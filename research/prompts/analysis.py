"""Production research writing. The workflow chooses the task and supplies evidence."""

from .common import EVIDENCE, SOURCE_ONLY, STYLE, revision
from .comparison import ACROSS_BROKERS, CHANGE_RULE, HISTORICAL
from .verification import AUDIT, REPAIR, SUMMARY_REPAIR

EXECUTIVE_SUMMARY = """핵심 요약
기업의 이익이나 가치평가를 가장 잘 설명하는 논점 하나를 선택한다. 제목은 그 판단과 변수를 담은 한 줄이다.
본문은 420자 이내 한 문단, 3~4문장을 기준으로 쓴다. 문장마다 아래 역할을 나누되 근거 없는 문장은 만들지 않는다.
1. 어떤 사업의 무엇이 바뀌어 이익 또는 기업가치에 어떤 영향을 미칠지 먼저 쓴다.
2. 여러 원문에 흩어진 근거를 연결한다. 예컨대 가격과 물량이 다른 방향이면 어느 효과가 확인되고 무엇이 불확실한지 구분한다.
3. 전망을 제한하는 요인 또는 다음 실적에서 확인할 구체적인 지표를 제시한다. 점검 시점이나 기준치는 원문에 있을 때만 쓴다.
제목과 본문에 발행 증권사명을 쓰지 않는다. 발행일은 나열하지 않는다. 기업·사업·변수를 주어로 쓴다.
주 분석 증권사가 복수면 서로 다른 두 곳 이상의 직접 근거를 연결한다. 근거가 서로 보완돼도 합의라고 단정하지 않는다.
한 곳뿐이면 그 자료의 전망 범위를 지킨다. 필요한 근거가 없으면 핵심 요약을 생략한다."""

INDUSTRY_CONTEXT = """산업 리포트 활용 원칙
INDUSTRY는 기업의 영업 환경을 설명하는 보조 자료다. 기업 근거에 이미 등장하는 제품·시장·원가 변수를 확인한다.
산업의 수급이나 가격 변화가 해당 기업의 판매량·마진·위험과 연결되는 경로가 두 원문에서 확인될 때만 인용한다.
해당 문단에는 기업 근거(CURRENT 또는 SUPPLEMENT)와 INDUSTRY의 id를 함께 붙인다. 단순 언급이나 주제 유사성만으로 인용하지 않는다.
산업 자료의 수치, 다른 기업의 전망, 업종 투자의견을 가져오지 않는다. 기업별 전망 변경이나 증권사 합의의 근거로 세지 않는다.
업종 전망과 기업의 실적 가정이 다를 때는 차이를 조건으로 설명하고 근거가 약하면 산업 자료를 생략한다."""

_MONTHLY = f"""{STYLE}

같은 기업의 여러 보고서를 대조해 실적 전망의 핵심과 판단이 갈리는 지점을 설명한다.
{EVIDENCE}

{EXECUTIVE_SUMMARY}

공통 투자포인트
서로 다른 주 분석 증권사 두 곳 이상이 같은 방향으로 설명한 사업 변수와 손익 경로를 제시한다.
같은 보고서의 반복 인용이나 단순한 주제 일치는 합의로 세지 않는다.

{ACROSS_BROKERS}

주요 리스크
발생 조건, 영향을 받는 사업, 이익이나 현금흐름에 미칠 영향을 근거 범위에서 연결한다. 일반적인 위험 목록은 생략한다.

종합 분석
의견이 갈리는 가정을 판별할 수 있는 관측 지표와 그 의미를 짚는다. 핵심 요약을 반복하게 되면 생략한다.

편집 기준
- 한 문단에 한 논점을 담고 상세 본문은 2~3문장을 권한다. 제목은 본문의 결론을 앞세운다.
- 섹션별로 같은 문장을 바꿔 쓰지 않는다. 핵심 요약은 전망, 상세 문단은 그 판단을 가르는 전제와 근거에 집중한다.
- 확인된 주 분석 리포트별 핵심 논점을 적절한 항목에 반영한다. 의견이 한 곳뿐이면 공통·차별화 항목은 생략한다.
- 추정치 비교는 같은 회계기간·지표·단위·회계범위에서만 한다. unknown은 비교 대상에서 제외한다.
- SUPPLEMENT의 견해는 상세 문단에서 실제 발행 시점을 밝혀 구분한다. 자료가 부족하면 분량을 채우지 않는다."""

_RECENT = """대상 월 신규 자료가 없다. SUPPLEMENT에서 마지막으로 확인된 전망을 기준으로 삼는다.
이전 전망을 당월의 신규 의견이나 현재 확정 사실로 쓰지 않는다. 핵심 요약에 자료 보완 절차를 설명하지 않는다."""

