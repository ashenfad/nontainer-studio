// The bridge between a call's persona and the studio's sessions: what a
// hand-off sends, how the turn that takes it is reported and answered,
// the call's own session followed, and the words made for the persona.
// Checked with Node's own test runner (no dependency): `npm test` in
// frontend/.
import assert from 'node:assert/strict'
import { afterEach, beforeEach, describe, it, mock } from 'node:test'

import {
    APPEND_MAX,
    MARKER,
    NO_SESSION,
    PROGRESS_EVERY_MS,
    PersonaBridge,
    REPLY_WAIT,
    SETTLE_MS,
    SPOKEN_MAX,
    TOGETHER,
    doingWords,
    handOffMessage,
    outcome,
    personWords,
    speakable,
    voiceLines,
    withoutFillers,
} from './persona-bridge.js'
import { appendOf } from './live-protocol.js'

/**
 * A channel that keeps what it was told, as GPT-Live's appends: so
 * these tests read what the persona would be sent.
 */
const recording = (sent) => ({ note: async (kind, text, handOff) => void sent.push(appendOf(kind, text, handOff)) })

/** A stand-in for a session: what it was told, and its turns played by the test. */
function fakeSession(name = 's1') {
    const watchers = new Set()
    const said = []
    return {
        name,
        said,
        watchers,
        say: mock.fn(async (text) => {
            said.push(text)
        }),
        watchTurns(fn) {
            watchers.add(fn)
            return () => watchers.delete(fn)
        },
        tell(happening) {
            for (const fn of watchers) fn(happening)
        },
        event(event) {
            this.tell({ type: 'event', event })
        },
    }
}

/** A hand-off that goes at once, waiting for no reply of the persona's. */
const NO_WAIT = { startMs: 0, maxMs: 0 }

function setup(session = fakeSession(), replyWait = NO_WAIT) {
    const sent = []
    const bridge = new PersonaBridge({ channel: recording(sent), current: () => session, replyWait })
    return { bridge, sent, session }
}

const handOff = (id) => ({ type: 'hand-off', id })
const heard = (text, id = text) => ({ type: 'you-done', text, id })
const spoke = (delta) => ({ type: 'persona', delta })
const spoken = { type: 'persona-done', cut: false }
const flush = async () => {
    for (let i = 0; i < 5; i++) await Promise.resolve()
}
const appends = (sent, kind) => sent.filter((e) => e.type === `session.${kind}.append`)

beforeEach(() => {
    mock.timers.enable({ apis: ['setTimeout', 'Date'], now: 0 })
})
afterEach(() => {
    mock.timers.reset()
})

