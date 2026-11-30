/**
 * The studio's sessions as a call's bridge needs them
 * (`persona-bridge.js`): a message sent to one, and its turns as they
 * happen, read off its event feed.
 *
 * A session's feed is followed from the moment something listens, never
 * replayed: the call hears what happens while it is on. One feed per
 * session, shared by everything listening to it, and closed when the last
 * listener stops: a browser holds only a few connections per site open at
 * once, and every feed is one.
 */

import { api, followEvents } from './api.js'

/** How long a dropped feed waits before following again. */
export const RECONNECT_MS = 1_000

/**
 * Makes requests one after another, in the order they are made: each
 * once the one before has been answered, or has failed.
 *
 * @returns {<T>(request: () => Promise<T>) => Promise<T>}
 */
export function inOrder() {
    /** @type {Promise<unknown>} */
    let last = Promise.resolve()
    return (request) => {
        const made = last.then(request, request)
        last = made.then(
            () => {},
            () => {},
        )
        return made
    }
}

/**
 * A call's lease with the studio's server, which says a call is on and
 * about which session: what the call wants the server to hold, brought
 * about one request at a time. Each request reads what is wanted as it
 * is made, so one made late never puts a moved call back, or outlives
 * its call: a hang-up while a request is out is followed by the end.
 */
export class Lease {
    /** What the server should hold, or null once the call is over.
     *  @type {{ session: string, voice: string, service: string } | null} */
    want = null
    /** The session the server holds the lease on, as it last answered,
     *  or null. @type {string | null} */
    holds = null
    #inOrder = inOrder()
    #server

    /**
     * @param {{
     *   lease: (name: string, voice: string, service: string) => Promise<unknown>,
     *   end: (name: string) => Promise<unknown>,
     * }} server
     */
    constructor(server) {
        this.#server = server
    }

    /** Brings the server in line with `want`, once the requests before
     *  have been answered; rejects with the server's refusal. */
    sync() {
        return this.#inOrder(async () => {
            const want = this.want
            if (want === null) {
                const held = this.holds
                if (held === null) return
                this.holds = null
                await this.#server.end(held)
                return
            }
            await this.#server.lease(want.session, want.voice, want.service)
            this.holds = want.session
        })
    }
}

/**
 * What a session's feed says, as the call hears it.
 *
 * @typedef {(
 *   | { type: 'turn', happening: import('./persona-bridge.js').TurnHappening }
 *   | { type: 'rewound' }
 * )} Heard
 */

/**
 * Reads a session's events, in order, into what the call hears: its
 * turns (how each started, what it did, what its agent said for the
 * call, and how it ended), and a rewind (an edit or a restore cut the
 * transcript).
 */
export class TurnReader {
    #reply = ''
    #status = 'completed'
    /** @type {string | null} */
    #error = null

