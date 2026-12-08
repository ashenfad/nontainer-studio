// Reading the notes the workspace sends about the agent's own calls
// (`report` events labelled `ws-ps`): how a call that ran on in the
// background ended.

// The head of the note telling of a background call's end: its id, its
// tool and what it ran, how it ended and after how long. A result
// starts on the line after the head; a failure's cause on the head
// itself.
const CALL_END =
    /^Call (\S+) \(([^:]+): (.*)\) (finished|ended with an error|was stopped|failed) after (\d+(?:\.\d+)? s)(?:\. Its result:| and returned no result: )/

const HOW = {
    finished: 'finished',
    'ended with an error': 'error',
    'was stopped': 'stopped',
    failed: 'failed',
}

// The line a call run on a fork of the session ends its result with
// when its change no longer applied there: the session it is held on.
const HELD =
    /^\[this call's changes were NOT applied to the workspace: .* They are held on session (\S+)\.\]$/m

/**
 * The end of a call that ran on in the background, read off the note
 * telling of it: `{id, tool, command, how, took, body, held}`, with
 * `how` one of finished, error, stopped or failed, `body` what it
 * returned (for one that failed, why it returned nothing), and `held`
 * the session its change is held on, or null. Null for any other text
 * (a lost call's note, say).
 */
export function callEnd(text) {
    const m = CALL_END.exec(text ?? '')
    if (m === null) return null
    const how = HOW[m[4]]
    const rest = text.slice(m[0].length)
    const body = how === 'failed' ? rest : rest.replace(/^\n/, '')
    return {
        id: m[1],
        tool: m[2],
        command: m[3],
        how,
        took: m[5],
        body,
        held: HELD.exec(body)?.[1] ?? null,
    }
}
