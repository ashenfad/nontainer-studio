<script>
    // The transcript. User bubbles carry an inline `edit`: submit
    // rewinds files + agent memory to before that turn AND truncates
    // the visible transcript — the edited prompt runs as a fresh turn
    // from there. One mental model: everything below gets replaced.
    import AgentMessage from './AgentMessage.svelte'
    import CallEndCard from './CallEndCard.svelte'
    import Markdown from './Markdown.svelte'
    import { answerPreview, leaf, said, workedFor } from './delegates.js'
    import { latestOnly } from './latest.js'
    import { callEnd } from './reports.js'
    import { voiceLines } from './persona-bridge.js'
    import SpokenLines from './SpokenLines.svelte'
    import { loadDelegates, published } from './runtime.svelte.js'
    import { viewFile } from './viewer.svelte.js'

    // `readonly` is a delegate's transcript: the parent agent drives
    // that session, so the handles that would rewind it are not offered.
    // `onSwitch` opens another session: a delegate's answer card opens
    // the delegate's own view.
    let { rt, readonly = false, onSwitch, onOpenApp } = $props()

    // What this session delegated, by name, or null until asked. A card
    // opens its delegate's view only while there is one to open: a
    // swept delegate's branch and transcript are gone, so its card
    // shows the answer it left here instead.
    let delegateRows = $state(null)
    const hasCards = $derived(rt.messages.some((m) => m.role === 'delegate'))
    const fetchDelegates = latestOnly(loadDelegates)
    // Which session the rows are for. Plain, not state: the effect
    // below writes the rows, and reading them there would make the
    // effect its own trigger.
    let rowsFor = null

    $effect(() => {
        const who = rt.name
        rt.delegateTick // an ask, an answer or a sweep may have moved them
        if (rowsFor !== who) {
            delegateRows = null
            rowsFor = who
        }
        if (!hasCards) return
        fetchDelegates(who)
            .then((rows) => {
                if (rows === latestOnly.SUPERSEDED || rowsFor !== who) return
                delegateRows = new Map(rows.map((r) => [r.name, r]))
            })
            .catch(() => {}) // the cards wait, unopenable, for the next refresh
    })

    // Open a delegate's view only once the server has said, just now,
    // that it is still there. The rows above can be stale: the sweep
    // takes a delegate on a timer, with no event for this transcript to
    // hear, and opening a swept name would make a new, empty session of
    // it. A delegate found gone turns its card into the expired one.
    let opening = $state(null)

    async function openDelegate(name) {
        const who = rt.name
        opening = name
        try {
            const rows = await loadDelegates(who)
            if (rowsFor !== who) return
            delegateRows = new Map(rows.map((r) => [r.name, r]))
            const row = delegateRows.get(name)
            if (row && row.status !== 'expired') onSwitch?.(name)
        } catch {
            // unreachable just now: stay here rather than guess
        } finally {
            opening = null
        }
    }

    // The composer prepends "[attached: /a, /b]" for the AGENT's
    // benefit; humans get chips. Split it back out for display.
    // the size a compaction marker's tooltip gives: "~84k → ~3k tokens"
    // A report that is not a background call's end (a lost call's
    // note, an event from outside the session): its first line,
    // labelled unless it is the workspace's own, without an "Its
    // result:" that leads into a body.
    function reportLine(msg) {
        const first = (msg.text.split('\n')[0] ?? '').replace(/\s*Its result:\s*$/, '')
        const label = msg.label && msg.label !== 'ws-ps' ? `${msg.label}: ` : ''
        const images = msg.images ? ` · ${msg.images} ${msg.images === 1 ? 'image' : 'images'}` : ''
        return `${label}${first}${images}`
    }

    function tokensLine(msg) {
        const k = (n) => (n >= 1000 ? `~${Math.round(n / 1000)}k` : `~${n}`)
        return msg.before ? `${k(msg.before)} → ${k(msg.after ?? 0)} tokens in context` : ''
    }

    function splitAttached(text) {
        const m = text.match(/^\[attached: ([^\]]+)\]\n?/)
        if (!m) return { files: [], body: text }
        return {
            files: m[1].split(', ').filter((p) => p.startsWith('/')),
            body: text.slice(m[0].length),
        }
    }

    let scroller = $state(null)
    let nearBottom = true

    // capture "was I near the bottom" BEFORE the DOM grows, restore after
    $effect.pre(() => {
        void rt.messages.length
        void rt.messages.at(-1)
        if (!scroller) return
        nearBottom =
            scroller.scrollHeight - scroller.scrollTop - scroller.clientHeight < 150
    })
    $effect(() => {
        void rt.messages.length
        void rt.messages.at(-1)?.items?.length
        if (scroller && nearBottom) scroller.scrollTop = scroller.scrollHeight
    })

    let editing = $state(null) // index of the user message being edited
    let draft = $state('')

    function startEdit(i, body) {
        editing = i
        draft = body
    }

    async function submitEdit(msg, files) {
        let message = draft.trim()
        if (!message || rt.busy) return
        // re-prepend the attach chips (uploads happened before the
        // turn, so the rewind keeps the files themselves)
        if (files.length) message = `[attached: ${files.join(', ')}]\n${message}`
        editing = null
        await rt.edit(msg.seq, message)
    }

    function editKeydown(e, msg, files) {
        if (e.key === 'Enter' && !e.shiftKey) {
            e.preventDefault()
            submitEdit(msg, files)
        } else if (e.key === 'Escape') {
            editing = null
        }
    }

    function focusEnd(node) {
        node.focus()
        node.selectionStart = node.selectionEnd = node.value.length
    }

    // A publish marker is an anchor, like a user message: restoring to
    // one rewinds the files and the agent's memory to where that
    // version was published and cuts the transcript after it. Armed on
    // the first tap, like the rail's delete — it unsays turns, even
    // though the workspace's own history keeps every one of them.
    let armedRestore = $state(null)

    // What the marker's app is NOW. The marker itself is a history
    // fact — it stays in the log, unmutated, because the publish
    // happened — but it must not keep offering a link to an app that
    // was unpublished, or to a version that was deleted. Resolved
    // against the same store-wide list the rail reads, so an unpublish
    // from the modal or the rail retitles every marker for it at once.
    // Restoring stays available in every state: the commit is anchored
    // in this session's own history, not in the publication.
    function status(msg) {
        // A stable URL can now point at a version without a page.
        if (!published.loaded) return { state: 'live' }
        const app = published.apps.find((a) => a.token === msg.token)
        if (!app) return { state: 'gone', text: 'since removed' }
        if (!app.versions.some((v) => v.name === msg.version))
            return { state: 'dropped', text: 'version removed' }
        return { state: 'live', app }
    }

    function restore(msg) {
        if (armedRestore !== msg.seq) {
            armedRestore = msg.seq
            setTimeout(() => armedRestore === msg.seq && (armedRestore = null), 3000)
            return
        }
        armedRestore = null
        rt.restoreTo(msg.seq)
    }