describe('a hand-off', () => {
    it('sends what was said since the last one, labelled, under the marker', async () => {
        const { bridge, session } = setup()
        bridge.event(spoke('Hi! What shall we build?'))
        bridge.event(spoken)
        bridge.event(heard('A todo list, please.'))
        bridge.event(handOff('del_1'))
        await flush()
        assert.deepEqual(session.said, [`${MARKER}\nVoice: Hi! What shall we build?\nPerson: A todo list, please.`])
        assert.deepEqual(bridge.open, ['del_1'])

        bridge.event(heard('Make it dark.'))
        bridge.event(handOff('del_2'))
        await flush()
        assert.equal(session.said[1], `${MARKER}\nPerson: Make it dark.`)
    })

    it("goes with the persona's reply to it, under way or just after", async () => {
        const { bridge, session } = setup(fakeSession(), REPLY_WAIT)
        bridge.event(heard('A todo list, please.'))
        bridge.event(spoke('Sure,'))
        bridge.event(handOff('del_1'))
        bridge.event(spoke(' passing that on.'))
        await flush()
        // the reply still going: the hand-off waits for its end
        assert.equal(session.say.mock.callCount(), 0)
        bridge.event(spoken)
        await flush()
        assert.deepEqual(session.said, [`${MARKER}\nPerson: A todo list, please.\nVoice: Sure, passing that on.`])

        // a reply that begins just after the hand-off goes with it too
        bridge.event(heard('Make it dark.'))
        bridge.event(handOff('del_2'))
        mock.timers.tick(REPLY_WAIT.startMs - 500)
        bridge.event(spoke('Ooh, dark it is.'))
        bridge.event(spoken)
        await flush()
        assert.equal(session.said[1], `${MARKER}\nPerson: Make it dark.\nVoice: Ooh, dark it is.`)

        // and isn't sent again with the next
        bridge.event(heard('And a timer.'))
        bridge.event(handOff('del_3'))
        mock.timers.tick(REPLY_WAIT.startMs)
        await flush()
        assert.equal(session.said[2], `${MARKER}\nPerson: And a timer.`)
    })

    it("leaves the person's next words, and a reply too long to wait for, to the next", async () => {
        const { bridge, session } = setup(fakeSession(), REPLY_WAIT)
        bridge.event(heard('A todo list.'))
        bridge.event(handOff('del_1'))
        bridge.event(spoke('On it.'))
        bridge.event(spoken)
        bridge.event(heard('Oh, and dark.'))
        await flush()
        assert.deepEqual(session.said, [`${MARKER}\nPerson: A todo list.\nVoice: On it.`])

        bridge.event(handOff('del_2'))
        bridge.event(spoke("Dark, got it, and while the builder works on that, here's a long thought"))
        mock.timers.tick(REPLY_WAIT.maxMs)
        await flush()
        assert.equal(session.said[1], `${MARKER}\nPerson: Oh, and dark.`)
        bridge.event(spoken)
        bridge.event(heard('Thanks.'))
        bridge.event(handOff('del_3'))
        mock.timers.tick(REPLY_WAIT.startMs)
        await flush()
        assert.equal(session.said[2], `${MARKER}\nVoice: Dark, got it, and while the builder works on that, here's a long thought\nPerson: Thanks.`)
    })

    it('sends nothing once the call is over while it waits for the reply', async () => {
        const { bridge, session } = setup(fakeSession(), REPLY_WAIT)
        bridge.event(heard('A todo list.'))
        bridge.event(handOff('del_1'))
        bridge.close()
        await flush()
        mock.timers.tick(REPLY_WAIT.maxMs)
        await flush()
        assert.equal(session.say.mock.callCount(), 0)
    })

    it("waits for the person's words to settle, but not long", async () => {
        const { bridge, session } = setup()
        bridge.event({ type: 'you', delta: 'a todo' })
        bridge.event(handOff('del_1'))
        await flush()
        assert.equal(session.say.mock.callCount(), 0)
        bridge.event(heard('A todo list.'))
        await flush()
        assert.deepEqual(session.said, [`${MARKER}\nPerson: A todo list.`])

        bridge.event({ type: 'you', delta: 'and a timer' })
        bridge.event(handOff('del_2'))
        mock.timers.tick(SETTLE_MS)
        await flush()
        assert.equal(session.said[1], `${MARKER}\nPerson: and a timer`)
    })

    it('goes nowhere without a session open, and says so', async () => {
        const { bridge, sent } = setup(null)
        bridge.event(heard('Build me a game.'))
        bridge.event(handOff('del_1'))
        await flush()
        assert.deepEqual(sent, [{ type: 'session.commentary.append', delegation_id: 'del_1', content: NO_SESSION }])
        assert.deepEqual(bridge.open, [])
    })

    it("says why the session couldn't take it", async () => {
        const { bridge, sent, session } = setup()
        session.say.mock.mockImplementationOnce(async () => {
            throw new Error("the session isn't open")
        })
        bridge.event(handOff('del_1'))
        await flush()
        assert.deepEqual(appends(sent, 'commentary'), [
            { type: 'session.commentary.append', delegation_id: 'del_1', content: "The request couldn't be passed on: the session isn't open" },
        ])
        assert.deepEqual(bridge.open, [])
    })
})

