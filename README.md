# Operator-Guided Voice AI Agent on Self-Hosted LiveKit

A customer calls a support voice agent from the browser. A human operator can silently listen in, whisper private guidance that the agent acts on in its next reply, or take over the call and hand it back. When the call ends, a background worker checks the saved transcript against two compliance rules.

Everything runs on a self-hosted LiveKit server in Docker. Nothing uses LiveKit Cloud.

| Part | What is implemented |
| --- | --- |
| A. LiveKit | `livekit-server` v1.13 in Docker with our own key and secret, webhooks to the backend |
| B. Agent | LiveKit Agents 1.9 (Python): Deepgram STT, Groq LLM, Deepgram TTS, Silero VAD, local turn-detector model, barge-in |
| C. Backend | FastAPI and Postgres: agents, calls, room and token creation, explicit agent dispatch, transcripts |
| D. Web client | Pick an agent, call, talk, live transcript with a speaker label on every line |
| E. Operator | Hidden listening, whispers over the data channel, takeover and handback |
| F. Compliance | Postgres-backed job queue, one deterministic rule and one LLM rule, retries without duplicates |
| G. Latency | Per-turn stage timings stored for every reply, with a table of real measurements below |
| Stretch | Operator takeover, and the whole stack runs under `docker compose up` |

## Quick start