</script>

<div class="log" bind:this={scroller}>
    {#if rt.messages.length === 0}
        <div class="empty">
            <h2>nontainer-studio</h2>
            <p>
                Ask the agent to build something. It works in a versioned
                workspace — edit any earlier prompt to rewind and retry, or
                publish what it builds.
            </p>
        </div>
    {/if}
    {#each rt.messages as msg, i (i)}
        {#if msg.role === 'user'}
            {@const parts = splitAttached(msg.text)}
            {#if editing === i}
                <div class="edit-box">
                    <textarea
                        bind:value={draft}
                        rows={Math.min(8, draft.split('\n').length + 1)}
                        onkeydown={(e) => editKeydown(e, msg, parts.files)}
                        use:focusEnd
                    ></textarea>
                    <div class="edit-actions">
                        <span class="edit-hint">replaces this turn and everything after</span>
                        <button onclick={() => (editing = null)}>cancel</button>
                        <button
                            class="send"
                            disabled={!draft.trim()}
                            onclick={() => submitEdit(msg, parts.files)}>send</button
                        >
                    </div>
                </div>
            {:else}
            <div class="user-row">
                <div class="user-bubble">
                    {#if msg.mid_turn}
                        <!-- it reached the agent with a tool result, inside
                             a turn already running -->
                        <span class="bubble-label">Sent mid-turn</span>
                    {/if}
                    {#if parts.files.length}
                        <div class="attach-chips">
                            {#each parts.files as p (p)}
                                <button
                                    class="attach-chip"
                                    title={p}
                                    onclick={() => viewFile(p)}
                                >
                                    <svg
                                        width="11"
                                        height="11"
                                        viewBox="0 0 24 24"
                                        fill="none"
                                        stroke="currentColor"
                                        stroke-width="2"
                                        stroke-linecap="round"
                                        stroke-linejoin="round"
                                        aria-hidden="true"
                                    >
                                        <path
                                            d="M21.44 11.05l-9.19 9.19a6 6 0 0 1-8.49-8.49l9.19-9.19a4 4 0 0 1 5.66 5.66l-9.2 9.19a2 2 0 0 1-2.83-2.83l8.49-8.48"
                                        ></path>
                                    </svg>
                                    {p.split('/').pop()}
                                </button>
                            {/each}
                        </div>
                    {/if}
                    {#if voiceLines(parts.body)}
                        <SpokenLines lines={voiceLines(parts.body) ?? []} />
                    {:else}
                        <span class="user-text">{parts.body}</span>
                    {/if}
                </div>
                {#if msg.head && msg.seq != null && !msg.mid_turn && !rt.busy && !readonly}
                    <button
                        class="edit"
                        title="edit this prompt — rewinds and replaces this turn and everything after"
                        onclick={() => startEdit(i, parts.body)}>edit</button
                    >
                {/if}
            </div>
            {/if}
        {:else if msg.role === 'agent'}
            <AgentMessage {msg} session={rt.name} />
        {:else if msg.role === 'publish'}
            {@const now = status(msg)}
            <div class="publish" class:removed={now.state !== 'live'}>
                <span>published <strong>{msg.version}</strong></span>
                {#if now.app?.headless}
                    <button class="restore" onclick={() => onOpenApp(msg.token)}>View runs</button>
                {:else if now.app}
                    <a href={now.app.url} target="_blank" rel="noopener">open ↗</a>
                {:else if now.text}
                    <span class="removed-note">{now.text}</span>
                {/if}
                {#if msg.seq != null && !rt.busy && !readonly}
                    <button
                        class="restore"
                        class:armed={armedRestore === msg.seq}
                        title="rewind the files and the agent's memory to this publish — the turns after it leave the transcript, and stay in the workspace's history"
                        onclick={() => restore(msg)}
                        >{armedRestore === msg.seq
                            ? 'really restore'
                            : 'restore to this publish'}</button
                    >
                {/if}
            </div>
        {:else if msg.role === 'delegate'}
            <!-- A peer's answer, as one line: whose it is, what became
                 of it, its gist. The whole of it is in the delegate's
                 own view, which the card opens, as a strip chip does.
                 Once the delegate is swept there is no view left, so
                 the answer it left here unfolds in place. -->
            {@const row = delegateRows?.get(msg.name)}
            <!-- The run this answer came from: a delegate given a second
                 task answers again, and the row is its latest run. -->
            {@const worked = workedFor(msg.started ? msg : row)}
            {#if delegateRows && (!row || row.status === 'expired')}
                <details class="delegate-card gone">
                    <summary>
                        <span class="mark">⑂</span>
                        <strong class="who">{leaf(msg.name, rt.name)}</strong>
                        <span class="what">{said(msg.status)}</span>
                        <span class="gist">{answerPreview(msg.text)}</span>
                        <span class="tag" title="the retention sweep took its branch">expired</span>
                    </summary>
                    <div class="delegate-answer"><Markdown text={msg.text} /></div>
                </details>
            {:else}
                <button
                    class="delegate-card"
                    disabled={!row || opening === msg.name}
                    title={`open ${msg.name}`}
                    onclick={() => openDelegate(msg.name)}
                >
                    <span class="mark">⑂</span>
                    <strong class="who">{leaf(msg.name, rt.name)}</strong>
                    <span class="what">{said(msg.status)}{worked ? ` · ${worked}` : ''}</span>
                    <span class="gist">{answerPreview(msg.text)}</span>
                    <span class="open">open →</span>
                </button>
            {/if}
        {:else if msg.role === 'compaction'}
            <details class="compaction">
                <summary title={tokensLine(msg)}>
                    Context compacted · {msg.turns} earlier {msg.turns === 1 ? 'turn' : 'turns'}
                    summarized for the agent
                </summary>
                <div class="compaction-summary"><Markdown text={msg.summary} /></div>
            </details>
        {:else if msg.role === 'report'}
            <!-- A call the agent left running reporting how it ended: a
                 card, unfolding to the result the agent read. Any other
                 report is one quiet line, unfolding to its text. -->
            {@const end = msg.label === 'ws-ps' ? callEnd(msg.text) : null}
            {#if end}
                <CallEndCard {end} images={msg.images} />
            {:else}
                <details class="report">
                    <summary>{reportLine(msg)}</summary>
                    <pre class="report-text">{msg.text}</pre>
                </details>
            {/if}
        {:else if msg.role === 'notice'}
            <div class="notice">{msg.text}</div>
        {:else if msg.role === 'error'}
            <div class="error">{msg.text}</div>
        {/if}
    {/each}
    {#if rt.busy && rt.messages.at(-1)?.role === 'user'}
        <div class="act-line act-live working">
            <span class="act-verb">Working</span><span class="act-rest">…</span>
        </div>
    {/if}
    <!-- Messages typed while the agent works: they are waiting, not
         said yet, so they sit at the bottom looking like it until the
         agent reads one at its next tool result. -->
    {#each rt.queued as q (q.id)}
        <div class="user-row queued-row">
            <div class="user-bubble queued">
                <span class="bubble-label">Queued · reaches the agent with its next step</span>
                <span class="user-text">{q.text}</span>
            </div>
            {#if !readonly}
                <button
                    class="edit"
                    title="take this message back — only while the agent has not read it"
                    aria-label="Withdraw queued message"
                    onclick={() => rt.withdraw(q.id)}>✕</button
                >
            {/if}
        </div>
    {/each}
</div>

<style>
    .log {
        flex: 1;
        overflow-y: auto;
        padding: 1rem 1.2rem;
        display: flex;
        flex-direction: column;
        gap: 0.35rem;
    }
    .empty {
        margin: auto;
        text-align: center;
        color: var(--text-muted);
        max-width: 420px;
    }
    .empty h2 {
        font-size: 1.6rem;
        margin-bottom: 0.5rem;
        color: var(--text);
        font-variation-settings: 'opsz' 72, 'SOFT' 80;
    }
    .empty p {
        font-size: 0.85rem;
        line-height: 1.5;
    }
    .user-row {
        display: flex;
        justify-content: flex-end;
        align-items: center;
        gap: 0.5rem;
        margin: 0.5rem 0 0.25rem;
    }
    .user-row .edit {
        opacity: 0;
        transition: opacity 0.15s;
        background: none;
        border: 1px solid var(--border);
        color: var(--text-muted);
        border-radius: 6px;
        font-size: 0.68rem;
        padding: 0.15rem 0.45rem;
        cursor: pointer;
        order: -1;
    }
    .user-row:hover .edit {
        opacity: 1;
    }
    .user-row .edit:hover {
        color: var(--text);
        border-color: var(--text-muted);
    }
    .edit-box {
        align-self: flex-end;
        width: min(80%, 560px);
        background: var(--user-bubble);
        border: 1px solid var(--border);
        border-radius: 12px 12px 4px 12px;
        padding: 0.5rem 0.6rem;
        margin: 0.5rem 0 0.25rem;
    }
    .edit-box textarea {
        width: 100%;
        background: none;
        border: none;
        outline: none;
        resize: vertical;
        color: var(--text);
        font: inherit;
        font-size: 0.88rem;
        line-height: 1.4;
    }
    .edit-actions {
        display: flex;
        align-items: center;
        gap: 0.5rem;
        padding-top: 0.35rem;
    }
    .edit-hint {
        margin-right: auto;
        color: var(--text-muted);
        font-size: 0.68rem;
    }
    .edit-actions button {
        background: none;
        border: 1px solid var(--border);
        color: var(--text-muted);
        border-radius: 6px;
        font-size: 0.72rem;
        padding: 0.2rem 0.6rem;
        cursor: pointer;
    }
    .edit-actions button:hover {
        color: var(--text);
        border-color: var(--text-muted);
    }
    .edit-actions button.send {
        color: var(--accent);
        border-color: color-mix(in srgb, var(--accent) 50%, transparent);
    }
    .edit-actions button.send:disabled {
        opacity: 0.4;
        cursor: default;
    }
    .queued-row .edit {
        opacity: 1;
    }
    .user-bubble.queued {
        opacity: 0.55;
        border: 1px dashed var(--border);
    }
    .bubble-label {
        display: block;
        font-size: 0.62rem;
        text-transform: uppercase;
        letter-spacing: 0.08em;
        color: var(--text-muted);
        padding-bottom: 0.2rem;
    }
    .user-bubble {
        background: var(--user-bubble);
        border-radius: 12px 12px 4px 12px;
        padding: 0.55rem 0.85rem;
        font-size: 0.88rem;
        max-width: 80%;
        word-break: break-word;
    }
    /* what was typed keeps its line breaks; the bubble around it doesn't,
       so the space between its parts never shows as a line of its own */
    .user-text {
        white-space: pre-wrap;
    }
    .attach-chips {
        display: flex;
        flex-wrap: wrap;
        gap: 0.3rem;
        padding-bottom: 0.4rem;
    }
    .attach-chip {
        display: inline-flex;
        align-items: center;
        gap: 0.3rem;
        background: rgba(255, 255, 255, 0.08);
        border: 1px solid rgba(255, 255, 255, 0.14);
        border-radius: 999px;
        color: var(--text);
        font-size: 0.7rem;
        padding: 0.14rem 0.55rem;
        cursor: pointer;
        max-width: 240px;
        overflow: hidden;
        text-overflow: ellipsis;
        white-space: nowrap;
    }
    .attach-chip:hover {
        background: rgba(255, 255, 255, 0.16);
    }
    .attach-chip svg {
        flex-shrink: 0;
        opacity: 0.7;
    }
    /* One line in the transcript. It never shrinks: the transcript is a
       scrolling flex column, where a child that clips its own overflow
       may otherwise be squeezed to a sliver once the column overflows. */
    .delegate-card {
        flex-shrink: 0;
        align-self: stretch;
        border: 1px solid var(--border);
        border-left: 3px solid var(--accent);
        border-radius: 8px;
        background: var(--surface);
        margin: 0.3rem 0;
        font-family: inherit;
        font-size: 0.8rem;
        color: var(--text-muted);
        text-align: left;
    }
    button.delegate-card,
    .delegate-card summary {
        display: flex;
        align-items: baseline;
        gap: 0.5rem;
        width: 100%;
        min-width: 0;
        padding: 0.45rem 0.8rem;
    }
    button.delegate-card {
        cursor: pointer;
    }
    button.delegate-card:hover:not(:disabled) {
        border-color: var(--text-muted);
        border-left-color: var(--accent);
    }
    button.delegate-card:hover:not(:disabled) .open {
        color: var(--accent);
    }
    button.delegate-card:disabled {
        cursor: default;
    }
    .delegate-card summary {
        cursor: pointer;
        list-style: none;
    }
    .delegate-card summary::-webkit-details-marker {
        display: none;
    }
    .delegate-card.gone {
        border-left-color: var(--border);
    }
    .delegate-card .mark {
        color: var(--accent);
    }
    .delegate-card .who {
        color: var(--text);
        font-weight: 600;
        white-space: nowrap;
    }
    .delegate-card .what {
        white-space: nowrap;
        font-size: 0.72rem;
    }
    .delegate-card .gist {
        flex: 1;
        min-width: 0;
        overflow: hidden;
        text-overflow: ellipsis;
        white-space: nowrap;
    }
    .delegate-card .open,
    .delegate-card .tag {
        flex-shrink: 0;
        font-size: 0.7rem;
    }
    .delegate-answer {
        padding: 0 0.8rem 0.5rem;
        overflow-x: auto;
    }
    .compaction {
        align-self: center;
        max-width: min(44rem, 100%);
        margin: 0.3rem 0;
        font-size: 0.72rem;
        color: var(--text-muted);
    }
    .compaction summary {
        cursor: pointer;
        list-style: none;
        text-align: center;
        background: rgba(255, 255, 255, 0.04);
        border-radius: 999px;
        padding: 0.2rem 0.8rem;
    }
    .compaction summary::-webkit-details-marker {
        display: none;
    }
    .compaction summary::before {
        content: '▸ ';
    }
    .compaction[open] summary::before {
        content: '▾ ';
    }
    .compaction-summary {
        margin-top: 0.4rem;
        padding: 0.6rem 0.9rem;
        border: 1px solid var(--border);
        border-radius: 0.5rem;
        background: var(--surface);
        color: var(--text);
        font-size: 0.8rem;
    }
    .report {
        align-self: center;
        max-width: min(44rem, 100%);
        margin: 0.3rem 0;
        font-size: 0.72rem;
        color: var(--text-muted);
    }
    .report summary {
        cursor: pointer;
        list-style: none;
        text-align: center;
        background: rgba(255, 255, 255, 0.04);
        border-radius: 999px;
        padding: 0.2rem 0.8rem;
    }
    .report summary::-webkit-details-marker {
        display: none;
    }
    .report summary::before {
        content: '▸ ';
    }
    .report[open] summary::before {
        content: '▾ ';
    }
    .report-text {
        margin-top: 0.4rem;
        padding: 0.6rem 0.9rem;
        border: 1px solid var(--border);
        border-radius: 0.5rem;
        background: var(--surface);
        color: var(--text);
        font-size: 0.75rem;
        white-space: pre-wrap;
        overflow-x: auto;
    }
    .notice {
        align-self: center;
        color: var(--text-muted);
        font-size: 0.72rem;
        background: rgba(255, 255, 255, 0.04);
        border-radius: 999px;
        padding: 0.2rem 0.8rem;
        margin: 0.3rem 0;
    }
    .publish {
        align-self: center;
        display: flex;
        align-items: center;
        gap: 0.5rem;
        color: var(--text-muted);
        font-size: 0.72rem;
        background: color-mix(in srgb, var(--success) 10%, transparent);
        border: 1px solid color-mix(in srgb, var(--success) 35%, transparent);
        border-radius: 999px;
        padding: 0.2rem 0.8rem;
        margin: 0.3rem 0;
    }
    .publish strong {
        color: var(--text);
    }
    /* Same weight as a live one: this publish HAPPENED, and dimming it
       would read as a lesser event rather than a removed app. Only the
       colour moves, from "there is something to open" to "there isn't". */
    .publish.removed {
        background: rgba(255, 255, 255, 0.04);
        border-color: var(--border);
    }
    .removed-note {
        color: var(--text-muted);
        font-style: italic;
    }
    .publish a {
        color: var(--success);
        text-decoration: none;
    }
    .publish a:hover {
        text-decoration: underline;
    }
    .publish .restore {
        background: none;
        border: 1px solid var(--border);
        color: var(--text-muted);
        border-radius: 999px;
        font-size: 0.66rem;
        padding: 0.02rem 0.45rem;
        cursor: pointer;
    }
    .publish .restore:hover,
    .publish .restore.armed {
        color: var(--text);
        border-color: var(--text-muted);
    }
    .error {
        color: var(--error);
        font-size: 0.8rem;
        background: color-mix(in srgb, var(--error) 12%, transparent);
        border: 1px solid color-mix(in srgb, var(--error) 40%, transparent);
        border-radius: 8px;
        padding: 0.45rem 0.7rem;
        margin: 0.3rem 0;
    }
    .working {
        cursor: default;
    }
</style>
