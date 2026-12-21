import hashlib
import json
import re
from decimal import Decimal, InvalidOperation
from typing import Literal

from langchain_core.exceptions import ModelRefusalError, OutputParserException
from langchain_core.prompts import ChatPromptTemplate
from langchain_openai import ChatOpenAI
from pydantic import BaseModel, Field, ValidationError

from research.ingest.pdf import compact, split_text
from research.prompts.analysis import ANSWER
from research.prompts.common import revision
from research.prompts.extraction import DOCUMENT
from research.prompts.verification import AUDIT

from .api_scope import after_call, before_call
from .config import UserFacingError, require_api_enabled
from .telemetry import event


class Claim(BaseModel):
    kind: Literal["driver", "risk", "outlook"]
    statement: str
    page: int = Field(ge=1)
    quote: str


class Forecast(BaseModel):
    metric: Literal["revenue", "operating_profit", "net_profit"]
    fiscal_period: str = Field(description="2027FY 또는 2027Q1 형태")
    value: str = Field(description="원문 숫자 그대로. 콤마 허용, 음수는 - 표시")
    unit: Literal["원", "백만원", "억원", "십억원", "조원"]
    accounting_scope: Literal["consolidated", "separate", "unknown"]
    is_estimate: bool
    page: int = Field(ge=1)
    quote: str = Field(description="항목, 연도/분기, 단위와 숫자가 포함된 원문 표/문장")


class Extraction(BaseModel):
    summary: str
    claims: list[Claim]
    forecasts: list[Forecast]


class DraftClaim(BaseModel):
    kind: Literal["driver", "risk", "outlook"]
    statement: str
    evidence_id: str


class DraftForecast(BaseModel):
    metric: Literal["revenue", "operating_profit", "net_profit"]
    fiscal_period: str
    value: str
    unit: Literal["원", "백만원", "억원", "십억원", "조원"]
    accounting_scope: Literal["consolidated", "separate", "unknown"]
    is_estimate: bool
    evidence_id: str


class DraftExtraction(BaseModel):
    summary: str
    claims: list[DraftClaim] = Field(max_length=6)
    forecasts: list[DraftForecast] = Field(max_length=12)


class Evidence(BaseModel):
    source_id: str
    quote: str


class Statement(BaseModel):
    text: str
    evidence: list[Evidence]


class Answer(BaseModel):
    statements: list[Statement]
    limitations: list[str]


class CitedStatement(BaseModel):
    text: str = Field(max_length=240)
    evidence_ids: list[str] = Field(min_length=1, max_length=1)


class CitedAnswer(BaseModel):
    statements: list[CitedStatement] = Field(max_length=6)
    limitations: list[str]


class Verdict(BaseModel):
    index: int
    supported: bool
    reason: str


class Audit(BaseModel):
    verdicts: list[Verdict]


def numbers(text):
    return {Decimal(m.replace(",", "")) for m in re.findall(r"(?<![\d.])-?\d[\d,]*(?:\.\d+)?", text)}


def inconsistent_revision(text):
    """Do not attach a report's own revision rate to a different dated baseline."""
    amount = r"([\d,]+(?:\.\d+)?)\s*(조원|십억원|억원|백만원|만원|원)"
    pattern = amount + r".{0,220}?" + amount + r".{0,25}?([\d.]+)\s*%\s*(상향|하향)"
    scales = {"조원": 10**12, "십억원": 10**9, "억원": 10**8, "백만원": 10**6, "만원": 10**4, "원": 1}
    for old, old_unit, new, new_unit, rate, direction in re.findall(pattern, text, re.S):
        before = Decimal(old.replace(",", "")) * scales[old_unit]
        after = Decimal(new.replace(",", "")) * scales[new_unit]
        if before <= 0:
            continue
        actual = (after - before) / before * 100
        claimed = Decimal(rate) * (1 if direction == "상향" else -1)
        if abs(actual - claimed) > Decimal("0.2"):
            return True
    return False


def numeric_expressions(text):
    """Keep units attached: a table's 3,587 must not become 3,587억원."""
    pattern = r"(-?\d[\d,]*(?:\.\d+)?)\s*(십억\s*원|백만\s*원|천만\s*원|조\s*원|억\s*원|만\s*원|천\s*원|원|달러|%|MW|GW|년|월|배)"
    return {
        (Decimal(value.replace(",", "")), compact(unit)) for value, unit in re.findall(pattern, text, re.I)
    }


def supported_expressions(text):
    """Normalize calendar-year labels only; never infer a financial unit from a bare value."""
    years = re.findall(r"(?<![\d.,])(20\d{2})(?:FY|[EFA])?(?![\d.,])", text, re.I)
    return numeric_expressions(text) | {(Decimal(year), "년") for year in years}


def source_text(page):
    tables = "\n".join(
        " | ".join(str(cell or "") for cell in row) for table in page.get("tables", []) for row in table
    )
    return page["text"] + "\n" + tables


