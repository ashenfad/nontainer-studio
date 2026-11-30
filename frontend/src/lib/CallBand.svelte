<script>
    // The call, above the composer: how it stands, its controls, and its
    // transcript (what was said, and what the studio told the voice). It
    // stays after the call ends, saying why, until dismissed.
    import { call } from './call.svelte.js'
    import { rail } from './runtime.svelte.js'

    /** @type {{ looking: string | null, canMove: boolean }} */
    let { looking, canMove } = $props()

    let open = $state(false)
    /** @type {HTMLElement | null} */
    let list = $state(null)

    const shown = $derived(call.active || call.lines.length > 0 || call.failure !== null || call.ended !== null)
    const titleOf = (/** @type {string | null} */ name) =>
        (name && rail.sessions.find((s) => s.name === name)?.title) || 'another session'
    const status = $derived.by(() => {
        if (call.phase === 'connecting') return `Calling ${call.name}…`
        if (call.phase === 'preparing') return `${call.name} is joining…`
        if (call.phase === 'ending') return 'Hanging up…'
        if (call.phase === 'live') {
            if (call.held) return `On hold: ${call.name} waits in "${titleOf(call.session)}"`
            if (call.personaSpeaking) return `${call.name} is speaking`
            return call.youSpeaking ? `${call.name} is listening` : `On a call with ${call.name}`
        }
        if (call.failure !== null) return `Couldn't start the call: ${call.failure}`
        return call.ended ?? 'The call ended.'
    })
    const pending = $derived(call.pending)

    // the newest line in view as the transcript grows
    $effect(() => {
        void call.lines.length
        if (open && list) list.scrollTop = list.scrollHeight
    })

    /** @param {import('./persona-transcript.js').Line} line */
    function who(line) {
        if (line.who === 'you') return 'You'
        if (line.who === 'persona') return call.name || 'Voice'
        return `studio · ${line.kind ?? 'note'}`
    }
</script>

{#if shown}
    <div class="call-band" class:live={call.phase === 'live'} class:held={call.held} class:over={!call.active}>
        <div class="row">
            <span class="dot" class:speaking={call.personaSpeaking || call.youSpeaking} aria-hidden="true"></span>
            <span class="status" role="status">{status}</span>
            {#if call.secondsLeft !== null && call.active}
                <span class="meta">{Math.ceil(call.secondsLeft / 60)} min left</span>
            {/if}
            {#if pending > 0}
                <span class="meta">{pending} with the builder</span>
            {/if}
            <span class="grow"></span>
            {#if call.held && canMove && looking}
                <button class="btn" onclick={() => call.move(looking)}>Move here</button>
            {/if}
            {#if call.phase === 'live'}
                <button class="btn" class:on={call.muted} onclick={() => call.toggleMute()}
                    >{call.muted ? 'Unmute' : 'Mute'}</button
                >
            {/if}
            {#if call.lines.length > 0}
                <button class="btn" class:on={open} aria-expanded={open} onclick={() => (open = !open)}
                    >Transcript</button
                >
            {/if}
            {#if call.active}
                <button class="btn end" disabled={call.phase === 'ending'} onclick={() => call.hangUp()}>Hang up</button>
            {:else}
                <button class="btn" aria-label="dismiss the call" onclick={() => call.dismiss()}>✕</button>
            {/if}
        </div>
        {#if call.note}
            <div class="note">{call.note}</div>
        {/if}
        {#if open && call.lines.length > 0}
            <ol class="lines" bind:this={list}>
                {#each call.lines as line, i (i)}
                    <li class={line.who} class:live={line.live} class:cut={line.cut}>
                        <span class="who">{who(line)}</span>
                        <span class="text">{line.text}{line.cut ? '…' : ''}</span>
                    </li>
                {/each}
            </ol>
        {/if}
    </div>
{/if}

<style>
    .call-band {
        flex-shrink: 0;
        margin: 0.45rem 1rem 0;
        padding: 0.4rem 0.6rem;
        background: var(--surface);
        border: 1px solid var(--border);
        border-radius: 0.5rem;
        font-size: 0.75rem;
        color: var(--text);
    }
    .call-band.live {
        border-color: var(--success);
    }
    .call-band.held {
        border-color: var(--warning);
    }
    .call-band.over {
        color: var(--text-muted);
    }
    .row {
        display: flex;
        align-items: center;
        gap: 0.45rem;
        min-width: 0;
        flex-wrap: wrap;
    }
    .dot {
        width: 0.5rem;
        height: 0.5rem;
        border-radius: 50%;
        flex-shrink: 0;
        background: var(--text-muted);
    }
    .live .dot {
        background: var(--success);
    }
    .held .dot {
        background: var(--warning);
    }
    .dot.speaking {
        animation: pulse 1s ease-in-out infinite;
    }
    @keyframes pulse {
        50% {
            opacity: 0.35;
        }
    }
    .status {
        min-width: 0;
        overflow-wrap: anywhere;
    }
    .meta {
        color: var(--text-muted);
        white-space: nowrap;
    }
    .grow {
        flex: 1;
    }
    .btn {
        background: none;
        border: 1px solid var(--border);
        color: var(--text-muted);
        border-radius: 0.35rem;
        font: inherit;
        padding: 0.15rem 0.5rem;
        cursor: pointer;
    }
    .btn:hover:not(:disabled) {
        color: var(--text);
        border-color: var(--text-muted);
    }
    .btn.on {
        color: var(--text);
        border-color: var(--text-muted);
    }
    .btn.end {
        color: var(--error);
        border-color: var(--error);
    }
    .note {
        margin-top: 0.3rem;
        color: var(--text-muted);
    }
    .lines {
        list-style: none;
        margin: 0.4rem 0 0;
        padding: 0;
        max-height: 14rem;
        overflow-y: auto;
        display: flex;
        flex-direction: column;
        gap: 0.25rem;
    }
    .lines li {
        display: flex;
        gap: 0.45rem;
        line-height: 1.35;
    }
    .who {
        flex-shrink: 0;
        min-width: 4.5rem;
        color: var(--text-muted);
    }
    .lines .note {
        margin: 0;
        color: var(--text-muted);
        font-size: 0.7rem;
    }
    .lines .live .text {
        opacity: 0.7;
    }
</style>
