// A call's transcript from its channel's events, and the notes kept
// beside it, checked with Node's own test runner (no dependency):
// `npm test` in frontend/.
import assert from 'node:assert/strict'
import { describe, it } from 'node:test'

import { MAX_LINES, applyEvent, withNote } from './persona-transcript.js'

const replay = (events) => events.reduce(applyEvent, [])

const you = (delta) => ({ type: 'you', delta })
const settled = (text, id, more = {}) => ({ type: 'you-done', text, id, ...more })
const persona = (delta) => ({ type: 'persona', delta })
const replyEnd = (cut = false) => ({ type: 'persona-done', cut })

describe("a call's transcript", () => {
    it("joins the person's live chunks, then settles them", () => {
        const live = replay([you('Make the'), you(' button blue')])
        assert.deepEqual(live, [{ who: 'you', text: 'Make the button blue', live: true }])
        const done = replay([you('Make the'), you(' button blue'), settled('Make the button blue.', 'evt_1')])
        assert.deepEqual(done, [{ who: 'you', text: 'Make the button blue.', live: false, id: 'evt_1' }])
    })

    it("joins the persona's chunks until its reply ends", () => {
        const lines = replay([settled('Hi.', 'evt_1'), persona("I'll get"), persona(' the builder on that.'), replyEnd()])
        assert.deepEqual(lines, [
            { who: 'you', text: 'Hi.', live: false, id: 'evt_1' },
            { who: 'persona', text: "I'll get the builder on that.", live: false },
        ])
    })

    it('marks a reply that stopped short', () => {
        assert.equal(replay([persona('So the'), replyEnd(true)])[0].cut, true)
        assert.equal(replay([persona('Done.'), replyEnd()])[0].cut, undefined)
        assert.deepEqual(replay([persona('Done.'), replyEnd()])[0], { who: 'persona', text: 'Done.', live: false })
    })

    it('starts a new line for each reply and each turn', () => {
        const lines = replay([persona('One.'), replyEnd(), persona('Two.'), replyEnd(), you('Three'), settled('Three.', 'e3')])
        assert.deepEqual(lines.map((line) => line.text), ['One.', 'Two.', 'Three.'])
    })

    it('keeps the person talking over the persona apart from it', () => {
        const lines = replay([persona('Let me'), you('Wait'), replyEnd(true), settled('Wait, stop.', 'e2'), persona('Sure.')])
        assert.deepEqual(lines, [
            { who: 'persona', text: 'Let me', live: false, cut: true },
            { who: 'you', text: 'Wait, stop.', live: false, id: 'e2' },
            { who: 'persona', text: 'Sure.', live: true },
        ])
    })

    it("puts a later reading of a turn in the earlier one's place", () => {
        const lines = replay([
            you('Make it'),
            settled('Make it', 'e1'),
            replyEnd(),
            you(' bigger'),
            settled('Make it bigger.', 'e2', { replaces: 'e1' }),
        ])
        assert.deepEqual(lines, [{ who: 'you', text: 'Make it bigger.', live: false, id: 'e2' }])
    })

    it('drops a turn that settled as nothing', () => {
        assert.deepEqual(replay([you('uh'), settled('', 'e1')]), [])
        assert.deepEqual(replay([settled('  ', 'e1')]), [])
    })

    it('settles a turn whose chunks never came', () => {
        assert.deepEqual(replay([settled('Hello.', 'e1')]), [{ who: 'you', text: 'Hello.', live: false, id: 'e1' }])
    })

    it('ends whatever was arriving when the call closes', () => {
        const lines = replay([persona('Goodb'), { type: 'closed' }])
        assert.deepEqual(lines, [{ who: 'persona', text: 'Goodb', live: false }])
    })

    it('leaves the transcript as it was for other events', () => {
        const lines = replay([settled('Hi.', 'e1')])
        assert.equal(applyEvent(lines, { type: 'connected' }), lines)
        assert.equal(applyEvent(lines, persona('')), lines)
        assert.equal(applyEvent(lines, replyEnd()), lines)
    })

    it('keeps the latest lines of a long call', () => {
        const events = []
        for (let i = 0; i < MAX_LINES + 5; i++) events.push(persona(`line ${i}`), replyEnd())
        const lines = replay(events)
        assert.equal(lines.length, MAX_LINES)
        assert.equal(lines.at(-1)?.text, `line ${MAX_LINES + 4}`)
    })

    it('keeps notes of what the studio told the persona beside what was said', () => {
        const said = replay([persona('Hi')])
        const noted = withNote(said, 'answer', 'The builder says: done.')
        assert.deepEqual(noted.at(-1), { who: 'note', kind: 'answer', text: 'The builder says: done.', live: false })
        assert.equal(withNote(said, 'context', ''), said)
        // the persona's reply still arriving goes on after a note
        assert.equal(applyEvent(noted, persona(' there'))[0].text, 'Hi there')
    })
})
