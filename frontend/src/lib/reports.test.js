// The notes about the agent's own calls, as the transcript reads them,
// checked with Node's own test runner: `npm test` in frontend/.
import assert from 'node:assert/strict'
import { test } from 'node:test'

import { callEnd } from './reports.js'

test('a finished call gives its tool, command, time and result', () => {
    const end = callEnd(
        'Call t3 (terminal: python slow.py) finished after 15 s. Its result:\nslept well\n',
    )
    assert.deepEqual(end, {
        id: 't3',
        tool: 'terminal',
        command: 'python slow.py',
        how: 'finished',
        took: '15 s',
        body: 'slept well\n',
        held: null,
    })
})

test('each way a call ends reads as its own outcome', () => {
    const head = 'Call t1 (run_python: import time …)'
    assert.equal(callEnd(`${head} ended with an error after 2.5 s. Its result:\nboom`).how, 'error')
    const stopped = callEnd(`${head} was stopped after 12 s. Its result:\n`)
    assert.equal(stopped.how, 'stopped')
    assert.equal(stopped.body, '')
    const failed = callEnd(`${head} failed after 0.4 s and returned no result: OSError: gone`)
    assert.equal(failed.how, 'failed')
    assert.equal(failed.body, 'OSError: gone') // the cause is on the head line
})

test('a command with parentheses and colons of its own stays whole', () => {
    const end = callEnd('Call t9 (terminal: echo (a): b) finished after 1.0 s. Its result:\n(a): b')
    assert.equal(end.tool, 'terminal')
    assert.equal(end.command, 'echo (a): b')
})

test('a change held on its fork names the session it is on', () => {
    const end = callEnd(
        'Call t4 (terminal: make) finished after 9 s. Its result:\nok\n' +
            "[this call's changes were NOT applied to the workspace: they conflict with /a.txt. " +
            'They are held on session s1-t4.]',
    )
    assert.equal(end.held, 's1-t4')
})

test('notes that are not a background call ending read as nothing', () => {
    assert.equal(
        callEnd('Call t2 (terminal: make) was lost: the process running it stopped.'),
        null,
    )
    assert.equal(callEnd('An event from outside the session.'), null)
    assert.equal(callEnd(''), null)
    assert.equal(callEnd(undefined), null)
})
