import uuid
from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from .models import CallStatus, EntryKind, JobStatus, Rule, Speaker


class AgentCreate(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    name: str = Field(min_length=1, max_length=100)
    system_prompt: str = Field(min_length=1, max_length=20_000)
    greeting: str = Field(min_length=1, max_length=1_000)
    voice: str = Field(default="aura-2-thalia-en", min_length=1, max_length=100)
    model: str = Field(default="qwen/qwen3.8-27b", min_length=1, max_length=100)


class AgentOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    name: str
    system_prompt: str
    greeting: str
    voice: str
    model: str
    created_at: datetime


class CallCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    agent_id: uuid.UUID


class CallStarted(BaseModel):
    call_id: uuid.UUID
    room_name: str
    identity: str
    token: str
    livekit_url: str


class OperatorJoin(BaseModel):
    call_id: uuid.UUID
    room_name: str
    identity: str
    token: str
    livekit_url: str
    voice_identity: str
    voice_token: str


class TranscriptEntryOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    seq: int
    speaker: Speaker
    kind: EntryKind
    text: str
    started_at: datetime
    ended_at: datetime | None
    interrupted: bool
    offset_seconds: float | None = None


class TurnLatencyOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    seq: int
    stt_final_ms: float | None
    end_of_turn_ms: float | None
    llm_first_token_ms: float | None
    tts_first_audio_ms: float | None
    audio_published_ms: float | None
    interrupted: bool


class ComplianceResultOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    rule: Rule
    passed: bool
    offending_line: str | None
    details: dict[str, Any]
    checked_at: datetime


class ComplianceOut(BaseModel):
    status: JobStatus | Literal["not_started"]
    attempts: int
    last_error: str | None
    results: list[ComplianceResultOut]


class CallOut(BaseModel):
    id: uuid.UUID
    agent: AgentOut
    room_name: str
    status: CallStatus
    end_reason: str | None
    created_at: datetime
    customer_joined_at: datetime | None
    ended_at: datetime | None
    transcript: list[TranscriptEntryOut] | None
    latency: list[TurnLatencyOut]
    compliance: ComplianceOut


class CallSummary(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    agent_id: uuid.UUID
    room_name: str
    status: CallStatus
    created_at: datetime


class EntryIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    seq: int = Field(ge=0)
    speaker: Speaker
    kind: EntryKind = EntryKind.speech
    text: str = Field(max_length=20_000)
    started_at: datetime
    ended_at: datetime | None = None
    interrupted: bool = False


class TurnIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    seq: int = Field(ge=0)
    stt_final_ms: float | None = None
    end_of_turn_ms: float | None = None
    llm_first_token_ms: float | None = None
    tts_first_audio_ms: float | None = None
    audio_published_ms: float | None = None
    interrupted: bool = False


class CallEventsIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    entries: list[EntryIn] = []
    turns: list[TurnIn] = []
    customer_joined_at: datetime | None = None


class CallCompleteIn(CallEventsIn):
    reason: str = Field(default="session_closed", max_length=100)


class AgentRuntimeConfig(BaseModel):
    call_id: uuid.UUID
    customer_identity: str
    name: str
    system_prompt: str
    greeting: str
    voice: str
    model: str
