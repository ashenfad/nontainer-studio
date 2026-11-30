<script>
    /** The call where its pane isn't shown: in the top bar while the
     *  person looks at another session. It says whose session the call
     *  is in and that it is on hold, with the pane's controls: Hang up,
     *  Back to the call's session, and Move here (not for a delegate's
     *  session, which takes no call). A call that ended there says why,
     *  with Back to its transcript, Call again and Close. On a phone it
     *  has room for the icons and a word or two. */
    import { call } from './call.svelte.js'
    import { rail } from './runtime.svelte.js'
    import CallMic from './CallMic.svelte'
    import PhoneIcon from './PhoneIcon.svelte'

    /** @type {{ looking: string | null, canMove: boolean, onSwitch: (name: string) => void }} */
    let { looking, canMove, onSwitch } = $props()

    const title = $derived(rail.sessions.find((s) => s.name === call.session)?.title || 'New session')
    const doing = $derived(call.phase === 'ending' ? 'Hanging up…' : call.held ? 'On hold' : 'Calling')
    /** Why the call is over, once it is. */
    const over = $derived(call.failure ?? call.ended ?? 'The call is over.')
</script>

<div class="chip" class:held={call.held} class:over={!call.active} role="status">
    <span class="phone"><PhoneIcon size={14} /></span>
    {#if !call.active}
        <span class="what" class:warn={call.failure !== null} title={over}>{over}</span>
        <button onclick={() => call.session !== null && onSwitch(call.session)} title="Back to the call's session, and its transcript">Back</button>
        {#if call.canCallAgain}<button onclick={() => call.again()} title="Call again about {title}">Call again</button>{/if}
        <button class="close" onclick={() => call.dismiss()} aria-label="Close" title="Close">✕</button>
    {:else}
        <span class="what">{doing}<span class="wide">{' · '}<span class="title" {title}>{title}</span></span></span>
        <button onclick={() => call.session !== null && onSwitch(call.session)} title="Back to the call's session">Back</button>
        {#if canMove && looking !== null}
            <button
                class="move"
                onclick={() => looking !== null && call.move(looking)}
                title="Move the call to this session: what you ask goes here from now on">Move here</button
            >
        {/if}
        {#if !call.held}<CallMic small />{/if}
        <button class="hang" onclick={() => call.hangUp()} disabled={call.phase === 'ending'} aria-label="Hang up" title="Hang up">
            <span class="wide">Hang up</span><span class="narrow">End</span>
        </button>
    {/if}
</div>

<style>
    .chip {
        display: inline-flex;
        flex: none;
        align-items: center;
        gap: 0.4rem;
        min-width: 0;
        border: 1px solid var(--border);
        border-radius: 999px;
        padding: 0.15rem 0.2rem 0.15rem 0.6rem;
        font-size: 0.8rem;
        color: var(--text);
        background: var(--surface);
    }
    .phone {
        display: inline-flex;
        color: var(--accent);
    }
    .held .phone,
    .held .what,
    .over .phone {
        color: var(--text-muted);
    }
    .what.warn {
        color: var(--error);
    }
    button.close {
        border: none;
        padding: 0.12rem 0.4rem;
        color: var(--text-muted);
    }
    button.close:hover {
        color: var(--text);
    }
    .what {
        max-width: 18rem;
        white-space: nowrap;
        overflow: hidden;
        text-overflow: ellipsis;
    }
    .title {
        font-weight: 600;
    }
    button {
        flex: none;
        background: transparent;
        color: var(--text);
        border: 1px solid var(--border);
        border-radius: 999px;
        padding: 0.12rem 0.6rem;
        font: inherit;
        cursor: pointer;
    }
    button:hover:not(:disabled) {
        background: var(--surface-hover);
    }
    button.hang {
        background: var(--error);
        border-color: var(--error);
        color: white;
    }
    .narrow {
        display: none;
    }
    /* on a phone, moving waits for a wider screen, and the words give way
       to the controls */
    @media (max-width: 700px) {
        .move,
        .wide,
        .what {
            display: none;
        }
        .narrow {
            display: inline;
        }
    }
</style>
