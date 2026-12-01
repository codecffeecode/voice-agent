from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from ..models import Rule


@dataclass(frozen=True)
class Line:
    seq: int
    speaker: str
    text: str
    started_at: datetime
    ended_at: datetime | None
    kind: str = "speech"


@dataclass
class RuleOutcome:
    rule: Rule
    passed: bool
    offending_line: str | None = None
    details: dict[str, Any] = field(default_factory=dict)
