# 리서치 데스크 실행 가이드

명령은 프로젝트 루트의 PowerShell에서 실행합니다. 기본 설치는 [README](../README.md#로컬-실행)를 참고하세요. 하위 폴더에 있는 Python 작업은 `python -m 패키지.모듈` 형식으로 실행합니다.

## 진입점

| 목적 | 명령 또는 파일 | 동작 |
| --- | --- | --- |
| 보고서 열람 | `.\start.bat` | 웹 서버를 시작하고 브라우저를 엽니다. |
| Studio 조회 | `.\start-studio.bat` | 읽기 전용 그래프를 엽니다. |
| 수집 및 검색 도구 | `.\.venv\Scripts\python.exe cli.py --help` | 가능한 하위 명령을 표시합니다. |
| 월간 작업 관리 | `.\.venv\Scripts\python.exe -m scripts.service --help` | 갱신·상태 조회 옵션을 표시합니다. |
| 예약 실행 | `scheduled_collect.py` | 기존 Windows 작업 스케줄러에서 쓰는 진입점입니다. 인수 없이 실행하면 `daily`를 실행합니다. |

## 폴더 구조

프로그램 코드는 `research/`, 수집 자료와 실행 기록은 `data/`, 열람용 파일은 `output/`에서 관리합니다. 기본 위치는 프로젝트 루트입니다.

| 작업 | 확인할 위치 |
| --- | --- |
| 수집 · 분석 · 발행 | [ingest](../research/ingest/) → [search](../research/search/) → [analysis](../research/analysis/) → [reports](../research/reports/) |
| LangGraph 실행 | [pipeline.py](../research/workflows/pipeline.py)에서 작업을 선택하고 [company.py](../research/workflows/company.py)에서 기업별 분석을 진행합니다. [repair.py](../research/workflows/repair.py)는 오류 유형을 판별합니다. |
| 모델과 프롬프트 | [llm.py](../research/llm.py) · [prompts](../research/prompts/README.md) |
| 작업 설정과 실행 잠금 | [service.py](../research/service.py) · [일일·월간 작업](../research/reports/review_service.py) |
| 저장과 내보내기 | [파일과 경로](../research/storage.py) · [본문과 인용](../research/reports/markdown.py) · [PDF·HTML 변환](../research/reports/reporting.py) |
| 웹 화면 · 조회 API | [web](../web/) · [조회 API](../research/web/routes.py) · [분석 데이터 구성](../research/web/reader.py) |
| 일괄 작업 · 점검 | [scripts](../scripts/) · [테스트](../tests/) · [검색 평가](../evaluation/) |

### 웹 화면과 조회 API

[웹 진입점](../web/index.html)에서 화면별 스크립트와 스타일을 불러옵니다. 별도 프런트엔드 빌드 없이 FastAPI가 정적 파일을 제공합니다.

| 변경할 기능 | 동작 | 스타일 |
| --- | --- | --- |
| 기업 목록 · 검색 · 정렬 | [companies.js](../web/js/companies.js) | [base.css](../web/css/base.css) |
| 종합 의견 · 목표주가 · 증권사 비교 | [report.js](../web/js/report.js) | [report.css](../web/css/report.css) |
| 실적 추정 · 원본 표 보기 | [forecasts.js](../web/js/forecasts.js) | [tables.css](../web/css/tables.css) |
| 보관함 · 원문 검색 | [library.js](../web/js/library.js) · [search.js](../web/js/search.js) | [library.css](../web/css/library.css) |
| 화면 전환 · 단축키 · 인쇄 | [app.js](../web/js/app.js) · [shared.js](../web/js/shared.js) | [responsive.css](../web/css/responsive.css) |

목표주가의 **평균 대비**는 `(증권사 목표주가 ÷ 전체 평균 목표주가 − 1) × 100`입니다. 집계 대상은 원문과 대조한 목표주가입니다. 막대를 선택하면 **증권사 비교** 탭에서 해당 행을 강조합니다.

분석 결과와 발행 파일이 서로 다른 컴퓨터에 있는 경우, 다운로드 시 등록된 종목·월·파일 경로가 일치하는 월간 보고서만 저장된 분석으로 다시 만듭니다. 생성 파일은 `output/monthly/reader/`와 `output/pdf/monthly/reader/`에 보관합니다. 이 과정에서 모델을 호출하거나 DB의 분석을 변경하지 않습니다.

### 데이터와 결과물

| 경로 | 용도 | 정리할 때 주의할 점 |
| --- | --- | --- |
| `data/pdf/` | 원본 PDF | DB에서 경로를 참조합니다. 원문 열람과 재검증에 필요합니다. |
| `data/chroma/` | 로컬 ChromaDB 벡터 색인 | 삭제 후 다시 만들면 문서 임베딩 비용이 생깁니다. 서버 모드는 `CHROMA_HOST`로 지정합니다. |
| `data/cache/` | 발행 목록, 업종 정보, 검색어 벡터, 관계 추출 결과, 키워드 색인 | `lexical.sqlite`는 로컬에서 재구축할 수 있습니다. 임베딩·관계 추출 캐시는 재생성 시 비용이 들 수 있습니다. |
| `data/runs/` | 수집 상태, 월간 자료, 기업별 검토 기록, 시총 순위 | `workflows/`는 중단 지점과 완료 상태, `reviews/daily/`는 일일 사용량, `logs/`는 웹·예약 실행 로그입니다. |
| `data/studio/` | Studio 실행 세션, 접속 설정, 사용량 | 비공개로 관리합니다. |
| `data/lab/` | 검색 평가, 과거 자료 확장, 요약 수정, 유지보수 기록 | 실험 재현 및 이전 결과 확인에 사용합니다. |
| `data/ocr_models/` | 한글·영문 OCR 언어 데이터 | 이미지 PDF 처리에 필요합니다. |
| `output/monthly/` · `output/pdf/monthly/` | HTML·Markdown 및 PDF | `reviews/연월/종목코드`에 월간 보고서가 있습니다. 기간별 일괄 발행본은 `companies/`와 `sectors/`로 나뉩니다. |

기존 설치에서 `data/workflows` 등 이전 위치에 자료가 있으면 해당 위치를 계속 사용합니다. 새 설치는 위 구조를 따릅니다. 경로는 [config.py의 DATA_GROUPS](../research/config.py)에서 관리합니다. 같은 항목을 이전 위치와 새 위치에 동시에 두면 충돌을 알립니다. 실행 중인 서비스의 파일을 수동으로 이동하지 마세요.

`.venv`는 웹·일일 작업, `.venv-studio`는 LangGraph Studio 개발 서버, `tests/node_modules`는 웹 화면 테스트에 사용합니다. 이 환경과 로컬 데이터, 생성 파일은 Git에서 제외됩니다.

## 설정

- `.env`에 DB 접속 정보를 넣습니다. 기존 환경변수가 같은 이름으로 설정되어 있다면 그 값이 우선합니다.
- `config/collection_jobs.example.json`을 `config/collection_jobs.json`으로 복사하면 다운로드·분석 동시 처리 수와 분석 예산을 조정할 수 있습니다. 서비스와 Studio는 별도 실행 예산을 사용합니다.
- 설정 파일을 생략하면 기본값을 사용합니다. 설정이나 사용량 파일이 손상되면 실행을 중단합니다. 사용량 파일은 누적 비용을 기록하므로 기존 기록을 보존한 채 복구하세요.
- 일반 분석 작업은 `data/api_paused.json`이 있으면 유료 호출을 차단합니다. 별도 예산을 부여한 Studio 실행과 검색 전용 임베딩 설정은 각각 확인하세요.
- 검색어 임베딩은 `RESEARCH_SEMANTIC_SEARCH_ENABLED=true`와 `RESEARCH_SEARCH_API_KEY`를 함께 설정해야 합니다. 새로운 검색어는 비용을 발생시킬 수 있습니다.

## 일일 갱신

한국 시간으로 오늘 발행된 산업 리포트를 공통으로 수집하고 기업 리포트는 종목코드별로 묶습니다. 같은 날 입력이 바뀌지 않은 기업은 제외합니다. 초기화한 DB에서 아래 명령으로 당일 목록과 기존 저장 자료를 미리 확인할 수 있습니다. API 중지 중에도 사용할 수 있고 PDF 다운로드, 임베딩, GPT 호출, DB 갱신은 없습니다. 실제 실행 시 새로 수집한 산업 자료에 따라 갱신 대상이 달라질 수 있습니다.

```powershell
.\.venv\Scripts\python.exe -m scripts.service daily --plan
```

| 항목 | 의미 |
| --- | --- |
| `listed` | 오늘 발행 목록의 중복 제거 후 기업 리포트 수 |
| `industry.listed` / `industry.stored` | 당일 산업 목록 건수 / 계획 조회 시 이미 처리된 PDF 수 |
| `total` / `cached_companies` | 이번 처리 대상 기업 수 / 변경이 없어 생략한 종목코드 |
| `reusable_history` | 보유한 직전 자료 중 재사용할 수 있는 건수 |
| `history_needed` | 최대 5건을 채우기 위한 부족분. 실제 다운로드 성공 건수는 원문 공개 상태에 따라 달라집니다. |

실행 예시입니다. 각 명령은 독립 실행이며 임베딩·분석 비용이 발생할 수 있습니다.

```powershell
# 대상 중 한 기업만 처리
.\.venv\Scripts\python.exe -m scripts.service daily --max-companies 1
# 남은 기업 처리
.\.venv\Scripts\python.exe -m scripts.service daily
```

- 오늘 리포트가 3건이고 과거 자료가 없다면, 어제까지 365일 범위에서 최대 5건을 찾아 총 8건을 분석합니다. 과거 자료가 이미 2건이면 3건만 추가 확보합니다.
- 이번 달 기존 자료 전체를 유지합니다. 직전 5건에 들어간 당월 자료는 중복 분석하지 않습니다. 이전 달 자료는 보완 자료로 표시하고, 그 밖의 과거 자료는 필요에 따라 RAG로 검색합니다.
- 본문이 너무 짧거나 외부 링크뿐인 자료는 5건에 포함하지 않습니다. 자료가 부족하면 확보한 범위에서만 분석합니다. 당일 원문이 전혀 읽히지 않거나 당일 근거를 인용한 승인 문단이 없으면 이전 발행본을 유지합니다.
- 같은 날 입력이 같으면 재실행을 건너뜁니다. 추가 발행, 원문 변경, 수집 실패 등으로 다시 처리할 때 기존 PDF와 인덱스, 추출 캐시를 재사용합니다. 종목이 여러 개면 순차 처리하며 한 기업의 실패는 별도로 기록합니다.
- Studio에서 `research_pipeline` → **오늘 발행 리포트**를 선택합니다. `Max Companies`에 **0**을 입력하면 미처리 기업 전체를 순서대로 분석합니다. 비워 두면 1개, 양수는 지정한 수까지 처리합니다. 이미 완료한 기업은 입력 자료가 바뀌지 않으면 건너뜁니다.
- 같은 데이터 폴더의 Studio `research_pipeline`(종목·오늘 발행), CLI `daily`와 일일 예약 작업이 한국 시간 하루 **3달러**의 추정 예산을 공유합니다. 호출 횟수에는 제한이 없습니다. CLI의 `analysis_budget_usd`가 더 낮으면 해당 한도를 적용합니다. 공개 사이트의 검색은 별도로 관리합니다.
- 일일 작업 상태는 `data/runs/reviews/daily/YYYY-MM-DD/status.json`, 일일 API 사용량은 같은 폴더의 `usage.json`에 기록합니다. 요청 시점의 한국 날짜를 기준으로 집계하며 자정에 새 예산을 적용합니다. 스레드 생성이나 재시작으로 예산이 초기화되지 않습니다.
- 호출 전 예상액을 확보하고 응답의 토큰 사용량으로 정산합니다. 진행 중이거나 사용량을 확인하지 못한 요청은 예약액으로 남습니다. 다음 요청의 예상액이 잔여 예산을 넘으면 중지합니다. 실제 청구액은 공급자의 과금 내역과 차이가 날 수 있습니다. `Finish.pipeline_result`에서 당일 사용액(`estimated_usd`), 예약액(`held_usd`), 잔여 예산(`remaining_usd`)을 확인합니다.
- 모델 응답이 비었거나 형식이 잘못되면 해당 요청만 최대 두 번 다시 시도합니다. 응답 거절은 재시도하지 않습니다. 오늘 발행 모드에서 응답 형식을 끝내 확인할 수 없는 기업은 발행을 보류하고 다음 기업으로 넘어갑니다. `Finish → pipeline_result → failed_companies`에서 보류한 종목코드를 확인할 수 있습니다. 같은 날 다시 실행하면 이미 완료한 기업은 기존 자료가 바뀌지 않은 경우 건너뜁니다.
- 예산 소진이나 일시적인 연결 오류로 작업이 중단되면 원인이 해소된 후 기존 스레드의 `Continue`로 중단 지점부터 재개합니다.
- 예약은 별도로 등록해야 합니다. PC 예약은 로그인된 Windows에서만 실행됩니다. 서버에서 사용할 때는 배포한 프로젝트 루트를 작업 디렉터리로 지정해 가상환경의 `python -m scripts.service daily`를 예약합니다. 자동 실행이 중지된 환경에서는 중지 설정을 그대로 따릅니다.

### 기업 분석에서 산업 자료를 확인하는 방법

1. Studio에서 새 스레드를 열고 `research_pipeline` → **오늘 발행 리포트**를 선택합니다. `Company`와 `Month`는 비워 두고 `Max Companies`로 처리 기업 수를 지정합니다. 이 값은 당일 산업 자료 수집 건수에 영향을 주지 않습니다.
2. `CollectIndustry`가 당일 산업 PDF를 처리하고 ChromaDB와 키워드 색인을 동기화합니다. 기존 PDF와 벡터는 재사용합니다. 신규 문단과 검색어의 임베딩은 실행 예산에 포함됩니다. 산업 PDF 전체를 별도 GPT 보고서로 생성하지 않습니다.
3. 종목 분석과 일일 갱신 모두 `CompanyAnalysis → IndustryContext`에서 저장된 산업 자료를 검색합니다. **종목 분석**을 단독 실행할 때는 산업 목록을 다시 수집하지 않습니다. 수집 기업 자료 중 가장 최근의 사용 가능한 원문 발행일을 포함한 30일을 대상으로 합니다. 신규 기업 자료가 없으면 보완 자료의 최신 발행일이 기준입니다.
4. 업종·기업명·사업 주제로 후보를 좁힌 뒤 벡터와 키워드로 검색합니다. 기업 논점과 공통 주제가 있고 기업명이 등장하거나 업종이 일치하는 문단, 또는 공통 주제가 둘 이상인 문단을 선별합니다. 원문과 페이지를 대조한 뒤 리포트당 한 문단, 최대 세 문단을 전달합니다.
5. `Finish → pipeline_result`에서 `industry`의 수집 내역과 `companies[].industry`의 검색 건수(`retrieved`) 및 승인된 본문 인용 건수(`cited`)를 확인합니다. 실제 인용분만 웹 **참고 리포트 → 산업 참고**에 표시합니다. 산업 자료는 기업 실적·목표주가·증권사 수·동일 증권사 전망 변화에 포함하지 않습니다.

산업 자료만 있는 날은 `INDUSTRY_ONLY`로 끝납니다. 외부 링크는 `external`로 구분합니다. 산업 목록 또는 색인 오류가 있으면 `PARTIAL`과 세부 상태를 확인하세요. 산업 근거가 부족하면 기업 자료만 사용합니다. 예산 소진 또는 실행 중지 시 추가 호출을 중단합니다.

## 수집과 분석

PDF 수집만 시험하려면 아래와 같이 수량을 제한하세요. 네이버에서 자료를 내려받아 로컬 파일과 DB에 저장합니다.

```powershell
.\.venv\Scripts\python.exe cli.py collect --category company --stock-code 005930 --limit 2
.\.venv\Scripts\python.exe cli.py status
```

월별 처리 상태와 기업별 워크플로 상태를 확인합니다. 아래의 연월과 코드는 예시입니다.

```powershell
.\.venv\Scripts\python.exe -m scripts.service status --month 2026-12
.\.venv\Scripts\python.exe -m scripts.service workflow-status --month 2026-12 --stock-code 005930
```

아래 표의 모듈은 `.\.venv\Scripts\python.exe -m` 뒤에 붙여 사용합니다. 실제 분석, 색인, 보고서 생성은 API 비용이 발생하거나 저장 결과를 갱신할 수 있습니다.

| 모듈 | 용도 |
| --- | --- |
| `scripts.service` | `update --month YYYY-MM`으로 수집부터 발행까지 실행합니다. `--existing-only`는 기존 자료를 사용합니다. |
| `scripts.collect_month` | `--start`, `--end`로 지정한 기간의 자료를 수집합니다. |
| `scripts.analyze_month` | 저장 자료를 분석하고 선택적으로 발행합니다. |
| `scripts.top_companies` | 시가총액 상위 기업의 `collect`, `run`, `status`를 지원합니다. |
| `scripts.history_corpus` | 과거 자료 확장 계획 작성, 수집, 분석을 나누어 실행합니다. |
| `research.ingest.ocr` | 한국어와 영어 OCR 모델을 다운로드합니다. |
| `research.reports.summary_refresh` | `plan`으로 예상 입력량을 확인하고, 별도 예산으로 `run` 또는 `repair`를 진행합니다. |
| `scripts.maintenance.validate` | 저장된 보고서와 원문을 대조합니다. |
| `scripts.maintenance.verify_context` | 저장된 시총 상위 종목 자료로 검색 문맥과 인용 페이지를 대조합니다. |
| `evaluation.benchmark` | [RAG 비교 실험](../evaluation/README.md)을 실행합니다. |

유지보수 명령의 기본 기준일은 한국 시간 오늘입니다. 이전 자료를 점검할 때는 월별 작업에 `--month YYYY-MM`, 과거 자료와 검색 문맥 점검에 `--as-of YYYY-MM-DD`를 지정합니다.

## LangGraph Studio

Studio는 별도 가상환경을 사용합니다. `.env`에 `LANGSMITH_API_KEY`를 설정한 뒤 다음 명령을 실행합니다.

```powershell
python -m venv .venv-studio
.\.venv-studio\Scripts\python.exe -m pip install -r requirements/studio.lock.txt
.\start-studio.bat
```

[LangGraph 설정](../langgraph.json)에서 두 그래프의 진입점을 확인할 수 있습니다.

- `research_pipeline`에서 **종목 분석** 또는 **오늘 발행 리포트**를 선택합니다. 자료 수집, PDF 저장, 색인, 기업별 분석을 처리합니다.
- `research_monthly`는 저장 자료로 한 기업의 분석과 검증 단계를 확인할 때 사용합니다.

실제 분석을 허용하려면 DB와 OpenAI 설정을 확인한 후 아래 명령으로 로컬 Studio를 다시 시작합니다. 시작 후 Studio에서 실행을 제출할 때 작업이 시작됩니다.

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File .\scripts\windows\start-studio.ps1 -EnableExecution -Restart -MaxUsd 3
```

## 테스트와 예약 상태

`tests/`의 Python 검사는 `ingest/`, `search/`, `analysis/`, `workflows/`, `platform/`으로 나뉩니다. 예를 들어 조회 API만 점검하려면 `python -m pytest tests/platform/test_web.py`를 실행합니다. `tests/frontend/`의 기본 테스트는 웹 진입점에 등록된 스크립트 순서를 따릅니다. 별도의 `reader.cjs`, `top10.cjs`, `vector.cjs`는 특정 저장 자료와 로컬 서버가 필요한 통합 점검입니다.

평가 입력 문항은 `evaluation/datasets/`에 보관합니다. `cases.json`은 간단한 검색 점검용이고 `benchmark.json`은 로컬에서 만든 비교 실험용입니다. 실험 결과와 실행 기록은 `data/lab/experiments/`에 남습니다.

```powershell
.\.venv\Scripts\python.exe -m pytest
.\.venv\Scripts\python.exe -m ruff check .
Push-Location tests
npm ci
npm test
Pop-Location
powershell -NoProfile -ExecutionPolicy Bypass -File .\scripts\windows\schedule.ps1 -Action Status
```

Python 검사는 임시 DB를 사용하고 UI 검사는 jsdom에서 실행됩니다. 예약 상태 조회는 등록 내용을 변경하지 않습니다. 실제 등록은 같은 스크립트의 `-Action Install`로 수행하며, 활성화 전에 유료 호출 설정과 예산을 확인하세요.
