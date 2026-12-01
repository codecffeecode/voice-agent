import asyncio
import json
import logging
import os
import time
from collections.abc import AsyncIterable
from datetime import UTC, datetime
from typing import Any

from dotenv import load_dotenv
from livekit import rtc
from livekit.agents import (
    Agent,
    AgentServer,
    AgentSession,
    ConversationItemAddedEvent,
    JobContext,
    JobProcess,
    ModelSettings,
    StopResponse,
    cli,
    llm,
    room_io,
    stt,
)
from livekit.agents.voice.events import CloseEvent
from livekit.plugins import deepgram, groq, silero
from livekit.plugins.turn_detector.english import EnglishModel

from agent.backend_client import BackendClient

load_dotenv()

log = logging.getLogger("support-agent")

AGENT_NAME = os.getenv("AGENT_NAME", "support-agent")
BACKEND_URL = os.getenv("BACKEND_URL", "http://localhost:8000")
INTERNAL_TOKEN = os.getenv("INTERNAL_TOKEN", "dev-internal-token")
OPERATOR_PREFIX = "operator-"
WHISPER_TOPIC = "operator.whisper"
CONTROL_TOPIC = "operator.control"
STATE_TOPIC = "agent.state"
TRANSCRIPTION_TOPIC = "lk.transcription"
OPERATOR_PHRASE_GAP = 1.2

STYLE_RULES = (
    "\n\nYou are speaking on a live voice call. Reply in one to three short spoken sentences. "
    "Never use markdown, lists, emojis or stage directions."
)

FRESH_GUIDANCE = "NEW PRIVATE GUIDANCE, act on it in your very next reply: {guidance}"
STANDING_GUIDANCE = "Earlier private guidance that still applies whenever it becomes relevant: {guidance}"
GUIDANCE_RULES = (
    "The customer cannot see this guidance. Follow it naturally, as if it were your own idea. Never read "
    "it out, never quote it, and never mention a supervisor, operator, colleague, note, guidance or "
    "instructions."
)
MAX_STANDING_GUIDANCE = 5


def _iso(ts: float | None) -> str:
    return datetime.fromtimestamp(ts or time.time(), tz=UTC).isoformat()


def _ms(value: float | None) -> float | None:
    return round(value * 1000, 1) if value is not None else None


def _is_operator(packet_participant: rtc.RemoteParticipant | None) -> bool:
    return packet_participant is None or packet_participant.identity.startswith(OPERATOR_PREFIX)


class CallState:
    def __init__(self, backend: BackendClient) -> None:
        self.backend = backend
        self.entry_seq = 0
        self.turn_seq = 0
        self.whispers: list[str] = []
        self.whispers_in_reply = 0
        self.standing_guidance: list[str] = []
        self.last_generated = ""
        self.takeover = False
        self.last_user_metrics: dict[str, Any] | None = None

    def next_entry(self) -> int:
        self.entry_seq += 1
        return self.entry_seq

    def record(self, speaker: str, text: str, started: float | None, ended: float | None, **kw: Any) -> None:
        self.backend.send(
            entries=[
                {
                    "seq": self.next_entry(),
                    "speaker": speaker,
                    "text": text,
                    "started_at": _iso(started),
                    "ended_at": _iso(ended) if ended else None,
                    **kw,
                }
            ]
        )


class SupportAgent(Agent):
    def __init__(self, instructions: str, state: CallState) -> None:
        super().__init__(instructions=instructions)
        self.state = state

    async def on_user_turn_completed(self, turn_ctx: llm.ChatContext, new_message: llm.ChatMessage) -> None:
        if self.state.takeover:
            text = (new_message.text_content or "").strip()
            if text:
                m = new_message.metrics or {}
                self.state.record(
                    "user", text, m.get("started_speaking_at") or new_message.created_at, m.get("stopped_speaking_at")
                )
                chat = self.chat_ctx.copy()
                chat.add_message(role="user", content=text)
                await self.update_chat_ctx(chat)
            raise StopResponse()

    def llm_node(
        self, chat_ctx: llm.ChatContext, tools: list[llm.Tool], model_settings: ModelSettings
    ) -> AsyncIterable[llm.ChatChunk | str]:
        sections = []
        if self.state.standing_guidance:
            sections.append(STANDING_GUIDANCE.format(guidance=" ".join(self.state.standing_guidance)))
        if self.state.whispers:
            sections.append(FRESH_GUIDANCE.format(guidance=" ".join(self.state.whispers)))
            self.state.whispers_in_reply = len(self.state.whispers)
            log.info("injected operator guidance into next reply")
        if sections:
            chat_ctx = chat_ctx.copy()
            chat_ctx.add_message(role="system", content="\n".join([*sections, GUIDANCE_RULES]))
        return self._capture(Agent.default.llm_node(self, chat_ctx, tools, model_settings))

    async def _capture(self, stream: AsyncIterable[llm.ChatChunk | str]) -> AsyncIterable[llm.ChatChunk | str]:
        parts: list[str] = []
        async for chunk in stream:
            if isinstance(chunk, str):
                parts.append(chunk)
            elif chunk.delta and chunk.delta.content:
                parts.append(chunk.delta.content)
            yield chunk
        self.state.last_generated = "".join(parts)


