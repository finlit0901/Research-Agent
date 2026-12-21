# 리서치 데스크

네이버 증권에 공개된 증권사 리포트를 모아 **기업별 월간 종합 보고서**를 만드는 금융 리서치 서비스입니다. 여러 증권사가 공통으로 주목한 변수와 전망이 엇갈린 이유를 정리하고, 각 판단의 근거를 원본 PDF의 해당 페이지까지 연결합니다.

[처리 흐름](#처리-흐름) · [기술 구성](#기술-구성) · [프로젝트 구조](#프로젝트-구조) · [로컬 실행](#로컬-실행) · [분석 결과 예시](#분석-결과-예시) · [운영 가이드](docs/usage.md) · [RAG 평가](evaluation/README.md)

## 주요 기능

| 기능 | 확인할 수 있는 내용 |
| --- | --- |
| **기업 리서치** | 업종·관심 기업으로 목록을 좁히거나 당월 리포트가 많은 순으로 정렬해 기업별 핵심 논점과 리스크를 읽습니다. |
| **목표주가와 실적 전망** | 증권사별 목표주가를 금액과 평균 대비 차이로 비교합니다. 막대를 누르면 해당 증권사의 투자의견과 원문으로 이동합니다. 실적 추정치는 같은 기간·회계범위끼리 비교합니다. |
| **과거 대비 전망 변화** | 같은 증권사가 이전에 제시한 전망과 최근 전망을 나란히 확인합니다. 비교 근거가 부족한 항목은 변화율을 비워 둡니다. |
| **리포트 보관함** | 제목·기업명·종목코드·증권사에서 일치한 단어를 강조합니다. 기업명을 누르면 종합 분석, 제목을 누르면 원문이 열립니다. |
| **원문 검색** | 키워드나 문장으로 근거를 찾고, 일치한 부분의 앞뒤 문맥과 다른 리포트의 유사 문단을 확인합니다. |
| **보고서 내보내기** | 종합 보고서를 PDF·HTML·Markdown으로 저장하고 세부 재무 추정치는 별도 부록으로 확인합니다. 현재 탭과 종합 의견을 함께 인쇄할 수도 있습니다. |

## 처리 흐름

운영자는 종목과 월을 지정하거나 **오늘 발행 리포트**를 선택할 수 있습니다. 일일 작업은 산업 리포트를 한 번 수집하고, 오늘 기업 리포트가 발행된 종목의 **월간 보고서를 기업당 한 건씩** 갱신합니다.

<a href="docs/research-flow.png">
  <img src="docs/research-flow.png" width="840" style="max-width: 100%; height: auto;" alt="네이버 증권 PDF 수집과 문단 분할, 리포트별 정보 추출과 과거 원문 검색, GPT 종합 분석, LangGraph 검증과 보완, 월간 보고서 발행">
</a>

### 1. 리포트 수집과 문서 처리

[네이버 증권 기업 리서치](https://stock.naver.com/research/company)의 목록과 상세 정보에서 종목코드, 증권사, 발행일, 투자의견, 목표주가와 PDF 주소를 수집합니다. 원본 파일을 보관하고 페이지별로 본문을 추출합니다. 이미지로 된 페이지는 필요에 따라 OCR로 읽습니다.

### 2. 문단 분할과 임베딩

LangChain의 `RecursiveCharacterTextSplitter`로 한 페이지의 본문을 최대 1,600자씩 나눕니다. 문단 경계에서 문맥이 끊기지 않도록 최대 200자를 겹쳐 둡니다.

페이지 원문과 발행 정보는 MariaDB에 보관합니다. 각 문단은 `text-embedding-3-small`로 벡터화해 리포트 ID, 페이지 번호와 함께 ChromaDB에 저장합니다. 기존 문단의 내용과 색인 버전이 같으면 저장된 벡터를 재사용합니다.

### 3. 리포트별 분석과 과거 근거 검색(RAG)

자료가 부족하면 과거 리포트로 보완하고 발행 시점을 구분합니다. GPT가 각 리포트에서 추정치와 핵심 논점을 추출하면, 이를 바탕으로 **실적·투자 논점·밸류에이션·위험 요인**에 관한 검색어를 만듭니다.

- **검색 범위** — 대상 월 직전 1년간 발행된 같은 기업의 자료를 검색합니다. 이미 보완에 쓴 자료는 제외하고, 같은 증권사가 기준 리포트보다 30~120일 전에 발행한 자료를 우선합니다.
- **검색 방식** — 검색어도 같은 모델로 임베딩합니다. 의미가 가까운 문단을 찾는 벡터 검색과 정확한 용어를 찾는 키워드 검색(BM25)의 순위를 결합합니다.
- **산업 근거** — 기업 원문의 기준일을 포함한 직전 30일의 산업 자료에서 사업 논점이 겹치는 문단을 최대 3건 선별합니다. 기업의 사업과 연결되는 업황 설명에만 함께 인용하며 목표주가와 실적 비교는 기업 자료로 계산합니다.
- **GPT API 입력** — 검색한 문단을 원본 PDF와 대조합니다. 확인된 문단과 앞뒤 문맥, 출처 정보(증권사·발행일·페이지 번호)를 리포트별 분석 결과와 함께 GPT API에 전달합니다.

### 4. 종합 분석과 검증

기업별 종합 분석에는 `gpt-6-luna`를 사용합니다. 여러 증권사의 리포트를 종합해 실적을 좌우하는 핵심 요인과 전망이 달라질 조건을 정리합니다. 증권사별로 어떤 가정이 다른지, 같은 증권사의 전망이 이전과 어떻게 달라졌는지 구분해 설명합니다. 각 문단에는 근거가 된 출처 ID를 연결합니다.

Python으로 숫자·단위·출처를 대조하고, GPT로 각 문장이 인용한 원문과 의미상 일치하는지 확인합니다. **LangGraph는 오류 유형에 따라 다음 작업을 선택합니다.**

| 검증 결과 | 후속 작업 |
| --- | --- |
| 수치 불일치 | 원본 표에서 해당 항목을 다시 추출합니다. |
| 출처 오류 | 인용한 페이지와 문단을 다시 대조합니다. |
| 근거 부족 | 검색어를 바꿔 과거 원문을 다시 찾습니다. |
| 전망 상충 | 관련 자료를 추가로 찾아 판단의 전제와 시점을 비교합니다. |

수정한 문단은 다시 검증합니다. 최대 두 차례 보완한 뒤에도 해결되지 않은 항목은 검토 대상으로 기록합니다.

### 5. 저장과 갱신

분석 결과와 인용 근거, 검증 상태를 MariaDB에 저장합니다. 웹에서는 GPT 호출 없이 저장된 결과를 읽습니다. 일일 작업은 같은 날 처리를 마친 종목에 변동이 없으면 건너뜁니다. 검증을 통과한 문단에 오늘 발행된 자료의 인용이 없으면 기존 보고서를 유지합니다.

## 기술 구성

| 영역 | 기술 | 역할 |
| --- | --- | --- |
| [수집과 문서 처리](research/ingest/) | Python, Requests, PyPDFLoader, PyMuPDF, pdfplumber | 발행 정보를 수집하고 PDF에서 본문과 표를 읽습니다. |
| [모델 연동](research/llm.py) | LangChain, ChatOpenAI, Pydantic | 작성 지침과 원문을 전달하고 `gpt-6-luna`의 응답을 정해진 구조로 받습니다. |
| [임베딩과 검색](research/search/) | OpenAIEmbeddings, ChromaDB, SQLite FTS5 | 문단과 검색어를 벡터화하고 벡터·키워드 검색 순위를 RRF로 결합합니다. |
| [분석과 검증](research/workflows/company.py) | LangGraph | 기업별 자료 보완, 검색, 초안 작성, 검증, 오류별 재처리를 제어합니다. |
| [데이터 관리](research/db.py) | MariaDB, SQLAlchemy | 리포트·페이지·추정치와 월간 보고서, 출처, 실행 상태를 관리합니다. |
| [웹 서비스](research/web/routes.py) | FastAPI, JavaScript | 기업 리서치, 리포트 보관함, 원문 검색과 파일 다운로드를 제공합니다. |

[단계별 프롬프트](research/prompts/README.md) · [수집부터 발행까지의 실행 코드](research/workflows/pipeline.py) · [오류 처리 로직](research/workflows/repair.py)

## 프로젝트 구조

```text
llm_agent/
├── research/           핵심 프로그램
│   ├── ingest/         네이버 증권 리포트 수집 및 PDF 본문 추출
│   ├── search/         문단 임베딩, 검색 색인 및 RAG 근거 검색
│   ├── analysis/       재무 수치 추출, 전망 비교 및 원문 검증
│   ├── prompts/        분석 단계별 프롬프트
│   ├── workflows/      LangGraph 실행, 조건 분기 및 오류 처리
│   ├── reports/        월간 보고서 생성 및 내보내기
│   └── web/            FastAPI 요청 처리 및 조회 데이터 구성
│
├── web/                기업 리서치, 리포트 보관함 및 원문 검색 화면
│   ├── js/             화면별 동작 및 데이터 조회
│   ├── css/            공통 스타일, 화면별 레이아웃 및 인쇄
│   └── fonts/          한글 글꼴 및 라이선스
│
├── data/               실행 시 생성 · 원본 PDF, 벡터 색인, 캐시 및 실행 기록
├── output/             실행 시 생성 · 보고서(PDF·HTML·Markdown)
│
├── scripts/            일괄 실행, 유지보수(maintenance/) 및 Windows 실행 도구
├── evaluation/         RAG 성능 평가 코드 및 문항(datasets/)
├── tests/              기능별 Python 테스트와 화면 테스트(frontend/)
├── deploy/             서버 배포 및 운영 설정
├── config/             실행 설정
├── docs/               사용 및 운영 가이드
└── requirements/       실행 환경별 라이브러리 목록
```

**증권사 원본 PDF**는 `data/pdf/`에, **기업별 월간 보고서 PDF**는 `output/pdf/monthly/reviews/연월/종목코드/`에 저장됩니다. 두 폴더는 Git에서 제외합니다.
[화면별 코드 위치](docs/usage.md#웹-화면과-조회-api) · [데이터 보관 기준](docs/usage.md#데이터와-결과물)

## 로컬 실행

Windows PowerShell과 Python 3.12 기준입니다. 프로젝트 루트에서 아래 명령을 실행하면 OpenAI 키 없이 SQLite로 웹 화면과 API를 확인할 수 있습니다. 처음에는 보고서 목록이 비어 있습니다. 서버는 `Ctrl+C`로 종료합니다.

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements/base.lock.txt
$env:DATABASE_URL = "sqlite:///data/local.sqlite"
.\.venv\Scripts\python.exe cli.py init
.\.venv\Scripts\python.exe app.py
```

[보고서 화면](http://127.0.0.1:8501) · [서버 상태](http://127.0.0.1:8501/api/health)

실제 수집·분석을 시작하려면 [환경 설정 예시](.env.example)를 참고해 `.env`를 작성합니다. 위 SQLite 설정은 현재 터미널에만 적용되므로 MariaDB 전환 시 새 터미널에서 실행합니다. 원본 PDF, 분석 결과와 API 키는 저장소에 포함하지 않습니다.

<details>
<summary>일일 갱신 대상 미리보기</summary>

초기화된 DB에서 오늘 발행 목록과 저장된 과거 자료를 조회합니다. PDF 다운로드나 유료 API 호출은 없습니다.

```powershell
.\.venv\Scripts\python.exe -m scripts.service daily --plan
```

실제 분석과 임베딩, 선택적으로 활성화하는 문장 검색에는 API 비용이 발생할 수 있습니다. 예약 실행은 별도 설정이 필요합니다. [일일 갱신 가이드](docs/usage.md#일일-갱신)

</details>

<details>
<summary>테스트와 코드 검사</summary>

```powershell
.\.venv\Scripts\python.exe -m pytest
.\.venv\Scripts\python.exe -m ruff check .
npm ci --prefix tests
npm test --prefix tests
```

[검색 방식 6종 비교 실험](evaluation/README.md)은 5개 기업의 자료로 구성한 50문항 파일럿입니다. 지표별 유효 표본 수와 자동 평가의 한계를 함께 기록했습니다.

</details>

[실행 및 예약 가이드](docs/usage.md) · [Linux 배포](deploy/README.md) · [의존성 목록](requirements/)

## 분석 결과 예시

**[배포 사이트에서 삼성전자 보고서 보기 ↗](https://115.68.199.158/?month=2026-12&view=research&company=005930)** · [이미지 원본 보기](docs/result.png)

2026년 12월 조회 화면입니다. 당월 신규 리포트가 없어 이전 리포트 5건을 바탕으로 종합 의견, 증권사별 목표주가, 영업이익 전망 변화를 정리했습니다.

<a href="docs/result.png">
  <img src="docs/result.png" width="760" style="max-width: 100%; height: auto;" alt="삼성전자 월간 리서치 화면. 종합 의견과 증권사별 목표주가, 주요 투자 논점, 같은 증권사의 연간 영업이익 추정치 변화를 보여줍니다.">
</a>