describe('the turn that takes it', () => {
    it('reports progress quietly, at most so often, and answers when it ends', async () => {
        const { bridge, sent, session } = setup()
        bridge.event(heard('A todo list.'))
        bridge.event(handOff('del_1'))
        await flush()
        session.tell({ type: 'started', prompt: session.said[0] })

        mock.timers.tick(PROGRESS_EVERY_MS)
        session.event({ kind: 'TextDelta', text: "I'll start with the page. Then the styles." })
        session.event({ kind: 'ToolStarted', callId: 'c1', name: 'file_write', args: { path: 'app/index.html' } })
        assert.deepEqual(appends(sent, 'thinking'), [
            { type: 'session.thinking.append', delegation_id: 'del_1', content: "The builder is writing the page. It said: I'll start with the page." },
        ])

        // within the interval, held back; the latest is sent when it's up
        session.event({ kind: 'ToolStarted', callId: 'c2', name: 'file_write', args: { path: 'app/style.css' } })
        session.event({ kind: 'ToolStarted', callId: 'c3', name: 'test_app', args: {} })
        assert.equal(appends(sent, 'thinking').length, 1)
        mock.timers.tick(PROGRESS_EVERY_MS)
        assert.equal(appends(sent, 'thinking').at(-1).content, 'The builder is trying the app.')
        assert.equal(appends(sent, 'thinking').length, 2)

        session.tell({ type: 'ended', status: 'completed', reply: 'Your **todo list** is ready: add items with `Enter`.\n\n```js\ncode()\n```', error: null })
        assert.deepEqual(appends(sent, 'commentary'), [
            { type: 'session.commentary.append', delegation_id: 'del_1', content: 'The builder says: Your todo list is ready: add items with Enter.' },
        ])
        assert.deepEqual(bridge.open, [])
    })

    it("takes a note the running turn was given, and answers at that turn's end", async () => {
        const { bridge, sent, session } = setup()
        bridge.event(heard('Also add a timer.'))
        bridge.event(handOff('del_1'))
        await flush()
        // a turn running already: the message rides a tool result
        session.event({ kind: 'ToolStarted', callId: 'c1', name: 'terminal', args: {} })
        assert.deepEqual(appends(sent, 'thinking'), [])
        session.event({ kind: 'Delivered', notes: [{ id: 'n1', kind: 'principal', label: 'person', text: session.said[0] }] })
        session.tell({ type: 'ended', status: 'completed', reply: 'Added a timer.', error: null })
        assert.deepEqual(appends(sent, 'commentary'), [{ type: 'session.commentary.append', delegation_id: 'del_1', content: 'The builder says: Added a timer.' }])
    })

    it('leaves one the turn missed for the turn after', async () => {
        const { bridge, sent, session } = setup()
        bridge.event(heard('Make it blue.'))
        bridge.event(handOff('del_1'))
        await flush()
        session.tell({ type: 'ended', status: 'completed', reply: 'Done with the earlier thing.', error: null })
        assert.deepEqual(appends(sent, 'commentary'), [])
        assert.deepEqual(bridge.open, ['del_1'])
        session.tell({ type: 'started', prompt: `typed words\n\n${session.said[0]}` })
        session.tell({ type: 'ended', status: 'completed', reply: "It's blue now.", error: null })
        assert.deepEqual(appends(sent, 'commentary'), [{ type: 'session.commentary.append', delegation_id: 'del_1', content: "The builder says: It's blue now." }])
    })

    it('answers every hand-off it took, the last with its reply', async () => {
        const { bridge, sent, session } = setup()
        bridge.event(heard('A todo list.'))
        bridge.event(handOff('del_1'))
        await flush()
        session.tell({ type: 'started', prompt: session.said[0] })
        bridge.event(heard('With dark mode.'))
        bridge.event(handOff('del_2'))
        await flush()
        session.event({ kind: 'Delivered', notes: [{ id: 'n1', kind: 'principal', label: 'person', text: session.said[1] }] })
        session.tell({ type: 'ended', status: 'completed', reply: 'A dark todo list.', error: null })
        assert.deepEqual(
            appends(sent, 'commentary').map((e) => [e.delegation_id, e.content]),
            [
                ['del_1', TOGETHER],
                ['del_2', 'The builder says: A dark todo list.'],
            ],
        )
    })

    it("ends every hand-off to the session when it doesn't complete", async () => {
        const { bridge, sent, session } = setup()
        bridge.event(heard('A todo list.'))
        bridge.event(handOff('del_1'))
        await flush()
        session.tell({ type: 'started', prompt: session.said[0] })
        bridge.event(heard('And a timer.'))
        bridge.event(handOff('del_2'))
        await flush()
        session.tell({ type: 'ended', status: 'failed', reply: '', error: 'the model refused' })
        assert.deepEqual(
            appends(sent, 'commentary').map((e) => [e.delegation_id, e.content]),
            [
                ['del_1', TOGETHER],
                ['del_2', 'The builder stopped before finishing: the model refused'],
            ],
        )
        assert.deepEqual(bridge.open, [])
    })

    it("answers with what the agent says, and not again at the turn's end", async () => {
        const { bridge, sent, session } = setup()
        bridge.event(heard('A clock.'))
        bridge.event(handOff('del_1'))
        await flush()
        // before a turn has the message, words are told, not an answer
        session.tell({ type: 'said', text: 'One moment.' })
        assert.deepEqual(bridge.open, ['del_1'])
        session.tell({ type: 'started', prompt: session.said[0] })
        session.tell({ type: 'said', text: 'Your clock is ready.' })
        assert.deepEqual(bridge.open, [])
        session.tell({ type: 'said', text: 'It ticks, too.' })
        session.tell({ type: 'ended', status: 'completed', reply: 'Built a clock in app/.', error: null })
        assert.deepEqual(
            appends(sent, 'commentary').map((e) => [e.delegation_id, e.content]),
            [
                [null, 'One moment.'],
                ['del_1', 'Your clock is ready.'],
                [null, 'It ticks, too.'],
            ],
        )
        // once the call is over, what the agent says goes nowhere
        bridge.close()
        session.tell({ type: 'said', text: 'Hello?' })
        assert.equal(appends(sent, 'commentary').length, 3)
    })

    it('tells quiet context about no hand-off', async () => {
        const { bridge, sent } = setup()
        bridge.context('The person stepped away.')
        assert.deepEqual(sent, [{ type: 'session.thinking.append', delegation_id: null, content: 'The person stepped away.' }])
        bridge.close()
        bridge.context('Anyone?')
        assert.equal(sent.length, 1)
    })

    it('reports on nothing once the call is over', async () => {
        const { bridge, sent, session } = setup()
        bridge.event(handOff('del_1'))
        await flush()
        session.tell({ type: 'started', prompt: session.said[0] })
        session.event({ kind: 'ToolStarted', callId: 'c1', name: 'terminal', args: {} })
        bridge.close()
        assert.equal(session.watchers.size, 0)
        mock.timers.tick(PROGRESS_EVERY_MS)
        bridge.event(handOff('del_2'))
        await flush()
        assert.deepEqual(sent, [])
        assert.equal(session.say.mock.callCount(), 1)
    })
})

