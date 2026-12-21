from copy import deepcopy
from datetime import date, datetime
from types import SimpleNamespace

import pytest

from research.analysis.synthesis import ReviewDraft
from research.analysis.verification import fingerprint
from research.config import UserFacingError
from research.reports.summary_refresh import (
    create_plan,
    generate,
    input_key,
    publish,
    recheck_pages,
    replacement,
    run_plan,
    saved_input,
    verify_summary,
)
from research.storage import save_json


def content():
    sources = {f"CURRENT:{n}:point:0": dict(id=f"CURRENT:{n}:point:0", report_id=n,
                company="테스트기업", broker=n + "증권", role="CURRENT", page=1,
                published="2026-12-01", text="수주가 실적을 뒷받침한다.",
                quote="수주 증가가 실적을 뒷받침한다. 원가 부담과 계약 이행 여부를 함께 확인해야 한다.") for n in ("A", "B")}
    paragraph = dict(section="공통 투자포인트", heading="수주와 원가", text="수주와 원가를 함께 확인한다.", source_ids=list(sources))
    return dict(company="테스트기업", stock_code="123456", period_start="2026-12-01", period_end="2026-12-14",
                sources=sources, paragraphs=[paragraph], current_reports=[], supplement_reports=[],
                forecasts=[{"unchanged": True}], retrieval={"hits": []}, workflow={"retries": 1},
                events=[], limitations=["existing"])


def forbid(*args, **kwargs):
    pytest.fail("Unexpected paid API call")


def test_plan_uses_saved_rows_and_skips_missing_analysis_without_llm(monkeypatch):
    monkeypatch.setattr("research.reports.summary_refresh.LLM", forbid)
    monkeypatch.setattr("research.reports.summary_refresh.token_count", lambda x: len(str(x)))
    c = content()
    rows = {"123456": dict(stock_code="123456", company=c["company"], content=c, updated_at=datetime(2026,12,14)),
            "654321": dict(stock_code="654321", company="본문없음", content={**c,"paragraphs":[]},updated_at=datetime(2026,12,14))}
    db = SimpleNamespace(monthly_list=lambda m: list(rows.values()), monthly_analysis=lambda m,k:rows[k])
    plan = create_plan(SimpleNamespace(chat_model="gpt-6-luna"), db, date(2026,12,1))
    assert plan["ready"] == 1 and plan["skipped"] == 1 and plan["expected_calls"] == 2
    assert plan["reserved_usd"] > plan["estimated_usd"] > 0
    assert plan["paid_calls"] == 0


def test_manual_summary_is_not_used_as_model_input_and_bad_citations_excluded():
    c = content()
    c["summary_editorial"] = {"method": "source_reviewed_edit"}
    c["paragraphs"].insert(0, dict(section="핵심 요약",heading="수동",text="HANDWRITTEN",source_ids=list(c["sources"])))
    c["sources"]["bad"] = {**next(iter(c["sources"].values())), "id":"bad", "quote":"BAD ORIGINAL"}
    c["verification"] = {"issues":[{"kind":"citations","source_id":"bad"}]}
    payload, sources = saved_input(c)
    assert "HANDWRITTEN" not in str(payload) and "BAD ORIGINAL" not in str(payload)
    assert len(sources) == 2 and len(payload["existing_analysis"]) == 1


