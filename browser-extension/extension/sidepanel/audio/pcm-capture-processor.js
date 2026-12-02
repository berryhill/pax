const TARGET_SAMPLE_RATE = 16000;
const CHUNK_SAMPLES = 1600; // 100ms @ 16kHz = 3,200 bytes Int16 PCM

class PcmCaptureProcessor extends AudioWorkletProcessor {
  constructor() {
    super();
    this._muted = false;
    this._ratio = sampleRate / TARGET_SAMPLE_RATE;
    this._phase = 0;
    this._prevSample = 0;
    this._outBuffer = new Int16Array(CHUNK_SAMPLES);
    this._outIndex = 0;
    this._sumSquares = 0;

    this.port.onmessage = (event) => {
      const msg = event.data;
      if (msg && msg.type === 'mute') {
        this._muted = Boolean(msg.muted);
      }
    };
  }

  process(inputs) {
    const inputChannels = inputs[0];
    if (!inputChannels || inputChannels.length === 0) {
      return true;
    }

    const channelData = inputChannels[0];
    if (!channelData || channelData.length === 0) {
      return true;
    }

    if (this._muted) {
      this._prevSample = channelData[channelData.length - 1];
      return true;
    }

    const len = channelData.length;
    const ratio = this._ratio;

    while (this._phase < len) {
      const idx = Math.floor(this._phase);
      const frac = this._phase - idx;
      const s0 = idx === 0 && this._phase < 1 ? this._prevSample : channelData[Math.max(0, idx - 1)];
      const s1 = channelData[idx];
      const sample = ratio === 1 ? s1 : s0 + (s1 - s0) * frac;

      const clamped = Math.max(-1, Math.min(1, sample));
      this._sumSquares += clamped * clamped;
      this._outBuffer[this._outIndex] =
        clamped < 0 ? Math.round(clamped * 0x8000) : Math.round(clamped * 0x7fff);
      this._outIndex += 1;

      if (this._outIndex >= CHUNK_SAMPLES) {
        const rms = Math.sqrt(this._sumSquares / CHUNK_SAMPLES);
        const chunk = this._outBuffer;
        this._outBuffer = new Int16Array(CHUNK_SAMPLES);
        this._outIndex = 0;
        this._sumSquares = 0;
        this.port.postMessage({ type: 'pcm', buffer: chunk.buffer, rms }, [chunk.buffer]);
      }

      this._phase += ratio;
    }

    this._phase -= len;
    this._prevSample = channelData[len - 1];
    return true;
  }
}

registerProcessor('pcm-capture-processor', PcmCaptureProcessor);
