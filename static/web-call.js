/**
 * Browser test call: you are the lead, talking to the agent through your microphone.
 * Ported from Callisa's web-call.ts. The media socket speaks the Twilio media-stream shape, so
 * the browser plays the phone carrier: it sends `start` and 20 ms frames of 8 kHz μ-law, plays the
 * agent's μ-law frames, echoes `mark`s once heard and obeys `clear` (the caller cut in).
 */

const TARGET_RATE = 8000;
const FRAME_SAMPLES = 160; // 20 ms at 8 kHz

// ---- G.711 μ-law -------------------------------------------------------------------------
const MULAW_DECODE = new Float32Array(256);
for (let i = 0; i < 256; i++) {
  const u = ~i & 0xff;
  const sign = u & 0x80;
  const exponent = (u >> 4) & 0x07;
  const mantissa = u & 0x0f;
  let sample = ((mantissa << 3) + 0x84) << exponent;
  sample -= 0x84;
  MULAW_DECODE[i] = (sign ? -sample : sample) / 32768;
}

function linearToMulaw(value) {
  const BIAS = 0x84;
  const CLIP = 32635;
  let sample = Math.round(Math.max(-1, Math.min(1, value)) * 32767);
  const sign = sample < 0 ? 0x80 : 0;
  if (sign) sample = -sample;
  if (sample > CLIP) sample = CLIP;
  sample += BIAS;
  let exponent = 7;
  for (let mask = 0x4000; (sample & mask) === 0 && exponent > 0; exponent--, mask >>= 1) {
    /* find the segment */
  }
  const mantissa = (sample >> (exponent + 3)) & 0x0f;
  return ~(sign | (exponent << 4) | mantissa) & 0xff;
}

function toBase64(bytes) {
  let binary = "";
  for (let i = 0; i < bytes.length; i++) binary += String.fromCharCode(bytes[i]);
  return btoa(binary);
}

function fromBase64(text) {
  const binary = atob(text);
  const out = new Uint8Array(binary.length);
  for (let i = 0; i < binary.length; i++) out[i] = binary.charCodeAt(i);
  return out;
}

const CAPTURE_WORKLET = `
class Capture extends AudioWorkletProcessor {
  process(inputs) {
    const channel = inputs[0] && inputs[0][0];
    if (channel) this.port.postMessage(channel.slice(0));
    return true;
  }
}
registerProcessor("agent-capture", Capture);
`;

export class WebCall {
  /**
   * @param {object} start  what the call is: {lead, campaign, agent}
   * @param {{onStatus?: Function, onEvent?: Function, onLevel?: Function}} events
   */
  constructor(start, events = {}) {
    this.startPayload = start;
    this.events = events;
    this.ws = null;
    this.ctx = null;
    this.stream = null;
    this.node = null;
    this.source = null;
    this.playhead = 0;
    this.playing = [];
    this.pending = [];
    this.phase = 0;
    this.accSum = 0;
    this.accCount = 0;
    this.levelAccum = 0;
    this.levelCount = 0;
    this.timers = [];
    this.stopped = false;
    this.muted = false;
  }

  async start() {
    this.events.onStatus?.("connecting");
    try {
      this.stream = await navigator.mediaDevices.getUserMedia({
        audio: { echoCancellation: true, noiseSuppression: true, autoGainControl: true, channelCount: 1 },
      });
    } catch {
      this.fail("Microphone permission was denied.");
      return;
    }
    if (this.stopped) {
      this.stream.getTracks().forEach((track) => track.stop());
      return;
    }
    const Ctx = window.AudioContext || window.webkitAudioContext;
    this.ctx = new Ctx();
    await this.ctx.resume();
    const moduleUrl = URL.createObjectURL(new Blob([CAPTURE_WORKLET], { type: "application/javascript" }));
    await this.ctx.audioWorklet.addModule(moduleUrl);
    URL.revokeObjectURL(moduleUrl);
    if (this.stopped) {
      this.stream.getTracks().forEach((track) => track.stop());
      this.ctx.close().catch(() => undefined);
      return;
    }
    this.source = this.ctx.createMediaStreamSource(this.stream);
    this.node = new AudioWorkletNode(this.ctx, "agent-capture");
    this.node.port.onmessage = (event) => this.onMic(event.data);
    this.source.connect(this.node);
    // The worklet must be pulled by the graph; a muted gain keeps the mic out of the speakers.
    const sink = this.ctx.createGain();
    sink.gain.value = 0;
    this.node.connect(sink).connect(this.ctx.destination);

    const scheme = location.protocol === "https:" ? "wss" : "ws";
    this.ws = new WebSocket(`${scheme}://${location.host}/media`);
    this.ws.onopen = () => {
      this.ws.send(JSON.stringify({ event: "start", start: { ...this.startPayload, mediaFormat: { encoding: "audio/x-mulaw", sampleRate: 8000, channels: 1 } } }));
      this.events.onStatus?.("live");
    };
    this.ws.onmessage = (event) => this.onMessage(event.data);
    this.ws.onerror = () => this.fail("Could not reach the call server.");
    this.ws.onclose = () => this.finish();
  }

