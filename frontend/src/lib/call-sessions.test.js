// What a call hears of the studio's sessions, and how it reaches the
// studio's server: `npm test` in frontend/.
import assert from 'node:assert/strict'
import { test } from 'node:test'

import { Lease, TurnReader, callSessions, followFromNow, inOrder } from './call-sessions.js'
import { refusal, startSession } from './live-channel.js'
import { mintPhonicToken, phonicRefusal } from './phonic-service.js'
import { SERVICES, serviceOf, servicesNow } from './call-services.js'

/** @param {Record<string, any>[]} events */
function heard(events) {
    const reader = new TurnReader()
    return events.flatMap((event) => reader.read(event))
}

test("a turn is read as it started, what it did, and how it ended", () => {
    assert.deepEqual(
        heard([
            { type: 'user', text: 'make a chart' },
            { type: 'text', delta: 'Looking. ' },
            { type: 'tool_start', name: 'file_write', args: { path: 'app/index.html' } },
            { type: 'tool_end', name: 'file_write' },
            { type: 'text', delta: 'Made ' },
            { type: 'text', delta: 'the chart.' },
            { type: 'done', run_id: 'r1' },
        ]).map((h) => h.type === 'turn' && h.happening),
        [
            { type: 'started', prompt: 'make a chart' },
            { type: 'event', event: { kind: 'TextDelta', text: 'Looking. ' } },
            { type: 'event', event: { kind: 'ToolStarted', name: 'file_write', args: { path: 'app/index.html' } } },
            { type: 'event', event: { kind: 'TextDelta', text: 'Made ' } },
            { type: 'event', event: { kind: 'TextDelta', text: 'the chart.' } },
            // the reply is what it wrote after its last tool call
            { type: 'ended', status: 'completed', reply: 'Made the chart.', error: null },
        ],
    )
})

test("a stopped or failed turn ends saying so, and the next starts afresh", () => {
    const ends = heard([
        { type: 'user', text: 'a' },
        { type: 'notice', text: 'turn stopped' },
        { type: 'done' },
        { type: 'wake' },
        { type: 'error', message: 'provider overloaded' },
        { type: 'done' },
        { type: 'user', text: 'b' },
        { type: 'done' },
    ]).filter((h) => h.type === 'turn' && h.happening.type !== 'started')
    assert.deepEqual(
        ends.map((h) => h.type === 'turn' && h.happening),
        [
            { type: 'ended', status: 'cancelled', reply: '', error: null },
            { type: 'ended', status: 'failed', reply: '', error: 'provider overloaded' },
            { type: 'ended', status: 'completed', reply: '', error: null },
        ],
    )
})

test("a woken turn opens on no words of the person's", () => {
    assert.deepEqual(heard([{ type: 'wake', head: 'h' }]), [
        { type: 'turn', happening: { type: 'started', prompt: '' } },
    ])
})

test("notes delivered mid-turn, the agent's say, and a rewind are heard", () => {
    assert.deepEqual(
        heard([
            { type: 'interject', id: 'n1', text: 'and make it blue' },
            { type: 'delegate', name: 's.scout', text: 'found it' },
            { type: 'say', text: 'Done, the chart is up.' },
            { type: 'truncate', to: 4 },
            { type: 'usage', input_tokens: 10 },
        ]),
        [
            { type: 'turn', happening: { type: 'event', event: { kind: 'Delivered', notes: [{ text: 'and make it blue', kind: 'principal' }] } } },
            { type: 'turn', happening: { type: 'event', event: { kind: 'Delivered', notes: [{ text: 'found it', kind: 'mechanism' }] } } },
            { type: 'turn', happening: { type: 'said', text: 'Done, the chart is up.' } },
            { type: 'rewound' },
        ],
    )
})

test("a session's feed is followed from now, and again from where it dropped", async () => {
    const asked = []
    const followed = []
    let drops = 1
    const stop = followFromNow('s1', (event) => followed.push(event.type), {
        ask: async (path) => {
            asked.push(path)
            return { next: 7 }
        },
        follow: async (name, since, onEvent) => {
            followed.push(`from ${since}`)
            onEvent({ type: 'user', cursor: since })
            if (drops-- > 0) throw new Error('dropped')
            await new Promise(() => {})
        },
        wait: async () => {},
    })
    await new Promise((r) => setImmediate(r))
    stop()
    // asked once where the feed stands; followed on past the event it had
    assert.equal(asked.length, 1)
    assert.match(asked[0], /^\/api\/sessions\/s1\/events\?wait=0&since=/)
    assert.deepEqual(followed, ['from 7', 'user', 'from 8', 'user'])
})

