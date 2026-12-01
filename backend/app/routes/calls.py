import logging
import uuid

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from .. import livekit_service as lk
from ..calls_service import get_call, to_call_out
from ..config import get_settings
from ..db import get_session
from ..models import AgentConfig, Call, CallStatus
from ..schemas import CallCreate, CallOut, CallStarted, CallSummary, OperatorJoin

router = APIRouter(prefix="/calls", tags=["calls"])
log = logging.getLogger(__name__)


@router.post("", response_model=CallStarted, status_code=status.HTTP_201_CREATED)
async def start_call(body: CallCreate, session: AsyncSession = Depends(get_session)) -> CallStarted:
    if not await session.get(AgentConfig, body.agent_id):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "agent not found")

    call_id = uuid.uuid4()
    room_name = lk.room_name_for(call_id)
    identity = f"{lk.CUSTOMER_PREFIX}{call_id.hex[:8]}"
    session.add(Call(id=call_id, agent_id=body.agent_id, room_name=room_name, customer_identity=identity))
    await session.commit()

    try:
        await lk.create_room_and_dispatch(call_id, room_name)
    except Exception as exc:
        log.exception("failed to create room or dispatch agent for call %s", call_id)
        call = await session.get(Call, call_id)
        if call:
            call.status = CallStatus.failed
            call.end_reason = "dispatch_failed"
            await session.commit()
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, "could not start call on LiveKit") from exc

    return CallStarted(
        call_id=call_id,
        room_name=room_name,
        identity=identity,
        token=lk.customer_token(room_name, identity),
        livekit_url=get_settings().livekit_public_url,
    )


@router.get("", response_model=list[CallSummary])
async def list_calls(
    status_filter: CallStatus | None = None, session: AsyncSession = Depends(get_session)
) -> list[Call]:
    stmt = select(Call).order_by(Call.created_at.desc()).limit(50)
    if status_filter:
        stmt = stmt.where(Call.status == status_filter)
    return list((await session.execute(stmt)).scalars())


@router.get("/{call_id}", response_model=CallOut)
async def read_call(call_id: uuid.UUID, session: AsyncSession = Depends(get_session)) -> CallOut:
    call = await get_call(session, call_id)
    if not call:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "call not found")
    return to_call_out(call)


@router.post("/{call_id}/operator", response_model=OperatorJoin)
async def join_as_operator(call_id: uuid.UUID, session: AsyncSession = Depends(get_session)) -> OperatorJoin:
    call = await get_call(session, call_id)
    if not call:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "call not found")
    if call.status not in (CallStatus.created, CallStatus.active):
        raise HTTPException(status.HTTP_409_CONFLICT, "call is not live")
    suffix = uuid.uuid4().hex[:8]
    identity = f"{lk.OPERATOR_PREFIX}{suffix}"
    voice_identity = f"{lk.OPERATOR_PREFIX}voice-{suffix}"
    return OperatorJoin(
        call_id=call.id,
        room_name=call.room_name,
        identity=identity,
        token=lk.operator_token(call.room_name, identity),
        livekit_url=get_settings().livekit_public_url,
        voice_identity=voice_identity,
        voice_token=lk.operator_voice_token(call.room_name, voice_identity),
    )