def test_generation_and_meaning_audit_are_cached_and_not_repeated(tmp_path, monkeypatch):
    c = content()
    candidate = {**c["paragraphs"][0], "section":"핵심 요약"}
    calls = []
    class FakeLLM:
        def __init__(self, cfg):
            pass
        def structured(self, schema, prompt, payload):
            calls.append("generate")
            assert payload["company"] == c["company"] and "passages" in payload
            return ReviewDraft(paragraphs=[candidate]), {"events":[{"estimated_usd":0.001}]}
    def validate(*args):
        calls.append("validate")
        return [candidate], [], [{"estimated_usd":0.001}]
    monkeypatch.setattr("research.reports.summary_refresh.LLM", FakeLLM)
    monkeypatch.setattr("research.reports.summary_refresh.validate_paragraphs", validate)
    first = generate(None,c,tmp_path)
    assert first == generate(None,c,tmp_path)
    assert calls == ["generate","validate"]
    updated = replacement(c,first,"gpt-6-luna","key")
    assert updated["summary_refresh"]["method"] == "llm_saved_evidence"
    for key in ("sources","forecasts","workflow","retrieval","current_reports"):
        assert updated[key] == c[key]
    assert updated["paragraphs"][1:] == c["paragraphs"]


def test_rejected_or_multiple_summaries_never_replace_existing_text(tmp_path, monkeypatch):
    c = content()
    candidate = {**c["paragraphs"][0],"section":"핵심 요약"}
    save_json(tmp_path/"draft.json", dict(draft={"paragraphs":[candidate,candidate]},events=[]))
    monkeypatch.setattr("research.reports.summary_refresh.LLM",forbid)
    monkeypatch.setattr("research.reports.summary_refresh.validate_paragraphs",forbid)
    result = generate(None,c,tmp_path)
    assert result["status"] == "REJECTED"
    with pytest.raises(UserFacingError):
        replacement(c,result,"gpt-6-luna","key")
    assert c["paragraphs"][0]["section"] == "공통 투자포인트"


def test_concurrent_update_is_not_overwritten():
    from contextlib import contextmanager
    c = content()
    current = SimpleNamespace(content=deepcopy(c),updated_at=datetime(2026,12,14,1),markdown="new",status="COMPLETE")
    @contextmanager
    def begin():
        yield SimpleNamespace(scalar=lambda query:current)
    db=SimpleNamespace(session=SimpleNamespace(begin=begin))
    row=dict(id="2026-12-01:123456",content=c,updated_at=datetime(2026,12,14))
    with pytest.raises(UserFacingError):
        publish(db,row,{"verification":{"status":"CHECKED"}},"replacement")
    assert current.content == c and current.markdown == "new"


def test_shared_budget_and_uncertain_usage_stop_before_paid_call(tmp_path, monkeypatch):
    c = content()
    row = dict(id="2026-12-01:123456",stock_code="123456",content=c,updated_at=datetime(2026,12,14))
    db=SimpleNamespace(monthly_analysis=lambda *args:row)
    cfg=SimpleNamespace(chat_model="gpt-6-luna",data_dir=tmp_path)
    from research.reports.summary_refresh import SUMMARY_VERSION, VERSION
    plan=dict(version=VERSION,summary_version=SUMMARY_VERSION,model=cfg.chat_model,month="2026-12",expected_calls=2,
              companies=[dict(status="READY",code="123456",original_updated_at=str(row["updated_at"]),
                              original_fingerprint=fingerprint(c),key=input_key(c,cfg.chat_model),reserved_usd=0.1)])
    monkeypatch.setattr("research.reports.summary_refresh.generate",forbid)
    with pytest.raises(UserFacingError,match="예산"):
        run_plan(cfg,db,plan,tmp_path,0.05)
    save_json(tmp_path/"usage.json",{"calls":[{"status":"STARTED"}]})
    with pytest.raises(UserFacingError,match="사용량"):
        run_plan(cfg,db,plan,tmp_path,2)


def test_published_summary_is_not_regenerated_on_resume(tmp_path, monkeypatch):
    from research.reports.summary_refresh import SUMMARY_VERSION, VERSION
    c=content()
    c["summary_refresh"]={"key":"done"}
    db=SimpleNamespace(monthly_analysis=lambda *args:{"content":c})
    cfg=SimpleNamespace(chat_model="gpt-6-luna",data_dir=tmp_path)
    plan=dict(version=VERSION,summary_version=SUMMARY_VERSION,model=cfg.chat_model,month="2026-12",expected_calls=2,
              companies=[dict(status="READY",code="123456",key="done")])
    monkeypatch.setattr("research.reports.summary_refresh.generate",forbid)
    assert run_plan(cfg,db,plan,tmp_path,2)=={"123456":{"status":"PUBLISHED"}}


