/**
 * OpenAI GPT-Live's client delegation protocol. A hand-off arrives as
 * `session.delegation.created` naming no task, the page answers with appends naming the hand-off, and quiet
 * context, things to say and instructions are appends of their own:
 * `thinking`, `commentary` and `instructions`. The GPT-Live channel
 * (`live-channel.js`) reads and writes these through here.
 */

/** Each note's append. @type {Record<import("./calls.js").NoteKind, "thinking" | "commentary" | "instructions">} */
const APPENDS = { context: "thinking", progress: "thinking", answer: "commentary", tell: "commentary", instruct: "instructions" };

/**
 * The event a note is sent as: context and progress are `thinking`, an
 * answer and something to tell are `commentary`, naming the hand-off
 * where there is one, and something to act on now is `instructions`.
 *
 * @param {import("./calls.js").NoteKind} kind
 * @param {string} text
 * @param {string | null} [handOff]  the delegation it reports on
 */
export function appendOf(kind, text, handOff = null) {
    return { type: `session.${APPENDS[kind]}.append`, delegation_id: handOff, content: text };
}

/**
 * The hand-off an event makes, by its delegation's id, or null: a
 * `client` delegation's (one to the service's own backend isn't the
 * studio's to answer).
 *
 * @param {Record<string, unknown>} event
 * @returns {string | null}
 */
export function handOffOf(event) {
    if (event.type !== "session.delegation.created") return null;
    const delegation = /** @type {{ id?: unknown, target?: unknown } | undefined} */ (event.delegation);
    return delegation?.target === "client" && typeof delegation.id === "string" ? delegation.id : null;
}
