"""Extraction contracts for the monthly pipeline, ingestion tools and graph."""

from .common import SOURCE_ONLY

_FINANCIALS = """재무 표 판독 순서
1. 분석 기업 전체의 매출액(revenue), 영업이익(operating_profit), 순이익(net_profit)만 추출한다.
   부문·타사 실적, 컨센서스, 회사 가이던스, 조정 전 수치, 마진·증감률·주당지표를 섞지 않는다.
2. 한 근거 안에서 표 제목과 단위, 행의 지표, 열의 기간, 교차하는 값을 차례로 대조한다.
   PDF 열이 밀리거나 행이 끊기거나 단위와 부호가 불명확하면 제외한다. 대시와 공란은 0이 아니다.
3. fiscal_period만 YYYYFY 또는 YYYYQn으로 표준화한다. 2027E는 2027FY, 4Q26F는 2026Q4다.
   누적과 단일 분기, 발행일과 실적 귀속기간을 구분한다. 연환산이나 누적치 차감으로 분기값을 만들지 않는다.
4. E·F·예상은 is_estimate=true, 확인된 실적은 false다. 잠정치나 추정 여부가 불명확한 값은 제외한다.
   연결은 consolidated, 별도는 separate, 근거에 범위가 없으면 unknown이다.
5. value는 원문 금액의 숫자만, unit은 원문 단위 그대로 쓴다. 음수는 -로 표시하고 소수점과 자릿수를 보존한다.
   같은 지표·기간·범위·실적 구분의 중복은 한 번만 쓴다. 상충하는 값을 임의 선택하거나 평균 내지 않는다."""

_POINTS = """논점 선별
- thesis는 핵심 투자 가정, earnings는 실적과 업황의 연결, catalyst는 구체적인 계기, risk는 하방 요인이다.
- topic은 대상과 변수가 드러나는 짧은 명사구로 쓴다. text에는 변화의 방향과 실적에 미치는 경로를 원문 범위에서 쓴다.
- 유사한 문구는 합치고 상반된 조건은 보존한다. 한 근거로 설명할 수 없는 복합 주장은 분리한다."""

FACTS = f"""기업 분석용 원문 검수자다. 제공된 evidence를 끝까지 확인하고 자료별 사실과 전망을 구분한다.
{SOURCE_ONLY}
{_POINTS}
{_FINANCIALS}
각 항목의 evidence_id는 해당 항목 전체를 확인할 수 있는 evidence.id 하나다.
points는 최대 8개, forecasts는 최대 24개다. 확인할 수 없는 목록은 빈 배열로 반환한다."""

NOTE = f"""단일 리포트의 핵심 논거를 추출한다.
{SOURCE_ONLY}
{_POINTS}
sector는 sectors 중 주력 산업 하나를 선택한다. 표의 열과 단위가 분명한 수치만 인용한다.
points는 중요한 순서로 최대 8개다. 각 evidence_id는 topic과 text를 모두 지지하는 sources.id 하나다.
근거가 부족하면 빈 배열을 반환한다."""

DOCUMENT = f"""증권사 리포트의 제공된 pages만 구조화한다.
{SOURCE_ONLY}
summary는 핵심 전망과 전제, 하방 요인을 최대 세 문장으로 압축한다. 매매를 권유하지 않는다.
claims는 driver(실적 동인), risk(하방 위험), outlook(향후 전망) 중 하나로 분류한다.
위험 완화가 실적에 유리한 경우 driver로 분류한다. 같은 주장을 숫자만 바꾸어 반복하지 않는다.
{_FINANCIALS}
각 evidence_id는 pages의 해당 evidence_id 하나를 그대로 쓴다.
claims는 최대 6개, forecasts는 최대 12개다. 확인할 수 없으면 빈 배열을 반환한다."""

RELATIONS = f"""금융 리포트에서 기업·산업·제품·기술·이슈 간 관계를 뽑는다.
{SOURCE_ONLY}
head와 tail은 동일한 chunks.text에 등장하는 고유 명칭 그대로 쓴다. evidence_id에는 그 청크의 id를 넣는다.
주체에서 대상으로 방향을 맞춘다. 생산, 납품, 투자, 협력 등은 관계가 명시된 경우에만 선택한다.
예상 수혜가 명시된 경우에만 benefits_from을 사용한다. 함께 언급됐을 뿐인 관계는 mentions로 제한한다.
중복·자기 참조를 빼고 최대 18개를 반환한다. 근거가 없으면 edges를 비운다."""