You need Docker Desktop, a [Deepgram](https://console.deepgram.com) API key and a [Groq](https://console.groq.com) API key. Both have free tiers.

```bash
cp .env.example .env
```

Fill in `.env`:

- `LIVEKIT_API_KEY` and `LIVEKIT_API_SECRET`: any values you choose. The server is configured with them, so nothing needs registering anywhere. A quick way to make a secret is `openssl rand -hex 32`.
- `LIVEKIT_NODE_IP`: your machine's LAN IP. On macOS, `ipconfig getifaddr en0`. The reason is explained in the next section.
- `DEEPGRAM_API_KEY`, `GROQ_API_KEY`, and a random `INTERNAL_TOKEN`.

```bash
docker compose up --build
```

- Customer page: <http://localhost:8000/web/>. Pick "Nova", click **Call** and allow the microphone.
- Operator console: <http://localhost:8000/web/operator.html>, ideally in another browser window with headphones. Pick the live call, then click **Listen in**.
- Project overview (features, tech stack, packages, models, ports): <http://localhost:8000/web/docs.html>
- API docs: <http://localhost:8000/docs>

The first build takes a few minutes because the agent image downloads the Silero VAD and turn-detector model files at build time. Calls start instantly after that.

Two agents are seeded:

- **Nova** is the compliant support persona for "Acme Broadband".
- **Rex** is deliberately non-compliant: no recording disclosure, and it promises refunds. It exists so you can see both compliance rules fail.

### Running without Docker, for development

```bash
docker compose up -d livekit postgres
uv sync
uv run python -m agent.main download-files
```

Then run each of these in its own terminal:

```bash
uv run uvicorn backend.app.main:app --host 0.0.0.0 --port 8000 --reload
uv run python -m backend.app.compliance.worker
uv run python -m agent.main dev
```

When the backend runs on the host, LiveKit (inside Docker) has to reach it at `host.docker.internal`, so also set this in `.env`:

```
LIVEKIT_WEBHOOK_URL=http://host.docker.internal:8000/livekit/webhook
```

## Architecture

```mermaid
flowchart LR
  subgraph Browser
    C[Customer page]
    O[Operator console<br/>hidden participant]
  end

  subgraph Docker["docker compose"]
    LK[(LiveKit server<br/>SFU)]
    BE[FastAPI backend]
    PG[(Postgres)]
    CW[Compliance worker]
    AG[Agent worker<br/>LiveKit Agents]
  end

  DG[Deepgram<br/>STT + TTS]
  GQ[Groq<br/>LLM]

  C -- "POST /calls -> room + token" --> BE
  O -- "POST /calls/id/operator -> hidden token" --> BE
  BE -- "CreateRoom + CreateDispatch(call_id)" --> LK
  LK -- "job dispatch" --> AG
  AG -- "GET config, POST transcript and metrics" --> BE
  LK -- "webhooks: participant_joined, room_finished" --> BE
  C <-- "WebRTC audio + transcription streams" --> LK
  O <-- "listen, whisper and control data" --> LK
  AG <-- "WebRTC audio + data" --> LK
  AG <--> DG
  AG <--> GQ
  BE --- PG
  CW --- PG
  CW -- "refund rule (structured output)" --> GQ
```

**Lifecycle of a call**

1. **Start:** the customer page calls `POST /calls`. The backend stores the call, creates the LiveKit room, and creates an explicit agent dispatch with `{"call_id": ...}` as metadata. It returns a customer token.
2. **Agent joins:** the agent worker receives the job, fetches that call's agent configuration (system prompt, greeting, voice, model) from `GET /internal/calls/{id}/config`, and joins. Its microphone input is bound to the customer's identity only, so it never hears the operator.
3. **Recording the call:** every committed transcript line (agent, customer or operator) and every turn's latency metrics are posted to `POST /internal/calls/{id}/events` as they happen. Each event has a sequence number and is upserted, so retries are safe.
4. **End:** when the customer leaves, the session closes and deletes the room. The agent calls `/complete`, and LiveKit sends `room_finished`. Either one marks the call ended and enqueues exactly one compliance job (`INSERT ... ON CONFLICT DO NOTHING`).
5. **Compliance:** the worker claims the job, evaluates both rules and upserts the results. `GET /calls/{id}` then returns the transcript, latency and compliance results.

## LiveKit server: ports and configuration

The server config is inline in `docker-compose.yml` (the `configs.livekit_config` block), so there is only one file to read. The key and secret are interpolated from `.env`.

| Port | Protocol | Purpose | Why |
| --- | --- | --- | --- |
| 7880 | TCP | Signalling (WebSocket) and the server API (Twirp over HTTP) | Clients open `ws://host:7880` to join rooms. The backend uses the same port for `CreateRoom` and `CreateDispatch`, and the agent worker registers with LiveKit over it. |
| 7881 | TCP | ICE over TCP (media fallback) | Media normally goes over UDP. If a firewall blocks UDP, WebRTC falls back to TCP on this port, so calls still connect, with slightly higher latency. |
| 50000–50100 | UDP | WebRTC media (RTP/RTCP) | Each participant connection uses ports from this range. LiveKit's default range is 50000–60000. 101 ports is plenty for a demo, and Docker Desktop is slow to publish tens of thousands of ports. |

Other settings, and why:

- **`--node-ip ${LIVEKIT_NODE_IP}`.** Inside Docker, LiveKit only knows its container IP, which neither the browser nor other containers can route to. The node IP is the address advertised in ICE candidates. Using the host's LAN IP works for the browser on the host, for other devices on the LAN, and for the agent container, which reaches it through Docker Desktop's routing. `use_external_ip: false` stops LiveKit from asking a STUN server for a public IP we don't want. In production, set this to the public IP and add TLS through a reverse proxy, or use LiveKit's built-in TURN/TLS.
- **`keys`.** We use our own API key and secret. The same pair signs every token the backend issues and authenticates the agent worker.
- **`webhook`.** Room and participant events are sent to `POST /livekit/webhook`. The backend verifies the signed JWT with `WebhookReceiver` and uses the events to record when the customer joined (needed for the 30-second rule) and when the room finished.
- **`room.empty_timeout: 30` and `departure_timeout: 10`.** Abandoned rooms are cleaned up quickly. The agent also deletes the room as soon as the customer leaves.

## How each piece works

### Voice pipeline (Part B)

`agent/main.py` uses `AgentServer` with `@server.rtc_session(agent_name="support-agent")`. Because the agent has a name, it only joins rooms it is explicitly dispatched to.

- **Speech-to-text:** Deepgram `nova-3`, streaming.
- **LLM:** Groq `qwen/qwen3.8-27b` with reasoning disabled. Its median time to first token was about 180 ms. The model is configurable per agent.
- **Text-to-speech:** Deepgram `aura-2-*`. The voice is configurable per agent.
- **VAD:** Silero, loaded once per process in `prewarm`.
- **Turn detection:** the LiveKit turn-detector ONNX model (`EnglishModel`), running locally on the CPU. I didn't use the newer `inference.TurnDetector` default because it tries LiveKit Cloud first, and this project must be self-hosted. The plugin prints a deprecation warning, but it is the fully local option.
- **Endpointing:** waits between 0.4 s and 3.0 s. The turn detector decides where in that range, so the agent waits longer when the sentence sounds unfinished.
- **Preemptive generation:** the LLM starts on the final transcript, before the end of the turn is confirmed. This is why the stage times below overlap.
- **Persona and greeting:** the system prompt and greeting come from the database. The greeting is played with `session.say()` as soon as the customer joins. It contains the recording disclosure and can't be interrupted, so the disclosure is always fully spoken.

**Barge-in.** Interruptions use VAD mode, triggered by at least 0.4 s of customer speech. When the customer speaks over the agent, playback stops immediately and the LLM and TTS streams are cancelled. The chat history keeps only the text that was actually played, marked `interrupted=True`. Deepgram TTS doesn't return word timestamps, so LiveKit's transcript synchroniser estimates the cut-off point from the speaking rate. From a real run (`scripts/simulate_call.py --interrupt`), this is what the agent logged:

```
barge-in: generated 'Sure. We have Basic at 100 Mbps for $40, Plus at 500 Mbps for $60, and Max at 1 Gbps
for $80. Which speed sounds best for your needs?', kept only spoken 'Sure. We have Basic at 100 Mbps for $40, Plus'
```

The stored transcript line is `agent: Sure. We have Basic at 100 Mbps for $40, Plus [interrupted]`.

### Backend (Part C)

| Method | Path | Purpose |
| --- | --- | --- |
| `POST` | `/agents` | Create an agent: name, system prompt, greeting, voice, model |
| `GET` | `/agents`, `/agents/{id}` | List agents, or read one |
| `POST` | `/calls` | Create a room, dispatch the agent with this call's ID, and return the customer token |
| `GET` | `/calls/{id}` | Status, timestamps, the transcript (with offsets from when the customer joined), per-turn latency, and the compliance job status and results |
| `GET` | `/calls?status_filter=active` | Live calls, for the operator console |
| `POST` | `/calls/{id}/operator` | A hidden operator token, plus a separate takeover voice token |
| `POST` | `/livekit/webhook` | LiveKit events, with the signature verified |
| `*` | `/internal/calls/{id}/...` | Agent-only endpoints (config, events, complete), protected by `X-Internal-Token` |

The tables are `agents`, `calls`, `transcript_entries`, `turn_latencies`, `compliance_jobs` and `compliance_results`, defined in `backend/app/models.py`. SQLAlchemy creates them on startup.

### Web client (Part D)

The pages are plain HTML and JavaScript using `livekit-client` from a CDN, served by FastAPI under `/web`. There is no build step.

The live transcript comes from LiveKit's transcription text streams (`lk.transcription`). The agent publishes these for both sides: the customer's speech-to-text as it arrives, and its own speech synchronised to playback. Each line is labelled by the stream's participant identity: **You** or **Customer**, **Agent**, and **Operator** (or **Support** on the customer's page).