test("a session's feed is one, shared, and closed with its last listener", () => {
    const follows = []
    const sessions = callSessions({
        titleOf: (name) => (name === 's1' ? 'Charts' : undefined),
        send: async () => {},
        follow: (name, onEvent) => {
            const entry = { name, onEvent, stopped: false }
            follows.push(entry)
            return () => (entry.stopped = true)
        },
    })
    const s1 = sessions('s1')
    assert.equal(sessions('s1'), s1)
    assert.equal(s1.title, 'Charts')
    const turns = []
    let rewinds = 0
    const stopTurns = s1.watchTurns((h) => turns.push(h.type))
    const stopRewinds = s1.watchRewinds(() => rewinds++)
    assert.equal(follows.length, 1)
    follows[0].onEvent({ type: 'user', text: 'hi' })
    follows[0].onEvent({ type: 'truncate', to: 0 })
    assert.deepEqual(turns, ['started'])
    assert.equal(rewinds, 1)
    stopTurns()
    assert.equal(follows[0].stopped, false)
    stopRewinds()
    assert.equal(follows[0].stopped, true)
})

test("a hand-off is a message to the session", async () => {
    const sent = []
    const sessions = callSessions({ titleOf: () => undefined, send: async (name, message) => void sent.push([name, message]), follow: () => () => {} })
    await sessions('s1').say('[via: voice call]\nPerson: hi')
    assert.deepEqual(sent, [['s1', '[via: voice call]\nPerson: hi']])
})

/** A fetch that answers `status` with `body`, keeping what it was sent. */
function answering(status, body) {
    const calls = []
    const fetch = async (url, init) => {
        calls.push({ url, init })
        return { ok: status < 400, status, json: async () => body }
    }
    return { fetch, calls }
}

test("a GPT-Live call starts through the studio's server, with no key in the page", async () => {
    const { fetch, calls } = answering(200, { session: { id: 'sess_1' }, transport: { sdp: 'answer' } })
    assert.deepEqual(await startSession({ model: 'm' }, 'offer', fetch), { id: 'sess_1', answer: 'answer' })
    assert.equal(calls[0].url, '/api/calls/live')
    assert.deepEqual(JSON.parse(calls[0].init.body), { session: { model: 'm' }, sdp: 'offer' })
    assert.equal(JSON.stringify(calls[0].init.headers).toLowerCase().includes('authorization'), false)
})

