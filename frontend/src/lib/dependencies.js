// What a session uses from others and what uses it, in words. The rows
// come from GET /api/sessions/{name}/dependencies.

const DEFAULT_TITLE = 'New session' // mirrors the server's fallback

/** The name a person knows a peer by. A hidden session nobody titled
 * goes by its slug, as it does in the rail. */
export const peerLabel = (row) =>
    row.session.startsWith('.') && row.title === DEFAULT_TITLE ? row.session : row.title

/** Whether a route can change its provider's data. It goes by the
 * method, so a GET that writes anyway is not caught. */
export const canWrite = (route) => !route.startsWith('GET ')

/** Is there anything to show, or anything that could not be read? */
export const hasConnections = (deps) =>
    !!deps &&
    [deps.uses, deps.used_by].some((side) => side.items.length > 0 || !side.complete)

/** ['a', 'b', 'c', 'd'] reads as "a, b and 2 others". */
function listed(names, shown = 3) {
    if (names.length === 1) return names[0]
    const most = names.length > shown ? shown - 1 : names.length - 1
    const rest = names.length - most
    return `${names.slice(0, most).join(', ')} and ${rest > 1 ? `${rest} others` : names.at(-1)}`
}

/** The peers and contributions among `rows`. Peers are told apart by
 * session, since two can share a title. */
function parties(rows) {
    const peers = new Map(rows.map((row) => [row.session, peerLabel(row)]))
    return { peers: [...peers.values()], names: [...new Set(rows.map((row) => row.name))] }
}

/** What deleting a session would do to the ones that use it, a line
 * each. Empty when nothing does and everything could be read. */
export function deleteWarnings({ used_by }) {
    const lines = []
    const services = parties(used_by.items.filter((row) => row.kind === 'service'))
    const libraries = parties(used_by.items.filter((row) => row.kind === 'library'))
    if (services.peers.length) {
        const verb = services.peers.length === 1 ? 'uses' : 'use'
        const noun = services.names.length === 1 ? 'service' : 'services'
        lines.push(`${listed(services.peers)} ${verb} this session's ${listed(services.names)} ${noun}.`)
    }
    if (libraries.peers.length) {
        const verb = libraries.peers.length === 1 ? 'keeps its copy' : 'keep their copies'
        lines.push(`${listed(libraries.peers)} ${verb} of ${listed(libraries.names)}, without updates.`)
    }
    if (!used_by.complete) lines.push("Some sessions couldn't be checked.")
    return lines
}