def validate_extraction(result: Extraction, pages):
    lookup = {p["number"]: source_text(p) for p in pages}
    out = result.model_dump()
    for item in out["claims"] + out["forecasts"]:
        source = lookup.get(item["page"], "")
        quote_ok = len(compact(item["quote"])) >= 12 and compact(item["quote"]) in compact(source)
        item["validation"] = "source_matched" if quote_ok else "unverified"
        if "value" in item:
            try:
                value = Decimal(item["value"].replace(",", ""))
                multiplier = {"원": 1, "백만원": 10**6, "억원": 10**8, "십억원": 10**9, "조원": 10**12}[
                    item["unit"]
                ]
                valid_period = bool(re.fullmatch(r"20\d{2}(?:FY|Q[1-4])", item["fiscal_period"]))
                # Numeric matching alone does not certify the financial table interpretation.
                quote_ok = quote_ok and value in numbers(item["quote"]) and valid_period
                item["value_krw"] = str(value * multiplier) if quote_ok else None
                item["validation"] = "source_matched" if quote_ok else "unverified"
                item["review_status"] = "needs_review"
            except (InvalidOperation, ValueError):
                item.update(validation="unverified", value_krw=None, review_status="needs_review")
    return out


def validate_answer(answer: Answer, hits):
    lookup = {h["id"]: h["text"] for h in hits}
    brokers = {h["report"]["broker"] for h in hits if h.get("report")}
    source_brokers = {h["id"]: h["report"]["broker"] for h in hits if h.get("report")}
    valid, rejected = [], 0
    for statement in answer.statements:
        evidence = []
        for e in statement.evidence:
            source = lookup.get(e.source_id, "")
            if len(compact(e.quote)) >= 8 and compact(e.quote) in compact(source):
                evidence.append(e)
        quoted = " ".join(e.quote for e in evidence)
        supported_numbers = numbers(quoted)
        named_brokers = {b for b in brokers if b and b in statement.text}
        cited_brokers = {source_brokers.get(e.source_id) for e in evidence}
        if (
            evidence
            and numbers(statement.text).issubset(supported_numbers)
            and numeric_expressions(statement.text).issubset(numeric_expressions(quoted))
            and (not brokers or (len(named_brokers) == 1 and named_brokers == cited_brokers))
        ):
            valid.append(statement.model_copy(update={"evidence": evidence}))
        else:
            rejected += 1
    return Answer(statements=valid, limitations=answer.limitations), rejected


class StructuredResponseError(UserFacingError):
    """The model returned no publishable object. Do not include response text in errors."""


def _response_issue(response, schema):
    raw = response.get("raw")
    meta = getattr(raw, "response_metadata", {}) or {}
    error = response.get("parsing_error")
    reason = meta.get("finish_reason")
    details = meta.get("incomplete_details") or {}
    blocks = getattr(raw, "content", [])
    if (isinstance(error, ModelRefusalError) or reason in ("refusal", "content_filter")
            or (isinstance(details, dict) and details.get("reason") == "content_filter")
            or (getattr(raw, "additional_kwargs", {}) or {}).get("refusal")
            or (isinstance(blocks, list) and any(isinstance(b, dict) and b.get("type") == "refusal" for b in blocks))):
        return "refusal"
    if reason in ("length", "max_output_tokens") or meta.get("status") == "incomplete":
        return "incomplete"
    if raw is None or error or not isinstance(response.get("parsed"), schema):
        return "invalid_schema" if error or blocks else "empty"
    return None