def test_bounded_repair_uses_validator_feedback_and_keeps_same_source_rules(tmp_path, monkeypatch):
    c = content()
    candidate = {**c["paragraphs"][0], "section":"핵심 요약"}
    captures=[]
    class FakeLLM:
        def __init__(self, cfg):
            pass
        def structured(self,schema,prompt,payload):
            captures.append((prompt,payload))
            return ReviewDraft(paragraphs=[candidate]), {"events":[]}
    monkeypatch.setattr("research.reports.summary_refresh.LLM",FakeLLM)
    monkeypatch.setattr("research.reports.summary_refresh.validate_paragraphs",lambda *a:([candidate],[],[]))
    feedback=dict(previous_draft={"paragraphs":[candidate]},issues=[{"reason":"원문에 없는 필수조건"}])
    result=generate(None,c,tmp_path,feedback)
    assert result["status"]=="ACCEPTED"
    assert captures[0][1]["validation_issues"]==feedback["issues"]
    assert "1회 수정" in captures[0][0] and "원문" in captures[0][0]
    assert generate(None,c,tmp_path,feedback)==result and len(captures)==1


def test_pdf_recheck_adds_evidence_without_changing_existing_sources(tmp_path):
    import hashlib

    import pymupdf
    pdf=pymupdf.open()
    page=pdf.new_page()
    page.insert_textbox((50,50,500,500),"Revenue growth supports earnings. Contract execution and input costs remain relevant. "*4)
    path=tmp_path/"original.pdf"
    pdf.save(path)
    pdf.close()
    c=content()
    before=deepcopy(c)
    report=dict(stock_code=c["stock_code"],broker="A증권",published=date(2026,12,1),
                pdf_path=str(path),file_hash=hashlib.sha256(path.read_bytes()).hexdigest())
    db=SimpleNamespace(report=lambda rid:report)
    issues=[dict(kind="citations",report_id="A",page=1)]
    added=recheck_pages(db,c,issues)
    assert len(added)==1 and c==before
    source=next(iter(added.values()))
    assert source["previous_source_id"]=="CURRENT:A:point:0"
    assert "Contract execution" in source["quote"] and source["evidence_type"]=="pdf_page_recheck"
    report["file_hash"]="changed"
    assert recheck_pages(db,c,issues)=={}


def test_summary_verification_does_not_rerun_unchanged_financial_checks(monkeypatch):
    c=content()
    c["paragraphs"][0]["section"]="핵심 요약"
    c["paragraphs"].append({**c["paragraphs"][0],"section":"주요 리스크"})
    captured=[]
    def verify(db, probe):
        captured.append(probe)
        return dict(status="CHECKED",fingerprint="internal",rag={},issues=[])
    monkeypatch.setattr("research.reports.summary_refresh.verify_content",verify)
    assert verify_summary(None,c)==dict(status="CHECKED",issues=[])
    assert len(captured[0]["paragraphs"])==1
    assert not captured[0].get("forecasts") and not captured[0].get("current_reports")


def test_alphanumeric_stock_scope_stays_whitelisted_and_path_safe(tmp_path):
    from research.api_scope import company_scope, permitted
    cfg=SimpleNamespace(data_dir=tmp_path)
    with company_scope(cfg,"0039P0",["0039P0"],tmp_path/"usage.json",max_calls=2,max_usd=1):
        assert permitted(cfg,"0039P0") and not permitted(cfg,"005930")
    assert not permitted(cfg,"0039P0")
    for code in ("../abc","0039p0","0039P00"):
        with pytest.raises(UserFacingError):
            with company_scope(cfg,code,[code],tmp_path/"usage.json",max_calls=2,max_usd=1):
                pytest.fail("Invalid stock code accepted")


