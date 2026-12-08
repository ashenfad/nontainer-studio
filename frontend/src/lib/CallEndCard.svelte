<script>
    // A call that ran on in the background, ended: what it ran, how it
    // ended and after how long, on one line that opens to what it
    // returned. A call whose change no longer applied to the session
    // says it is held, and where. `end` is what `callEnd` read off the
    // note; `images` counts the images the agent was handed with it.
    let { end, images = 0 } = $props()

    const HOW = {
        finished: 'finished',
        error: 'ended with an error',
        stopped: 'was stopped',
        failed: 'failed',
    }
</script>

<details class="end {end.how}" class:held={end.held !== null}>
    <summary title={`call ${end.id}: ${end.tool} ${end.command}`}>
        <span class="mark">⧗</span>
        <strong class="tool">{end.tool}</strong>
        <span class="command">{end.command}</span>
        {#if images}
            <span class="images">{images} {images === 1 ? 'image' : 'images'}</span>
        {/if}
        {#if end.held !== null}
            <span
                class="how kept"
                title={`its change wasn't applied to the session: it is held on session ${end.held}. Open the card to see why.`}
                >held after {end.took}</span
            >
        {:else}
            <span class="how">{HOW[end.how]} after {end.took}</span>
        {/if}
    </summary>
    {#if end.body.trim() !== ''}
        <pre>{end.body}</pre>
    {/if}
</details>

<style>
    .end {
        flex-shrink: 0;
        align-self: stretch;
        border: 1px solid var(--border);
        border-left: 3px solid var(--success);
        border-radius: 8px;
        background: var(--surface);
        margin: 0.3rem 0;
        font-size: 0.8rem;
        color: var(--text-muted);
    }
    .end.error,
    .end.failed {
        border-left-color: var(--error);
    }
    .end.stopped {
        border-left-color: var(--text-muted);
    }
    .end.held {
        border-left-color: var(--warning);
    }
    summary {
        display: flex;
        align-items: baseline;
        gap: 0.5rem;
        min-width: 0;
        padding: 0.45rem 0.8rem;
        cursor: pointer;
        list-style: none;
        white-space: nowrap;
    }
    summary::-webkit-details-marker {
        display: none;
    }
    .tool {
        color: var(--text);
        font-weight: 600;
    }
    .command {
        flex: 1;
        min-width: 0;
        overflow: hidden;
        text-overflow: ellipsis;
        font-family: var(--font-mono);
        font-size: 0.74rem;
    }
    .images,
    .how {
        flex-shrink: 0;
        font-size: 0.72rem;
    }
    .kept {
        color: var(--warning);
    }
    pre {
        margin: 0;
        padding: 0.5rem 0.8rem 0.6rem;
        border-top: 1px solid var(--border);
        color: var(--text);
        font-size: 0.75rem;
        white-space: pre-wrap;
        overflow-x: auto;
    }
</style>