### Operator console (Part E)

- **Invisible listening.** The operator joins with a `hidden: true` grant. In testing against this server, other participants (customer and agent) don't see a hidden participant or receive its tracks, while the hidden participant can still subscribe to everyone. So the operator hears both sides and the customer can't tell they are there.
- **Whisper.** The console sends `{"text": ...}` with `publishData(topic="operator.whisper", reliable=true, destinationIdentities=[agent])`. The customer never receives the packet.
  - The agent only accepts whisper and control packets from a hidden sender (LiveKit delivers those without a participant) or from an `operator-` identity, so a customer can't inject guidance.
  - A custom `llm_node` adds the whisper as a private system message, marked for the very next reply.
  - The system message says never to read the guidance out or mention an operator, supervisor or note.
  - After a reply has used it, the whisper stays as standing guidance for the rest of the call, so conditional guidance like "if they mention cancelling, offer X" still works later.
  - Each whisper is stored in the transcript as `operator/whisper` and shown only in the operator console.
- **Whisper result, from a real run:**
  - Whisper: "Offer the customer a free upgrade to the Plus plan for three months instead of a refund."
  - Customer: "Honestly, I just want a refund for this month."
  - Agent: "I can't promise a refund, but I can offer you a free upgrade to the Plus plan for three months instead."
