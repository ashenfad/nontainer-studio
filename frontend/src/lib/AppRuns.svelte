<script>
    import { api } from './api.js'

    let { app, onChanged, workingSession = null } = $props()
    const endpoint = $derived(workingSession
        ? `/api/sessions/${workingSession}/app/schedules`
        : `/api/apps/${app.token}/schedules`)
    let expanded = $state(false)
    const visible = $derived(app.headless || expanded)
    let snapshot = $state.raw(null)
    let loadError = $state('')
    let actionError = $state('')
    let busy = $state(false)

    // A published view is keyed by version. A rollback in another
    // window can still reach the clock before the app list catches up.
    function accept(data) {
        if (!workingSession && data.version !== app.current) {
            snapshot = null
            loadError = 'The current version changed. Refreshing…'
            onChanged()
            return
        }
        snapshot = data
        loadError = ''
    }

    // Stop polling during a mutation so an earlier GET can never
    // overwrite its result. A hidden dashboard panel costs no reads.
    $effect(() => {
        if (busy || !visible) return
        const path = endpoint
        let active = true
        let timer
        async function refresh() {
            try {
                const data = await api(path)
                if (active) accept(data)
            } catch (error) {
                if (active) loadError = error.message
            }
            if (active) timer = setTimeout(refresh, 3000)
        }
        refresh()
        return () => {
            active = false
            clearTimeout(timer)
        }
    })

    async function act(action, id) {
        busy = true
        actionError = ''
        try {
            const path = id == null ? endpoint : `${endpoint}/${encodeURIComponent(id)}`
            accept(await api(`${path}/${action}`, {}))
            if (id == null) onChanged(snapshot)
        } catch (error) {
            actionError = error.message
        } finally {
            busy = false
        }
    }

    const clock = new Intl.DateTimeFormat(undefined, {
        month: 'short', day: 'numeric', hour: 'numeric', minute: '2-digit',
        second: '2-digit', timeZoneName: 'short',
    })
    const when = (seconds) => clock.format(seconds * 1000)
    const elapsed = (seconds) => seconds < 1 ? Math.round(seconds * 1000) + ' ms' : seconds.toFixed(1) + ' s'
    const versionLabel = (version) => version?.startsWith('working:')
        ? 'Working · ' + version.slice(8, 16)
        : version
    const waiting = {
        rate_limit: 'Shared start limit reached',
        reserved_worker: 'Worker reserved for regular schedules',
        capacity: 'All workers busy',
        admission_limit: 'Waiting for the next poll',
    }
</script>

