import logging
from datetime import UTC, datetime

from fastapi import APIRouter, Depends, Header, HTTPException, Request, status
from sqlalchemy.ext.asyncio import AsyncSession

from ..calls_service import end_call, find_call_by_room, mark_customer_joined
from ..db import get_session
from ..livekit_service import webhook_receiver

router = APIRouter(tags=["livekit"])
log = logging.getLogger(__name__)


@router.post("/livekit/webhook", status_code=status.HTTP_204_NO_CONTENT)
async def livekit_webhook(
    request: Request,
    authorization: str = Header(default=""),
    session: AsyncSession = Depends(get_session),
) -> None:
    body = (await request.body()).decode()
    try:
        event = webhook_receiver().receive(body, authorization)
    except Exception as exc:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "invalid webhook signature") from exc

    call = await find_call_by_room(session, event.room.name) if event.room.name else None
    if not call:
        return

    if event.event == "participant_joined" and event.participant.identity == call.customer_identity:
        joined = datetime.fromtimestamp(event.participant.joined_at_ms / 1000 or event.created_at, tz=UTC)
        await mark_customer_joined(session, call.id, joined)
    elif event.event == "room_finished":
        await end_call(session, call.id, "room_finished")
    else:
        return
    log.info("webhook %s for call %s", event.event, call.id)
    await session.commit()