test("the studio's refusals and OpenAI's are told apart", async () => {
    assert.match(refusal(503, { error: { code: 'no_key', message: 'x' } }), /OPENAI_API_KEY/)
    assert.match(refusal(429, { error: { code: 'too_many' }, retry_after_seconds: 12 }), /try again in 12s/)
    assert.match(refusal(403, { error: 'calls are the studio page\'s own' }), /its own page/)
    assert.match(refusal(403, { error: { code: null, message: 'no access' } }), /can't use GPT-Live: no access/)
    assert.match(refusal(401, { error: { message: 'bad key' } }), /refused the studio's key/)
    const { fetch } = answering(503, { error: { code: 'no_key' } })
    await assert.rejects(startSession({}, 'offer', fetch), /OPENAI_API_KEY/)
})

test("a Phonic token is minted by the studio's server", async () => {
    const { fetch, calls } = answering(200, { token: 'tok', expires_at: 1 })
    assert.equal(await mintPhonicToken(fetch), 'tok')
    assert.equal(calls[0].url, '/api/calls/phonic/token')
    assert.equal(calls[0].init.method, 'POST')
    const refused = answering(503, { error: 'no_key' })
    await assert.rejects(mintPhonicToken(refused.fetch), /PHONIC_API_KEY/)
    assert.match(phonicRefusal(502, { error: 'refused', status: 401, phonic: { error: { message: 'bad key' } } }), /refused the studio's key \(401\): bad key/)
    assert.match(phonicRefusal(429, { error: 'too_many', retry_after_seconds: 30 }), /try again in 30s/)
})

test("the services are the server's names for them, ready as it says", async () => {
    assert.deepEqual(SERVICES.map((s) => s.id), ['live', 'phonic'])
    assert.equal(serviceOf('phonic').id, 'phonic')
    assert.equal(serviceOf('unknown').id, 'live')
    const now = await servicesNow(async () => ({ services: [{ id: 'live', ready: false }, { id: 'phonic', ready: true }] }))
    assert.deepEqual(now.map((s) => [s.service.id, s.ready]), [['live', false], ['phonic', true]])
    const down = await servicesNow(async () => {
        throw new Error('down')
    })
    assert.deepEqual(down.map((s) => s.ready), [false, false])
})

test("requests made in order are answered in order, a failure holding up nothing", async () => {
    const lease = inOrder()
    const done = []
    let release
    const slow = new Promise((r) => (release = r))
    const first = lease(async () => {
        await slow
        done.push('lease')
    })
    const second = lease(async () => {
        done.push('end')
        throw new Error('refused')
    })
    const third = lease(async () => done.push('next lease'))
    await new Promise((r) => setImmediate(r))
    // nothing goes before the first is answered
    assert.deepEqual(done, [])
    release()
    await first
    await assert.rejects(second, /refused/)
    await third
    assert.deepEqual(done, ['lease', 'end', 'next lease'])
})

/**
 * The studio's server's leases, as a stand-in: one call at a time, a
 * request answered when the test says.
 */
function fakeServer() {
    const server = {
        /** @type {{ session: string, voice: string } | null} */
        call: null,
        /** @type {string[]} */
        log: [],
        /** @type {(() => void)[]} */
        waiting: [],
        hold: false,
        /** @param {() => void} apply */
        answer(apply) {
            if (!server.hold) return Promise.resolve(apply())
            return new Promise((resolve) => server.waiting.push(() => resolve(apply())))
        },
        lease: (session, voice) =>
            server.answer(() => {
                server.log.push(`lease ${session}`)
                server.call = { session, voice }
            }),
        end: (session) =>
            server.answer(() => {
                server.log.push(`end ${session}`)
                if (server.call?.session === session) server.call = null
            }),
        release() {
            server.hold = false
            for (const go of server.waiting.splice(0)) go()
        },
    }
    return server
}

const settle = () => new Promise((r) => setImmediate(r))

test("a hang-up while the first lease is out ends it once it lands", async () => {
    const server = fakeServer()
    const lease = new Lease(server)
    server.hold = true
    lease.want = { session: 'a', voice: 'Marin', service: 'live' }
    const started = lease.sync()
    await settle()
    // hung up before the server answered
    lease.want = null
    const ended = lease.sync()
    server.release()
    await started
    await ended
    await settle()
    assert.deepEqual(server.log, ['lease a', 'end a'])
    assert.equal(server.call, null)
})

test("a renewal made while a move is out renews where the call went", async () => {
    const server = fakeServer()
    const lease = new Lease(server)
    lease.want = { session: 'a', voice: 'Marin', service: 'live' }
    await lease.sync()
    server.hold = true
    lease.want = { ...lease.want, session: 'b' }
    const moved = lease.sync()
    const renewed = lease.sync()
    server.release()
    await moved
    // the renewal waited for the move, and read where the call is now
    for (let i = 0; i < 5 && server.waiting.length === 0 && server.log.length < 3; i++) await settle()
    server.release()
    await renewed
    assert.deepEqual(server.log, ['lease a', 'lease b', 'lease b'])
    assert.equal(server.call?.session, 'b')
})

test("a hang-up while a move is out ends the call where it went", async () => {
    const server = fakeServer()
    const lease = new Lease(server)
    lease.want = { session: 'a', voice: 'Marin', service: 'live' }
    await lease.sync()
    server.hold = true
    lease.want = { ...lease.want, session: 'b' }
    const moved = lease.sync()
    await settle()
    lease.want = null
    const ended = lease.sync()
    server.release()
    await moved
    for (let i = 0; i < 5 && server.log.length < 3; i++) {
        server.release()
        await settle()
    }
    await ended
    assert.deepEqual(server.log, ['lease a', 'lease b', 'end b'])
    assert.equal(server.call, null)
})

test("a call started over keeps its lease where it was", async () => {
    const server = fakeServer()
    const lease = new Lease(server)
    lease.want = { session: 'a', voice: 'Marin', service: 'live' }
    await lease.sync()
    // the old call ends and the new one starts before the end is made
    lease.want = null
    const ended = lease.sync()
    lease.want = { session: 'a', voice: 'Cedar', service: 'live' }
    const started = lease.sync()
    await ended
    await started
    assert.deepEqual(server.call, { session: 'a', voice: 'Cedar' })
    assert.equal(lease.holds, 'a')
})

test("a refused lease leaves the server where it was", async () => {
    const server = fakeServer()
    server.lease = async () => {
        throw new Error('a delegate takes no call')
    }
    const lease = new Lease(server)
    lease.want = { session: 'child', voice: 'Marin', service: 'live' }
    await assert.rejects(lease.sync(), /delegate/)
    assert.equal(lease.holds, null)
    lease.want = null
    await lease.sync()
    // nothing held, so nothing to end
    assert.deepEqual(server.log, [])
})
