/**
 * A call's audio as raw PCM, for a service that carries it over a
 * WebSocket rather than media tracks (Phonic's, `phonic-channel.js`): the
 * microphone captured as PCM16 chunks at the service's rate, and the
 * voice's PCM16 chunks played back to back, cleared at once when the
 * person speaks over it.
 */

/** The capture worklet: the microphone, resampled from the context's rate
 *  to the service's and posted as PCM16 a chunk at a time. */
const CAPTURE_WORKLET = `
class Pcm16Capture extends AudioWorkletProcessor {
    constructor(options) {
        super();
        this.ratio = sampleRate / options.processorOptions.rate;
        // kept apart: a posted frame's buffer is transferred, and its length reads 0
        this.size = options.processorOptions.frame;
        this.frame = new Int16Array(this.size);
        this.filled = 0;
        this.at = 0;
        this.last = 0;
        this.quiet = new Float32Array(128);
    }
    process(inputs) {
        // a source with nothing to give (a disabled or ended track) is silence, which still goes
        const input = inputs[0][0] ?? this.quiet;
        // linear interpolation across the block, carrying the position over
        while (this.at < input.length) {
            const i = Math.floor(this.at);
            const f = this.at - i;
            const a = i === 0 ? this.last : input[i - 1];
            const b = input[i];
            const v = Math.max(-1, Math.min(1, a + (b - a) * f));
            this.frame[this.filled++] = v < 0 ? v * 0x8000 : v * 0x7fff;
            if (this.filled === this.size) {
                this.port.postMessage(this.frame.buffer, [this.frame.buffer]);
                this.frame = new Int16Array(this.size);
                this.filled = 0;
            }
            this.at += this.ratio;
        }
        this.at -= input.length;
        this.last = input[input.length - 1];
        return true;
    }
}
registerProcessor("pcm16-capture", Pcm16Capture);
`;

/** The loudest a PCM16 sample may be and still count as silence (about -54 dBFS). */
const SILENT = 64;

/** @param {ArrayBuffer} buffer */
export function base64Of(buffer) {
    const bytes = new Uint8Array(buffer);
    let text = "";
    for (let i = 0; i < bytes.length; i += 0x8000) text += String.fromCharCode(...bytes.subarray(i, i + 0x8000));
    return btoa(text);
}

/**
 * The microphone as PCM16 chunks at `rate`, `chunkMs` long, base64, to
 * `onChunk`: one every `chunkMs` for as long as it runs, silence while
 * the track gives nothing (disabled, or ended).
 *
 * @param {MediaStream} stream
 * @param {(base64: string) => void} onChunk
 * @param {{ rate: number, chunkMs: number }} options
 */
export async function startCapture(stream, onChunk, { rate, chunkMs }) {
    const context = new AudioContext();
    // a context made after the call's awaits may start suspended
    void context.resume();
    const url = URL.createObjectURL(new Blob([CAPTURE_WORKLET], { type: "text/javascript" }));
    try {
        await context.audioWorklet.addModule(url);
    } finally {
        URL.revokeObjectURL(url);
    }
    const source = context.createMediaStreamSource(stream);
    const node = new AudioWorkletNode(context, "pcm16-capture", { processorOptions: { rate, frame: Math.round((rate * chunkMs) / 1000) } });
    node.port.onmessage = (e) => onChunk(base64Of(e.data));
    source.connect(node);
    return {
        stop: () => {
            source.disconnect();
            node.disconnect();
            void context.close();
        },
    };
}

/**
 * The voice's playback: PCM16 chunks at `rate` queued back to back, and
 * cleared at once when the person speaks over it. What plays also goes to
 * `stream`, for the moving mark. A service may send silence between
 * replies, as Phonic does, all the time: only sound counts as busy.
 *
 * @param {number} rate
 */
export function playback(rate) {
    const context = new AudioContext({ sampleRate: rate });
    const tap = context.createMediaStreamDestination();
    const out = context.createGain();
    out.connect(context.destination);
    out.connect(tap);
    /** @type {Set<AudioBufferSourceNode>} */
    const playing = new Set();
    let next = 0;
    /** When the last chunk with sound in it ends. */
    let heard = 0;
    return {
        stream: tap.stream,
        resume: () => context.resume(),
        /** @param {string} base64 */
        push(base64) {
            const bytes = Uint8Array.from(atob(base64), (c) => c.charCodeAt(0));
            const samples = new Int16Array(bytes.buffer, 0, Math.floor(bytes.length / 2));
            if (samples.length === 0) return;
            const buffer = context.createBuffer(1, samples.length, rate);
            const channel = buffer.getChannelData(0);
            let loud = false;
            for (let i = 0; i < samples.length; i++) {
                channel[i] = samples[i] / 0x8000;
                if (!loud && (samples[i] > SILENT || samples[i] < -SILENT)) loud = true;
            }
            const source = context.createBufferSource();
            source.buffer = buffer;
            source.connect(out);
            next = Math.max(next, context.currentTime + 0.02);
            source.start(next);
            next += buffer.duration;
            if (loud) heard = next;
            playing.add(source);
            source.onended = () => playing.delete(source);
        },
        clear() {
            for (const source of playing) source.stop();
            playing.clear();
            next = 0;
            heard = 0;
        },
        /** Whether anything is still to be heard. */
        busy: () => context.currentTime < heard,
        close: () => void context.close(),
    };
}
