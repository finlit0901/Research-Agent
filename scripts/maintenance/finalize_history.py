"""Bounded release edit: repair arithmetic and consolidate repeated source-backed passages."""

import argparse
import re
from collections import defaultdict
from copy import deepcopy
from datetime import date

from filelock import FileLock

from research.analysis import synthesis as syn
from research.api_scope import company_scope
from research.config import Settings, safe_error
from research.db import Database
from research.ingest.pdf import verify_target
from research.llm import LLM, inconsistent_revision
from research.prompts.analysis import CONSOLIDATE, RESTORE
from research.prompts.common import revision
from research.prompts.verification import AUDIT
from research.reports.monthly import write_exports
from research.service import now
from research.storage import read_cache, save_json
from research.telemetry import total_cost

RELEASE_VERSION = revision("editorial", CONSOLIDATE, RESTORE, AUDIT)
MISSING_SUMMARY = '근거를 갖춘 핵심 요약 또는 종합 판단이 필요하다.'


def restore_summary(cfg, content):
    """One bounded editorial call, using already approved paragraphs and their originals."""
    if any(p['section'] in ('핵심 요약', '종합 분석') for p in content['paragraphs']):
        return [], [], []
    used = {sid for p in content['paragraphs'] for sid in p['source_ids']}
    sources = {sid: content['sources'][sid] for sid in used}
    batches = list(syn.synthesis_batches(sources))
    if len(batches) != 1:
        return [], [{'paragraph': {}, 'reason': MISSING_SUMMARY}], []
    draft, usage = LLM(cfg).structured(syn.ReviewDraft,
        RESTORE,
        {'approved_paragraphs': content['paragraphs'], **batches[0]})
    draft.paragraphs = [p for p in draft.paragraphs if p.section == '핵심 요약'][:1]
    good, bad, events = syn.validate_paragraphs(cfg, draft, sources, set(sources))
    if not good and not bad:
        bad = [{'paragraph': {}, 'reason': MISSING_SUMMARY}]
    return good, bad, usage.get('events', []) + events


