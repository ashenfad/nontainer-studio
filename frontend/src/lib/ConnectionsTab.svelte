<script>
    // What this session uses from others and what uses it. The shell
    // fetches the rows, since they also decide whether this tab shows.
    import { canWrite, peerLabel } from './dependencies.js'

    let { deps, failed, onSwitch } = $props()
</script>

{#snippet side(title, rows, unread)}
    {#if rows.items.length || !rows.complete}
        <section>
            <h3>{title}</h3>
            {#each rows.items as row, i (i)}
                <article>
                    <div class="line">
                        {#if row.deleted}
                            <!-- no way in: opening a name that is gone
                                 would make a new session of it -->
                            <strong>{peerLabel(row)}</strong>
                        {:else}
                            <button type="button" title="open {peerLabel(row)}" onclick={() => onSwitch(row.session)}
                                >{peerLabel(row)}</button
                            >
                        {/if}
                        <span
                            >{row.name}
                            {row.kind}{row.version ? ` ${row.version}` : ''}</span
                        >
                        {#if row.deleted}<span class="mark">session deleted</span>{/if}
                    </div>
                    {#if row.routes.length}
                        <ul>
                            {#each row.routes as route (route)}
                                <li>
                                    <code>{route}</code>
                                    {#if canWrite(route) && !row.deleted}<span class="mark">can write</span>{/if}
                                </li>
                            {/each}
                        </ul>
                    {/if}
                </article>
            {/each}
            {#if !rows.complete}<p class="issue">{unread}</p>{/if}
        </section>
    {/if}
{/snippet}

<div class="connections">
    {#if failed}<p class="issue" role="status">Couldn't check connections.</p>{/if}
    {#if deps}
        {@render side('Uses', deps.uses, "Some of this session's connections couldn't be read.")}
        {@render side('Used by', deps.used_by, "Some sessions couldn't be checked.")}
    {:else if !failed}
        <p>Loading connections…</p>
    {/if}
</div>

<style>
    .connections {
        overflow: auto;
        padding: 0.4rem 0.65rem;
        color: var(--text-muted);
        font-size: 0.84rem;
    }
    h3 {
        margin: 0.6rem 0 0.1rem;
        font-family: inherit;
        font-size: 0.65rem;
        font-weight: 400;
        text-transform: uppercase;
        letter-spacing: 0.08em;
    }
    article {
        padding: 0.45rem 0;
        border-bottom: 1px solid var(--border);
    }
    .line {
        display: flex;
        align-items: baseline;
        flex-wrap: wrap;
        gap: 0.15rem 0.65rem;
    }
    button {
        padding: 0;
        border: 0;
        background: none;
        color: var(--text);
        font: inherit;
        font-weight: 600;
        text-align: start;
        cursor: pointer;
        overflow-wrap: anywhere;
    }
    strong {
        color: var(--text);
        overflow-wrap: anywhere;
    }
    button:hover {
        color: var(--accent);
        text-decoration: underline;
    }
    ul {
        margin: 0.25rem 0 0;
        padding: 0;
        list-style: none;
    }
    li {
        display: flex;
        align-items: baseline;
        gap: 0.5rem;
    }
    code {
        color: var(--text);
        overflow-wrap: anywhere;
    }
    .mark,
    .issue {
        color: var(--warning);
    }
    .mark {
        flex-shrink: 0;
        font-size: 0.7rem;
    }
    .issue {
        margin: 0.4rem 0;
    }
</style>
