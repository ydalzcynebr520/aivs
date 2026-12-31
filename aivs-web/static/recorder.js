class PcmRecorder extends AudioWorkletProcessor {
  constructor() {
    super();
    this.limit = 30 * sampleRate;
    this.total = 0;
    this.chunk = new Float32Array(4096);
    this.used = 0;
    this.peak = 0;
    this.finished = false;
    this.port.onmessage = () => this.finish();
  }

  flush() {
    if (!this.used) return;
    const samples = this.chunk.slice(0, this.used);
    this.port.postMessage({samples, total: this.total, peak: this.peak}, [samples.buffer]);
    this.used = 0;
    this.peak = 0;
  }

  finish() {
    if (this.finished) return;
    this.flush();
    this.finished = true;
    this.port.postMessage({done: true});
  }

  process(inputs) {
    if (this.finished) return false;
    const channels = inputs[0];
    if (!channels?.length) return true;
    const count = Math.min(channels[0].length, this.limit - this.total);
    for (let i = 0; i < count; i++) {
      let value = 0;
      for (const channel of channels) value += channel[i];
      value /= channels.length;
      this.chunk[this.used++] = value;
      this.total++;
      this.peak = Math.max(this.peak, Math.abs(value));
      if (this.used === this.chunk.length) this.flush();
    }
    if (this.total === this.limit) this.finish();
    return !this.finished;
  }
}

registerProcessor("aivs-pcm-recorder", PcmRecorder);
