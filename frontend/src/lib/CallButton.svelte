<script>
    // Starts a voice call about the session in view, on the service and
    // voice last picked here (per browser). The studio's server holds the
    // services' keys: one it has no key for can't be picked.
    import { onMount } from 'svelte'

    import { call } from './call.svelte.js'
    import { SERVICES, servicesNow } from './call-services.js'
    import { voiceName } from './calls.js'
    import PhoneIcon from './PhoneIcon.svelte'

    /** @type {{ session: string | null, disabled?: boolean }} */
    let { session, disabled = false } = $props()

    /** @type {{ service: import('./calls.js').CallService, ready: boolean }[]} */
    let services = $state(SERVICES.map((service) => ({ service, ready: false })))
    let loaded = $state(false)
    let menu = $state(false)
    /** @type {HTMLElement | null} */
    let root = $state(null)

    // the menu closes on a click elsewhere, or Escape
    /** @param {MouseEvent} e */
    function outside(e) {
        if (menu && root && !root.contains(/** @type {Node} */ (e.target))) menu = false
    }
    /** @param {KeyboardEvent} e */
    function escape(e) {
        if (menu && e.key === 'Escape') menu = false
    }

    /** @returns {{ service: string, voice: string }} */
    function remembered() {
        try {
            const saved = JSON.parse(localStorage.getItem('nts.call') ?? 'null')
            if (saved && typeof saved.service === 'string' && typeof saved.voice === 'string') return saved
        } catch {
            // a choice that doesn't read is no choice: the default stands
        }
        return { service: SERVICES[0].id, voice: SERVICES[0].voices[0] }
    }
    let choice = $state(remembered())
    $effect(() => {
        try {
            localStorage.setItem('nts.call', JSON.stringify(choice))
        } catch {
            // the choice holds for this page only
        }
    })

    const picked = $derived(services.find((s) => s.service.id === choice.service) ?? services[0])
    // the picked service when the server can start calls on it, else the first it can
    const usable = $derived(picked.ready ? picked : services.find((s) => s.ready))
    const voice = $derived(
        usable && usable.service.voices.includes(choice.voice) ? choice.voice : usable?.service.voices[0] ?? '',
    )
    const why = $derived(
        !loaded
            ? 'Asking the studio which call services it has…'
            : usable === undefined
              ? 'No call service: set OPENAI_API_KEY (GPT-Live) or PHONIC_API_KEY (Phonic) where the studio runs, and restart it.'
              : disabled
                ? "A delegate's session takes no calls: its parent drives it."
                : `Call ${voiceName(voice)} on ${usable.service.label} about this session`,
    )

    onMount(async () => {
        services = await servicesNow()
        loaded = true
    })

    function start() {
        if (session === null || usable === undefined || disabled || call.active) return
        menu = false
        void call.start(session, { service: usable.service.id, voice })
    }

    /** @param {string} id */
    function pickService(id) {
        const service = services.find((s) => s.service.id === id)
        if (!service?.ready) return
        choice = { service: id, voice: service.service.voices[0] }
    }
</script>

<svelte:window onclick={outside} onkeydown={escape} />

<span class="call-button" bind:this={root}>
    <button
        class="chrome-btn start"
        title={call.active ? 'A call is on' : why}
        aria-label="start a voice call"
        disabled={call.active || usable === undefined || disabled || session === null}
        onclick={start}><PhoneIcon size={15} /></button
    >
    <button
        class="chrome-btn caret"
        class:on={menu}
        title="call service and voice"
        aria-label="call service and voice"
        aria-expanded={menu}
        onclick={() => (menu = !menu)}>▾</button
    >
    {#if menu}
        <div class="menu" role="dialog" aria-label="call service and voice">
            <div class="label">Service</div>
            {#each services as s (s.service.id)}
                <label class="service" class:off={!s.ready}>
                    <input
                        type="radio"
                        name="call-service"
                        checked={usable?.service.id === s.service.id}
                        disabled={!s.ready}
                        onchange={() => pickService(s.service.id)}
                    />
                    {s.service.label}
                    {#if !s.ready}<span class="hint">no key on the server</span>{/if}
                </label>
            {/each}
            {#if usable}
                <label class="label" for="call-voice">Voice</label>
                <select
                    id="call-voice"
                    value={voice}
                    onchange={(e) => (choice = { service: usable.service.id, voice: e.currentTarget.value })}
                >
                    {#each usable.service.voices as v (v)}
                        <option value={v}>{voiceName(v)}</option>
                    {/each}
                </select>
            {/if}
        </div>
    {/if}
</span>

<style>
    .call-button {
        position: relative;
        display: inline-flex;
        align-items: center;
    }
    .chrome-btn {
        display: inline-flex;
        align-items: center;
        background: none;
        border: none;
        color: var(--text-muted);
        font-size: 0.95rem;
        line-height: 1;
        padding: 0.3rem 0.45rem;
        border-radius: 6px;
        cursor: pointer;
    }
    .chrome-btn:hover:not(:disabled) {
        color: var(--text);
        background: var(--surface-hover);
    }
    .chrome-btn:disabled {
        opacity: 0.45;
        cursor: default;
    }
    .chrome-btn.on {
        color: var(--text);
    }
    .caret {
        font-size: 0.7rem;
        padding-left: 0.15rem;
    }
    .menu {
        position: absolute;
        top: calc(100% + 0.3rem);
        right: 0;
        z-index: 20;
        display: flex;
        flex-direction: column;
        gap: 0.35rem;
        min-width: 13rem;
        padding: 0.6rem 0.7rem;
        background: var(--surface);
        border: 1px solid var(--border);
        border-radius: 0.5rem;
        box-shadow: 0 6px 20px rgb(0 0 0 / 0.35);
        font-size: 0.8rem;
        color: var(--text);
    }
    .label {
        color: var(--text-muted);
        font-size: 0.7rem;
        margin-top: 0.15rem;
    }
    .service {
        display: flex;
        align-items: center;
        gap: 0.4rem;
        cursor: pointer;
    }
    .service.off {
        color: var(--text-muted);
        cursor: default;
    }
    .hint {
        font-size: 0.65rem;
        color: var(--text-muted);
    }
    select {
        background: var(--input-bg);
        color: var(--text);
        border: 1px solid var(--border);
        border-radius: 0.35rem;
        padding: 0.2rem 0.3rem;
        font: inherit;
    }
</style>