def test_second_repair_uses_last_draft_and_shared_ledger_with_all_costs(tmp_path, monkeypatch):
    from research.reports.summary_refresh import SUMMARY_VERSION, VERSION
    c = content()
    row = dict(id="2026-12-01:123456",stock_code="123456",content=c,updated_at=datetime(2026,12,14))
    cfg = SimpleNamespace(chat_model="gpt-6-luna",data_dir=tmp_path)
    db = SimpleNamespace(monthly_analysis=lambda *args:row,report=lambda *args:None)
    key = input_key(c,cfg.chat_model)
    plan = dict(version=VERSION,summary_version=SUMMARY_VERSION,model=cfg.chat_model,month="2026-12",expected_calls=2,
                companies=[dict(status="READY",code="123456",key=key,original_updated_at=str(row["updated_at"]),
                                original_fingerprint=fingerprint(c),reserved_usd=.01)])
    cache = tmp_path/"123456"/key[:16]
    save_json(tmp_path/"results.json",{"123456":{"status":"REJECTED","issues":[{"reason":"writing"}]}})
    monkeypatch.setattr("research.reports.summary_refresh.generate",forbid)
    # A second pass cannot bypass the required first attempt.
    assert run_plan(cfg,db,plan,tmp_path,2,repair=True,repair_attempt=2)["123456"]["status"]=="REJECTED"
    for index,directory in enumerate([cache,cache/"repair-1"]):
        save_json(directory/"result.json",{"status":"REJECTED","events":[{"estimated_usd":.001*(index+1)}]})
        save_json(directory/"draft.json",{"draft":{"last_attempt":index}})
    captured=[]
    def generate_last(cfg, content, directory, feedback):
        assert directory==cache/"repair-2" and feedback["previous_draft"]=={"last_attempt":1}
        from research.api_scope import ACTIVE
        assert ACTIVE.get()["ledger"]==tmp_path/"usage.json" and ACTIVE.get()["max_usd"]==2
        return dict(status="ACCEPTED",paragraphs=[{**c["paragraphs"][0],"section":"핵심 요약"}],
                    events=[{"estimated_usd":.003}],added_sources={})
    monkeypatch.setattr("research.reports.summary_refresh.generate",generate_last)
    monkeypatch.setattr("research.reports.summary_refresh.verify_summary",lambda *a:{"status":"CHECKED","issues":[]})
    monkeypatch.setattr("research.reports.summary_refresh.render_markdown",lambda *a:"markdown")
    monkeypatch.setattr("research.reports.summary_refresh.write_exports",lambda *a:{})
    monkeypatch.setattr("research.reports.summary_refresh.publish",lambda db,row,value,md:captured.append(value))
    assert run_plan(cfg,db,plan,tmp_path,2,repair=True,repair_attempt=2)["123456"]["status"]=="PUBLISHED"
    assert captured[0]["summary_refresh"]["attempts"]==3
    assert captured[0]["estimated_usd"]==pytest.approx(.006)
    with pytest.raises(UserFacingError,match="최대 2회"):
        run_plan(cfg,db,plan,tmp_path,2,repair=True,repair_attempt=3)


