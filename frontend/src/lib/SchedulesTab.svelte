<script>
    import { api } from './api.js'
    import { viewFile } from './viewer.svelte.js'
    import { SvelteSet } from 'svelte/reactivity'

    let { name } = $props()
    const endpoint = $derived(`/api/sessions/${encodeURIComponent(name)}/schedules`)
    let schedules = $state(null)
    let loadError = $state('')
    let actionError = $state('')
    let busy = $state(false)
    const expanded = new SvelteSet()
    let readVersion = 0

    $effect(() => {
        const path = endpoint
        let active = true
        async function refresh() {
            if (busy) return
            const version = ++readVersion
            try {
                const data = await api(path)
                if (active && version === readVersion) {
                    schedules = data.schedules
                    loadError = ''
                }
            } catch (error) {
                if (active && version === readVersion) loadError = error.message
            }
        }
        refresh()
        const timer = setInterval(refresh, 3000)
        return () => {
            active = false
            clearInterval(timer)
        }
    })

    async function act(schedule, action) {
        busy = true
        readVersion += 1
        actionError = ''
        try {
            const result = await api(`${endpoint}/${encodeURIComponent(schedule)}/${action}`, {})
            schedules = (await api(endpoint)).schedules
            loadError = ''
            const last = schedules.find((item) => item.name === schedule)?.last
            if (result.error && result.error !== last?.error) actionError = result.error
        } catch (error) {
            actionError = error.message
        } finally {
            busy = false
        }
    }

    function toggle(schedule) {
        if (expanded.has(schedule)) expanded.delete(schedule)
        else expanded.add(schedule)
    }

    function runTime(timestamp, timezone) {
        return new Intl.DateTimeFormat(undefined, {
            month: 'short', day: 'numeric', hour: 'numeric', minute: '2-digit',
            second: timestamp % 60 ? '2-digit' : undefined,
            timeZoneName: 'short', timeZone: timezone,
        }).format(timestamp * 1000)
    }
</script>

<div class="schedule-list">
    {#if loadError || actionError}
        <p class="issue" role="alert">{actionError || loadError}</p>
    {/if}
    {#if schedules === null && !loadError}
        <p>Loading schedules…</p>
    {:else if schedules?.length === 0}
        <p>No schedules yet. Ask the agent to schedule a command or reminder.</p>
    {:else}
        {#each schedules ?? [] as item (item.name)}
            {@const open = expanded.has(item.name)}
            {@const ended = item.until != null && item.state === 'done'}
            {@const detailsId = `schedule-details-${encodeURIComponent(item.name)}`}
            <article>
                <div class="row">
                    <button
                        type="button"
                        class="disclosure"
                        aria-expanded={open}
                        aria-controls={detailsId}
                        onclick={() => toggle(item.name)}
                    >
                        <span class="chevron" aria-hidden="true">{open ? '▾' : '▸'}</span>
                        <span class="overview">
                            <strong>{item.name}</strong>
                            {#if item.next != null}
                                <span>Next run {runTime(item.next, item.timezone)}</span>
                            {/if}
                            {#if item.until != null}
                                <span>{ended ? 'Ended' : 'Until'} {runTime(item.until, item.timezone)}</span>
                            {/if}
                        </span>
                        <span class="status">{item.state}</span>
                    </button>
                    {#if item.at_home}
                        <div class="actions">
                            {#if !ended || item.hold}
                                <button type="button" disabled={busy} onclick={() => act(item.name, item.hold ? 'resume' : 'pause')}>
                                    {item.hold ? (ended ? 'Clear hold' : 'Resume') : 'Pause'}
                                </button>
                            {/if}
                            <button type="button" disabled={busy || !!item.hold} onclick={() => act(item.name, 'run')}>
                                Run now
                            </button>
                        </div>
                    {/if}
                </div>
                {#if item.error}<p class="issue">{item.error}</p>{/if}
                {#if item.hold}<p class="issue">{item.hold}</p>{/if}
                {#if item.last && item.last.state !== 'ok'}
                    <p class="issue">Last run {item.last.state}{item.last.error ? ` · ${item.last.error}` : ''}</p>
                {/if}
                <div class="details" id={detailsId} hidden={!open}>
                    {#if item.command}
                        <dl>
                            <dt>Command</dt>
                            <dd><code>{item.command}</code></dd>
                            <dt>Schedule</dt>
                            <dd>{item.when} · {item.timezone}</dd>
                            {#if item.until != null}
                                <dt>Automatic runs</dt>
                                <dd>No starts at or after {runTime(item.until, item.timezone)}. Runs in progress can finish.</dd>
                            {/if}
                            <dt>Last run</dt>
                            <dd>
                                {#if item.last}
                                    {item.last.state} · {item.last.finished == null
                                        ? `due ${runTime(item.last.due, item.timezone)}`
                                        : `finished ${runTime(item.last.finished, item.timezone)}`}
                                    {#if item.last.started != null}
                                        <p>Started {runTime(item.last.started, item.timezone)}</p>
                                    {/if}
                                    {#if item.last.output_tail}<pre>{item.last.output_tail}</pre>{/if}
                                {:else}
                                    No runs yet
                                {/if}
                            </dd>
                        </dl>
                    {/if}
                    <button type="button" class="definition" onclick={() => viewFile(item.path)}>
                        {item.path}
                    </button>
                </div>
            </article>
        {/each}
    {/if}
</div>

<style>
    .schedule-list {
        overflow: auto;
        padding: 0.4rem 0.65rem;
        color: var(--text-muted);
        font-size: 0.84rem;
    }
    article {
        padding: 0.35rem 0;
        border-bottom: 1px solid var(--border);
    }
    .row, .actions {
        display: flex;
        align-items: center;
        flex-wrap: wrap;
        gap: 0.3rem;
    }
    button {
        padding: 0.25rem 0.55rem;
        border: 1px solid var(--border);
        border-radius: 6px;
        background: var(--surface);
        color: var(--text);
        cursor: pointer;
    }
    button:disabled { opacity: 0.5; cursor: default; }
    button:not(:disabled):hover { background: var(--surface-hover); }
    .disclosure {
        flex: 1 1 12rem;
        min-width: 0;
        display: flex;
        align-items: center;
        gap: 0.4rem;
        border: 0;
        background: transparent;
        text-align: start;
    }
    .overview {
        flex: 1;
        display: flex;
        align-items: baseline;
        flex-wrap: wrap;
        gap: 0.15rem 0.65rem;
        min-width: 0;
    }
    strong, code, pre { color: var(--text); overflow-wrap: anywhere; }
    .overview span, .status, .chevron { color: var(--text-muted); }
    .issue, .details { margin: 0.25rem 0 0.25rem 1.5rem; }
    .issue { color: var(--warning); overflow-wrap: anywhere; }
    dl {
        display: grid;
        grid-template-columns: auto minmax(0, 1fr);
        gap: 0.3rem 0.65rem;
        margin: 0.3rem 0 0.45rem;
    }
    dd { margin: 0; }
    pre {
        margin-top: 0.3rem;
        max-height: 8rem;
        overflow: auto;
        white-space: pre-wrap;
    }
    .definition {
        border: 0;
        background: transparent;
        color: var(--link);
        font-family: var(--font-mono);
        padding-inline: 0;
        text-align: start;
        overflow-wrap: anywhere;
    }
</style>
