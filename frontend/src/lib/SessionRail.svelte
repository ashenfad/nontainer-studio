<script>
    // Session list: server view overlaid with live runtime status.
    // Pulsing dot = a turn in flight; steady green = finished while
    // you were elsewhere (cleared on focus).
    import {
        rail,
        published,
        peekRuntime,
        renameSession,
        loadDelegates,
        loadDependencies,
        setDelegatePinned,
    } from './runtime.svelte.js'
    import { deleteWarnings } from './dependencies.js'

    const DEFAULT_TITLE = 'New session' // mirrors the server's fallback

    let { active, activeApp, onSwitch, onCreate, onDelete, onFork, onOpenApp } =
        $props()

    // Only the rail filters names. Deep links, status, and app origins
    // still resolve through the complete session list.
    let showHidden = $state(localStorage.getItem('nts.showHidden') === '1')
    const hasHidden = $derived(rail.sessions.some((s) => s.name.startsWith('.')))
    const visible = $derived(rail.sessions.filter((s) =>
        showHidden || s.name === active || !s.name.startsWith('.')
    ))

    function toggleHidden() {
        showHidden = !showHidden
        localStorage.setItem('nts.showHidden', showHidden ? '1' : '0')
    }

    // An app's origin session may be deleted — the app is not. That is
    // why this list is store-wide and why the row says so: those apps
    // are reachable from no session's own panel.
    const originOf = (a) => rail.sessions.find((s) => s.name === a.session) ?? null

    function ago(seconds) {
        if (!seconds) return ''
        const mins = Math.round((Date.now() / 1000 - seconds) / 60)
        if (mins < 1) return 'just now'
        if (mins < 60) return `${mins}m ago`
        const hours = Math.round(mins / 60)
        if (hours < 24) return `${hours}h ago`
        return `${Math.round(hours / 24)}d ago`
    }

    let armed = $state(null) // session name whose delete is one tap away
    let checking = $state(null) // session name whose dependents are being read
    let warnings = $state([]) // what deleting the armed session would break
    let disarming // the timer that takes the armed delete back
    let renaming = $state(null) // session name being retitled
    let draft = $state('')
    let cancelled = false // Escape sets it; blur (which commits) checks it

    function startRename(s) {
        renaming = s.name
        // the default isn't a name worth editing — start empty there
        draft = s.title === DEFAULT_TITLE ? '' : s.title
    }

    async function commitRename(s) {
        const next = draft.trim()
        renaming = null
        if (cancelled) {
            cancelled = false // Escape: blur still fires, don't save
            return
        }
        // Unchanged means "I looked at it", not "make it mine": writing
        // here would silently promote the AGENT's title to the human's
        // and pin it, so the agent could never update the label again.
        if (next === s.title) return
        try {
            await renameSession(s.name, next)
        } catch (e) {
            // Say so where the human is looking. Without this the title
            // just snaps back to the old one — indistinguishable from
            // "the rename didn't take" and from "I mistyped".
            peekRuntime(s.name)?.messages.push({
                role: 'error',
                text: `rename failed: ${e.message}`,
            })
        }
    }

    function autofocus(node) {
        node.focus()
        node.select()
    }

    // First tap arms, second confirms. Arming waits to hear what uses the
    // session, so the second tap never comes before the warning.
    async function del(s, e) {
        e.stopPropagation()
        if (armed === s.name) {
            // the tail of a double-click is not an answer to a warning
            // that has only just appeared
            if (warnings.length && e.detail > 1) return
            armed = null
            onDelete(s.name)
            return
        }
        if (checking === s.name) return
        armed = null
        checking = s.name
        const lines = await dependentsOf(s.name)
        if (checking !== s.name) return // another row was tapped meanwhile
        checking = null
        warnings = lines
        armed = s.name
        clearTimeout(disarming)
        disarming = setTimeout(() => (armed = null), lines.length ? 10000 : 3000)
    }

    /** Take the delete back, armed or still being checked. */
    function disarm() {
        armed = null
        checking = null
    }

    /** What a delete would break. A session whose dependents cannot be
     * read, or not in time, can still be deleted. */
    async function dependentsOf(name) {
        let timer
        const late = new Promise((_, reject) => {
            timer = setTimeout(() => reject(new Error('timed out')), 5000)
        })
        try {
            return deleteWarnings(await Promise.race([loadDependencies(name), late]))
        } catch {
            return ["Couldn't check what uses this session."]
        } finally {
            clearTimeout(timer)
        }
    }

    function fork(s, e) {
        e.stopPropagation()
        disarm()
        onFork(s.name)
    }

    // -- delegates: the listing behind the ⑂ badge ----------------------
    // Delegates are not rail rows (they are forked by a tool call, not
    // by a human), but they are branches that age out, so the human
    // needs somewhere to see them and to pin one. One session's list
    // at a time, fetched on open: nothing here polls.
    let listing = $state(null) // session whose delegates are showing
    let delegates = $state([])
    let delegateError = $state('')

    async function toggleDelegates(s, e) {
        e.stopPropagation()
        if (listing === s.name) {
            listing = null
            return
        }
        listing = s.name
        delegates = []
        delegateError = ''
        try {
            const rows = await loadDelegates(s.name)
            if (listing === s.name) delegates = rows
        } catch (err) {
            delegateError = err.message
        }
    }

    async function togglePin(s, d) {
        delegateError = ''
        try {
            const next = await setDelegatePinned(s.name, d.name, !d.pinned)
            delegates = delegates.map((r) => (r.name === next.name ? next : r))
        } catch (err) {
            delegateError = err.message
        }
    }

    // `boss.scout` under `boss` — the label says what the parent does
    const childOf = (s, d) =>
        d.name.startsWith(s.name + '.') ? d.name.slice(s.name.length + 1) : d.name

    // A swept delegate's branch is gone and its answer with it; that is
    // the one status worth saying in plainer words than the job's own.
    const said = (d) => (d.status === 'expired' ? 'swept' : d.status)

    function status(s) {
        // server busy is the truth for background sessions (they hold
        // no event stream); the foreground runtime is fresher between
        // rail polls
        const rt = peekRuntime(s.name)
        if (s.busy || (rt?.foreground && rt.busy)) return 'busy'
        if (rail.unseen.includes(s.name) || rt?.unseen) return 'unseen'
        return ''
    }