class LLM:
    MAX_OUTPUT_TOKENS = 6000
    MAX_FORMAT_ATTEMPTS = 3

    def __init__(self, cfg):
        require_api_enabled(cfg)
        if not cfg.api_key:
            raise ValueError("OPENAI_API_KEY를 설정하세요.")
        self.cfg = cfg
        self.client = ChatOpenAI(
            model=cfg.chat_model,
            api_key=cfg.api_key,
            timeout=120,
            max_retries=1,
            # Studio can otherwise implicitly stream model tokens during graph execution.
            # A structured result needs the complete message and its usage metadata.
            disable_streaming=True,
            use_responses_api=True,
            max_tokens=self.MAX_OUTPUT_TOKENS,
        )

    def structured(self, schema, system, data):
        require_api_enabled(self.cfg)
        prompt = ChatPromptTemplate.from_messages([("system", "{instructions}"), ("human", "{payload}")])
        chain = prompt | self.client.with_structured_output(
            schema,
            method="json_schema",
            strict=True,
            include_raw=True,
        )
        payload = json.dumps(data, ensure_ascii=False, default=str)
        # Conservative input allowance including the structured output schema and message overhead.
        size = sum(len(s.encode("utf-8")) for s in (
            payload, json.dumps(schema.model_json_schema(), ensure_ascii=False)))
        events = []
        retry_prompt = system + "\n필수 항목과 근거를 유지하고 문장을 간결하게 작성해 지정한 형식으로 응답을 완결한다."
        for attempt in range(1, self.MAX_FORMAT_ATTEMPTS + 1):
            require_api_enabled(self.cfg)
            instructions = system if attempt == 1 else retry_prompt
            ticket = before_call(schema.__name__, model=self.cfg.chat_model,
                                 input_tokens=size + len(instructions.encode("utf-8")) + 1024,
                                 output_tokens=self.MAX_OUTPUT_TOKENS)
            try:
                response = chain.invoke({"instructions": instructions, "payload": payload}) or {}
            except (ModelRefusalError, OutputParserException, json.JSONDecodeError, ValidationError) as exc:
                response = {"parsing_error": exc}
            except Exception as exc:
                after_call(ticket, error=exc)
                raise
            raw = response.get("raw")
            usage = dict(getattr(raw, "usage_metadata", None) or {})
            details = usage.get("input_token_details") or {}
            usage["input_tokens_details"] = {"cached_tokens": details.get("cache_read", 0)}
            issue = _response_issue(response, schema)
            record = event(self.cfg.chat_model, dict(usage), schema.__name__)
            record.update(prompt_sha256=hashlib.sha256(instructions.encode("utf-8")).hexdigest(),
                          attempt=attempt, response_status=issue or "valid")
            events.append(record)
            if not issue:
                after_call(ticket, record)
                usage["events"] = events
                usage["response_model"] = raw.response_metadata.get("model_name", self.cfg.chat_model)
                return response["parsed"], usage
            failure = StructuredResponseError(f"{schema.__name__} 응답 오류({issue}, {attempt}회). 발행을 보류합니다.")
            # Failed parses may still be billable. Never discard their usage on retry.
            after_call(ticket, record, error=failure)
            if issue == "refusal" or attempt == self.MAX_FORMAT_ATTEMPTS:
                raise failure

    def extract(self, report, pages):
        # Intentionally bounded. UI/exports disclose the extraction page coverage.
        selected, evidence = [], {}
        for p in pages[:5]:
            for n, passage in enumerate(split_text(source_text(p)[:15000], size=2200, overlap=300)):
                eid = f"P{p['number']}E{n}"
                evidence[eid] = (p["number"], passage)
                selected.append({"evidence_id": eid, "page": p["number"], "text": passage})
        draft, usage = self.structured(
            DraftExtraction,
            DOCUMENT,
            {"title": report["title"], "company": report["company"], "pages": selected},
        )
        claims, forecasts = [], []
        for items, model, target in [(draft.claims, Claim, claims), (draft.forecasts, Forecast, forecasts)]:
            for item in items:
                if item.evidence_id in evidence:
                    page, quote = evidence[item.evidence_id]
                    target.append(model(**item.model_dump(exclude={"evidence_id"}), page=page, quote=quote))
        parsed = Extraction(summary=draft.summary, claims=claims, forecasts=forecasts)
        result = validate_extraction(parsed, pages[:5])
        unique = {}
        for f in result["forecasts"]:
            key = (
                f["metric"],
                f["fiscal_period"],
                f["accounting_scope"],
                f["is_estimate"],
                f["value"].replace(",", ""),
                f["unit"],
            )
            if key not in unique or f["validation"] == "source_matched":
                unique[key] = f
        result["forecasts"] = list(unique.values())
        result.update(
            model=self.cfg.chat_model,
            extraction_version=revision("document", DOCUMENT),
            pages_used=[p["number"] for p in pages[:5]],
            usage=usage,
        )
        return result

    def answer(self, query, hits):
        # The model selects immutable evidence IDs. Python supplies the quotes,
        # so a model cannot accidentally paraphrase or fabricate a quotation.
        sources, evidence_map = [], {}
        for h in hits:
            for i, passage in enumerate(split_text(h["text"], size=700, overlap=100)):
                eid = f"E{len(evidence_map) + 1}"
                evidence_map[eid] = Evidence(source_id=h["id"], quote=passage)
                sources.append(
                    {
                        "evidence_id": eid,
                        "company": h["report"]["company"],
                        "broker": h["report"]["broker"],
                        "published": str(h["report"]["published"]),
                        "page": h["page"],
                        "text": passage,
                    }
                )
        parsed, usage = self.structured(
            CitedAnswer,
            ANSWER,
            {"question": query, "sources": sources},
        )
        statements = [
            Statement(
                text=s.text, evidence=[evidence_map[eid] for eid in s.evidence_ids if eid in evidence_map]
            )
            for s in parsed.statements
        ]
        return Answer(statements=statements, limitations=parsed.limitations), usage

    def verify(self, answer, hits):
        """A separate entailment pass complements, but does not replace, human review."""
        lookup = {h["id"]: h for h in hits}
        cases = [
            {
                "index": i,
                "statement": s.text,
                "evidence": [
                    {"broker": lookup[e.source_id]["report"]["broker"], "text": e.quote} for e in s.evidence
                ],
            }
            for i, s in enumerate(answer.statements)
        ]
        audit, usage = self.structured(
            Audit,
            AUDIT,
            {"cases": cases},
        )
        approved = {
            i
            for i in range(len(answer.statements))
            if len([v for v in audit.verdicts if v.index == i]) == 1
            and next(v for v in audit.verdicts if v.index == i).supported
        }
        kept = [s for i, s in enumerate(answer.statements) if i in approved]
        return (
            Answer(statements=kept, limitations=answer.limitations),
            len(answer.statements) - len(kept),
            usage,
        )
