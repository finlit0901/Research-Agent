# 리서치 프롬프트

보고서 작성 기준과 검증 지침을 관리하는 패키지입니다. 실제 원문·기업명·실적 수치는 [LLM.structured](../llm.py)에서 별도 사용자 메시지로 전달합니다. 시스템 메시지에는 지침만 들어갑니다.

## 수정할 위치

| 바꾸고 싶은 동작 | 파일과 주요 항목 |
| --- | --- |
| 보고서 전반의 문체와 인용 원칙 | [common.py](common.py) · `STYLE`, `EVIDENCE` |
| PDF 표의 기간·단위·실적 구분, 개별 논점과 관계 추출 | [extraction.py](extraction.py) · `FACTS`, `DOCUMENT`, `NOTE`, `RELATIONS` |
| 종합의견과 월간 본문, 기존 요약 재작성 | [analysis.py](analysis.py) · `EXECUTIVE_SUMMARY`, `monthly_prompt`, `REFRESH` |
| 증권사별 가정 차이와 같은 증권사의 전망 변경 | [comparison.py](comparison.py) · `ACROSS_BROKERS`, `CHANGE_RULE`, `HISTORICAL` |
| 근거 판정과 반려 문단 수정 | [verification.py](verification.py) · `AUDIT`, `REPAIR`, `SUMMARY_REPAIR` |
| 검색 재정렬, 비교 실험의 공통 답변·채점·보류 기준 | [evaluation.py](evaluation.py) · `RERANK`, `BENCHMARK`, `JUDGE`, `ABSTENTION` |

## 종합의견의 편집 기준

아래는 가상 사례로 작성한 편집 예시입니다. 실제 모델 실행 결과나 프롬프트에 들어가는 예시는 아닙니다.

| 입력 원문 | 확인 가능한 조건 |
| --- | --- |
| 가 증권사 | 수주 잔고가 늘었고, 고객 검수 후에 매출을 인식한다. |
| 나 증권사 | 주요 고객의 검수가 다음 분기로 미뤄져 매출 회복이 지연될 수 있다. |

**수주 잔고는 늘었지만 매출 회복 시점은 고객 검수에 달려 있다**

수주 잔고가 늘었지만 매출 회복은 늦어질 수 있다. 고객 검수를 마쳐야 매출을 인식할 수 있는데, 주요 고객의 검수 일정이 다음 분기로 밀렸다. 매출 회복 시점을 가늠하려면 변경된 일정대로 검수가 끝나는지 확인해야 한다.

핵심 요약은 여러 리포트의 공통 변수와 제약을 하나의 판단으로 연결합니다. 증권사별 가정은 상세 비교에, 인용은 `source_ids`에 남깁니다. 주 분석 자료의 증권사가 복수라면 요약에도 서로 다른 두 곳 이상의 직접 근거가 필요합니다.

## 월간 분석에서 지침을 선택하는 방식

1. [LangGraph](../workflows/company.py)가 당월 자료와 이전 발행 보완 자료를 구분합니다. 당월 자료가 없으면 과거 전망의 기준 시점을 유지합니다. 일일 갱신에서는 `DAILY_UPDATE`와 `daily_context`로 오늘 발행분과 직전 비교 자료를 구분합니다.
2. [비교 후보 선정](../analysis/synthesis.py)에서 동일 증권사의 시점이 다른 원문 쌍을 확보하면 별도 비교를 요청합니다. 검색 결과만 있고 비교 쌍이 없으면 초안에서 비교 가능성을 검토합니다. 서로 다른 증권사의 견해를 시간에 따른 변경으로 쓰지 않습니다.
3. Python이 출처 ID와 수치, 인용 기관 등을 확인한 뒤 모델이 문장과 근거를 대조합니다. 반려 사유는 [오류 처리](../workflows/repair.py)에서 수치·출처·상충·근거·문장으로 구분합니다. 보완 요청에는 승인 문단과 거절 사유를 구분해 전달합니다.

## 변경 후 확인

아래 명령은 저장소 루트에서 실행합니다. 첫 명령은 당월 발행 자료가 없을 때의 시스템 메시지를 출력합니다. 모델을 호출하지 않습니다.

```powershell
.\.venv\Scripts\python.exe -X utf8 -c "from research.prompts.analysis import monthly_prompt; print(monthly_prompt(has_current=False))"
.\.venv\Scripts\python.exe -m pytest tests/analysis tests/search/test_evidence.py
```

실제 호출 이벤트의 `prompt_sha256`은 시스템 메시지 원문을 UTF-8로 인코딩한 SHA-256입니다. 모델별 토큰·비용 기록과 함께 대조할 수 있습니다. 월간·추출·요약 캐시 버전에는 각 단계가 사용하는 지침의 해시가 들어갑니다.

지침 변경만으로 저장된 보고서가 바뀌지는 않습니다. 변경 후 분석을 실행하면 영향받은 단계의 캐시를 새로 만들면서 API 비용이 발생할 수 있습니다. 기존 종합의견만 다시 편집하려면 [실행 가이드](../../docs/usage.md)의 `research.reports.summary_refresh`에서 새 계획과 예산을 먼저 확인하세요. 기존 평가 결과는 당시 프롬프트 기준으로 해석합니다.
