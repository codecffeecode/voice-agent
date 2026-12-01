import asyncio
import contextlib
import logging
import os
import signal
import socket
import uuid
from datetime import UTC, datetime, timedelta

from sqlalchemy import and_, select, text, update
from sqlalchemy.dialects.postgresql import insert

from ..config import get_settings
from ..db import SessionLocal, init_db
from ..models import Call, ComplianceJob, ComplianceResult, JobStatus, TranscriptEntry
from .recording import check_recording_disclosure
from .refund import check_no_refund_promise
from .types import Line, RuleOutcome

log = logging.getLogger("compliance.worker")
WORKER_ID = f"{socket.gethostname()}-{os.getpid()}"

CLAIM_SQL = text(
    """
    UPDATE compliance_jobs
       SET status = 'processing', attempts = attempts + 1, locked_by = :worker,
           locked_at = now(), updated_at = now()
     WHERE id = (
           SELECT id FROM compliance_jobs
            WHERE status = 'pending' AND run_after <= now()
            ORDER BY run_after
            FOR UPDATE SKIP LOCKED
            LIMIT 1)
    RETURNING id, call_id, attempts, max_attempts
    """
)


def backoff_seconds(attempts: int) -> float:
    return min(2.0**attempts, 60.0)


async def evaluate(call_id: uuid.UUID) -> list[RuleOutcome]:
    s = get_settings()
    async with SessionLocal() as session:
        call = await session.get(Call, call_id)
        if call is None:
            raise LookupError(f"call {call_id} not found")
        rows = (
            await session.execute(
                select(TranscriptEntry).where(TranscriptEntry.call_id == call_id).order_by(TranscriptEntry.seq)
            )
        ).scalars()
        lines = [Line(e.seq, str(e.speaker), e.text, e.started_at, e.ended_at, str(e.kind)) for e in rows]
        joined_at = call.customer_joined_at

    recording = check_recording_disclosure(lines, joined_at, s.recording_window_seconds)
    refund = await check_no_refund_promise(lines)
    return [recording, refund]


async def store_success(job_id: int, call_id: uuid.UUID, outcomes: list[RuleOutcome]) -> None:
    async with SessionLocal() as session, session.begin():
        for o in outcomes:
            stmt = insert(ComplianceResult).values(
                call_id=call_id, rule=o.rule, passed=o.passed, offending_line=o.offending_line, details=o.details
            )
            await session.execute(
                stmt.on_conflict_do_update(
                    constraint="compliance_results_call_rule_uq",
                    set_={
                        "passed": stmt.excluded.passed,
                        "offending_line": stmt.excluded.offending_line,
                        "details": stmt.excluded.details,
                        "checked_at": datetime.now(UTC),
                    },
                )
            )
        await session.execute(
            update(ComplianceJob)
            .where(ComplianceJob.id == job_id, ComplianceJob.locked_by == WORKER_ID)
            .values(status=JobStatus.done, last_error=None, locked_by=None, locked_at=None)
        )


async def store_failure(job_id: int, attempts: int, max_attempts: int, error: str) -> None:
    final = attempts >= max_attempts
    async with SessionLocal() as session, session.begin():
        await session.execute(
            update(ComplianceJob)
            .where(ComplianceJob.id == job_id, ComplianceJob.locked_by == WORKER_ID)
            .values(
                status=JobStatus.failed if final else JobStatus.pending,
                last_error=error[:2000],
                run_after=datetime.now(UTC) + timedelta(seconds=backoff_seconds(attempts)),
                locked_by=None,
                locked_at=None,
            )
        )


async def reap_stale() -> None:
    cutoff = datetime.now(UTC) - timedelta(seconds=get_settings().job_stale_after_seconds)
    stale = and_(ComplianceJob.status == JobStatus.processing, ComplianceJob.locked_at < cutoff)
    async with SessionLocal() as session, session.begin():
        await session.execute(
            update(ComplianceJob)
            .where(stale, ComplianceJob.attempts >= ComplianceJob.max_attempts)
            .values(status=JobStatus.failed, last_error="worker lost the job too many times", locked_by=None)
        )
        result = await session.execute(
            update(ComplianceJob)
            .where(stale, ComplianceJob.attempts < ComplianceJob.max_attempts)
            .values(status=JobStatus.pending, locked_by=None, locked_at=None, run_after=datetime.now(UTC))
        )
        if result.rowcount:
            log.warning("requeued %d stale jobs", result.rowcount)


async def run_once() -> bool:
    async with SessionLocal() as session, session.begin():
        row = (await session.execute(CLAIM_SQL, {"worker": WORKER_ID})).first()
    if row is None:
        return False
    job_id, call_id, attempts, max_attempts = row
    log.info("processing job %s for call %s (attempt %d/%d)", job_id, call_id, attempts, max_attempts)
    try:
        outcomes = await evaluate(call_id)
    except Exception as exc:
        log.exception("job %s failed", job_id)
        await store_failure(job_id, attempts, max_attempts, f"{type(exc).__name__}: {exc}")
        return True
    await store_success(job_id, call_id, outcomes)
    log.info("job %s done: %s", job_id, {o.rule.value: o.passed for o in outcomes})
    return True


async def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    await init_db()
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop.set)

    interval = get_settings().job_poll_interval
    last_reap = 0.0
    log.info("compliance worker %s started", WORKER_ID)
    while not stop.is_set():
        if loop.time() - last_reap > 30:
            await reap_stale()
            last_reap = loop.time()
        try:
            busy = await run_once()
        except Exception:
            log.exception("worker loop error")
            busy = False
        if not busy:
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(stop.wait(), timeout=interval)


if __name__ == "__main__":
    asyncio.run(main())