    /**
     * @param {Record<string, any>} event  one of the feed's events
     * @returns {Heard[]}
     */
    read(event) {
        /** @param {import('./persona-bridge.js').TurnHappening} happening */
        const turn = (happening) => [{ type: /** @type {const} */ ('turn'), happening }]
        switch (event.type) {
            case 'user':
            case 'wake':
                this.#begin()
                // a woken turn opens on its delegates' answers, not on words of the person's
                return turn({ type: 'started', prompt: event.type === 'user' ? String(event.text ?? '') : '' })
            case 'interject':
                return turn({
                    type: 'event',
                    event: { kind: 'Delivered', notes: [{ text: String(event.text ?? ''), kind: 'principal' }] },
                })
            case 'delegate':
                return turn({
                    type: 'event',
                    event: { kind: 'Delivered', notes: [{ text: String(event.text ?? ''), kind: 'mechanism' }] },
                })
            case 'text':
                this.#reply += event.delta ?? ''
                return turn({ type: 'event', event: { kind: 'TextDelta', text: String(event.delta ?? '') } })
            case 'tool_start':
                // the agent's last words are what it wrote after its last tool call
                this.#reply = ''
                return turn({
                    type: 'event',
                    event: {
                        kind: 'ToolStarted',
                        name: String(event.name ?? ''),
                        args: event.args !== null && typeof event.args === 'object' ? event.args : {},
                    },
                })
            case 'say':
                return turn({ type: 'said', text: String(event.text ?? '') })
            case 'notice':
                if (event.text === 'turn stopped') this.#status = 'cancelled'
                return []
            case 'error':
                this.#status = 'failed'
                this.#error = String(event.message ?? '')
                return []
            case 'done': {
                const ended = turn({ type: 'ended', status: this.#status, reply: this.#reply, error: this.#error })
                this.#begin()
                return ended
            }
            case 'truncate':
                return [{ type: 'rewound' }]
            default:
                return []
        }
    }

    #begin() {
        this.#reply = ''
        this.#status = 'completed'
        this.#error = null
    }
}

/**
 * Follows session `name`'s feed from now, handing each event to
 * `onEvent`, and following again from where it stopped when the feed
 * drops. Stopped by the returned function.
 *
 * @param {string} name
 * @param {(event: Record<string, any>) => void} onEvent
 * @param {{ follow?: typeof followEvents, ask?: typeof api, wait?: (ms: number) => Promise<void> }} [deps]
 * @returns {() => void}
 */
export function followFromNow(name, onEvent, { follow = followEvents, ask = api, wait = (ms) => new Promise((r) => setTimeout(r, ms)) } = {}) {
    const stop = new AbortController()
    void (async () => {
        /** @type {number | null} */
        let cursor = null
        while (!stop.signal.aborted) {
            try {
                // where the feed stands now: what came before isn't the call's
                cursor ??= (await ask(`/api/sessions/${encodeURIComponent(name)}/events?wait=0&since=${Number.MAX_SAFE_INTEGER}`)).next
                await follow(
                    name,
                    cursor,
                    (event) => {
                        if (typeof event.cursor === 'number') cursor = event.cursor + 1
                        onEvent(event)
                    },
                    stop.signal,
                )
            } catch (e) {
                if (stop.signal.aborted) return
                console.warn(`the call lost ${name}'s feed:`, e)
            }
            if (!stop.signal.aborted) await wait(RECONNECT_MS)
        }
    })()
    return () => stop.abort()
}

/**
 * A session as the call needs it: the bridge's `BridgeSession`, and a
 * rewind heard.
 *
 * @typedef {import('./persona-bridge.js').BridgeSession & {
 *   watchRewinds: (watcher: () => void) => () => void,
 * }} CallSession
 */

/**
 * The call's sessions, by name: one each, its feed shared.
 *
 * @param {object} deps
 * @param {(name: string) => string | undefined} deps.titleOf  a session's title, as the rail has it
 * @param {(name: string, message: string) => Promise<unknown>} [deps.send]  a message to a session
 * @param {(name: string, onEvent: (event: Record<string, any>) => void) => () => void} [deps.follow]
 */
export function callSessions({
    titleOf,
    send = (name, message) => api(`/api/sessions/${encodeURIComponent(name)}/chat`, { message }),
    follow = followFromNow,
}) {
    /** @type {Map<string, CallSession>} */
    const sessions = new Map()

    /** @param {string} name @returns {CallSession} */
    function make(name) {
        /** @type {Set<(happening: import('./persona-bridge.js').TurnHappening) => void>} */
        const turns = new Set()
        /** @type {Set<() => void>} */
        const rewinds = new Set()
        /** @type {(() => void) | null} */
        let stop = null
        let reader = new TurnReader()

        const listening = () => {
            if (stop === null && turns.size + rewinds.size > 0) {
                reader = new TurnReader()
                stop = follow(name, (event) => {
                    for (const heard of reader.read(event)) {
                        if (heard.type === 'rewound') for (const fn of [...rewinds]) fn()
                        else for (const fn of [...turns]) fn(heard.happening)
                    }
                })
            } else if (stop !== null && turns.size + rewinds.size === 0) {
                stop()
                stop = null
            }
        }

        /**
         * @template T
         * @param {Set<T>} set @param {T} fn
         */
        const subscribe = (set, fn) => {
            set.add(fn)
            listening()
            return () => {
                set.delete(fn)
                listening()
            }
        }

        return {
            name,
            get title() {
                return titleOf(name) ?? ''
            },
            async say(text) {
                await send(name, text)
            },
            watchTurns: (watcher) => subscribe(turns, watcher),
            watchRewinds: (watcher) => subscribe(rewinds, watcher),
        }
    }

    /** @param {string} name */
    return (name) => {
        let session = sessions.get(name)
        if (session === undefined) {
            session = make(name)
            sessions.set(name, session)
        }
        return session
    }
}