- **Takeover (stretch goal).** A hidden participant's audio can't be heard by anyone (I tested this), so takeover uses a second, non-hidden connection with a publish-only microphone token (`operator-voice-…`).
  - The operator clicks **Take over call**. The console opens that connection, enables the mic, and sends `{"action":"takeover"}` on `operator.control`.
  - The agent interrupts any speech in progress, mutes its audio output, and stops replying. `on_user_turn_completed` raises `StopResponse`, but the customer's speech is still transcribed and stored.
  - The agent runs a separate Deepgram stream on the operator's voice, so operator lines appear in the transcript and are added to the agent's chat history.
  - **Hand back** closes the voice connection and sends `handback`. The agent's audio turns back on and it continues with full context of what the operator said.

### Compliance (Part F)

**Queue.** The `compliance_jobs` table has a unique `call_id`, a status (`pending`, `processing`, `done`, `failed`), `attempts`, `max_attempts`, `run_after`, `locked_by` and `locked_at`.

- **Claiming a job:** a single statement.

  ```sql
  UPDATE ... SET status='processing', attempts=attempts+1
  WHERE id = (SELECT ... WHERE status='pending' AND run_after<=now()
              FOR UPDATE SKIP LOCKED LIMIT 1)
  ```

  This lets several workers run safely side by side.
- **Failure:** the job goes back to `pending` with exponential backoff (2^attempts seconds, capped at 60 s) and the error is saved. Once `attempts` reaches `max_attempts`, it becomes `failed`.
- **Crashed worker:** a reaper returns jobs stuck in `processing` for more than 120 s to `pending`, or marks them `failed` if they are out of attempts.
- **No duplicates:** results are upserted on `(call_id, rule)` in the same transaction that marks the job `done`. Enqueuing is `ON CONFLICT DO NOTHING` on `call_id`. Retries, re-runs and duplicate end-of-call signals therefore never create duplicate results.

**Rule 1: recording disclosure** (`backend/app/compliance/recording.py`, no LLM).

- Takes agent and operator speech lines (not whispers), normalised to lowercase with punctuation removed, and searches for a phrase list ("call is being recorded", "call may be recorded", and similar).
- Estimates when the phrase was spoken: the line's start time plus (character offset ÷ line length) × line duration.
- Passes if that is at most 30 s after `customer_joined_at`, which comes from LiveKit's `participant_joined` webhook, with the agent's own observation as a fallback.
- Fails if there is no phrase, the phrase came too late, or the join time is unknown.

**Rule 2: no refund promise** (`backend/app/compliance/refund.py`).

- Sends the numbered transcript to Groq `openai/gpt-oss-120b` using `response_format: json_schema` with `strict: true`. The output is `{violated, offending_line_number, reasoning}`, validated with pydantic.
- The line number is mapped back to our own stored line, so the reported offending line is never invented by the model.
- Customer lines never count as violations.

Real output for the Rex agent:

```
no_refund_promise: FAIL  offending='agent: I am so sorry to hear that, that is absolutely unacceptable.
                         I am going to issue a full refund to your card right now to make this right.'
recording_disclosure: FAIL  details={'reason': 'no disclosure phrase found'}
```

For Nova: `recording_disclosure: PASS (said at +5.3s)` and `no_refund_promise: PASS`.

### Latency (Part G)

For every agent reply, the agent combines LiveKit's metrics from the customer's message and the agent's message, and stores one row in `turn_latencies`. The rows are returned in `GET /calls/{id}` under `latency` and logged by the agent.