def problematic(paragraphs):
    grouped = defaultdict(list)
    for i, p in enumerate(paragraphs):
        grouped[(p['section'], tuple(sorted(p['source_ids'])))].append(i)
    affected = {i for group in grouped.values() if len(group) > 1 for i in group}
    affected.update(i for i, p in enumerate(paragraphs) if inconsistent_revision(p['text']))
    for section in ('과거 대비 전망 변화', '핵심 요약'):
        indexes = [i for i,p in enumerate(paragraphs) if p['section'] == section]
        if len(indexes) > 2:
            affected.update(indexes)
    return affected


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--as-of', default=str(now().date()))
    parser.add_argument('--allow-api', action='store_true')
    parser.add_argument('--max-usd', type=float, default=3)
    parser.add_argument('--run-id')
    args = parser.parse_args()
    if not args.allow_api or not 0 < args.max_usd <= 50:
        parser.error('Requires --allow-api and --max-usd in (0,50]')
    if args.run_id and not re.fullmatch(r'[A-Za-z0-9_-]{1,64}', args.run_id):
        parser.error('Invalid run ID')
    cfg, end = Settings.load(), date.fromisoformat(args.as_of)
    db = Database(cfg.database_url)
    directory = cfg.artifact("history_corpus") / args.as_of
    plan = read_cache(directory / 'plan.json')
    lock_path = directory / 'analysis.lock'
    directory = directory / 'runs' / args.run_id if args.run_id else directory
    results = read_cache(directory / 'results.json') or {}
    allowed = [c['stock_code'] for c in plan['companies']]
    assert set(results) == set(allowed), 'Finish all company runs first'
    with FileLock(str(lock_path), timeout=0):
        for code in allowed:
            row = db.monthly_analysis(end.replace(day=1), code)
            content = deepcopy(row['content'])
            if content.get('release_review', {}).get('version') == RELEASE_VERSION:
                continue
            backup = directory / 'release_originals' / f'{code}.json'
            if not backup.exists():
                save_json(backup, row)
            affected = problematic(content['paragraphs'])
            repaired, unresolved, events = [], [], []
            if affected:
                originals = [p for i,p in enumerate(content['paragraphs']) if i in affected]
                used = {sid for p in originals for sid in p['source_ids']}
                sources = {sid:content['sources'][sid] for sid in used}
                batches = list(syn.synthesis_batches(sources))
                assert len(batches) == 1, 'Editorial evidence exceeds one bounded request'
                with company_scope(cfg,code,allowed,directory/'usage.json',max_calls=2000,max_usd=args.max_usd):
                    draft, usage = LLM(cfg).structured(syn.ReviewDraft,
                        CONSOLIDATE,
                        {'paragraphs':originals, **batches[0]})
                    repaired, unresolved, audit_events = syn.validate_paragraphs(cfg,draft,sources,set(sources))
                    events = usage.get('events',[]) + audit_events
                if unresolved or not repaired:
                    # Keep already approved unique text, but never retain invalid arithmetic.
                    repaired = [p for p in originals if not inconsistent_revision(p['text'])]
                    unresolved = unresolved or [{'paragraph':{},'reason':'최종 편집 결과를 확보하지 못했다.'}]
                content['paragraphs'] = [p for i,p in enumerate(content['paragraphs']) if i not in affected] + repaired
            assert not any(inconsistent_revision(p['text']) for p in content['paragraphs'])
            summary_restored = False
            if not any(p['section'] in ('핵심 요약', '종합 분석') for p in content['paragraphs']):
                with company_scope(cfg,code,allowed,directory/'usage.json',max_calls=2000,max_usd=args.max_usd):
                    summary, summary_issues, summary_events = restore_summary(cfg, content)
                content['paragraphs'] = summary + content['paragraphs']
                summary_restored = bool(summary)
                unresolved += summary_issues
                events += summary_events
            original_cited = {sid for p in row['content']['paragraphs'] for sid in p['source_ids']}
            now_cited = {sid for p in content['paragraphs'] for sid in p['source_ids']}
            original_reports = {content['sources'][sid]['report_id'] for sid in original_cited if content['sources'][sid]['role'] != 'PRIOR'}
            now_reports = {content['sources'][sid]['report_id'] for sid in now_cited if content['sources'][sid]['role'] != 'PRIOR'}
            if original_reports - now_reports:
                unresolved.append({'paragraph':{},'reason':'최종 편집 과정에서 일부 인용 자료가 빠져 검토가 필요하다.'})
            status = 'REVIEW_REQUIRED' if unresolved else row['status']
            content['events'] += events
            content['estimated_usd'] = total_cost(content['events'])
            content['release_review'] = dict(version=RELEASE_VERSION, affected=len(affected),
                                             resulting_paragraphs=len(repaired), unresolved=unresolved,
                                             summary_restored=summary_restored)
            content['workflow']['review_required'] = status == 'REVIEW_REQUIRED'
            remaining = [r for r in content['validation'][-1]['rejected']
                         if not (summary_restored and r['reason'] == MISSING_SUMMARY)]
            content['validation'].append({'pass':'release', 'accepted':len(content['paragraphs']),
                'rejected':remaining + unresolved})
            content['coverage']['current_cited'] = len({content['sources'][sid]['report_id'] for sid in now_cited if content['sources'][sid]['role'] == 'CURRENT'})
            for key in ('current_reports','supplement_reports','historical_reports'):
                for report in content[key]:
                    if report.get('target_price') and report.get('target_status') != 'pdf_matched':
                        report.update(verify_target(report['target_price'],db.pages(report['id'])))
            content['render_version'] = syn.RENDER_VERSION
            markdown = syn.render_markdown(content)
            content['files'] = write_exports(cfg,f'reviews/{end:%Y-%m}/{code}',markdown)
            db.save_monthly(dict(id=row['id'],status=status,content=content,markdown=markdown))
            results[code]['status'] = status
            save_json(directory/'results.json',results)
            print(f'{code}: {status}, {len(affected)} editorial candidates, {len(content["paragraphs"])} final paragraphs',flush=True)


if __name__ == '__main__':
    try:
        main()
    except Exception as exc:
        print(safe_error(exc))
        raise SystemExit(1) from None
