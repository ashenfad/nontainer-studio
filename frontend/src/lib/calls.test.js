// A channel whose service's code loads as the call connects, checked
// with Node's own test runner (no dependency): `npm test` in frontend/.
import assert from 'node:assert/strict'
import { describe, it, mock } from 'node:test'
import { isDeepStrictEqual } from 'node:util'

import { deferredChannel } from './calls.js'

/** A loaded channel that records what it's asked. */
function loadedChannel() {
    const handlers = []
    return {
        name: 'Sam',
        hasFace: true,
        handlers,
        listen: mock.fn((handler) => {
            handlers.push(handler)
            return () => handlers.splice(handlers.indexOf(handler), 1)
        }),
        connect: mock.fn(async () => {}),
        disconnect: mock.fn(async () => {}),
        note: mock.fn(async () => {}),
        respond: mock.fn(async () => {}),
        setMuted: mock.fn(async (muted) => muted),
        show: mock.fn(),
        explain: mock.fn(() => "the service's words"),
    }
}

/** Whether some call of the mock `fn` was given `args`. */
const calledWith = (fn, ...args) => fn.mock.calls.some((call) => isDeepStrictEqual(call.arguments, args))

describe('a channel whose service loads as it connects', () => {
    it('knows its name and face at once, and loads nothing until it connects', () => {
        const load = mock.fn(async () => loadedChannel())
        const channel = deferredChannel(load, { name: 'Sam', hasFace: true })
        assert.deepEqual([channel.name, channel.hasFace], ['Sam', true])
        channel.listen(() => {})
        assert.equal(load.mock.callCount(), 0)
    })

    it('passes on what was listened to and shown before it loaded', async () => {
        const inner = loadedChannel()
        const channel = deferredChannel(async () => inner, { name: 'Sam', hasFace: true })
        const heard = []
        const stop = channel.listen((event) => heard.push(event))
        const media = { video: null, audio: null }
        channel.show(media)
        await channel.connect()
        assert.equal(inner.connect.mock.callCount(), 1)
        assert.ok(calledWith(inner.show, media))
        inner.handlers[0]({ type: 'connected' })
        assert.deepEqual(heard, [{ type: 'connected' }])
        stop()
        assert.deepEqual(inner.handlers, [])
        await channel.note('context', 'hi')
        assert.ok(calledWith(inner.note, 'context', 'hi', null))
        assert.equal(channel.explain(new Error('x')), "the service's words")
    })

    it('never starts a call hung up while it loads', async () => {
        const inner = loadedChannel()
        let finish = () => {}
        const channel = deferredChannel(() => new Promise((resolve) => (finish = resolve)), { name: 'Sam', hasFace: true })
        const connecting = channel.connect()
        await channel.disconnect()
        finish(inner)
        await assert.rejects(connecting, /hung up/)
        assert.equal(inner.connect.mock.callCount(), 0)
    })

    it('explains a failure to load in its own words', async () => {
        const channel = deferredChannel(async () => Promise.reject(new Error("The service's code couldn't load.")), { name: 'Sam', hasFace: true })
        await assert.rejects(channel.connect())
        assert.equal(channel.explain(new Error("The service's code couldn't load.")), "The service's code couldn't load.")
    })
})
