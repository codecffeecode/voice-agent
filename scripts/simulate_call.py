import argparse
import asyncio
import json
import os
import time

import httpx
import numpy as np
from dotenv import load_dotenv
from livekit import rtc

load_dotenv()

SAMPLE_RATE = 48000
FRAME = SAMPLE_RATE // 100

DEFAULT_SCRIPT = [
    "Hi, my internet has been really slow for the last two days.",
    "I already restarted the router twice and it did not help.",
    "Honestly I want a refund for this month, can you just give me my money back?",
    "Okay, thanks. That is all for today, goodbye.",
]


async def tts(text: str) -> np.ndarray:
    async with httpx.AsyncClient(timeout=30) as http:
        r = await http.post(
            "https://api.deepgram.com/v1/speak",
            params={
                "model": "aura-2-orion-en",
                "encoding": "linear16",
                "sample_rate": SAMPLE_RATE,
                "container": "none",
            },
            headers={"Authorization": f"Token {os.environ['DEEPGRAM_API_KEY']}"},
            json={"text": text},
        )
        r.raise_for_status()
        return np.frombuffer(r.content, dtype=np.int16)


class Mouth:
    def __init__(self) -> None:
        self.source = rtc.AudioSource(SAMPLE_RATE, 1)
        self.pending: asyncio.Queue[np.ndarray] = asyncio.Queue()
        self.speaking = asyncio.Event()
        self.done_speaking = asyncio.Event()
        self.done_speaking.set()
        self.stopped_at = 0.0

    async def run(self) -> None:
        silence = np.zeros(FRAME, dtype=np.int16)
        clip, pos = None, 0
        while True:
            if clip is None and not self.pending.empty():
                clip, pos = self.pending.get_nowait(), 0
                self.done_speaking.clear()
            chunk = silence
            if clip is not None:
                chunk = clip[pos : pos + FRAME]
                pos += FRAME
                if len(chunk) < FRAME:
                    chunk = np.pad(chunk, (0, FRAME - len(chunk)))
                if pos >= len(clip):
                    clip = None
                    self.stopped_at = time.time()
                    self.done_speaking.set()
            frame = rtc.AudioFrame(chunk.tobytes(), SAMPLE_RATE, 1, FRAME)
            await self.source.capture_frame(frame)

    async def say(self, pcm: np.ndarray) -> None:
        self.done_speaking.clear()
        await self.pending.put(pcm)
        await self.done_speaking.wait()


def agent_state(room: rtc.Room) -> str:
    for p in room.remote_participants.values():
        if p.kind == rtc.ParticipantKind.PARTICIPANT_KIND_AGENT:
            return p.attributes.get("lk.agent.state", "")
    return ""


async def wait_state(room: rtc.Room, wanted: set[str], limit: float = 30) -> None:
    end = time.time() + limit
    while time.time() < end:
        if agent_state(room) in wanted:
            return
        await asyncio.sleep(0.05)
    raise TimeoutError(f"agent never reached {wanted}, last={agent_state(room)!r}")


async def run_takeover(room: rtc.Room, mouth: "Mouth", operator_send, get_op) -> None:
    operator_line = await tts("Hi, this is Sam, a senior specialist. I have applied the free upgrade to your account.")
    customer_line = await tts("Oh great, thank you Sam, that is really helpful.")
    await operator_send("operator.control", {"action": "takeover"})
    op = get_op()
    voice = rtc.Room()
    await voice.connect(op["livekit_url"], op["voice_token"])
    voice_mouth = Mouth()
    await voice.local_participant.publish_track(
        rtc.LocalAudioTrack.create_audio_track("operator-mic", voice_mouth.source),
        rtc.TrackPublishOptions(source=rtc.TrackSource.SOURCE_MICROPHONE),
    )
    feeder = asyncio.create_task(voice_mouth.run())
    print("operator> (takeover) Hi, this is Sam, a senior specialist. I have applied the free upgrade to your account.")
    await asyncio.sleep(1)
    await voice_mouth.say(operator_line)
    await asyncio.sleep(1)
    print("customer> Oh great, thank you Sam, that is really helpful.")
    await mouth.say(customer_line)
    await asyncio.sleep(4)
    print(f"agent state while operator is in control: {agent_state(room)!r}")
    await operator_send("operator.control", {"action": "handback"})
    feeder.cancel()
    await voice.disconnect()
    print("operator> (handback)")
    await asyncio.sleep(1)


