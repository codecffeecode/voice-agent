const LK = window.LivekitClient;

export async function api(path, options = {}) {
  const res = await fetch(path, {
    headers: { "content-type": "application/json" },
    ...options,
  });
  if (!res.ok) {
    const body = await res.text();
    throw new Error(`${res.status} ${body}`);
  }
  return res.status === 204 ? null : res.json();
}

export function speakerFor(identity, attributes, customerIdentity) {
  if (attributes?.speaker === "operator" || identity?.startsWith("operator-")) return "operator";
  if (identity === customerIdentity || identity?.startsWith("customer-")) return "customer";
  return "agent";
}

export const LABELS = { customer: "Customer", agent: "Agent", operator: "Operator", whisper: "Whisper" };

const MERGEABLE = new Set(["customer", "operator"]);

export class TranscriptView {
  constructor(el, labels = LABELS) {
    this.el = el;
    this.labels = labels;
    this.rows = new Map();
  }

  clear() {
    this.el.innerHTML = "";
    this.rows.clear();
  }

  upsert(id, speaker, text, final = true) {
    let entry = this.rows.get(id);
    if (!entry) {
      const last = this.el.lastElementChild;
      if (MERGEABLE.has(speaker) && last?.dataset.speaker === speaker) {
        entry = { row: last, prefix: `${last.querySelector(".text").textContent} ` };
      } else {
        const row = document.createElement("div");
        row.className = `line ${speaker}`;
        row.dataset.speaker = speaker;
        row.innerHTML = `<span class="who"></span><span class="text"></span><span class="time"></span>`;
        row.querySelector(".who").textContent = this.labels[speaker] ?? speaker;
        row.querySelector(".time").textContent = new Date().toLocaleTimeString();
        this.el.appendChild(row);
        entry = { row, prefix: "" };
      }
      this.rows.set(id, entry);
    }
    entry.row.querySelector(".text").textContent = entry.prefix + text;
    entry.row.classList.toggle("interim", !final);
    this.el.scrollTop = this.el.scrollHeight;
  }

  note(text) {
    this.upsert(`note-${crypto.randomUUID()}`, "note", text);
  }
}

export function attachTranscription(room, view, customerIdentity) {
  room.registerTextStreamHandler("lk.transcription", async (reader, participantInfo) => {
    const attrs = reader.info.attributes ?? {};
    const speaker = speakerFor(participantInfo.identity, attrs, customerIdentity);
    const id = attrs["lk.segment_id"] ?? reader.info.id;
    let text = "";
    for await (const chunk of reader) {
      text += chunk;
      view.upsert(id, speaker, text, false);
    }
    const final = attrs["lk.transcription_final"] === "true" || speaker === "agent";
    if (text.trim()) view.upsert(id, speaker, text, final);
  });
}

export function attachAudio(room, container, skipIdentityPrefix = null) {
  room.on(LK.RoomEvent.TrackSubscribed, (track, _pub, participant) => {
    if (track.kind !== LK.Track.Kind.Audio) return;
    if (skipIdentityPrefix && participant.identity.startsWith(skipIdentityPrefix)) return;
    const el = track.attach();
    el.dataset.sid = track.sid;
    el.muted = container.dataset.muted === "true";
    container.appendChild(el);
  });
  room.on(LK.RoomEvent.TrackUnsubscribed, (track) => track.detach().forEach((el) => el.remove()));
}

export function setAudioMuted(container, muted) {
  container.dataset.muted = String(muted);
  container.querySelectorAll("audio").forEach((el) => { el.muted = muted; });
}

export function setStatus(el, text, tone = "") {
  el.textContent = text;
  el.className = `status ${tone}`;
}

export { LK };
