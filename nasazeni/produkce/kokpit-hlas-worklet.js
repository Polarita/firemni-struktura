/* AudioWorklet procesory pro živý hlas v Kokpitu Polarita (M-05).
 * 1. PolaritaMicProcessor ("polarita-mic-processor"):
 *    - Přijímá Float32 z mikrofonu (sampleRate prohlížeče, typicky 44.1 / 48 kHz),
 *    - resampluje na přesných 16000 Hz PCM16 little-endian,
 *    - počítá lokální RMS úroveň (pro indikátor řeči / lokální barge-in signál),
 *    - odesílá 100ms chunky (1600 vzorků) přes port.postMessage.
 * 2. PolaritaSpeakerProcessor ("polarita-speaker-processor"):
 *    - Kruhový buffer pro přehrávání 24000 Hz PCM16 little-endian z Gemini Live,
 *    - lineární převzorkování na sampleRate prohlížeče,
 *    - okamžité přerušení přehrávání (barge-in) na zprávu { type: "clear" } (< 10 ms).
 */

const MIC_TARGET_RATE = 16000;
const MIC_CHUNK_SAMPLES = 1600; // 100 ms při 16000 Hz
const DEFAULT_VAD_RMS = 0.055;
const VAD_COOLDOWN_SEC = 0.12;

const SPEAKER_SOURCE_RATE = 24000;
const SPEAKER_RING_SECONDS = 60;
const SPEAKER_RING_CAPACITY = SPEAKER_SOURCE_RATE * SPEAKER_RING_SECONDS;

function clampUnit(value) {
  if (value > 1) return 1;
  if (value < -1) return -1;
  return value;
}

function floatToPcm16Sample(value) {
  const clamped = clampUnit(value);
  return clamped < 0 ? Math.round(clamped * 32768) : Math.round(clamped * 32767);
}

class PolaritaMicProcessor extends AudioWorkletProcessor {
  constructor() {
    super();
    this._muted = false;
    this._vadThreshold = DEFAULT_VAD_RMS;
    this._step = sampleRate / MIC_TARGET_RATE;
    this._phase = 0;
    this._prevSample = 0;
    this._chunk = new Float32Array(MIC_CHUNK_SAMPLES);
    this._chunkIndex = 0;
    this._sumSquares = 0;
    this._lastVadTime = -1;

    this.port.onmessage = (event) => {
      const msg = event.data;
      if (!msg || typeof msg !== "object") return;
      if (msg.type === "mute") {
        this._muted = Boolean(msg.muted);
        if (this._muted) {
          this._chunkIndex = 0;
          this._sumSquares = 0;
          this.port.postMessage({ type: "rms", rms: 0 });
        }
      } else if (msg.type === "set-vad" && typeof msg.threshold === "number" && msg.threshold > 0) {
        this._vadThreshold = msg.threshold;
      } else if (msg.type === "reset") {
        this._phase = 0;
        this._prevSample = 0;
        this._chunkIndex = 0;
        this._sumSquares = 0;
      }
    };
  }

  _flushChunk() {
    const buffer = new ArrayBuffer(MIC_CHUNK_SAMPLES * 2);
    const view = new DataView(buffer);
    for (let i = 0; i < MIC_CHUNK_SAMPLES; i++) {
      view.setInt16(i * 2, floatToPcm16Sample(this._chunk[i]), true);
    }
    const rms = Math.sqrt(this._sumSquares / MIC_CHUNK_SAMPLES);
    this._chunkIndex = 0;
    this._sumSquares = 0;
    this.port.postMessage(
      {
        type: "audio",
        pcm16: buffer,
        rms,
        sampleRate: MIC_TARGET_RATE,
        samples: MIC_CHUNK_SAMPLES,
      },
      [buffer]
    );
  }

  process(inputs) {
    const inputGroup = inputs[0];
    const channel = inputGroup && inputGroup[0];
    if (!channel || channel.length === 0) return true;
    if (this._muted) return true;

    let blockSq = 0;
    for (let i = 0; i < channel.length; i++) {
      const s = channel[i];
      blockSq += s * s;
    }
    const blockRms = Math.sqrt(blockSq / channel.length);
    if (blockRms >= this._vadThreshold && currentTime - this._lastVadTime >= VAD_COOLDOWN_SEC) {
      this._lastVadTime = currentTime;
      this.port.postMessage({ type: "vad", rms: blockRms });
    }

    const len = channel.length;
    while (this._phase < len - 1) {
      const idx = Math.floor(this._phase);
      const frac = this._phase - idx;
      const s0 = idx < 0 ? this._prevSample : channel[idx];
      const s1 = channel[idx + 1];
      const sample = clampUnit(s0 + (s1 - s0) * frac);

      this._chunk[this._chunkIndex++] = sample;
      this._sumSquares += sample * sample;

      if (this._chunkIndex === MIC_CHUNK_SAMPLES) {
        this._flushChunk();
      }
      this._phase += this._step;
    }

    this._prevSample = channel[len - 1];
    this._phase -= len;
    return true;
  }
}

