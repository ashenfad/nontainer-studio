/**
 * A call with a voice, one at a time for the whole page, about one
 * session: the one it was started in, or moved to. What the voice hands
 * off goes there (`persona-bridge.js`). While the person looks at another
 * session the call holds: their microphone is muted, the voice is told,
 * and it still tells that session's news; back in it, the call goes on. A
 * call on hold waits as long as its session has work going on (a hand-off
 * still open, a turn running); once all has been quiet on hold for a
 * while, it ends.
 *
 * Each call is a channel (`calls.js`) on the service the person picked
 * (`call-services.js`): this file knows no service's own terms. The
 * voice plays in an audio element the page keeps while the call runs,
 * wherever the person looks. The voice never speaks first, so once it is
 * ready the call asks it to open.
 *
 * The studio's server is told the call is on (a lease, renewed while the
 * call lasts and moved with it), which is what gives the session's agent
 * its `say` tool and tells it about the call. Nothing about a call is
 * kept: the page holds its transcript until it is dismissed, and the
 * last call's end goes into the next call's recap.
 *
 * A call starts fast: the session's recap (made by the server) is asked
 * for while it connects. If it has come when the voice is ready, the
 * voice opens with it; if not, the voice opens saying it is catching up,
 * told the recap is on its way, and is given it when it comes (asked to
 * tell it, unless the person has started talking). A call moved to
 * another session is given that session's recap the same way.
 *
 * An edit or a restore in the call's session rewinds it: what the voice
 * heard of the session no longer holds, so the call starts over, with a
 * fresh recap.
 */

import { api } from './api.js'
import { Lease, callSessions } from './call-sessions.js'
import { serviceOf } from './call-services.js'
import { PersonaBridge, REPLY_WAIT } from './persona-bridge.js'
import { applyEvent, withNote } from './persona-transcript.js'
import { rail } from './runtime.svelte.js'

/** What the voice is asked to open with: in a new session; with the
 *  session's recap in hand; or while the recap is still on its way. */
export const GREETINGS = {
    fresh: "Greet the person in one short sentence and ask what they'd like to build.",
    recap: "Greet the person, tell them in a sentence or two where this session stands, from the recap you were given, and ask what they'd like to do next.",
    catchingUp: "Greet the person in one short sentence, and say you're catching up on where this session left off.",
}
/** What the voice is told while the recap is on its way. */
export const RECAP_COMING = "A recap of this session is on its way from the studio: it comes as a note, as the builder's news does."
/** What it is asked once the recap has come, if the person hasn't spoken meanwhile. */
export const RECAP_READY = "Tell the person in a sentence or two where this session stands, from the recap you were just given, and ask what they'd like to do next."
/** The same, for a new session (a call moved to one). */
export const RECAP_FRESH = "Tell the person this session is new, and ask what they'd like to build in it."
/** What it is asked if the recap couldn't be made. */
export const RECAP_MISSING = "The recap couldn't be made: tell the person you couldn't catch up on this session, and ask what they'd like to work on."
/** What the voice is told when the person leaves the call's session. */
export const STEPPED_AWAY =
    "The person stepped away to another session in the studio: they can hear you, but you can't hear them. Keep anything you say short, and ask nothing until they're back."
/** What the voice is told when they come back. */
export const BACK = 'The person is back on the call.'
/** @param {string} title */
export const MOVED = (title) =>
    `The person moved the call to another session, "${title}": what they ask from now on goes there. A request still open in the session before is told by its name when it's done.`
/** What the person is told when a rewind starts the call over. */
export const REWOUND = 'The session was rewound, so the call started over.'

/** How often a call on hold looks whether it has waited long enough. */
export const HOLD_CHECK_MS = 30_000
/** How long a call may wait on hold, all quiet. */
export const HOLD_FOR_MS = 15 * 60_000
/** How often the studio's server is told the call is still on: well
 *  inside its lease, so one late renewal doesn't end it. */
