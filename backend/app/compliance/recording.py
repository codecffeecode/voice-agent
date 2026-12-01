import re
from datetime import datetime

from ..models import Rule
from .types import Line, RuleOutcome

DISCLOSURE_PHRASES = (
    "call is being recorded",
    "call may be recorded",
    "call will be recorded",
    "call is recorded",
    "this call is being monitored and recorded",
    "being recorded for quality",
    "recording this call",
)

_WS = re.compile(r"\s+")
_PUNCT = re.compile(r"[^\w\s']")


def _normalize(text: str) -> str:
    return _WS.sub(" ", _PUNCT.sub(" ", text.lower())).strip()


def _phrase_time(line: Line, start_char: int, norm_len: int) -> datetime:
    if not line.ended_at or norm_len == 0:
        return line.started_at
    fraction = start_char / norm_len
    return line.started_at + (line.ended_at - line.started_at) * fraction


def check_recording_disclosure(
    lines: list[Line], customer_joined_at: datetime | None, window_seconds: float
) -> RuleOutcome:
    if customer_joined_at is None:
        return RuleOutcome(
            Rule.recording_disclosure,
            passed=False,
            details={"reason": "customer join time unknown", "window_seconds": window_seconds},
        )

    for line in lines:
        if line.speaker not in ("agent", "operator") or line.kind != "speech":
            continue
        norm = _normalize(line.text)
        for phrase in DISCLOSURE_PHRASES:
            idx = norm.find(phrase)
            if idx < 0:
                continue
            said_at = _phrase_time(line, idx, len(norm))
            offset = (said_at - customer_joined_at).total_seconds()
            details = {
                "matched_phrase": phrase,
                "line_seq": line.seq,
                "said_at_offset_seconds": round(offset, 2),
                "window_seconds": window_seconds,
            }
            if offset <= window_seconds:
                return RuleOutcome(Rule.recording_disclosure, passed=True, details=details)
            return RuleOutcome(
                Rule.recording_disclosure,
                passed=False,
                offending_line=line.text,
                details={**details, "reason": "disclosure came after the window"},
            )

    return RuleOutcome(
        Rule.recording_disclosure,
        passed=False,
        details={"reason": "no disclosure phrase found", "window_seconds": window_seconds},
    )
