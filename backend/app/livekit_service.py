import json
import uuid
from datetime import timedelta

from livekit import api

from .config import get_settings

CUSTOMER_PREFIX = "customer-"
OPERATOR_PREFIX = "operator-"


def room_name_for(call_id: uuid.UUID) -> str:
    return f"call-{call_id}"


def _client() -> api.LiveKitAPI:
    s = get_settings()
    return api.LiveKitAPI(s.livekit_url, s.livekit_api_key, s.livekit_api_secret)


async def create_room_and_dispatch(call_id: uuid.UUID, room_name: str) -> None:
    s = get_settings()
    async with _client() as lk:
        await lk.room.create_room(api.CreateRoomRequest(name=room_name, empty_timeout=120, departure_timeout=10))
        await lk.agent_dispatch.create_dispatch(
            api.CreateAgentDispatchRequest(
                agent_name=s.agent_name,
                room=room_name,
                metadata=json.dumps({"call_id": str(call_id)}),
            )
        )


def customer_token(room_name: str, identity: str) -> str:
    s = get_settings()
    return (
        api.AccessToken(s.livekit_api_key, s.livekit_api_secret)
        .with_identity(identity)
        .with_name("Customer")
        .with_ttl(timedelta(hours=1))
        .with_grants(
            api.VideoGrants(
                room_join=True,
                room=room_name,
                can_publish=True,
                can_subscribe=True,
                can_publish_data=True,
            )
        )
        .to_jwt()
    )


def operator_token(room_name: str, identity: str) -> str:
    s = get_settings()
    return (
        api.AccessToken(s.livekit_api_key, s.livekit_api_secret)
        .with_identity(identity)
        .with_name("Operator")
        .with_ttl(timedelta(hours=1))
        .with_grants(
            api.VideoGrants(
                room_join=True,
                room=room_name,
                hidden=True,
                can_publish=True,
                can_subscribe=True,
                can_publish_data=True,
            )
        )
        .to_jwt()
    )


def operator_voice_token(room_name: str, identity: str) -> str:
    s = get_settings()
    return (
        api.AccessToken(s.livekit_api_key, s.livekit_api_secret)
        .with_identity(identity)
        .with_name("Support specialist")
        .with_ttl(timedelta(hours=1))
        .with_grants(
            api.VideoGrants(
                room_join=True,
                room=room_name,
                can_publish=True,
                can_publish_sources=["microphone"],
                can_subscribe=False,
                can_publish_data=False,
            )
        )
        .to_jwt()
    )


def webhook_receiver() -> api.WebhookReceiver:
    s = get_settings()
    return api.WebhookReceiver(api.TokenVerifier(s.livekit_api_key, s.livekit_api_secret))