export const LEASE_EVERY_MS = 20_000

/**
 * @typedef {"idle" | "connecting" | "preparing" | "live" | "ending"} Phase
 * @typedef {import("./calls.js").Channel} Channel
 * @typedef {import("./calls.js").ChannelEvent} ChannelEvent
 * @typedef {{ service: string, voice: string }} Choice  the service and voice a call is made on
 * @typedef {{ fresh: boolean, text: string }} Recap
 * @typedef {{ who: "you" | "persona", text: string }} SaidLine
 */

/** The studio's server's side of a call. */
const server = {
    /** @param {string} name @param {string} voice @param {string} service */
    lease: (name, voice, service) => api(`/api/sessions/${encodeURIComponent(name)}/call`, { voice, service }),
    /** @param {string} name */
    end: (name) => api(`/api/sessions/${encodeURIComponent(name)}/call`, undefined, 'DELETE'),
    /** @param {string} name @param {SaidLine[]} lines @returns {Promise<Recap>} */
    recap: (name, lines) => api(`/api/sessions/${encodeURIComponent(name)}/recap`, { lines }),
    /** @param {string} name */
    busy: async (name) => (await api(`/api/sessions/${encodeURIComponent(name)}`)).busy === true,
}

export class Call {
    /** @type {Phase} */
    phase = $state('idle')
    /** The call's session, by name: where it was started or moved to,
     *  and where its hand-offs go. Kept after the call ends, with its
     *  transcript, until dismissed. @type {string | null} */
    session = $state(null)
    /** The person is looking at another session: the call waits, their
     *  microphone muted. */
    held = $state(false)
    /** The person hung up: the call's band is gone at once, though the
     *  call may still be finishing. */
    closed = $state(false)
    /** @type {import("./persona-transcript.js").Line[]} */
    lines = $state([])
    /** Why the last call couldn't start, or null. @type {string | null} */
    failure = $state(null)
    /** Why the last call ended, or null while one runs. @type {string | null} */
    ended = $state(null)
    /** Something worth knowing about the call in progress, or null. @type {string | null} */
    note = $state(null)
    personaSpeaking = $state(false)
    youSpeaking = $state(false)
    muted = $state(false)
    /** Seconds left when the call is capped, as last told. @type {number | null} */
    secondsLeft = $state(null)
    /** The call's voice, by name: its own for this call, which the next
     *  may not share. Kept with the transcript after the call. */
    name = $state('')

    /** The call in progress, until it is over. @type {Channel | null} */
    #channel = null
    /** The call started last, over or not. @type {Channel | null} */
    #latest = null
    /** The call last hung up on. @type {Channel | null} */
    #hungUp = null
    /** @type {HTMLAudioElement | null} */
    #audio = null
    /** The call in progress's bridge to the studio. @type {PersonaBridge | null} */
    #bridge = null
    /** The service and voice of the call in progress. @type {Choice | null} */
    #choice = null
    /** The service and voice of the last call, over or not: what Call
     *  again calls on. @type {Choice | null} */
    #lastChoice = null
    /** The session the person is looking at, by name. @type {string | null} */
    #looking = null
    /** The hold muted the microphone, so coming back unmutes it. */
    #holdMuted = false
    /** When the call on hold was last seen with work going on in its
     *  session, or the hold began: it ends once quiet this long. */
    #quietSince = 0
    /** @type {ReturnType<typeof setInterval> | null} */
    #holdTimer = null
    /** @type {ReturnType<typeof setInterval> | null} */
    #leaseTimer = null
    /** The call's lease with the studio's server. @type {Lease} */
    #lease
    /** Stops hearing of rewinds in the call's session. @type {(() => void) | null} */
    #stopRewinds = null
    /** The recap of the call's session, once it has come. @type {Recap | null} */
    #recap = null
    /** The voice has been asked to open. */
    #greeted = false
    /** Counts the recaps asked for: one asked before another is stale. */
    #asks = 0
    /** How many times the person had spoken when the recap was awaited:
     *  one who has spoken since isn't interrupted with it. */
    #heardBefore = 0
    /** What was said on the last call, and about which session: the
     *  next call about it reads its end in the recap. @type {{ session: string, lines: SaidLine[] } | null} */
    #previous = null
    #open
    #find
    #brief
    #server
    #holdFor
    #replyWait