class PolaritaSpeakerProcessor extends AudioWorkletProcessor {
  constructor() {
    super();
    this._ring = new Float32Array(SPEAKER_RING_CAPACITY);
    this._readIdx = 0;
    this._writeIdx = 0;
    this._available = 0;
    this._step = SPEAKER_SOURCE_RATE / sampleRate;
    this._fracPos = 0;
    this._s0 = 0;
    this._hasS0 = false;
    this._playing = false;

    this.port.onmessage = (event) => {
      const msg = event.data;
      if (!msg || typeof msg !== "object") return;
      if (msg.type === "clear") {
        this._clearBuffer();
        this.port.postMessage({ type: "cleared" });
      } else if (msg.type === "audio" && msg.pcm16) {
        this._enqueuePcm16(msg.pcm16);
      }
    };
  }

  _clearBuffer() {
    this._readIdx = 0;
    this._writeIdx = 0;
    this._available = 0;
    this._fracPos = 0;
    this._s0 = 0;
    this._hasS0 = false;
    this._playing = false;
  }

  _enqueuePcm16(raw) {
    let view;
    if (raw instanceof ArrayBuffer) {
      view = new DataView(raw);
    } else if (ArrayBuffer.isView(raw)) {
      view = new DataView(raw.buffer, raw.byteOffset, raw.byteLength);
    } else {
      return;
    }

    const sampleCount = Math.floor(view.byteLength / 2);
    if (sampleCount === 0) return;

    const wasPlaying = this._playing;
    for (let i = 0; i < sampleCount; i++) {
      const sample = view.getInt16(i * 2, true) / 32768;
      this._ring[this._writeIdx] = sample;
      this._writeIdx = (this._writeIdx + 1) % SPEAKER_RING_CAPACITY;
      if (this._available < SPEAKER_RING_CAPACITY) {
        this._available++;
      } else {
        this._readIdx = (this._readIdx + 1) % SPEAKER_RING_CAPACITY;
      }
    }
    this._playing = true;
    if (!wasPlaying) {
      this.port.postMessage({ type: "playback_start" });
    }
  }

  _popSample() {
    const val = this._ring[this._readIdx];
    this._readIdx = (this._readIdx + 1) % SPEAKER_RING_CAPACITY;
    this._available--;
    return val;
  }

  process(_inputs, outputs) {
    const outputGroup = outputs[0];
    if (!outputGroup || outputGroup.length === 0) return true;
    const ch0 = outputGroup[0];

    if (this._available === 0 && !this._hasS0) {
      ch0.fill(0);
      for (let c = 1; c < outputGroup.length; c++) {
        outputGroup[c].fill(0);
      }
      if (this._playing) {
        this._playing = false;
        this.port.postMessage({ type: "playback_end" });
      }
      return true;
    }

    for (let i = 0; i < ch0.length; i++) {
      if (!this._hasS0) {
        if (this._available > 0) {
          this._s0 = this._popSample();
          this._hasS0 = true;
        } else {
          ch0[i] = 0;
          continue;
        }
      }

      while (this._fracPos >= 1) {
        this._fracPos -= 1;
        if (this._available > 0) {
          this._s0 = this._popSample();
        } else {
          this._hasS0 = false;
          this._s0 = 0;
          this._fracPos = 0;
          break;
        }
      }

      if (!this._hasS0) {
        ch0[i] = 0;
        continue;
      }

      const s1 = this._available > 0 ? this._ring[this._readIdx] : 0;
      ch0[i] = this._s0 + (s1 - this._s0) * this._fracPos;
      this._fracPos += this._step;
    }

    for (let c = 1; c < outputGroup.length; c++) {
      outputGroup[c].set(ch0);
    }

    if (this._available === 0 && !this._hasS0 && this._playing) {
      this._playing = false;
      this.port.postMessage({ type: "playback_end" });
    }
    return true;
  }
}

registerProcessor("polarita-mic-processor", PolaritaMicProcessor);
registerProcessor("polarita-speaker-processor", PolaritaSpeakerProcessor);
