<script>
    /** The call with the voice, as a band above its session: a mark that
     *  moves with the call's audio, what was said, and the call's
     *  controls. What the studio told the voice isn't shown here. It
     *  shows in the call's session only (the call's chip stands in for it
     *  elsewhere). On a phone or a short window it is a strip: a small
     *  mark, the latest lines, the controls. Hanging up closes it; a call
     *  the studio or the service ended keeps its transcript here, saying
     *  why, until the person closes it. Its voice plays from the page, not
     *  here, so it is heard from any session. */
    import { call } from './call.svelte.js'
    import CallMic from './CallMic.svelte'
    import VoiceMark from './VoiceMark.svelte'

    /** @type {HTMLOListElement | undefined} */
    let captions = $state()

    /** What was said, either side: the notes the studio sent stay out. */
    const said = $derived(call.lines.filter((line) => line.who !== 'note'))

    /** The captions follow the latest words, unless the person scrolled
     *  up to read; scrolled back down, they follow again. */
    let following = true
    /** How near the end counts as at it, in pixels. */
    const NEAR_END = 24

    function onScroll() {
        if (captions) following = captions.scrollHeight - captions.scrollTop - captions.clientHeight < NEAR_END
    }

    $effect(() => {
        void said
        if (following) captions?.scrollTo({ top: captions.scrollHeight })
    })

    // a band that changes size (a window resized, a phone turned) keeps the latest words in view
    $effect(() => {
        const el = captions
        if (!el) return
        const resized = new ResizeObserver(() => {
            if (following) el.scrollTop = el.scrollHeight
        })
        resized.observe(el)
        return () => resized.disconnect()
    })

    const veil = $derived(
        call.phase === 'connecting'
            ? 'Calling…'
            : call.phase === 'preparing'
              ? `${call.name} is getting ready…`
              : call.phase === 'ending'
                ? 'Hanging up…'
                : call.phase === 'idle'
                  ? 'Call over'
                  : null,
    )
    const status = $derived(call.failure ?? call.ended ?? call.note)
    const minutesLeft = $derived(call.secondsLeft === null ? null : Math.max(1, Math.ceil(call.secondsLeft / 60)))
</script>

<section class="call" aria-label="Call with {call.name}">
    <div class="face" class:speaking={call.personaSpeaking}>
        <VoiceMark />
        {#if veil}<div class="veil">{veil}</div>{/if}
    </div>
    <div class="side">
        <ol class="captions" bind:this={captions} onscroll={onScroll} aria-live="polite">
            {#each said as line, i (i)}
                <li class={line.who} class:live={line.live}>
                    <span class="who">{line.who === 'you' ? 'You' : call.name}</span>
                    {line.text}{line.cut ? '…' : ''}
                </li>
            {:else}
                {#if call.phase === 'live'}<li class="hint">Say something: {call.name} is listening.</li>{/if}
            {/each}
        </ol>
        <div class="controls">
            {#if call.active}
                <CallMic />
                <button class="btn hang" onclick={() => call.hangUp()} disabled={call.phase === 'ending'}>Hang up</button>
            {:else}
                {#if call.canCallAgain}<button class="btn" onclick={() => call.again()}>Call again</button>{/if}
                <button class="btn secondary" onclick={() => call.dismiss()}>Close</button>
            {/if}
            {#if status}
                <span class="status" class:warn={call.failure !== null} title={status}>{status}</span>
            {:else if minutesLeft !== null}
                <span class="status">about {minutesLeft} min left</span>
            {/if}
            {#if call.youSpeaking}<span class="you-speaking" title="You're speaking">●</span>{/if}
        </div>
    </div>
</section>

<style>
    .call {
        flex: none;
        display: flex;
        gap: 0.9rem;
        height: 12rem;
        padding: 0.6rem 0.9rem;
        border-bottom: 1px solid var(--border);
        background: var(--surface);
    }
    .face {
        position: relative;
        flex: none;
        width: 12rem;
        border-radius: 10px;
        overflow: hidden;
        background: #111;
        outline: 2px solid transparent;
        transition: outline-color 0.15s;
    }
    .face.speaking {
        outline-color: var(--accent);
    }
    .veil {
        position: absolute;
        inset: 0;
        display: flex;
        align-items: center;
        justify-content: center;
        padding: 0.5rem;
        text-align: center;
        color: #ddd;
        background: rgba(0, 0, 0, 0.55);
        font-size: 0.85rem;
    }
    .side {
        flex: 1;
        min-width: 0;
        display: flex;
        flex-direction: column;
        gap: 0.45rem;
    }
    .captions {
        flex: 1;
        min-height: 0;
        overflow-y: auto;
        margin: 0;
        padding: 0;
        list-style: none;
        font-size: 0.9rem;
        line-height: 1.4;
    }
    .captions li {
        margin: 0 0 0.25rem;
    }
    .captions li.live {
        color: var(--text-muted);
    }
    .captions .hint {
        color: var(--text-muted);
    }
    .who {
        font-weight: 600;
        margin-right: 0.3rem;
    }
    .captions li.persona .who {
        color: var(--accent);
    }
    .controls {
        display: flex;
        align-items: center;
        gap: 0.5rem;
        flex-wrap: wrap;
    }
    .btn {
        background: var(--accent);
        color: white;
        border: none;
        border-radius: 6px;
        padding: 0.3rem 0.8rem;
        font: inherit;
        font-size: 0.85rem;
        cursor: pointer;
    }
    .btn:hover:not(:disabled) {
        background: var(--accent-hover);
    }
    .btn:disabled {
        opacity: 0.6;
        cursor: default;
    }
    .btn.secondary {
        background: transparent;
        color: var(--text);
        border: 1px solid var(--border);
    }
    .btn.secondary:hover {
        background: var(--surface-hover);
    }
    .btn.hang {
        background: var(--error);
    }
    .status {
        font-size: 0.82rem;
        color: var(--text-muted);
    }
    .status.warn {
        color: var(--error);
    }
    .you-speaking {
        color: var(--success);
        font-size: 0.7rem;
    }
    /* a phone, or a window with little height to spare: a strip with a
       small mark, the latest couple of lines and the controls on one row */
    @media (max-width: 700px), (max-height: 640px) {
        .call {
            height: 5.25rem;
            gap: 0.6rem;
            padding: 0.4rem 0.6rem;
        }
        .face {
            width: 4.45rem;
            border-radius: 8px;
        }
        .veil {
            padding: 0.2rem;
            font-size: 0.66rem;
        }
        .side {
            gap: 0.3rem;
        }
        .captions {
            font-size: 0.82rem;
            line-height: 1.35;
        }
        .captions li {
            margin: 0;
        }
        .controls {
            flex-wrap: nowrap;
            gap: 0.4rem;
            min-width: 0;
        }
        .controls .btn {
            flex: none;
            padding: 0.25rem 0.7rem;
            font-size: 0.8rem;
        }
        .status {
            min-width: 0;
            overflow: hidden;
            text-overflow: ellipsis;
            white-space: nowrap;
            font-size: 0.75rem;
        }
    }
</style>
