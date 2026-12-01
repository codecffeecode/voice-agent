import uuid
from datetime import UTC, datetime

from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from .config import get_settings
from .models import Call, CallStatus, ComplianceJob, TranscriptEntry, TurnLatency
from .schemas import (
    AgentOut,
    CallEventsIn,
    CallOut,
    ComplianceOut,
    ComplianceResultOut,
    TranscriptEntryOut,
    TurnLatencyOut,
)


async def get_call(session: AsyncSession, call_id: uuid.UUID) -> Call | None:
    return await session.get(Call, call_id, populate_existing=True)


async def apply_events(session: AsyncSession, call_id: uuid.UUID, events: CallEventsIn) -> None:
    if events.entries:
        stmt = insert(TranscriptEntry).values([{"call_id": call_id, **e.model_dump()} for e in events.entries])
        await session.execute(
            stmt.on_conflict_do_update(
                constraint="transcript_entries_call_seq_uq",
                set_={
                    "speaker": stmt.excluded.speaker,
                    "kind": stmt.excluded.kind,
                    "text": stmt.excluded.text,
                    "started_at": stmt.excluded.started_at,
                    "ended_at": stmt.excluded.ended_at,
                    "interrupted": stmt.excluded.interrupted,
                },
            )
        )
    if events.turns:
        stmt = insert(TurnLatency).values([{"call_id": call_id, **t.model_dump()} for t in events.turns])
        await session.execute(
            stmt.on_conflict_do_update(
                constraint="turn_latencies_call_seq_uq",
                set_={
                    c.name: stmt.excluded[c.name]
                    for c in TurnLatency.__table__.columns
                    if c.name not in ("id", "call_id", "seq", "created_at")
                },
            )
        )
    if events.customer_joined_at:
        await mark_customer_joined(session, call_id, events.customer_joined_at)


async def mark_customer_joined(session: AsyncSession, call_id: uuid.UUID, at: datetime) -> None:
    await session.execute(
        update(Call).where(Call.id == call_id, Call.customer_joined_at.is_(None)).values(customer_joined_at=at)
    )
    await session.execute(
        update(Call).where(Call.id == call_id, Call.status == CallStatus.created).values(status=CallStatus.active)
    )


async def end_call(session: AsyncSession, call_id: uuid.UUID, reason: str) -> None:
    await session.execute(
        update(Call)
        .where(Call.id == call_id, Call.status.in_([CallStatus.created, CallStatus.active]))
        .values(status=CallStatus.ended, ended_at=datetime.now(UTC), end_reason=reason)
    )
    await session.execute(
        insert(ComplianceJob)
        .values(call_id=call_id, max_attempts=get_settings().job_max_attempts)
        .on_conflict_do_nothing(index_elements=["call_id"])
    )


async def find_call_by_room(session: AsyncSession, room_name: str) -> Call | None:
    return (await session.execute(select(Call).where(Call.room_name == room_name))).scalar_one_or_none()


def to_call_out(call: Call) -> CallOut:
    joined = call.customer_joined_at
    transcript = None
    if call.status in (CallStatus.ended, CallStatus.failed) or call.entries:
        transcript = [
            TranscriptEntryOut.model_validate(e).model_copy(
                update={"offset_seconds": round((e.started_at - joined).total_seconds(), 2) if joined else None}
            )
            for e in call.entries
        ]
    job = call.job
    return CallOut(
        id=call.id,
        agent=AgentOut.model_validate(call.agent),
        room_name=call.room_name,
        status=call.status,
        end_reason=call.end_reason,
        created_at=call.created_at,
        customer_joined_at=call.customer_joined_at,
        ended_at=call.ended_at,
        transcript=transcript,
        latency=[TurnLatencyOut.model_validate(t) for t in call.turns],
        compliance=ComplianceOut(
            status=job.status if job else "not_started",
            attempts=job.attempts if job else 0,
            last_error=job.last_error if job else None,
            results=[ComplianceResultOut.model_validate(r) for r in sorted(call.results, key=lambda r: r.rule)],
        ),
    )