{#if !app.headless}
    <button class="toggle" aria-expanded={expanded} onclick={() => (expanded = !expanded)}>
        <span aria-hidden="true">{expanded ? '▾' : '▸'}</span>
        {expanded ? 'Hide runs' : 'View runs'}
        {#if !expanded}
            {#if workingSession} · Working version{/if}
            {#if snapshot?.enabled ?? app.schedules_enabled}
                <span class="on"> · Enabled</span>
            {:else if workingSession}
                · Schedules off
            {/if}
        {/if}
    </button>
{/if}
{#if visible}
    <section class:dashboard={!app.headless} aria-label="Scheduled runs">
        {#if loadError || actionError}
            <p class="issue" role="alert">{actionError || loadError}</p>
        {/if}
        {#if snapshot}
            <div class="row">
                <h3>Scheduled runs · {workingSession ? 'Working version' : app.current}</h3>
                <strong class:on={snapshot.enabled}>{snapshot.enabled ? 'Enabled' : 'Off'}</strong>
                {#if snapshot.enabled || app.scheduled || app.headless}
                    <button disabled={busy} onclick={() => act(snapshot.enabled ? 'disable' : 'enable')}>
                        {snapshot.enabled ? 'Disable schedules' : 'Enable schedules'}
                    </button>
                {/if}
            </div>
            {#if !app.scheduled && !app.headless}
                <p>This version has no schedules.
                    {#if snapshot.enabled}Approval still applies when schedules return.{/if}
                </p>
            {:else if workingSession}
                <p>
                    Enabling lets the latest committed app run unattended and update the live database,
                    even with preview closed. Publishing switches schedules to the published version.
                </p>
            {:else}
                <p>
                    Enabling lets this app run unattended and update its live database,
                    even after the session is deleted. Approval follows the current published version,
                    including rollbacks. Unpublishing returns control to the working version if the session exists.
                </p>
            {/if}
            {#if snapshot.discovering}
                <p role="status">Reading schedules…</p>
            {:else if snapshot.discovery_error}
                <p class="issue">Discovery failed · {snapshot.discovery_error}
                    {#if snapshot.discovery?.retry_at != null}
                        · {snapshot.discovery.consecutive_failures} consecutive failures · retry after {when(snapshot.discovery.retry_at)}
                    {/if}
                </p>
            {/if}
            {#if snapshot.discovery?.last_duration != null}
                <p>Last discovery {elapsed(snapshot.discovery.last_duration)} · {snapshot.discovery.retries} retries this watch</p>
            {/if}
            {#each Object.entries(snapshot.ignored ?? {}) as [index, reason]}
                <p class="issue">Ignored entry {index} · {reason}</p>
            {/each}
            {#each snapshot.discovering ? [] : snapshot.schedules as job}
                <article>
                    <div class="row">
                        <strong>{job.id}</strong>
                        {#if job.every}
                            Every {job.every}
                        {:else if job.cron}
                            <code>{job.cron}</code> {job.tz || 'UTC'}
                        {:else if job.at != null}
                            Once · {when(job.at)}
                        {/if}
                        <button disabled={busy} onclick={() => act(job.hold ? 'resume' : 'pause', job.id)}>
                            {job.hold ? 'Resume' : 'Pause'}
                        </button>
                    </div>
                    {#if job.error}<p class="issue">Invalid schedule · {job.error}</p>{/if}
                    {#if job.hold}<p class="issue">Paused · {job.hold}</p>{/if}
                    {#if job.running}
                        <p class="on">Running {versionLabel(job.running.version)} · started {when(job.running.started)}</p>
                    {/if}
                    {#if job.deferred && !job.hold && !job.running && snapshot.enabled}
                        <p role="status">Waiting · {waiting[job.deferred.reason] ?? 'Waiting for capacity'} · due {when(job.deferred.due)}{job.deferred.since != null ? ` · waiting since ${when(job.deferred.since)}` : ''}</p>
                    {:else if job.next_due != null}
                        <p>Next due {when(job.next_due)}</p>
                    {/if}
                    {#if job.stats?.consecutive_failures >= 2}
                        <p class="issue">{job.stats.consecutive_failures} consecutive failed runs</p>
                    {/if}
                    {#if job.stats}
                        <p>{job.stats.runs} runs · {job.stats.failures} failed · {job.stats.missed} missed · {job.stats.overlaps} overlaps · {job.stats.overruns} overruns · {job.stats.coalesced} skipped</p>
                        {#if job.stats.last_duration != null}
                            <p>Last start lag {elapsed(job.stats.last_lag)} · ran for {elapsed(job.stats.last_duration)} · waited {elapsed(job.stats.last_wait)}</p>
                        {/if}
                    {/if}
                    {#if job.last}
                        <p class:issue={job.last.state !== 'ok'}>
                            Last run {job.last.state} · due {when(job.last.due)}
                            {job.last.error ? ` · ${job.last.error}` : ''}
                        </p>
                    {/if}
                </article>
            {:else}
                {#if app.scheduled && snapshot.enabled && !snapshot.discovering && !snapshot.discovery_error}
                    <p>No schedules discovered yet.</p>
                {/if}
            {/each}
            <h3>Run history</h3>
            {#each snapshot.history as run}
                <article>
                    <div class="row">
                        <strong>{run.id}</strong>
                        <span title={run.version}>{versionLabel(run.version)}</span>
                        <span class:issue={run.state !== 'ok'}>{run.state}</span>
                    </div>
                    <p>
                        Due {when(run.due)}
                        {#if run.started != null} · started {when(run.started)}{/if}
                        {#if run.finished != null} · finished {when(run.finished)}{/if}
                    </p>
                    {#if run.error}<p class="issue">{run.error}</p>{/if}
                </article>
            {:else}
                <p>No runs yet.</p>
            {/each}
        {:else if !loadError}
            <p>Loading schedules…</p>
        {/if}
    </section>
{/if}

<style>
    section {
        flex: 1;
        overflow: auto;
        overflow-wrap: anywhere;
        padding: 0.75rem;
        color: var(--text-muted);
        font-size: 0.78rem;
        line-height: 1.5;
    }
    .dashboard { max-height: 42%; }
    h3, strong, code { color: var(--text); }
    h3 { font-size: 1rem; }
    section > h3 { margin-top: 1rem; }
    p { margin-top: 0.2rem; }
    article {
        padding: 0.55rem 0;
        margin-top: 0.4rem;
        border-top: 1px solid var(--border);
    }
    .row {
        display: flex;
        align-items: center;
        flex-wrap: wrap;
        gap: 0.4rem;
    }
    .on { color: var(--success); }
    .issue { color: var(--warning); }
    button {
        margin-left: auto;
        padding: 0.2rem 0.5rem;
        border: 1px solid var(--border);
        border-radius: 6px;
        background: var(--surface);
        color: var(--text);
        font-size: 0.75rem;
        cursor: pointer;
    }
    button:disabled { opacity: 0.5; cursor: default; }
    button:not(:disabled):hover { background: var(--surface-hover); }
    .toggle {
        margin: 0;
        border-radius: 0;
        text-align: left;
        padding: 0.45rem 0.75rem;
    }
</style>