def test_uncompleted_source_verification_cannot_publish(tmp_path, monkeypatch):
    from research.reports.summary_refresh import SUMMARY_VERSION, VERSION
    c=content()
    row=dict(id="2026-12-01:123456",stock_code="123456",content=c,updated_at=datetime(2026,12,14))
    cfg=SimpleNamespace(chat_model="gpt-6-luna",data_dir=tmp_path)
    plan=dict(version=VERSION,summary_version=SUMMARY_VERSION,model=cfg.chat_model,month="2026-12",expected_calls=2,
              companies=[dict(status="READY",code="123456",key=input_key(c,cfg.chat_model),
                              original_updated_at=str(row["updated_at"]),original_fingerprint=fingerprint(c),reserved_usd=.01)])
    monkeypatch.setattr("research.reports.summary_refresh.generate",lambda *a,**k:dict(status="ACCEPTED",
                        paragraphs=[{**c["paragraphs"][0],"section":"핵심 요약"}],events=[]))
    monkeypatch.setattr("research.reports.summary_refresh.verify_summary",lambda *a:{"status":"NO_DATA","issues":[]})
    monkeypatch.setattr("research.reports.summary_refresh.publish",forbid)
    monkeypatch.setattr("research.reports.summary_refresh.write_exports",forbid)
    result=run_plan(cfg,SimpleNamespace(monthly_analysis=lambda *a:row),plan,tmp_path,2)
    assert result["123456"]["status"]=="SOURCE_REVIEW_REQUIRED"


def test_parse_failure_reserves_cost_without_claiming_success_or_resetting_usage(tmp_path):
    from research.reports.summary_refresh import account_parse_failure
    c=content()
    cache=tmp_path/"123456"/"original"
    save_json(cache/"before.json",{"stock_code":"123456","content":c})
    prior=dict(stock_code="999999",stage="Audit",status="COMPLETE",event={"estimated_usd":.1})
    failed=dict(stock_code="123456",stage="ReviewDraft",status="FAILED",event=None,error="ValidationError")
    save_json(tmp_path/"usage.json",{"calls":[prior,failed],"estimated_usd":.1})
    cfg=SimpleNamespace(chat_model="gpt-6-luna")
    result=account_parse_failure(cfg,tmp_path,{"code":"123456","reserved_usd":.02},cache)
    from research.reports.summary_refresh import read_usage
    usage=read_usage(tmp_path/"usage.json")
    assert usage["calls"][0]==prior and usage["calls"][1]["status"]=="FAILED_ACCOUNTED"
    assert usage["calls"][1]["error"]=="ValidationError"
    assert result["status"]=="REJECTED" and result["events"][0]["usage"] is None
    assert usage["estimated_usd"]>=.12
    account_parse_failure(cfg,tmp_path,{"code":"123456","reserved_usd":.02},cache)
    assert read_usage(tmp_path/"usage.json")==usage
    failed.update(error="APITimeoutError")
    save_json(tmp_path/"usage.json",{"calls":[prior,failed],"estimated_usd":.1})
    with pytest.raises(UserFacingError,match="형식 오류"):
        account_parse_failure(cfg,tmp_path,{"code":"123456","reserved_usd":.02},cache)


def test_rechecked_native_evidence_replaces_old_quote_and_remaps_saved_analysis(tmp_path,monkeypatch):
    c=content()
    old_id=next(iter(c['sources']))
    new_id=old_id+':pdf_recheck:hash'
    native={**c['sources'][old_id],'id':new_id,'quote':'Canonical PDF page text with directly verified wording.',
            'previous_source_id':old_id,'evidence_type':'pdf_page_recheck'}
    class FakeLLM:
        def __init__(self,cfg):pass
        def structured(self,schema,prompt,payload):
            ids={s['id'] for s in payload['sources']}
            assert new_id in ids and old_id not in ids
            assert payload['existing_analysis'] and new_id in payload['existing_analysis'][0]['source_ids']
            assert new_id in payload['previous_draft']['paragraphs'][0]['source_ids']
            return ReviewDraft(paragraphs=[]),{'events':[]}
    monkeypatch.setattr('research.reports.summary_refresh.LLM',FakeLLM)
    result=generate(None,c,tmp_path,dict(issues=[],rechecked_sources={new_id:native},
                                        previous_draft={'paragraphs':c['paragraphs']}))
    assert result['status']=='REJECTED'  # Empty model output still cannot publish.
    assert old_id in c['sources'] and new_id not in c['sources']