describe("the call's own session", () => {
    /** A bridge whose call is in `session`, following it. */
    function attended() {
        const session = fakeSession('s1')
        const sent = []
        const bridge = new PersonaBridge({ channel: recording(sent), current: () => session, home: () => 's1', replyWait: NO_WAIT })
        bridge.attend(session)
        return { bridge, sent, session }
    }

    it("is followed from the start: what the person types is told, and a turn's end", () => {
        const { sent, session } = attended()
        session.tell({ type: 'started', prompt: '[attached: ["/workspace/uploads/a.png"]]\nMake it **blue**.' })
        session.event({ kind: 'Delivered', notes: [{ id: 'n1', kind: 'principal', label: 'person', text: 'And bigger.' }] })
        session.tell({ type: 'ended', status: 'completed', reply: "It's blue, and bigger.", error: null })
        assert.deepEqual(
            sent.map((e) => [e.type, e.delegation_id, e.content]),
            [
                ['session.thinking.append', null, 'The person typed to the builder, not aloud: "Make it blue."'],
                ['session.thinking.append', null, 'The person typed to the builder, not aloud: "And bigger."'],
                ['session.commentary.append', null, "The builder says: It's blue, and bigger."],
            ],
        )
    })

    it('tells a turn already running when the call began as it ends', () => {
        const { sent, session } = attended()
        session.event({ kind: 'ToolStarted', callId: 'c1', name: 'terminal', args: {} })
        session.tell({ type: 'ended', status: 'completed', reply: 'The timer has sounds now.', error: null })
        assert.deepEqual(sent, [{ type: 'session.commentary.append', delegation_id: null, content: 'The builder says: The timer has sounds now.' }])
    })

    it("tells a turn's end once: by its hand-off, or by what the agent said", async () => {
        const { bridge, sent, session } = attended()
        bridge.event(heard('A clock.'))
        bridge.event(handOff('del_1'))
        await flush()
        session.tell({ type: 'started', prompt: session.said[0] })
        session.tell({ type: 'ended', status: 'completed', reply: 'A clock.', error: null })
        assert.deepEqual(appends(sent, 'commentary'), [{ type: 'session.commentary.append', delegation_id: 'del_1', content: 'The builder says: A clock.' }])
        session.tell({ type: 'started', prompt: 'Typed.' })
        session.tell({ type: 'said', text: 'Done, it ticks.' })
        session.tell({ type: 'ended', status: 'completed', reply: 'Long reply.', error: null })
        assert.deepEqual(
            appends(sent, 'commentary').map((e) => e.content),
            ['The builder says: A clock.', 'Done, it ticks.'],
        )
        assert.deepEqual(
            appends(sent, 'thinking').map((e) => e.content),
            ['The person typed to the builder, not aloud: "Typed."'],
        )
    })

    it("isn't told of another session's own turns", async () => {
        const { bridge, sent } = attended()
        const other = fakeSession('s2')
        bridge.attend(other)
        other.tell({ type: 'started', prompt: 'Typed elsewhere.' })
        other.tell({ type: 'ended', status: 'completed', reply: 'Done.', error: null })
        assert.deepEqual(sent, [])
    })
})