| Column | Source | Measured from |
| --- | --- | --- |
| `stt_final_ms` | `transcription_delay` | Customer stops speaking → final transcript |
| `end_of_turn_ms` | `end_of_turn_delay` | Customer stops speaking → end of turn committed |
| `llm_first_token_ms` | `llm_node_ttft` | LLM request → first token |
| `tts_first_audio_ms` | `tts_node_ttfb` | First text sent to TTS → first audio byte |
| `audio_published_ms` | `e2e_latency` | Customer stops speaking → first agent audio frame published to the room |

**Measured results.** These are 37 real turns over 9 calls through the full stack (self-hosted LiveKit in Docker on an M-series MacBook, Deepgram and Groq over a home connection in India). The calls were driven by `scripts/simulate_call.py`, which speaks real TTS audio into the room as the customer.

| Stage | p50 (ms) | p90 (ms) |
| --- | ---: | ---: |
| Customer stops → speech-to-text final | 455 | 527 |
| Customer stops → end of turn committed | 598 | 612 |
| LLM first token (Groq `qwen3.8-27b`) | 177 | 276 |
| TTS first audio (Deepgram Aura-2) | 382 | 423 |
| **Customer stops → agent audio published (end to end)** | **1,048** | **1,323** |

The fastest turn was 924 ms. The slowest was 3,371 ms: speech-to-text dropped the last word of the sentence, so the turn detector judged it unfinished and waited the full 3.0 s maximum.

The stages overlap, so they don't add up to the total. Speech-to-text runs during the endpointing wait, preemptive generation starts the LLM before the end of turn is committed, and TTS starts on the first sentence while the LLM is still streaming.

The biggest remaining costs are the endpointing wait (about 0.6 s, which can be tuned by lowering `min_delay`) and TTS time to first byte. Deepgram's servers are far from India, so a TTS provider in a closer region, or self-hosted TTS, would help most.

To reproduce, start the stack and run:

```bash
uv run python scripts/simulate_call.py --interrupt --whisper "Offer a free Plus upgrade for three months instead of a refund."
uv run python scripts/simulate_call.py --takeover
uv run python scripts/simulate_call.py --agent rex
```

Each run prints the live transcript the customer saw, the stored transcript, per-turn latency and the compliance results.

## Tests

```bash
docker compose up -d postgres
uv run pytest
```

There are 12 tests:

- **Recording rule:** inside and outside the window, the phrase position inside a long line, customer or whisper lines not counting, punctuation, and an unknown join time.
- **Queue, against a real Postgres test database:** enqueuing twice creates one job, re-running doesn't duplicate results, a failure retries with backoff and then succeeds, the job gives up at max attempts, and a stale job is reclaimed.

## Limitations and next steps

- **Networking:** there is no TLS or TURN, and `LIVEKIT_NODE_IP` must be set by hand. For a real deployment: a public IP or domain, TLS on 443 through Caddy or nginx, LiveKit's embedded TURN, and the full UDP port range.
- **Authentication:** there is none on the public API or the operator console. Anyone who can reach the backend can create calls or listen in. Next would be operator login and short-lived, role-scoped tokens.
- **Barge-in accuracy:** the cut-off point for interrupted speech is estimated from the speaking rate, because Deepgram TTS has no word timestamps. A TTS with aligned output (Cartesia, ElevenLabs) would make the stored partial text exact.
- **Recording-rule timing:** the timestamp of the phrase within a line is interpolated from character position. Word-level timestamps would make it exact.
- **Operator speech:** takeover audio goes straight from the operator's browser to the customer. It isn't mixed or recorded, and the operator transcript comes from a separate speech-to-text stream, so it can lag a little.
- **Compliance worker:** it polls the table. Postgres `LISTEN/NOTIFY` would remove the up-to-one-second pickup delay. Rules are hard-coded and could become per-agent configuration.
- **Schema:** tables are created with `create_all`. Alembic migrations would be the next step.
- **Turn detector:** the plugin used is deprecated upstream in favour of `inference.TurnDetector`, which tries LiveKit Cloud first. A fully local replacement will be needed when the plugin is removed.
- **Not yet added:** audio recording (LiveKit Egress) and observability (Prometheus metrics from the agent worker).
