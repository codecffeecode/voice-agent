import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import func, select, update

from backend.app import calls_service
from backend.app.compliance import worker
from backend.app.compliance.types import RuleOutcome
from backend.app.db import SessionLocal
from backend.app.models import (
    AgentConfig,
    Call,
    ComplianceJob,
    ComplianceResult,
    JobStatus,
    Rule,
    Speaker,
    TranscriptEntry,
)


async def make_call() -> uuid.UUID:
    joined = datetime.now(UTC)
    async with SessionLocal() as s:
        agent = AgentConfig(name="t", system_prompt="p", greeting="g", voice="v", model="m")
        s.add(agent)
        await s.flush()
        call = Call(agent_id=agent.id, room_name=f"r-{uuid.uuid4()}", customer_identity="c", customer_joined_at=joined)
        s.add(call)
        await s.flush()
        s.add(
            TranscriptEntry(
                call_id=call.id,
                seq=1,
                speaker=Speaker.agent,
                text="This call is being recorded.",
                started_at=joined + timedelta(seconds=1),
                ended_at=joined + timedelta(seconds=3),
            )
        )
        await s.commit()
        return call.id


async def end(call_id: uuid.UUID) -> None:
    async with SessionLocal() as s:
        await calls_service.end_call(s, call_id, "test")
        await s.commit()


async def count(model, call_id: uuid.UUID) -> int:
    async with SessionLocal() as s:
        return await s.scalar(select(func.count()).select_from(model).where(model.call_id == call_id))


async def job_for(call_id: uuid.UUID) -> ComplianceJob:
    async with SessionLocal() as s:
        return (await s.execute(select(ComplianceJob).where(ComplianceJob.call_id == call_id))).scalar_one()


@pytest.fixture
def fake_refund(monkeypatch):
    calls = {"n": 0, "fail": 0}

    async def check(lines):
        calls["n"] += 1
        if calls["fail"]:
            calls["fail"] -= 1
            raise RuntimeError("llm down")
        return RuleOutcome(Rule.no_refund_promise, passed=True, details={"reasoning": "ok"})

    monkeypatch.setattr(worker, "check_no_refund_promise", check)
    return calls


async def test_ending_twice_enqueues_one_job(db):
    call_id = await make_call()
    await end(call_id)
    await end(call_id)
    assert await count(ComplianceJob, call_id) == 1


async def test_job_runs_and_rerun_does_not_duplicate_results(db, fake_refund):
    call_id = await make_call()
    await end(call_id)

    assert await worker.run_once()
    assert (await job_for(call_id)).status == JobStatus.done
    assert await count(ComplianceResult, call_id) == 2

    async with SessionLocal() as s:
        await s.execute(update(ComplianceJob).values(status=JobStatus.pending))
        await s.commit()
    assert await worker.run_once()
    assert await count(ComplianceResult, call_id) == 2
    assert not await worker.run_once()


async def test_failure_retries_with_backoff_then_succeeds(db, fake_refund):
    fake_refund["fail"] = 1
    call_id = await make_call()
    await end(call_id)

    assert await worker.run_once()
    job = await job_for(call_id)
    assert job.status == JobStatus.pending
    assert job.attempts == 1
    assert "llm down" in job.last_error
    assert job.run_after > datetime.now(UTC)
    assert not await worker.run_once()

    async with SessionLocal() as s:
        await s.execute(update(ComplianceJob).values(run_after=func.now()))
        await s.commit()
    assert await worker.run_once()
    job = await job_for(call_id)
    assert job.status == JobStatus.done
    assert job.attempts == 2
    assert job.last_error is None


async def test_gives_up_after_max_attempts(db, fake_refund):
    fake_refund["fail"] = 99
    call_id = await make_call()
    await end(call_id)
    async with SessionLocal() as s:
        await s.execute(update(ComplianceJob).values(max_attempts=2))
        await s.commit()

    for _ in range(2):
        async with SessionLocal() as s:
            await s.execute(update(ComplianceJob).values(run_after=func.now()))
            await s.commit()
        assert await worker.run_once()
    job = await job_for(call_id)
    assert job.status == JobStatus.failed
    assert await count(ComplianceResult, call_id) == 0


async def test_stale_processing_job_is_requeued(db, fake_refund):
    call_id = await make_call()
    await end(call_id)
    async with SessionLocal() as s:
        await s.execute(
            update(ComplianceJob).values(
                status=JobStatus.processing,
                attempts=1,
                locked_by="dead-worker",
                locked_at=datetime.now(UTC) - timedelta(hours=1),
            )
        )
        await s.commit()

    await worker.reap_stale()
    assert (await job_for(call_id)).status == JobStatus.pending
    assert await worker.run_once()
    assert (await job_for(call_id)).status == JobStatus.done
