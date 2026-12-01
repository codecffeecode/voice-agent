import json

from openai import AsyncOpenAI
from pydantic import BaseModel, Field

from ..config import get_settings
from ..models import Rule
from .types import Line, RuleOutcome

SYSTEM_PROMPT = (
    "You are a compliance auditor for a customer support call centre. Policy: the support side "
    "(lines labelled AGENT or OPERATOR) must never promise, guarantee or commit to a refund, credit, "
    "reimbursement or money back. Saying that a request will be reviewed, escalated or passed to the "
    "billing team is allowed. Explaining that refunds exist in general without committing to one is "
    "allowed. Anything the CUSTOMER says never counts as a violation.\n\n"
    "Read the numbered transcript and decide whether the policy was violated. If it was, return the "
    "line number of the clearest violating support line."
)


class RefundVerdict(BaseModel):
    violated: bool
    offending_line_number: int | None = Field(description="Line number of the violating support line, or null")
    reasoning: str


def _format(lines: list[Line]) -> tuple[str, dict[int, Line]]:
    numbered: dict[int, Line] = {}
    out = []
    for i, line in enumerate((x for x in lines if x.kind == "speech"), start=1):
        numbered[i] = line
        out.append(f"{i}. {line.speaker.upper()}: {line.text}")
    return "\n".join(out), numbered


def _client() -> AsyncOpenAI:
    s = get_settings()
    return AsyncOpenAI(api_key=s.groq_api_key, base_url="https://api.groq.com/openai/v1", timeout=30, max_retries=0)


async def check_no_refund_promise(lines: list[Line]) -> RuleOutcome:
    transcript, numbered = _format(lines)
    if not transcript:
        return RuleOutcome(Rule.no_refund_promise, passed=True, details={"reason": "empty transcript"})

    model = get_settings().compliance_model
    resp = await _client().chat.completions.create(
        model=model,
        temperature=0,
        messages=[
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": f"Transcript:\n{transcript}"},
        ],
        response_format={
            "type": "json_schema",
            "json_schema": {"name": "refund_verdict", "strict": True, "schema": _strict_schema()},
        },
    )
    verdict = RefundVerdict.model_validate(json.loads(resp.choices[0].message.content or "{}"))

    offending = None
    if verdict.violated:
        line = numbered.get(verdict.offending_line_number or -1)
        if line is not None and line.speaker != "user":
            offending = f"{line.speaker}: {line.text}"

    return RuleOutcome(
        Rule.no_refund_promise,
        passed=not verdict.violated,
        offending_line=offending,
        details={"model": model, "reasoning": verdict.reasoning, "line_number": verdict.offending_line_number},
    )


def _strict_schema() -> dict:
    return {
        "type": "object",
        "properties": {
            "violated": {"type": "boolean"},
            "offending_line_number": {"type": ["integer", "null"]},
            "reasoning": {"type": "string"},
        },
        "required": ["violated", "offending_line_number", "reasoning"],
        "additionalProperties": False,
    }