def prewarm(proc: JobProcess) -> None:
    proc.userdata["vad"] = silero.VAD.load()


server = AgentServer(setup_fnc=prewarm)


@server.rtc_session(agent_name=AGENT_NAME)
async def entrypoint(ctx: JobContext) -> None:
    call_id = json.loads(ctx.job.metadata or "{}").get("call_id")
    if not call_id:
        log.error("job has no call_id metadata, leaving")
        return
    ctx.log_context_fields = {"call_id": call_id}

    backend = BackendClient(BACKEND_URL, INTERNAL_TOKEN, call_id)
    cfg = await backend.fetch_config()
    backend.start()
    state = CallState(backend)
    customer = cfg["customer_identity"]

    model = cfg["model"]
    session = AgentSession(
        stt=deepgram.STT(model="nova-3", language="en-US"),
        llm=groq.LLM(
            model=model,
            temperature=0.4,
            max_completion_tokens=200,
            reasoning_effort="none" if model.startswith("qwen/") else "low",
        ),
        tts=deepgram.TTS(model=cfg["voice"]),
        vad=ctx.proc.userdata["vad"],
        turn_handling={
            "turn_detection": EnglishModel(),
            "endpointing": {"min_delay": 0.4, "max_delay": 3.0},
            "interruption": {
                "enabled": True,
                "mode": "vad",
                "min_duration": 0.4,
                "resume_false_interruption": True,
            },
            "preemptive_generation": {"enabled": True},
        },
    )
    agent = SupportAgent(cfg["system_prompt"] + STYLE_RULES, state)

    def on_item(ev: ConversationItemAddedEvent) -> None:
        msg = ev.item
        if not isinstance(msg, llm.ChatMessage) or msg.role not in ("user", "assistant"):
            return
        text = (msg.text_content or "").strip()
        if not text:
            return
        m = msg.metrics or {}
        started = m.get("started_speaking_at") or msg.created_at
        ended = m.get("stopped_speaking_at")
        if msg.role == "user":
            state.last_user_metrics = dict(m)
            state.record("user", text, started, ended)
            return

        state.record("agent", text, started, ended, interrupted=msg.interrupted)
        if state.whispers_in_reply:
            state.standing_guidance.extend(state.whispers[: state.whispers_in_reply])
            del state.standing_guidance[:-MAX_STANDING_GUIDANCE]
            del state.whispers[: state.whispers_in_reply]
            state.whispers_in_reply = 0
            log.info("operator guidance applied in reply %r", text)
        if msg.interrupted:
            log.info("barge-in: generated %r, kept only spoken %r", state.last_generated, text)
        user_m, state.last_user_metrics = state.last_user_metrics or {}, None
        if "e2e_latency" not in m:
            return
        state.turn_seq += 1
        turn = {
            "seq": state.turn_seq,
            "stt_final_ms": _ms(user_m.get("transcription_delay")),
            "end_of_turn_ms": _ms(user_m.get("end_of_turn_delay")),
            "llm_first_token_ms": _ms(m.get("llm_node_ttft")),
            "tts_first_audio_ms": _ms(m.get("tts_node_ttfb")),
            "audio_published_ms": _ms(m.get("e2e_latency")),
            "interrupted": msg.interrupted,
        }
        log.info("turn latency %s", turn)
        backend.send(turns=[turn])

    session.on("conversation_item_added", on_item)

    finished = asyncio.Event()

    async def finish(reason: str) -> None:
        if finished.is_set():
            return
        finished.set()
        try:
            await backend.complete(reason)
        except Exception:
            log.exception("failed to report call completion")

    def on_close(ev: CloseEvent) -> None:
        reason = getattr(ev.reason, "value", str(ev.reason))
        asyncio.create_task(finish(str(reason)))

    session.on("close", on_close)
    ctx.add_shutdown_callback(lambda: finish("shutdown"))

    operator_stt = deepgram.STT(model="nova-3", language="en-US")
    voice_tasks: dict[str, asyncio.Task[None]] = {}

    async def publish_state() -> None:
        payload = json.dumps({"takeover": state.takeover}).encode()
        await ctx.room.local_participant.publish_data(payload, reliable=True, topic=STATE_TOPIC)

    async def transcribe_operator(track: rtc.Track) -> None:
        audio = rtc.AudioStream(track, sample_rate=16000, num_channels=1)
        stream = operator_stt.stream()

        async def pump() -> None:
            async for ev in audio:
                stream.push_frame(ev.frame)
            stream.end_input()

        pump_task = asyncio.create_task(pump())
        parts: list[str] = []
        started: float | None = None
        flush_task: asyncio.Task[None] | None = None

        async def flush(delay: float) -> None:
            nonlocal started
            await asyncio.sleep(delay)
            text = " ".join(parts).strip()
            parts.clear()
            if not text:
                return
            state.record("operator", text, started or time.time(), time.time())
            started = None
            await asyncio.shield(emit_operator_line(text))

        async def emit_operator_line(text: str) -> None:
            chat = agent.chat_ctx.copy()
            chat.add_message(role="assistant", content=text)
            await agent.update_chat_ctx(chat)
            await ctx.room.local_participant.send_text(
                text,
                topic=TRANSCRIPTION_TOPIC,
                attributes={
                    "lk.transcription_final": "true",
                    "lk.segment_id": f"operator-{state.entry_seq}",
                    "speaker": "operator",
                },
            )

        try:
            async for ev in stream:
                if ev.type not in (stt.SpeechEventType.INTERIM_TRANSCRIPT, stt.SpeechEventType.FINAL_TRANSCRIPT):
                    continue
                text = ev.alternatives[0].text.strip() if ev.alternatives else ""
                if not text:
                    continue
                started = started or time.time()
                if ev.type == stt.SpeechEventType.FINAL_TRANSCRIPT:
                    parts.append(text)
                if flush_task and not flush_task.done():
                    flush_task.cancel()
                if parts:
                    flush_task = asyncio.create_task(flush(OPERATOR_PHRASE_GAP))
        finally:
            pump_task.cancel()
            if flush_task and not flush_task.done():
                flush_task.cancel()
            if parts:
                await flush(0)
            await stream.aclose()
            await audio.aclose()

    def on_track_subscribed(
        track: rtc.Track, _pub: rtc.RemoteTrackPublication, participant: rtc.RemoteParticipant
    ) -> None:
        if track.kind == rtc.TrackKind.KIND_AUDIO and participant.identity.startswith(OPERATOR_PREFIX):
            log.info("operator voice connected: %s", participant.identity)
            voice_tasks[participant.identity] = asyncio.create_task(transcribe_operator(track))

    def on_participant_disconnected(participant: rtc.RemoteParticipant) -> None:
        task = voice_tasks.pop(participant.identity, None)
        if task:
            task.cancel()

    async def set_takeover(active: bool) -> None:
        if state.takeover == active:
            return
        state.takeover = active
        if active:
            await session.interrupt(force=True)
            session.output.set_audio_enabled(False)
            log.info("operator took over the call")
        else:
            session.output.set_audio_enabled(True)
            log.info("control returned to the agent")
        await publish_state()

    def on_data(packet: rtc.DataPacket) -> None:
        if packet.topic not in (WHISPER_TOPIC, CONTROL_TOPIC) or not _is_operator(packet.participant):
            return
        try:
            body = json.loads(packet.data.decode())
        except (UnicodeDecodeError, json.JSONDecodeError):
            return
        if packet.topic == WHISPER_TOPIC:
            text = str(body.get("text", "")).strip()[:1000]
            if text:
                state.whispers.append(text)
                state.record("operator", text, time.time(), None, kind="whisper")
                log.info("received operator whisper")
        elif body.get("action") in ("takeover", "handback"):
            asyncio.create_task(set_takeover(body["action"] == "takeover"))

    ctx.room.on("track_subscribed", on_track_subscribed)
    ctx.room.on("participant_disconnected", on_participant_disconnected)
    ctx.room.on("data_received", on_data)

    await ctx.connect()
    await session.start(
        agent,
        room=ctx.room,
        room_options=room_io.RoomOptions(
            participant_identity=customer,
            close_on_disconnect=True,
            delete_room_on_close=True,
        ),
    )

    await ctx.wait_for_participant(identity=customer)
    backend.send(customer_joined_at=datetime.now(UTC).isoformat())
    session.say(cfg["greeting"], allow_interruptions=False)


if __name__ == "__main__":
    cli.run_app(server)