    /**
     * @param {object} [deps]
     * @param {(choice: Choice) => Channel} [deps.open]  a channel for one call
     * @param {(name: string) => import("./call-sessions.js").CallSession} [deps.find]  a session, by name
     * @param {(name: string, lines: SaidLine[]) => Promise<Recap | null>} [deps.brief]  a session's recap, by name, with the end of the last call about it
     * @param {typeof server} [deps.studio]  the studio's server's side of a call
     * @param {() => number} [deps.holdFor]  how long a call may wait on hold, all quiet, in ms
     * @param {{ startMs: number, maxMs: number }} [deps.replyWait]  how long a hand-off waits for the voice's reply to it (`persona-bridge.js`)
     */
    constructor({
        open = (choice) => serviceOf(choice.service).open({ voice: choice.voice }),
        find = callSessions({ titleOf: (name) => rail.sessions.find((s) => s.name === name)?.title }),
        brief = (name, lines) => server.recap(name, lines),
        studio = server,
        holdFor = () => HOLD_FOR_MS,
        replyWait = REPLY_WAIT,
    } = {}) {
        this.#open = open
        this.#find = find
        this.#brief = brief
        this.#server = studio
        this.#lease = new Lease(studio)
        this.#holdFor = holdFor
        this.#replyWait = replyWait
    }

    /** Whether a call is starting, running or ending. */
    get active() {
        return this.phase !== 'idle'
    }

    /** How many hand-offs await their answers. */
    get pending() {
        return this.#bridge?.open.length ?? 0
    }

    /** The call's audio both ways, for showing who is speaking; null when
     *  its channel doesn't offer it. */
    streams() {
        return this.#channel?.streams?.() ?? null
    }