</script>

<nav class="rail">
    <div class="brand">nontainer<span>-studio</span></div>
    <div class="rail-title">
        sessions
        {#if hasHidden}
            <button
                class="hidden-toggle"
                aria-label="Show hidden sessions"
                aria-pressed={showHidden}
                onclick={toggleHidden}
            >{showHidden ? 'Hide' : 'Show hidden'}</button>
        {/if}
    </div>
    <div class="items">
        {#each visible as s (s.name)}
            <div
                class="row"
                class:active={s.name === active}
                class:armed={armed === s.name}
            >
                {#if renaming === s.name}
                    <!-- the whole row, not just the label: an input
                         nested in the switch button would swallow its
                         own clicks -->
                    <input
                        class="rename"
                        aria-label="rename session"
                        placeholder={s.title}
                        bind:value={draft}
                        use:autofocus
                        onblur={() => commitRename(s)}
                        onkeydown={(e) => {
                            if (e.key === 'Enter') e.currentTarget.blur()
                            else if (e.key === 'Escape') {
                                cancelled = true
                                e.currentTarget.blur()
                            }
                        }}
                    />
                {:else}
                    <button
                        class="item"
                        onclick={() => {
                            disarm()
                            onSwitch(s.name)
                        }}
                        ondblclick={() => startRename(s)}
                    >
                        <!-- The dot carries the session's state at rest: a
                             turn running (pulse), something unseen
                             (green), and its delegates. A ring that
                             pulses is delegates still working; a solid
                             one is answers waiting for this session's
                             next turn. The counts are in the tray. -->
                        <span
                            class="dot {status(s)}"
                            class:answered={s.delegates}
                            class:delegating={!s.delegates && s.delegates_running}
                            title={s.delegates
                                ? `${s.delegates} delegate answer${s.delegates === 1 ? '' : 's'} waiting`
                                : s.delegates_running
                                  ? `${s.delegates_running} delegate${s.delegates_running === 1 ? '' : 's'} working`
                                  : ''}
                        ></span>
                        <span class="name" title="{s.title} (double-click to rename)"
                            >{s.name.startsWith('.') && s.title === DEFAULT_TITLE ? s.name : s.title}</span
                        >
                    </button>
                    <!-- The row's actions, over the end of the title
                         rather than beside it: at rest the title has the
                         whole width, and on hover, keyboard focus, or an
                         armed delete the tray slides over its tail. -->
                    <div class="tray">
                        {#if s.delegates}
                            <!-- A delegate this session sent off has
                                 answered. Pull, not push: the answer is
                                 waiting and reaches the agent on this
                                 session's next turn, which is when this
                                 clears. -->
                            <button
                                class="chip waiting"
                                title="{s.delegates} delegate answer{s.delegates === 1
                                    ? ''
                                    : 's'} waiting — they reach this session on its next turn. Click to list them."
                                onclick={(e) => toggleDelegates(s, e)}
                                >⑂{s.delegates}</button
                            >
                        {:else if s.delegates_running}
                            <!-- Delegates at work: a parent waiting on
                                 them has ended its turn, and its own dot
                                 is quiet. This says it is not done. -->
                            <button
                                class="chip working"
                                title="{s.delegates_running} delegate{s.delegates_running === 1
                                    ? ''
                                    : 's'} working — click to list them"
                                onclick={(e) => toggleDelegates(s, e)}
                                >⑂{s.delegates_running}</button
                            >
                        {:else if s.delegate_count}
                            <!-- Nothing waiting, but the branches are
                                 still there and still ageing out: a way
                                 into the list, not news. -->
                            <button
                                class="chip forked"
                                title="{s.delegate_count} delegate{s.delegate_count === 1
                                    ? ''
                                    : 's'} — click to list them"
                                onclick={(e) => toggleDelegates(s, e)}
                                >⑂{s.delegate_count}</button
                            >
                        {/if}
                        <button
                            class="fork"
                            title="fork {s.title} — same files and conversation, its own universe from here"
                            aria-label="fork {s.title}"
                            onclick={(e) => fork(s, e)}
                        >
                            ⑂
                        </button>
                        <button
                            class="delete"
                            class:armed={armed === s.name}
                            title={armed === s.name
                                ? 'click again to delete everything this session owns'
                                : `delete ${s.title}`}
                            aria-label="delete {s.title}"
                            onclick={(e) => del(s, e)}
                        >
                            {armed === s.name ? 'sure?' : '×'}
                        </button>
                    </div>
                {/if}
            </div>
            {#if armed === s.name && warnings.length}
                <div class="dependents" role="alert">
                    {#each warnings as line (line)}<p>{line}</p>{/each}
                </div>
            {/if}
            {#if listing === s.name}
                <!-- Branches, listed where the human can act on them: a
                     delegate nobody deals with is swept on the studio's
                     retention TTL, and a pin is what exempts one. -->
                <div class="delegates">
                    {#if delegateError}
                        <div class="delegate-note error">{delegateError}</div>
                    {:else if !delegates.length}
                        <div class="delegate-note">nothing delegated yet</div>
                    {:else}
                        {#each delegates as d (d.name)}
                            <div class="delegate">
                                <!-- the name opens the delegate's own
                                     transcript, read-only: the parent
                                     agent drives it, the human reads
                                     it. A swept branch has nothing
                                     left to read. -->
                                <button
                                    class="delegate-name"
                                    disabled={d.status === 'expired'}
                                    title={d.status === 'expired'
                                        ? `${d.name} — swept, nothing left to read`
                                        : `open ${d.name} (read-only)`}
                                    onclick={() => onSwitch(d.name)}
                                    >{childOf(s, d)}</button
                                >
                                <span
                                    class="delegate-meta"
                                    title={d.known
                                        ? ''
                                        : 'asked before the studio kept delegates in the call table — this is what the record knows'}
                                    >{said(d)}{d.known ? '' : '?'} · {ago(
                                        d.touched,
                                    )}</span
                                >
                                <button
                                    class="pin"
                                    class:on={d.pinned}
                                    disabled={d.status === 'expired' || !d.known}
                                    title={d.pinned
                                        ? 'pinned — the sweep leaves this branch alone; click to let it age out'
                                        : 'pin this branch against the retention sweep'}
                                    onclick={() => togglePin(s, d)}>pin</button
                                >
                            </div>
                        {/each}
                    {/if}
                </div>
            {/if}
        {/each}
    </div>
    <div class="new">
        <button class="new-btn" onclick={() => onCreate()}>+ New session</button>
    </div>
    {#if published.apps.length}
        <div class="rail-title">published</div>
        <div class="apps">
            {#each published.apps as a (a.token)}
                {@const origin = originOf(a)}
                <button
                    class="app-row"
                    class:active={a.token === activeApp}
                    onclick={() => onOpenApp(a.token)}
                >
                    <span class="app-name" title={a.title}>{a.title}</span>
                    <span class="app-meta">
                        {#if a.headless}View runs · {/if}{a.current} · {a.versions.length} version{a.versions
                            .length === 1
                            ? ''
                            : 's'} · {ago(a.published)}
                    </span>
                    {#if origin}
                        <!-- svelte-ignore a11y_click_events_have_key_events -->
                        <!-- svelte-ignore a11y_no_static_element_interactions -->
                        <span
                            class="app-origin link"
                            title="open {origin.title}"
                            onclick={(e) => {
                                e.stopPropagation()
                                onSwitch(a.session)
                            }}>from {origin.title}</span
                        >
                    {:else}
                        <span class="app-origin gone">session deleted</span>
                    {/if}
                </button>
            {/each}
        </div>
    {/if}
</nav>

<style>
    .rail {
        width: 200px;
        flex-shrink: 0;
        border-right: 1px solid var(--border);
        background: var(--surface);
        display: flex;
        flex-direction: column;
        overflow: hidden;
    }
    .brand {
        font-family: var(--font-display);
        font-variation-settings: 'opsz' 40, 'SOFT' 80;
        font-weight: 600;
        font-size: 1.05rem;
        padding: 0.9rem 1rem 0.7rem;
        border-bottom: 1px solid var(--border);
        color: var(--text);
    }
    .brand span {
        color: var(--accent);
    }
    .rail-title {
        display: flex;
        align-items: center;
        justify-content: space-between;
        font-size: 0.65rem;
        text-transform: uppercase;
        letter-spacing: 0.08em;
        color: var(--text-muted);
        padding: 0.8rem 1rem 0.3rem;
    }
    .hidden-toggle {
        background: none;
        border: none;
        padding: 0;
        font-size: 0.72rem;
        color: var(--text-muted);
        cursor: pointer;
    }
    .hidden-toggle:hover,
    .hidden-toggle[aria-pressed='true'] {
        color: var(--accent);
    }
    .apps {
        overflow-y: auto;
        display: flex;
        flex-direction: column;
        padding: 0 0.5rem 0.6rem;
        max-height: 40%;
        flex: none;
    }
    .app-row {
        display: flex;
        flex-direction: column;
        align-items: flex-start;
        gap: 0.05rem;
        background: none;
        border: none;
        border-radius: 6px;
        padding: 0.3rem 0.45rem;
        cursor: pointer;
        text-align: left;
        width: 100%;
    }
    .app-row:hover,
    .app-row.active {
        background: var(--surface-hover);
    }
    .app-name {
        color: var(--text-muted);
        font-size: 0.78rem;
        max-width: 100%;
        overflow: hidden;
        text-overflow: ellipsis;
        white-space: nowrap;
    }
    .app-row.active .app-name,
    .app-row:hover .app-name {
        color: var(--text);
    }
    .app-meta {
        color: var(--text-muted);
        font-size: 0.62rem;
    }
    .app-origin {
        font-size: 0.62rem;
        color: var(--text-muted);
    }
    .app-origin.link:hover {
        color: var(--accent);
        text-decoration: underline;
    }
    .app-origin.gone {
        color: var(--warning);
    }
    .items {
        flex: 1;
        overflow-y: auto;
        display: flex;
        flex-direction: column;
        padding: 0 0.5rem;
    }
    .row {
        /* what the tray fades into: the row's own background, hovered
           or not, so an armed tray left on screen blends in too */
        --row-bg: var(--surface);
        position: relative;
        display: flex;
        align-items: center;
        border-radius: 6px;
    }
    .row:hover,
    .row.active {
        --row-bg: var(--surface-hover);
        background: var(--row-bg);
    }
    /* The row's actions sit over the end of the title, not beside it:
       hidden and click-through at rest, so the title has the row's
       whole width and a click anywhere on it switches; shown on hover,
       on keyboard focus within the row, and while a delete is armed.
       Keyboard focus, not any focus: a click leaves the row's button
       focused, and :focus-within would keep the tray over the title of
       the session just switched to. */
    .tray {
        position: absolute;
        top: 0;
        right: 0;
        bottom: 0;
        display: flex;
        align-items: center;
        gap: 0.05rem;
        padding-left: 1.4rem;
        border-radius: 0 6px 6px 0;
        background: linear-gradient(to right, transparent, var(--row-bg) 1.1rem);
        opacity: 0;
        pointer-events: none;
        transition: opacity 0.15s;
    }
    .row:hover .tray,
    .row:has(:focus-visible) .tray,
    .row.armed .tray {
        opacity: 1;
        pointer-events: auto;
    }
    .row.active .item {
        color: var(--text);
        font-weight: 600;
    }
    .item {
        display: flex;
        align-items: center;
        gap: 0.5rem;
        flex: 1;
        min-width: 0;
        background: none;
        border: none;
        color: var(--text-muted);
        font-size: 0.82rem;
        padding: 0.4rem 0.5rem;
        cursor: pointer;
        text-align: left;
    }
    .row:hover .item {
        color: var(--text);
    }
    .fork {
        background: none;
        border: none;
        color: var(--text-muted);
        font-size: 0.95rem;
        line-height: 1;
        padding: 0.25rem 0.2rem;
        border-radius: 5px;
        cursor: pointer;
        flex-shrink: 0;
    }
    .fork:hover {
        color: var(--accent);
    }
    .delete {
        background: none;
        border: none;
        color: var(--text-muted);
        font-size: 0.85rem;
        line-height: 1;
        padding: 0.25rem 0.45rem;
        margin-right: 0.15rem;
        border-radius: 5px;
        cursor: pointer;
        flex-shrink: 0;
    }
    .delete:hover {
        color: var(--error);
    }
    .delete.armed {
        color: var(--error);
        font-size: 0.68rem;
        font-weight: 600;
    }
    .name {
        overflow: hidden;
        text-overflow: ellipsis;
        white-space: nowrap;
    }
    .rename {
        width: 100%;
        min-width: 0;
        background: var(--input-bg);
        border: 1px solid var(--accent);
        border-radius: 5px;
        color: var(--text);
        font-family: inherit;
        font-size: 0.82rem;
        /* line up with the .item text it replaces */
        padding: 0.4rem 0.5rem;
        margin: 0 0.15rem;
        outline: none;
    }
    .dependents {
        padding: 0.15rem 0.5rem 0.4rem 1.05rem;
        color: var(--warning);
        font-size: 0.72rem;
        overflow-wrap: anywhere;
    }
    .dependents p {
        margin: 0 0 0.3rem;
    }
    .delegates {
        display: flex;
        flex-direction: column;
        gap: 0.1rem;
        padding: 0.15rem 0.5rem 0.4rem 1.05rem;
    }
    .delegate {
        display: flex;
        align-items: baseline;
        gap: 0.35rem;
    }
    .delegate-name {
        background: none;
        border: none;
        padding: 0;
        font-family: inherit;
        text-align: left;
        cursor: pointer;
        color: var(--text-muted);
        font-size: 0.72rem;
        overflow: hidden;
        text-overflow: ellipsis;
        white-space: nowrap;
    }
    .delegate-name:hover:not(:disabled) {
        color: var(--accent);
        text-decoration: underline;
    }
    .delegate-name:disabled {
        cursor: default;
        opacity: 0.6;
    }
    .delegate-meta {
        color: var(--text-muted);
        font-size: 0.62rem;
        flex: 1;
        min-width: 0;
        overflow: hidden;
        text-overflow: ellipsis;
        white-space: nowrap;
    }
    .delegate-note {
        color: var(--text-muted);
        font-size: 0.62rem;
    }
    .delegate-note.error {
        color: var(--error);
    }
    .pin {
        background: none;
        border: none;
        color: var(--text-muted);
        font-family: inherit;
        font-size: 0.62rem;
        padding: 0.05rem 0.25rem;
        border-radius: 999px;
        cursor: pointer;
        flex-shrink: 0;
    }
    .pin:hover:not(:disabled) {
        color: var(--accent);
    }
    .pin.on {
        color: var(--accent);
        background: color-mix(in srgb, var(--accent) 16%, transparent);
    }
    .pin:disabled {
        cursor: default;
        opacity: 0.5;
    }
    /* a delegate count in the tray: a way into the delegate list */
    .chip {
        border: none;
        font-family: inherit;
        background: none;
    }
    .waiting {
        cursor: pointer;
        flex-shrink: 0;
        font-size: 0.62rem;
        line-height: 1;
        padding: 0.15rem 0.3rem;
        border-radius: 999px;
        color: var(--accent);
        background: color-mix(in srgb, var(--accent) 16%, transparent);
    }
    /* at work: the parent's own dot may be quiet while they run */
    .working {
        cursor: pointer;
        flex-shrink: 0;
        font-size: 0.62rem;
        line-height: 1;
        padding: 0.15rem 0.3rem;
        color: var(--accent);
        animation: pulse 1.2s ease-in-out infinite;
    }
    /* nothing waiting: a way into the list, not news */
    .forked {
        cursor: pointer;
        flex-shrink: 0;
        font-size: 0.62rem;
        line-height: 1;
        padding: 0.15rem 0.3rem;
        color: var(--text-muted);
    }
    .forked:hover {
        color: var(--accent);
    }
    .dot {
        width: 7px;
        height: 7px;
        border-radius: 50%;
        background: var(--border);
        flex-shrink: 0;
    }
    .dot.busy {
        background: var(--accent);
        animation: pulse 1.2s ease-in-out infinite;
    }
    .dot.unseen {
        background: var(--success);
    }
    /* delegates, on the dot so they show at rest: a solid ring is
       answers waiting for the next turn, a pulsing one delegates still
       working. The gap is the row's own background. */
    .dot.answered {
        box-shadow:
            0 0 0 1.5px var(--row-bg),
            0 0 0 3px var(--accent);
    }
    .dot.delegating {
        box-shadow:
            0 0 0 1.5px var(--row-bg),
            0 0 0 3px var(--accent);
        animation: pulse 1.2s ease-in-out infinite;
    }
    .new {
        padding: 0.6rem;
        border-top: 1px solid var(--border);
    }
    .new-btn {
        width: 100%;
        background: var(--input-bg);
        border: 1px solid var(--border);
        border-radius: 6px;
        color: var(--text);
        font-family: inherit;
        font-size: 0.78rem;
        padding: 0.4rem 0.55rem;
        cursor: pointer;
        text-align: left;
    }
    .new-btn:hover {
        border-color: var(--text-muted);
        background: var(--surface-hover);
    }
</style>
