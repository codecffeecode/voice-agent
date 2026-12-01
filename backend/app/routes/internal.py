import secrets
import uuid

from fastapi import APIRouter, Depends, Header, HTTPException, status
from sqlalchemy.ext.asyncio import AsyncSession

from ..calls_service import apply_events, end_call, get_call
from ..config import get_settings
from ..db import get_session
from ..schemas import AgentRuntimeConfig, CallCompleteIn, CallEventsIn


def require_internal(x_internal_token: str = Header(default="")) -> None:
    if not secrets.compare_digest(x_internal_token, get_settings().internal_token):
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "invalid internal token")


router = APIRouter(prefix="/internal/calls", tags=["internal"], dependencies=[Depends(require_internal)])


@router.get("/{call_id}/config", response_model=AgentRuntimeConfig)
async def call_config(call_id: uuid.UUID, session: AsyncSession = Depends(get_session)) -> AgentRuntimeConfig:
    call = await get_call(session, call_id)
    if not call:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "call not found")
    a = call.agent
    return AgentRuntimeConfig(
        call_id=call.id,
        customer_identity=call.customer_identity,
        name=a.name,
        system_prompt=a.system_prompt,
        greeting=a.greeting,
        voice=a.voice,
        model=a.model,
    )


@router.post("/{call_id}/events", status_code=status.HTTP_204_NO_CONTENT)
async def post_events(call_id: uuid.UUID, body: CallEventsIn, session: AsyncSession = Depends(get_session)) -> None:
    if not await get_call(session, call_id):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "call not found")
    await apply_events(session, call_id, body)
    await session.commit()


@router.post("/{call_id}/complete", status_code=status.HTTP_204_NO_CONTENT)
async def complete_call(call_id: uuid.UUID, body: CallCompleteIn, session: AsyncSession = Depends(get_session)) -> None:
    if not await get_call(session, call_id):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "call not found")
    await apply_events(session, call_id, body)
    await end_call(session, call_id, body.reason)
    await session.commit()
