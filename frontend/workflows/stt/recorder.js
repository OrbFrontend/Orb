// Records the microphone and turns the take into 16 kHz mono chunks the recognizer reads.

const RATE = 16000;
const CHUNK_MAX = 28 * RATE;
const CHUNK_MIN = 20 * RATE;
const WINDOW = RATE / 10;

export const micAvailable = () => Boolean(navigator.mediaDevices?.getUserMedia) && typeof MediaRecorder !== "undefined";

/** Start recording; the session's `finish()` resolves to the take's samples, `cancel()` drops it. */
export async function openRecording() {
  const stream = await navigator.mediaDevices.getUserMedia({
    audio: { channelCount: 1, echoCancellation: true, noiseSuppression: true, autoGainControl: true },
  });
  let recorder;
  try {
    recorder = new MediaRecorder(stream);
  } catch (e) {
    for (const track of stream.getTracks()) track.stop();
    throw e;
  }
  const parts = [];
  recorder.addEventListener("dataavailable", (e) => e.data.size && parts.push(e.data));
  const stopped = new Promise((resolve) => recorder.addEventListener("stop", resolve, { once: true }));
  const close = () => {
    if (recorder.state !== "inactive") recorder.stop();
    for (const track of stream.getTracks()) track.stop();
  };
  recorder.start();
  const startedAt = performance.now();
  return {
    seconds: () => (performance.now() - startedAt) / 1000,
    cancel: close,
    async finish() {
      close();
      await stopped;
      return decode(new Blob(parts, { type: recorder.mimeType }));
    },
  };
}

async function decode(blob) {
  const bytes = await blob.arrayBuffer();
  if (!bytes.byteLength) return new Float32Array(0);
  // Decoding resamples to the context's rate; an offline context opens no output device.
  const audio = await new OfflineAudioContext(1, 1, RATE).decodeAudioData(bytes);
  if (audio.numberOfChannels === 1) return audio.getChannelData(0);
  const mono = new Float32Array(audio.length);
  for (let c = 0; c < audio.numberOfChannels; c++) {
    const channel = audio.getChannelData(c);
    for (let i = 0; i < mono.length; i++) mono[i] += channel[i] / audio.numberOfChannels;
  }
  return mono;
}

function energy(samples, at) {
  let sum = 0;
  for (let i = at; i < at + WINDOW; i++) sum += samples[i] * samples[i];
  return sum;
}

/** Split a take into pieces the recognizer reads whole, cutting each at its quietest tenth of a second past 20 s. */
export function chunks(samples) {
  const out = [];
  let start = 0;
  while (samples.length - start > CHUNK_MAX) {
    let cut = start + CHUNK_MAX;
    let quietest = Number.POSITIVE_INFINITY;
    for (let at = start + CHUNK_MIN; at + WINDOW <= start + CHUNK_MAX; at += WINDOW) {
      const e = energy(samples, at);
      if (e < quietest) {
        quietest = e;
        cut = at + WINDOW / 2;
      }
    }
    out.push(samples.subarray(start, cut));
    start = cut;
  }
  if (samples.length > start) out.push(samples.subarray(start));
  return out;
}

/** Samples as base64 16-bit little-endian PCM. */
export function pcmBase64(samples) {
  const pcm = new Int16Array(samples.length);
  for (let i = 0; i < samples.length; i++) pcm[i] = Math.max(-1, Math.min(1, samples[i])) * 0x7fff;
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.addEventListener("load", () => resolve(String(reader.result).split(",", 2)[1] || ""));
    reader.addEventListener("error", () => reject(reader.error));
    reader.readAsDataURL(new Blob([pcm.buffer]));
  });
}