  setMuted(muted) {
    this.muted = muted;
  }

  stop() {
    if (this.ws && this.ws.readyState === WebSocket.OPEN) {
      this.ws.send(JSON.stringify({ event: "stop" }));
      this.ws.close();
    }
    this.finish();
  }

  // ---- protocol ---------------------------------------------------------------------------
  onMessage(raw) {
    if (typeof raw !== "string") return;
    let message;
    try {
      message = JSON.parse(raw);
    } catch {
      return;
    }
    switch (message.event) {
      case "media":
        if (message.media?.payload) this.play(fromBase64(message.media.payload));
        break;
      case "mark":
        if (message.mark?.name) this.echoMark(message.mark.name);
        break;
      case "clear":
        this.clearPlayback();
        break;
      default:
        this.events.onEvent?.(message);
    }
  }

  // ---- audio out --------------------------------------------------------------------------
  play(bytes) {
    const ctx = this.ctx;
    if (!ctx) return;
    const buffer = ctx.createBuffer(1, bytes.length, TARGET_RATE);
    const data = buffer.getChannelData(0);
    for (let i = 0; i < bytes.length; i++) data[i] = MULAW_DECODE[bytes[i]];
    const node = ctx.createBufferSource();
    node.buffer = buffer;
    node.connect(ctx.destination);
    const at = Math.max(ctx.currentTime + 0.04, this.playhead);
    node.start(at);
    this.playhead = at + buffer.duration;
    this.playing.push(node);
    node.onended = () => {
      this.playing = this.playing.filter((item) => item !== node);
    };
  }

  echoMark(name) {
    const ctx = this.ctx;
    const delay = ctx ? Math.max(0, this.playhead - ctx.currentTime) : 0;
    const timer = window.setTimeout(() => {
      if (this.ws?.readyState === WebSocket.OPEN) this.ws.send(JSON.stringify({ event: "mark", mark: { name } }));
    }, delay * 1000);
    this.timers.push(timer);
  }

  clearPlayback() {
    for (const node of this.playing) {
      try {
        node.stop();
      } catch {
        /* already stopped */
      }
    }
    this.playing = [];
    this.playhead = this.ctx?.currentTime ?? 0;
  }

  // ---- audio in ---------------------------------------------------------------------------
  onMic(chunk) {
    const ctx = this.ctx;
    if (!ctx || !this.ws || this.ws.readyState !== WebSocket.OPEN) return;
    // Boxcar decimation to 8 kHz: averaging each output's input window is a cheap low-pass.
    const ratio = ctx.sampleRate / TARGET_RATE;
    for (let i = 0; i < chunk.length; i++) {
      this.accSum += chunk[i];
      this.accCount += 1;
      this.phase += 1;
      if (this.phase >= ratio) {
        this.phase -= ratio;
        const sample = this.muted ? 0 : this.accSum / this.accCount;
        this.accSum = 0;
        this.accCount = 0;
        this.pending.push(sample);
        this.levelAccum += sample * sample;
        this.levelCount += 1;
      }
    }
    while (this.pending.length >= FRAME_SAMPLES) {
      const frame = this.pending.splice(0, FRAME_SAMPLES);
      const bytes = new Uint8Array(FRAME_SAMPLES);
      for (let i = 0; i < FRAME_SAMPLES; i++) bytes[i] = linearToMulaw(frame[i]);
      this.ws.send(JSON.stringify({ event: "media", media: { track: "inbound", payload: toBase64(bytes) } }));
    }
    if (this.levelCount >= 640) {
      this.events.onLevel?.(Math.min(1, Math.sqrt(this.levelAccum / this.levelCount) * 4));
      this.levelAccum = 0;
      this.levelCount = 0;
    }
  }

  // ---- teardown ---------------------------------------------------------------------------
  fail(detail) {
    this.events.onStatus?.("error", detail);
    this.finish(false);
  }

  finish(notify = true) {
    if (this.stopped) return;
    this.stopped = true;
    for (const timer of this.timers) window.clearTimeout(timer);
    this.clearPlayback();
    this.node?.port.close();
    this.source?.disconnect();
    this.node?.disconnect();
    this.stream?.getTracks().forEach((track) => track.stop());
    this.ctx?.close().catch(() => undefined);
    if (this.ws && this.ws.readyState <= WebSocket.OPEN) this.ws.close();
    if (notify) this.events.onStatus?.("ended");
  }
}
