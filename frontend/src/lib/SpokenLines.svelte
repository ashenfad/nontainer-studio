<script>
    /** A message that came by voice, in its bubble: what the person said,
     *  under a label saying so. The voice's side of the call, between
     *  their words, is folded away while their own words are there to
     *  show, and opens from the label. */
    /** @type {{ lines: { who: 'person' | 'voice', text: string }[] }} */
    let { lines } = $props()

    /** How many of the voice's lines the message holds. */
    const voiceCount = $derived(lines.filter((line) => line.who === 'voice').length)
    const foldable = $derived(voiceCount > 0 && lines.some((line) => line.who === 'person'))
    let unfolded = $state(false)
    const shown = $derived(foldable && !unfolded ? lines.filter((line) => line.who === 'person') : lines)
</script>

<!-- one block of its own: the bubble it sits in keeps its text's line breaks -->
<div class="spoken-message">
    <div class="label">
        By voice
        {#if foldable}
            <button
                class="fold"
                onclick={() => (unfolded = !unfolded)}
                aria-expanded={unfolded}
                title={unfolded ? "Hide the voice's side of the call" : "Show the voice's side of the call, between your words"}
            >
                <svg
                    class="chevron"
                    class:open={unfolded}
                    width="10"
                    height="10"
                    viewBox="0 0 24 24"
                    fill="none"
                    stroke="currentColor"
                    stroke-width="3"
                    stroke-linecap="round"
                    stroke-linejoin="round"
                    aria-hidden="true"><polyline points="9 6 15 12 9 18"></polyline></svg
                >
                {voiceCount}
                {voiceCount === 1 ? 'line' : 'lines'} from the voice
            </button>
        {/if}
    </div>
    <div class="spoken">
        {#each shown as line, i (i)}
            <div class={line.who}>{line.text}</div>
        {/each}
    </div>
</div>

<style>
    .spoken-message {
        white-space: normal;
    }
    .spoken {
        display: flex;
        flex-direction: column;
        gap: 0.2rem;
        white-space: normal;
        overflow-wrap: anywhere;
    }
    .spoken .voice {
        font-size: 0.82rem;
        color: var(--text-muted);
    }
    .label {
        display: flex;
        align-items: center;
        gap: 0.4rem;
        font-size: 0.68rem;
        font-weight: 600;
        letter-spacing: 0.06em;
        text-transform: uppercase;
        color: var(--text-muted);
        margin-bottom: 0.2rem;
        white-space: normal;
    }
    /* the voice's side of the call, folded: quieter than the label it sits in */
    .fold {
        display: inline-flex;
        align-items: center;
        gap: 0.2rem;
        background: none;
        border: none;
        padding: 0;
        color: var(--text-muted);
        font: inherit;
        font-weight: 500;
        letter-spacing: normal;
        text-transform: none;
        font-size: 0.72rem;
        cursor: pointer;
    }
    .fold:hover {
        color: var(--text);
    }
    .chevron {
        transition: transform 0.15s;
    }
    .chevron.open {
        transform: rotate(90deg);
    }
    @media (prefers-reduced-motion: reduce) {
        .chevron {
            transition: none;
        }
    }
</style>