    /**
     * Starts a call about session `session`, from a click: browsers play
     * audio only after one.
     *
     * @param {string} session
     * @param {Choice} choice
     * @param {{ why?: string, fresh?: boolean }} [options]  `why`, a note shown as it starts; `fresh`, its recap reads no earlier call
     */
    async start(session, choice, { why, fresh = false } = {}) {
        if (this.active) return
        this.phase = 'connecting'
        this.session = session
        this.held = false
        this.lines = []
        this.failure = null
        this.ended = null
        this.note = why ?? null
        this.muted = false
        this.secondsLeft = null
        const channel = this.#open(choice)
        this.#channel = channel
        this.#latest = channel
        this.#choice = choice
        this.#lastChoice = choice
        this.name = channel.name
        // the page's audio element plays this call, as it did the last
        this.#showTracks()
        const bridge = new PersonaBridge({
            channel: {
                // what the voice is told is kept in the transcript too
                note: (kind, text, handOff) => {
                    this.lines = withNote(this.lines, kind, text)
                    return channel.note(kind, text, handOff)
                },
            },
            current: () => (this.session === null ? null : this.#find(this.session)),
            home: () => this.session,
            replyWait: this.#replyWait,
        })
        this.#bridge = bridge
        // the server's half first: a session it won't call about (a
        // delegate's) refuses here, before the microphone is asked for
        this.#lease.want = { session, voice: channel.name, service: choice.service }
        try {
            await this.#lease.sync()
        } catch (error) {
            // hung up while it was asked: that call is over already
            if (this.#channel !== channel) return
            this.#lease.want = null
            this.failure = `The studio couldn't start a call here: ${error instanceof Error ? error.message : error}`
            this.#over({ keep: false })
            return
        }
        // hung up while it was asked: its end follows it, in turn
        if (this.#channel !== channel) return
        this.#leaseTimer = setInterval(() => this.#renew(), LEASE_EVERY_MS)
        // the recap is made while the call connects: its token and joining take seconds
        this.#recap = null
        this.#greeted = false
        const previous = !fresh && this.#previous?.session === session ? this.#previous.lines : []
        void this.#prepare(session, channel, previous)
        this.#attend(session, bridge)
        // subscribed before connect(), to see the call's first events
        channel.listen((event) => {
            if (this.#channel !== channel) return
            this.lines = applyEvent(this.lines, event)
            bridge.event(event)
            this.#changed(event)
        })
        try {
            await channel.connect()
        } catch (error) {
            // a connect the person hung up on failed as it should: nothing to tell
            if (this.#latest !== channel || this.#hungUp === channel) return
            this.failure = channel.explain(error)
            // the failure says it; an end the channel reported on the way would say it twice
            this.ended = null
            this.#over({ keep: false })
        }
    }

    /**
     * Ends the call in progress. The person's own hang-up (no `why`)
     * closes the call's band too; an end the studio makes keeps it,
     * saying why.
     *
     * @param {string} [why]  what the person is told
     */
    async hangUp(why) {
        const channel = this.#channel
        if (channel === null) return
        this.phase = 'ending'
        this.ended = why ?? 'You hung up.'
        this.#hungUp = channel
        if (why === undefined) this.closed = true
        try {
            await channel.disconnect()
        } finally {
            if (this.#channel === channel) this.#over()
        }
    }

    /** Whether the last call can be made again: it is over, and its
     *  session is known. */
    get canCallAgain() {
        return !this.active && this.session !== null && this.#lastChoice !== null
    }

    /** Calls again about the last call's session, on its service and
     *  voice, from a click. */
    again() {
        const choice = this.#lastChoice
        if (this.canCallAgain && this.session !== null && choice !== null) void this.start(this.session, choice)
    }

    /** Mutes the microphone, or unmutes it. */
    async toggleMute() {
        const channel = this.#channel
        if (channel === null || this.phase !== 'live') return
        this.muted = await channel.setMuted(!this.muted)
        // the person's own choice now: coming back from a hold leaves it
        this.#holdMuted = false
    }

    /**
     * The person is looking at session `name` (null for none): away from
     * the call's session the call holds, and back in it, goes on.
     *
     * @param {string | null} name
     */
    looking(name) {
        this.#looking = name
        void this.#applyHold()
    }

    /**
     * Moves the call to session `name`: what the person asks from now on
     * goes there, and the voice is told.
     *
     * @param {string} name
     */
    async move(name) {
        const channel = this.#channel
        const choice = this.#choice
        const before = this.#lease.want
        if (channel === null || choice === null || before === null || name === this.session) return
        this.#lease.want = { ...before, session: name }
        try {
            await this.#lease.sync()
        } catch (error) {
            // a lease refused leaves the server's where it was
            if (this.#channel === channel && this.#lease.want?.session === name) this.#lease.want = before
            this.note = `The call couldn't move there: ${error instanceof Error ? error.message : error}`
            return
        }
        if (this.#channel !== channel) return
        this.session = name
        this.note = null
        if (this.#bridge !== null) this.#attend(name, this.#bridge)
        // a recap of the session before, still on its way, is stale now
        this.#asks += 1
        this.#recap = null
        const title = this.#find(name).title || 'a new session'
        // told it moved, then where the new session stands
        this.#bridge?.context(MOVED(title))
        this.#heardBefore = this.#heard()
        void this.#prepare(name, channel, [])
        await this.#applyHold({ tell: false })
    }

    /** The transcript of the last call, cleared away. */
    dismiss() {
        if (this.active) return
        this.lines = []
        this.failure = null
        this.ended = null
        this.note = null
        this.session = null
    }

    /**
     * Plays the voice in `audio` until the returned function is called:
     * an element kept while the call runs, wherever the person looks.
     *
     * @param {HTMLAudioElement} audio
     * @returns {() => void}
     */
    attachAudio(audio) {
        this.#audio = audio
        this.#showTracks()
        return () => {
            if (this.#audio !== audio) return
            this.#audio = null
            this.#showTracks()
        }
    }

    #showTracks() {
        this.#channel?.show({ video: null, audio: this.#audio })
    }

    /** Tells the studio's server the call is still on. */
    #renew() {
        if (this.#lease.want === null) return
        this.#lease.sync().catch((e) => console.warn("couldn't renew the call with the studio:", e))
    }


    /**
     * Holds the call while the person looks at another session, and goes
     * on when they're back; the voice is told either way, unless `tell`
     * is false (a move says so itself).
     *
     * @param {{ tell?: boolean }} [options]
     */
    async #applyHold({ tell = true } = {}) {
        const channel = this.#channel
        if (channel === null || this.phase !== 'live') return
        const away = this.#looking !== this.session
        if (away && !this.held) {
            this.held = true
            this.#quietSince = Date.now()
            this.#holdTimer ??= setInterval(() => this.#holdTooLong(), HOLD_CHECK_MS)
            if (tell) this.#bridge?.context(STEPPED_AWAY)
            if (!this.muted) {
                this.#holdMuted = true
                this.muted = await channel.setMuted(true)
            }
        } else if (!away && this.held) {
            this.held = false
            this.#stopHoldTimer()
            if (tell) this.#bridge?.context(BACK)
            if (this.#holdMuted) {
                this.#holdMuted = false
                this.muted = await channel.setMuted(false)
            }
        }
    }

    /**
     * Has the bridge follow session `name`, the call's: the turns it runs
     * that no hand-off started are told too, and a rewind of it starts the
     * call over.
     *
     * @param {string} name
     * @param {PersonaBridge} bridge
     */
    #attend(name, bridge) {
        const session = this.#find(name)
        bridge.attend(session)
        this.#stopRewinds?.()
        this.#stopRewinds = session.watchRewinds(() => void this.#rewound(name))
    }

    /**
     * Session `name` was rewound (an edit or a restore): the call about
     * it starts over, on the same service and voice, with a fresh recap.
     *
     * @param {string} name
     */
    async #rewound(name) {
        const choice = this.#choice
        if (this.#channel === null || choice === null || this.session !== name) return
        await this.hangUp(REWOUND)
        // the new call holds as the old one did if the person looks elsewhere
        await this.start(name, choice, { why: REWOUND, fresh: true })
    }

    /** How many times the person has spoken on the call. */
    #heard() {
        return this.lines.filter((line) => line.who === 'you').length
    }

    /**
     * Asks for the recap of session `name` for the call on `channel`:
     * told with the greeting if it comes first, else as soon as it comes.
     *
     * @param {string} name
     * @param {Channel} channel
     * @param {SaidLine[]} previous  the end of the last call about it
     */
    async #prepare(name, channel, previous) {
        const ask = ++this.#asks
        const recap = await this.#brief(name, previous).catch(() => null)
        // a call over, or moved since: another recap is its
        if (this.#channel !== channel || ask !== this.#asks) return
        if (!this.#greeted) {
            this.#recap = recap
            return
        }
        if (recap === null) {
            this.#bridge?.instruct(RECAP_MISSING)
            return
        }
        this.#bridge?.context(recap.text)
        // one who has started talking isn't interrupted with it: it's there when it's useful
        if (this.#heard() === this.#heardBefore) this.#bridge?.instruct(recap.fresh ? RECAP_FRESH : RECAP_READY)
    }

    /** Asks the voice to open: with the recap, if it has come, or saying
     *  it is catching up, told the recap is on its way. */
    #greet() {
        const channel = this.#channel
        if (channel === null || this.#greeted) return
        this.#greeted = true
        const recap = this.#recap
        let greeting = GREETINGS.catchingUp
        if (recap === null) {
            this.#heardBefore = this.#heard()
            this.#bridge?.context(RECAP_COMING)
        } else {
            this.#bridge?.context(recap.text)
            greeting = recap.fresh ? GREETINGS.fresh : GREETINGS.recap
        }
        void channel.respond(greeting).catch(() => {})
    }

    /**
     * A call on hold that has been quiet long enough ends. Work in its
     * session (a hand-off still open, or a turn running) keeps it, and
     * quiet is counted from when the work was last seen, so the news of
     * work that ends is told before the call does.
     */
    async #holdTooLong() {
        if (!this.held) return
        const name = this.session
        const busy = (this.#bridge?.open.length ?? 0) > 0 || (name !== null && (await this.#server.busy(name).catch(() => false)))
        // back, moved or over while it looked
        if (!this.held || this.session !== name) return
        if (busy) {
            this.#quietSince = Date.now()
            return
        }
        const holdFor = this.#holdFor()
        if (Date.now() - this.#quietSince < holdFor) return
        const minutes = Math.round(holdFor / 60_000)
        void this.hangUp(`The call ended after ${minutes} quiet minute${minutes === 1 ? '' : 's'} on hold.`)
    }

    #stopHoldTimer() {
        if (this.#holdTimer !== null) clearInterval(this.#holdTimer)
        this.#holdTimer = null
    }

    /** @param {ChannelEvent} event */
    #changed(event) {
        switch (event.type) {
            case 'queued':
                this.note = 'The service is busy: trying again.'
                break
            case 'connected':
                this.note = null
                break
            case 'closed':
                this.#over()
                break
            case 'preparing':
                this.phase = 'preparing'
                break
            case 'ready':
                this.phase = 'live'
                this.#greet()
                // the person may have looked away while it connected
                void this.#applyHold()
                break
            case 'speaking':
                if (event.who === 'persona') this.personaSpeaking = event.speaking
                else this.youSpeaking = event.speaking
                break
            case 'time-left':
                this.secondsLeft = event.seconds
                break
            case 'slow':
                this.note = 'Still connecting: a VPN or a privacy extension can block calls.'
                break
            case 'mic-silent':
                // a muted microphone is silent by choice
                this.note = event.silent && !this.muted ? 'Your microphone is on, but no sound from it reaches the call.' : null
                break
            case 'network':
                this.note = event.quality === 'good' ? null : event.quality === 'poor' ? 'The connection is poor.' : 'The connection dropped.'
                break
            case 'ended':
                if (this.ended === null) this.ended = event.why
                break
        }
    }

    /**
     * The call is over, however it ended. `keep` false: it never started,
     * and leaves nothing for the next call's recap.
     *
     * @param {{ keep?: boolean }} [options]
     */
    #over({ keep = true } = {}) {
        const name = this.session
        this.#channel = null
        this.#choice = null
        // hand-offs still open go unanswered: the turns they started go on
        this.#bridge?.close()
        this.#bridge = null
        this.#stopRewinds?.()
        this.#stopRewinds = null
        this.#stopHoldTimer()
        if (this.#leaseTimer !== null) clearInterval(this.#leaseTimer)
        this.#leaseTimer = null
        this.#lease.want = null
        this.#lease.sync().catch((e) => console.warn("couldn't tell the studio the call ended:", e))
        this.#holdMuted = false
        this.held = false
        this.phase = 'idle'
        this.personaSpeaking = false
        this.youSpeaking = false
        this.lines = applyEvent(this.lines, { type: 'closed' })
        if (keep && name !== null) {
            /** @type {SaidLine[]} */
            const said = []
            for (const line of this.lines) if (line.who === 'you' || line.who === 'persona') said.push({ who: line.who, text: line.text })
            if (said.length > 0) this.#previous = { session: name, lines: said }
        }
        // what's shown goes with the band
        if (this.closed) {
            this.closed = false
            this.dismiss()
        }
    }
}

/** The page's call. */
export const call = new Call()