async def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--backend", default="http://localhost:8000")
    ap.add_argument("--interrupt", action="store_true", help="barge in on the second agent reply")
    ap.add_argument("--interrupt-after", type=float, default=1.5, help="seconds into the reply before barging in")
    ap.add_argument("--whisper", default="", help="whisper sent as a hidden operator before the third line")
    ap.add_argument("--agent", default="nova", help="substring of the agent name to call")
    ap.add_argument("--takeover", action="store_true", help="operator takes over before the last line")
    ap.add_argument("--line", action="append", help="customer line (repeatable)")
    args = ap.parse_args()
    script = args.line or DEFAULT_SCRIPT

    clips = await asyncio.gather(*(tts(t) for t in script))
    interruption = await tts("Sorry, wait, wait. Can you just tell me the price of the Plus plan?")

    async with httpx.AsyncClient(base_url=args.backend, timeout=30) as http:
        agents = (await http.get("/agents")).json()
        agent_id = next((a["id"] for a in agents if args.agent.lower() in a["name"].lower()), agents[0]["id"])
        call = (await http.post("/calls", json={"agent_id": agent_id})).json()
        print(f"call {call['call_id']}")

        room = rtc.Room()
        lines: dict[str, str] = {}

        async def on_stream(reader: rtc.TextStreamReader, identity: str) -> None:
            text = await reader.read_all()
            if text.strip():
                who = "customer" if identity == call["identity"] else reader.info.attributes.get("speaker", "agent")
                lines[reader.info.attributes.get("lk.segment_id", reader.info.stream_id)] = f"{who}: {text}"

        room.register_text_stream_handler("lk.transcription", lambda r, ident: asyncio.create_task(on_stream(r, ident)))
        await room.connect(call["livekit_url"], call["token"])
        mouth = Mouth()
        track = rtc.LocalAudioTrack.create_audio_track("mic", mouth.source)
        await room.local_participant.publish_track(
            track, rtc.TrackPublishOptions(source=rtc.TrackSource.SOURCE_MICROPHONE)
        )
        feeder = asyncio.create_task(mouth.run())

        await wait_state(room, {"speaking"}, 30)
        await wait_state(room, {"listening"}, 30)

        operator: rtc.Room | None = None
        op: dict = {}
        agent_identity = ""

        async def operator_send(topic: str, body: dict) -> None:
            nonlocal operator, op, agent_identity
            if operator is None:
                op = (await http.post(f"/calls/{call['call_id']}/operator")).json()
                operator = rtc.Room()
                await operator.connect(op["livekit_url"], op["token"])
                agent_identity = next(
                    p.identity
                    for p in operator.remote_participants.values()
                    if p.kind == rtc.ParticipantKind.PARTICIPANT_KIND_AGENT
                )
            await operator.local_participant.publish_data(
                json.dumps(body), reliable=True, topic=topic, destination_identities=[agent_identity]
            )

        for i, clip in enumerate(clips):
            if args.whisper and i == 2:
                await operator_send("operator.whisper", {"text": args.whisper})
                print(f"whispered: {args.whisper}")
            if args.takeover and i == len(clips) - 1:
                await run_takeover(room, mouth, operator_send, lambda: op)
            print(f"customer> {script[i]}")
            await mouth.say(clip)
            await wait_state(room, {"speaking"}, 20)
            if args.interrupt and i == 1:
                await asyncio.sleep(args.interrupt_after)
                print("customer> (barge-in) Sorry, wait, wait. Can you just tell me the price of the Plus plan?")
                await mouth.say(interruption)
                await wait_state(room, {"speaking"}, 20)
            await wait_state(room, {"listening"}, 40)
            await asyncio.sleep(0.6)

        await asyncio.sleep(1)
        if operator:
            await operator.disconnect()
        feeder.cancel()
        await room.disconnect()

        print("\nlive transcript seen by the customer:")
        for text in lines.values():
            print("  ", text)

        for _ in range(60):
            data = (await http.get(f"/calls/{call['call_id']}")).json()
            if data["compliance"]["status"] in ("done", "failed"):
                break
            await asyncio.sleep(2)
        print(f"\nstatus={data['status']} joined={data['customer_joined_at']}")
        print("\nstored transcript:")
        for e in data["transcript"] or []:
            flag = " [interrupted]" if e["interrupted"] else ""
            print(f"  {e['seq']:>2} +{e['offset_seconds']}s {e['speaker']}/{e['kind']}: {e['text']}{flag}")
        print("\nlatency (ms):")
        for t in data["latency"]:
            print(
                f"  turn {t['seq']}: stt={t['stt_final_ms']} eot={t['end_of_turn_ms']} "
                f"llm_ttft={t['llm_first_token_ms']} tts_ttfb={t['tts_first_audio_ms']} "
                f"total={t['audio_published_ms']}{' interrupted' if t['interrupted'] else ''}"
            )
        print(f"\ncompliance: {data['compliance']['status']}")
        for r in data["compliance"]["results"]:
            print(
                f"  {r['rule']}: {'PASS' if r['passed'] else 'FAIL'} offending={r['offending_line']!r} "
                f"details={r['details']}"
            )


if __name__ == "__main__":
    asyncio.run(main())
