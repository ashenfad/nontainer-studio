<script>
    // The session's calls running on in the background, above its
    // composer: a test the person spoke over, say, which came back to
    // the agent while it ran. Its turn has ended, so the session would
    // read as done; this is where it shows that it is not. Each card
    // says what the call runs and for how long, with a button that
    // stops it: the agent hears that it was stopped.
    //
    // Rows come from the background endpoint: on open, whenever the
    // runtime says they likely changed (a call came back, an end was
    // reported, a turn started or ended), and every couple of seconds
    // while one runs, since a call's end reaches this page only once
    // the agent is told of it.
    import { loadBackground, stopBackground } from './runtime.svelte.js'
    import { latestOnly } from './latest.js'

    let { rt, name } = $props()

    const POLL_MS = 2000
    let rows = $state([])
    let now = $state(Date.now() / 1000)
    /** Calls a stop was asked for, until their rows go. */
    let stopping = $state(new Set())

    // The poll and an event can overlap. Only the newest request's rows
    // are shown: an older one answering last would bring back a call
    // the newer one had already seen end.
    const fetchRows = latestOnly(loadBackground)

    async function load(who) {
        try {
            const fresh = await fetchRows(who)
            if (fresh === latestOnly.SUPERSEDED || who !== name) return
            rows = fresh
            const ids = new Set(fresh.map((r) => r.id))
            if ([...stopping].some((id) => !ids.has(id)))
                stopping = new Set([...stopping].filter((id) => ids.has(id)))
        } catch {
            // a failed refresh keeps what was showing; the next one retries
        }
    }

    // Which session the rows are for. Plain, not state: the effect below
    // writes `rows`, and reading it there would make the effect its own
    // trigger.
    let shownFor = null

    $effect(() => {
        const who = name
        rt?.backgroundTick // refresh when the runtime says something changed
        if (shownFor !== who) {
            rows = []
            stopping = new Set()
            shownFor = who
        }
        load(who)
    })

    // on whether any runs, not on the rows: they're replaced on every
    // poll, which would restart the timers before they ever fired
    const running = $derived(rows.length > 0)
    $effect(() => {
        if (!running) return
        const who = name
        now = Date.now() / 1000
        const poll = setInterval(() => {
            if (document.visibilityState === 'visible') load(who)
        }, POLL_MS)
        const tick = setInterval(() => (now = Date.now() / 1000), 1000)
        return () => {
            clearInterval(poll)
            clearInterval(tick)
        }
    })

    function elapsed(started) {
        const s = Math.max(0, Math.round(now - started))
        return s < 60 ? `${s}s` : `${Math.floor(s / 60)}m ${s % 60}s`
    }

    async function stop(id) {
        const who = name
        stopping = new Set([...stopping, id])
        try {
            await stopBackground(who, id)
        } catch (e) {
            // ended first, most likely: the refresh below drops its row
            console.warn(`${who}: stopping call ${id} failed:`, e)
            stopping = new Set([...stopping].filter((x) => x !== id))
        }
        // Only while its session is still the one shown: requests share
        // one sequence, so a refresh for a session switched away from
        // would supersede the shown session's own and leave its rows
        // empty.
        if (who === name) load(who)
    }
</script>

{#if rows.length}
    <div class="background-strip" aria-live="polite">
        <span class="label"
            >⧗ in the background: {rows.length} running · the agent hears how each ends</span
        >
        <div class="cards">
            {#each rows as r (r.id)}
                <div class="card" title={`${r.tool}: ${r.summary}`}>
                    <span class="head">
                        <span class="dot"></span>
                        <span class="who">{r.tool}</span>
                        <span class="when">{elapsed(r.started)}</span>
                        <button
                            class="stop"
                            disabled={stopping.has(r.id)}
                            title="stop it: the agent hears that it was stopped"
                            aria-label="Stop {r.tool} {r.id}"
                            onclick={() => stop(r.id)}
                            >{stopping.has(r.id) ? 'stopping…' : 'stop'}</button
                        >
                    </span>
                    <span class="doing">{r.summary}</span>
                </div>
            {/each}
        </div>
    </div>
{/if}

<style>
    .background-strip {
        flex-shrink: 0;
        display: flex;
        flex-direction: column;
        gap: 0.3rem;
        padding: 0.45rem 1rem 0;
    }
    .label {
        color: var(--text-muted);
        font-size: 0.7rem;
    }
    .cards {
        display: grid;
        /* a narrow chat pane gets one column that fits it, not a 15rem
           card spilling into the panel beside it */
        grid-template-columns: repeat(auto-fill, minmax(min(15rem, 100%), 1fr));
        gap: 0.35rem;
    }
    .card {
        display: flex;
        flex-direction: column;
        gap: 0.1rem;
        min-width: 0;
        background: var(--surface);
        border: 1px solid var(--border);
        border-radius: 0.5rem;
        color: var(--text-muted);
        font-size: 0.7rem;
        padding: 0.3rem 0.6rem;
    }
    .head {
        display: flex;
        align-items: center;
        gap: 0.4rem;
        min-width: 0;
    }
    .dot {
        width: 0.45rem;
        height: 0.45rem;
        border-radius: 50%;
        flex-shrink: 0;
        background: var(--accent);
        animation: pulse 1.4s ease-in-out infinite;
    }
    .who {
        color: var(--text);
        font-weight: 600;
        overflow: hidden;
        text-overflow: ellipsis;
        white-space: nowrap;
        min-width: 0;
    }
    .when {
        margin-left: auto;
        flex-shrink: 0;
        font-variant-numeric: tabular-nums;
    }
    .stop {
        flex-shrink: 0;
        background: none;
        border: 1px solid var(--border);
        border-radius: 999px;
        color: var(--text-muted);
        font-family: inherit;
        font-size: 0.68rem;
        padding: 0 0.5rem;
        cursor: pointer;
    }
    .stop:hover:not(:disabled) {
        color: var(--text);
        border-color: var(--error);
        background: color-mix(in srgb, var(--error) 18%, transparent);
    }
    .stop:disabled {
        cursor: default;
        opacity: 0.6;
    }
    .doing {
        /* under the name, lined up with it past the dot */
        padding-left: 0.85rem;
        font-family: var(--font-mono);
        overflow: hidden;
        text-overflow: ellipsis;
        white-space: nowrap;
    }
    @keyframes pulse {
        50% {
            opacity: 0.35;
        }
    }
    @media (prefers-reduced-motion: reduce) {
        .dot {
            animation: none;
        }
    }
</style>
