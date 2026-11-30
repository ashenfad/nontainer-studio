<script>
    /** The face slot for a voice without a face: a mark that moves with
     *  the call's audio. Its ring pulses with the person's voice as they
     *  speak, its core moves with the persona's as it speaks, it shimmers
     *  while a hand-off awaits its answer, and it dims while the call
     *  holds. The levels come from the call's own audio (its channel's
     *  `streams`), read with the Web Audio API each frame. */
    import { call } from './call.svelte.js'

    /** @type {HTMLDivElement | undefined} */
    let mark = $state()

    $effect(() => {
        const el = mark
        if (!el) return
        /** @type {AudioContext | null} */
        let context = null
        /**
         * What each side's level is read from: its stream, and the nodes
         * reading it. A new call brings new streams (Call again, or a
         * rewind starting the call over, the pane still in view), and
         * the nodes follow them.
         *
         * @typedef {{ stream: MediaStream, source: MediaStreamAudioSourceNode, node: AnalyserNode }} Reading
         * @type {{ you: Reading | null, persona: Reading | null }}
         */
        const reading = { you: null, persona: null }
        const samples = new Float32Array(512)
        /** @param {Reading | null} was @param {MediaStream | null | undefined} stream @returns {Reading | null} */
        const follow = (was, stream) => {
            if ((was?.stream ?? null) === (stream ?? null)) return was
            was?.source.disconnect()
            if (!stream) return null
            context ??= new AudioContext()
            const node = context.createAnalyser()
            node.fftSize = samples.length
            const source = context.createMediaStreamSource(stream)
            source.connect(node)
            return { stream, source, node }
        }
        /** How loud, from 0 to 1. @param {Reading | null} read */
        const level = (read) => {
            if (read === null) return 0
            read.node.getFloatTimeDomainData(samples)
            let sum = 0
            for (const v of samples) sum += v * v
            return Math.min(1, Math.sqrt(sum / samples.length) * 5)
        }
        let frame = 0
        const tick = () => {
            const streams = call.streams()
            try {
                reading.you = follow(reading.you, streams?.you)
                reading.persona = follow(reading.persona, streams?.persona)
            } catch {
                // a browser that won't read the call's audio: the mark keeps still
                reading.you = reading.persona = null
            }
            el.style.setProperty('--you', level(reading.you).toFixed(3))
            el.style.setProperty('--persona', level(reading.persona).toFixed(3))
            el.classList.toggle('waiting', call.pending > 0)
            frame = requestAnimationFrame(tick)
        }
        frame = requestAnimationFrame(tick)
        return () => {
            cancelAnimationFrame(frame)
            void context?.close()
        }
    })
</script>

<div class="mark" class:held={call.held} bind:this={mark} aria-hidden="true">
    <div class="ring"></div>
    <div class="core"></div>
</div>

<style>
    .mark {
        --you: 0;
        --persona: 0;
        position: absolute;
        inset: 0;
        display: flex;
        align-items: center;
        justify-content: center;
        background: radial-gradient(circle at 50% 40%, #1c2230, #0c0f15);
        transition: opacity 0.3s;
    }
    .core,
    .ring {
        position: absolute;
        width: 38%;
        aspect-ratio: 1;
        border-radius: 50%;
    }
    .core {
        background: radial-gradient(circle at 35% 30%, color-mix(in srgb, var(--accent) 55%, white), var(--accent));
        transform: scale(calc(1 + var(--persona) * 0.35));
        box-shadow: 0 0 calc(8px + var(--persona) * 40px) color-mix(in srgb, var(--accent) 60%, transparent);
        transition: transform 60ms linear;
    }
    .ring {
        border: 2px solid color-mix(in srgb, var(--accent) 55%, transparent);
        transform: scale(calc(1.15 + var(--you) * 0.6));
        opacity: calc(0.25 + var(--you) * 0.75);
        transition:
            transform 60ms linear,
            opacity 60ms linear;
    }
    .mark:global(.waiting) .core {
        animation: shimmer 2.4s ease-in-out infinite;
    }
    @keyframes shimmer {
        0%,
        100% {
            filter: brightness(1);
        }
        50% {
            filter: brightness(1.35) saturate(1.3);
        }
    }
    .held {
        opacity: 0.4;
    }
    @media (prefers-reduced-motion: reduce) {
        .mark:global(.waiting) .core {
            animation: none;
        }
        .core,
        .ring {
            transition: none;
        }
    }
</style>