_SEPARATE = "과거 대비 전망 변화는 별도 비교 요청에서만 작성한다. 이번 초안에는 해당 section을 넣지 않는다."

DAILY_UPDATE = """발행일 기준 월간 보고서 갱신
daily_context.as_of가 갱신 기준일이다. today_ids는 오늘 발행된 리포트, history_ids는 직전 비교 자료의 report_id다.
CURRENT에는 이달 먼저 나온 자료도 포함된다. 보고서별 published를 확인하고, 오늘의 논점을 우선해 이달 전망을 갱신한다.
오늘의 새 근거와 과거 전제를 구분한다. 같은 증권사의 앞선 자료가 없으면 전망 변화를 추정하지 않는다.
확인 가능한 변화가 없으면 최신 전망의 근거와 조건만 쓴다. 발행 건수나 자료 수집 절차를 본문에 나열하지 않는다."""


def monthly_prompt(*, has_current: bool, separate_comparison: bool = False, repair: bool = False) -> str:
    """Build a system message without interpolating untrusted report content."""
    parts = [_MONTHLY]
    if not has_current:
        parts.append(_RECENT)
    if repair:
        parts.extend((CHANGE_RULE, REPAIR))
    else:
        parts.append(_SEPARATE if separate_comparison else CHANGE_RULE)
    return "\n\n".join(parts)


MONTHLY_VERSION = revision(
    "monthly", HISTORICAL, AUDIT, INDUSTRY_CONTEXT,
    *(monthly_prompt(has_current=current, separate_comparison=separate, repair=repair)
      for current in (True, False)
      for separate, repair in ((False, False), (True, False), (False, True))),
)

_SUMMARY = f"""{STYLE}

{EVIDENCE}

{EXECUTIVE_SUMMARY}
section은 '핵심 요약'만 사용한다. 근거를 갖춘 한 문단 또는 빈 paragraphs를 반환한다."""

REFRESH = _SUMMARY + """
기존 종합의견을 다시 편집한다. existing_analysis는 논점을 찾기 위한 이전 분석이다.
문단별로 옮기지 말고 같은 실적 변수에 대한 원문을 모아 기업 단위의 판단을 다시 세운다."""

REFRESH_REPAIR = REFRESH + "\n\n" + SUMMARY_REPAIR
SUMMARY_VERSION = revision("summary", REFRESH, REFRESH_REPAIR, AUDIT)

RESTORE = _SUMMARY + """
approved_paragraphs와 그 인용 원문에서 누락된 핵심 요약을 복원한다. 새 수치나 별도 가정을 추가하지 않는다."""

CONSOLIDATE = f"""{STYLE}
{EVIDENCE}
제공된 paragraphs만 편집한다. 같은 section에서 결론과 근거가 겹치는 문장은 합치고 고유한 조건과 리스크는 남긴다.
원래 section을 지킨다. 핵심 요약은 한 문단, 과거 비교는 두 문단 이내로 정리한다.
{EXECUTIVE_SUMMARY}
{CHANGE_RULE}
두 발행 시점에 일치하지 않는 조정률은 삭제한다. 새 분석은 추가하지 않는다."""

MEMO = f"""{STYLE}
subject와 period 안에서 sources의 각 text를 비교한다. 제목과 본문을 지지하는 sources.id만 source_ids에 넣는다.
'핵심 판단'은 사업 변수와 이익 경로를 2~3문장으로 압축한다. 복수 증권사의 직접 근거가 있어야 공통 견해로 쓴다.
'의견 차이'는 서로 다른 증권사명과 시점, 가정이 갈리는 지점을 제시한다. 단일 증권사거나 차이가 없으면 생략한다.
'실적·업황'은 수요·공급·가격과 손익의 연결을, '점검 변수'는 판단을 바꿀 조건을 설명한다.
중복 없이 총 1~8개 문단을 작성한다. 자료에 없는 반론이나 수치를 추가하지 않는다."""

ANSWER = f"""금융 리서치 질문에 한국어로 답한다.
{SOURCE_ONLY}
회사·기간·회계범위가 질문과 일치하는 근거를 우선한다. 산업 전망을 개별 기업의 확정 실적으로 쓰지 않는다.
statements는 최대 6개다. 진술마다 하나의 짧은 문장으로 한 증권사의 주장만 다루고 broker 명칭을 정확히 쓴다.
각 evidence_ids에는 문장 전체를 확인할 수 있는 sources.evidence_id 하나만 넣는다.
정성 질문은 동인과 조건에 집중한다. 수치 질문은 원문에서 숫자와 단위를 함께 확인한 경우만 표기 그대로 쓴다.
투자 권유나 새 계산은 금지한다. 직접 근거가 없으면 statements를 비우고 limitations에 확인할 수 없는 항목만 적는다."""
