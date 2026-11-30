<script>
    /** The call's microphone, on or off, as an icon button: in the call's
     *  band, and in its chip where the band isn't shown. `small` fits a
     *  chip's row. */
    import { call } from './call.svelte.js'

    let { small = false } = $props()
    const size = $derived(small ? 14 : 16)
</script>

<button
    class="mic"
    class:small
    class:off={call.muted}
    onclick={() => call.toggleMute()}
    disabled={call.phase !== 'live'}
    aria-pressed={call.muted}
    aria-label="Mute"
    title={call.muted ? 'Unmute your microphone' : 'Mute your microphone'}
>
    {#if call.muted}
        <svg width={size} height={size} viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><line x1="1" y1="1" x2="23" y2="23"></line><path d="M9 9v3a3 3 0 0 0 5.12 2.12M15 9.34V4a3 3 0 0 0-5.94-.6"></path><path d="M17 16.95A7 7 0 0 1 5 12v-2m14 0v2a7 7 0 0 1-.11 1.23"></path><line x1="12" y1="19" x2="12" y2="23"></line><line x1="8" y1="23" x2="16" y2="23"></line></svg>
    {:else}
        <svg width={size} height={size} viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M12 1a3 3 0 0 0-3 3v8a3 3 0 0 0 6 0V4a3 3 0 0 0-3-3z"></path><path d="M19 10v2a7 7 0 0 1-14 0v-2"></path><line x1="12" y1="19" x2="12" y2="23"></line><line x1="8" y1="23" x2="16" y2="23"></line></svg>
    {/if}
</button>

<style>
    .mic {
        flex: none;
        display: inline-flex;
        align-items: center;
        justify-content: center;
        width: 1.75rem;
        height: 1.75rem;
        padding: 0;
        background: transparent;
        border: 1px solid var(--border);
        border-radius: 6px;
        color: var(--text);
        cursor: pointer;
    }
    /* a chip's: round, like the chip's other buttons */
    .mic.small {
        width: 1.45rem;
        height: 1.45rem;
        border-radius: 999px;
    }
    .mic:hover:not(:disabled) {
        background: var(--surface-hover);
    }
    .mic.off {
        color: var(--error);
        border-color: var(--error);
        background: color-mix(in srgb, var(--error) 12%, transparent);
    }
    .mic:disabled {
        opacity: 0.5;
        cursor: default;
    }
</style>
