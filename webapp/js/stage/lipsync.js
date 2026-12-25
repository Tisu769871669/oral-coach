// Audio-energy driven lip sync.
//
// One shared input node collects the AI voice from two sources:
//   * the remote WebRTC stream (Coach replies and Duplex Moshi audio). It is *played* by an
//     <audio> element (Chrome only renders remote WebRTC audio into WebAudio when it is also
//     attached to a media element), and only *analysed* here.
//   * the <audio id="clip-audio"> element used for REST replies (opener / text input), which is
//     routed input + speakers through createMediaElementSource.
// Every consumer (the subtitle scheduler, the current VRM / Live2D stage) gets its own
// AudioMeter (= its own AnalyserNode) and disposes it when it goes away, so switching
// renderers never leaks analyser nodes.

const VOWELS = ["aa", "ih", "ou", "ee", "oh"];

function clamp01(x) {
  return x < 0 ? 0 : x > 1 ? 1 : x;
}

export class AudioMeter {
  constructor(lipsync, { noiseFloor = 0.012, gain = 9.0 } = {}) {
    this.lipsync = lipsync;
    this.noiseFloor = noiseFloor;
    this.gain = gain;
    this.analyser = null;
    this.disposed = false;
    this.volume = 0; // smoothed 0..1
    this.values = Object.fromEntries(VOWELS.map((v) => [v, 0]));
    this._time = null;
    this._freq = null;
  }

  _bind() {
    const ls = this.lipsync;
    if (this.analyser || this.disposed || !ls.ctx || !ls.input) return;
    this.analyser = ls.ctx.createAnalyser();
    this.analyser.fftSize = 1024;
    this.analyser.smoothingTimeConstant = 0.25;
    this._time = new Float32Array(this.analyser.fftSize);
    this._freq = new Uint8Array(this.analyser.frequencyBinCount);
    ls.input.connect(this.analyser);
  }

  _bandEnergy(fromHz, toHz) {
    const nyquist = this.lipsync.ctx.sampleRate / 2;
    const bins = this._freq.length;
    const a = Math.max(0, Math.floor((fromHz / nyquist) * bins));
    const b = Math.min(bins - 1, Math.ceil((toHz / nyquist) * bins));
    let sum = 0;
    for (let i = a; i <= b; i++) sum += this._freq[i];
    return sum / Math.max(1, b - a + 1) / 255;
  }

  /** Advance smoothing by dt seconds and return {volume, aa, ih, ou, ee, oh}. */
  update(dt) {
    this._bind();
    let rms = 0;
    let low = 0;
    let mid = 0;
    let high = 0;
    if (this.analyser) {
      this.analyser.getFloatTimeDomainData(this._time);
      let acc = 0;
      for (let i = 0; i < this._time.length; i++) acc += this._time[i] * this._time[i];
      rms = Math.sqrt(acc / this._time.length);
      this.analyser.getByteFrequencyData(this._freq);
      low = this._bandEnergy(150, 700);
      mid = this._bandEnergy(700, 1600);
      high = this._bandEnergy(1600, 4200);
    }
    const target = clamp01((rms - this.noiseFloor) * this.gain);
    // Fast attack, slower release -> lively but not jittery.
    const k = target > this.volume ? 1 - Math.exp(-dt * 28) : 1 - Math.exp(-dt * 11);
    this.volume += (target - this.volume) * k;

    const total = low + mid + high + 1e-4;
    const lr = low / total;
    const mr = mid / total;
    const hr = high / total;
    const v = this.volume;
    const targets = {
      aa: v * (0.55 + 0.45 * mr),
      oh: v * lr * 0.55,
      ou: v * lr * 0.3,
      ih: v * hr * 0.55,
      ee: v * hr * 0.3,
    };
    const kv = 1 - Math.exp(-dt * 18);
    for (const name of VOWELS) {
      this.values[name] += (clamp01(targets[name]) - this.values[name]) * kv;
    }
    return { volume: this.volume, ...this.values };
  }

  dispose() {
    if (this.disposed) return;
    this.disposed = true;
    if (this.analyser) {
      try {
        this.lipsync.input.disconnect(this.analyser);
      } catch (_) {}
      this.analyser = null;
    }
    this.lipsync.meters.delete(this);
  }
}

export class LipSync {
  constructor(opts = {}) {
    this.opts = opts;
    this.ctx = null;
    this.input = null;
    this.streamSource = null;
    this.elementSources = new WeakMap();
    this.meters = new Set();
  }

  /** Must be called from a user gesture at least once (autoplay policy). */
  ensureContext() {
    if (!this.ctx) {
      const Ctx = window.AudioContext || window.webkitAudioContext;
      if (!Ctx) return null;
      this.ctx = new Ctx();
      this.input = this.ctx.createGain(); // analysis bus only, never routed to the speakers
    }
    if (this.ctx.state === "suspended") {
      this.ctx.resume().catch(() => {});
    }
    return this.ctx;
  }

  /** A new analyser tap on the AI voice; call meter.dispose() when done. */
  createMeter(opts = {}) {
    const meter = new AudioMeter(this, { ...this.opts, ...opts });
    this.meters.add(meter);
    return meter;
  }

  attachStream(stream) {
    if (!this.ensureContext()) return;
    if (this.streamSource) {
      try {
        this.streamSource.disconnect();
      } catch (_) {}
      this.streamSource = null;
    }
    if (stream && stream.getAudioTracks().length) {
      this.streamSource = this.ctx.createMediaStreamSource(stream);
      this.streamSource.connect(this.input); // analysis only; <audio> plays it
    }
  }

  attachElement(el) {
    if (!this.ensureContext() || this.elementSources.has(el)) return;
    const src = this.ctx.createMediaElementSource(el);
    src.connect(this.input);
    src.connect(this.ctx.destination);
    this.elementSources.set(el, src);
  }
}
