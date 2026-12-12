<script>
    // Shared by the author's preview and the rail, including apps
    // whose authoring session has been deleted.
    import AppRuns from './AppRuns.svelte'
    import PublishedPanel from './PublishedPanel.svelte'

    // `tick` is whatever else should force a reload — a manual reload,
    // and in a live session the runtime's version counter.
    let { app, tick = 0, onSwitch, onChanged } = $props()

    // The app's URL is stable by design, so the CURRENT VERSION has to
    // be in the cache-busting key: making an older version current
    // changes what the URL serves without changing the URL, and a
    // keyed iframe with an identical src would keep showing the old one.
    const src = $derived(`${app.url}?v=${app.current}-${tick}`)
</script>

{#key src}
    {#if !app.headless}
        <!-- allow-modals: agent apps use alert()/confirm() for error
             surfacing. Still NO allow-same-origin — the app stays an
             opaque origin, unable to reach the studio API. What makes the
             app's own assets load from an opaque origin is the CORS header
             the /apps mount adds (see cors_for_apps). allow="autoplay":
             sound may start only in a frame every frame above has granted
             it to, and a video player plays its narration one frame down. -->
        <iframe
            title="published app"
            {src}
            sandbox="allow-scripts allow-forms allow-modals"
            allow="autoplay"
        ></iframe>
    {/if}
    {#if app.has_schedules || app.scheduled || app.headless || app.schedules_enabled}
        <AppRuns {app} {onChanged} />
    {/if}
{/key}
<PublishedPanel {app} {onSwitch} {onChanged} />

<style>
    iframe {
        flex: 1;
        border: none;
        background: #fff;
        min-height: 0;
    }
</style>