describe('words for the persona', () => {
    it('are speakable', () => {
        assert.equal(speakable('See [the docs](https://x.dev) and `app/main.js`.'), 'See the docs and app/main.js.')
        assert.equal(speakable('## Done\n- one\n- two\n\n```\nnpm i\n```\nBye.'), 'Done one two Bye.')
        assert.equal(speakable('Call 555-123-4567 or +44 20 7946 0958.'), 'Call a number shown on screen or a number shown on screen.')
        assert.equal(speakable('Released 2026-11-28, version 0.40.1, 1,108 tests.'), 'Released 2026-11-28, version 0.40.1, 1,108 tests.')
        const long = `${'A sentence that goes on. '.repeat(60)}`
        assert.ok(speakable(long).length <= SPOKEN_MAX)
        assert.equal(speakable(long).endsWith('.'), true)
    })

    it('name what a tool is doing, without paths', () => {
        assert.equal(doingWords('file_edit', { path: 'app/style.css' }), 'editing the styles')
        assert.equal(doingWords('file_write', { path: 'app/main.ts' }), 'writing the code')
        assert.equal(doingWords('run_python', {}), 'running code')
        assert.equal(doingWords('something_new', {}), 'working')
    })

    it('say how a turn ended', () => {
        assert.match(outcome('completed', '', null), /preview shows/)
        assert.equal(outcome('cancelled', 'x', null), 'The builder was stopped before it finished.')
        assert.match(outcome('interrupted', '', 'lost'), /resume it on screen/)
        assert.equal(outcome('failed', '', null), 'The builder stopped before finishing.')
    })

    it('fit an append', async () => {
        const { bridge, sent, session } = setup()
        bridge.event(handOff('del_1'))
        await flush()
        session.tell({ type: 'started', prompt: session.said[0] })
        session.tell({ type: 'ended', status: 'failed', reply: '', error: 'x'.repeat(5000) })
        assert.ok(appends(sent, 'commentary')[0].content.length <= APPEND_MAX)
    })

    it("read back as the person's own", () => {
        const message = handOffMessage([
            { who: 'persona', text: 'What shall we build?', live: false },
            { who: 'you', text: 'A clock.', live: false },
        ])
        assert.equal(personWords(message), 'A clock.')
        assert.equal(personWords('Person: typed, not spoken'), 'Person: typed, not spoken')
    })

    it('hand off with something said, always, the voice by its role', () => {
        assert.equal(handOffMessage([]), `${MARKER}\n(The voice passed this on with nothing new said since the last request.)`)
        assert.equal(handOffMessage([{ who: 'persona', text: 'Hang on', live: false, cut: true }]), `${MARKER}\nVoice: Hang on…`)
    })

    it("pass on the person's words without their fillers, and nothing else changed", () => {
        assert.equal(withoutFillers("Uh, no, I'd like to see what the builder can do"), "No, I'd like to see what the builder can do")
        assert.equal(withoutFillers('Hmm. Make it blue, umm, please.'), 'Make it blue, please.')
        assert.equal(withoutFillers('The hummingbird and the umbrella, er, the parasol'), 'The hummingbird and the umbrella, the parasol')
        assert.equal(withoutFillers('Umm'), '')
        const message = handOffMessage([
            { who: 'persona', text: 'Uh, anything specific?', live: false },
            { who: 'you', text: 'Uh, no.', live: false },
            { who: 'you', text: 'Um.', live: false },
        ])
        // the voice's words as said; the person's without fillers, a line of nothing else gone
        assert.equal(message, `${MARKER}\nVoice: Uh, anything specific?\nPerson: No.`)
    })

    it('read back line by line for the chat, a voice an earlier call named too', () => {
        assert.deepEqual(voiceLines(`${MARKER}\nVoice: What shall we build?\nPerson: A clock.\nSam: On it.`), [
            { who: 'voice', text: 'What shall we build?' },
            { who: 'person', text: 'A clock.' },
            { who: 'voice', text: 'On it.' },
        ])
        assert.equal(voiceLines('Typed: not by voice'), null)
    })
})
