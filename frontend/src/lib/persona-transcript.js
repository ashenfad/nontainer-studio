/**
 * A call's transcript, from its channel's events (`calls.js`): what the
 * person said, as the service settled it, and what the persona said, as
 * it played.
 *
 * The person's words arrive as live chunks (`you`), then settled
 * (`you-done`), which may differ from the chunks joined and is the record
 * of the turn; a later reading can replace an earlier one, by its id. The
 * persona's words arrive as chunks while it speaks (`persona`), and its
 * reply ends with `persona-done`, cut short when the person spoke over it
 * or it was revised. Chunks carry their own spaces, so they join as they
 * are. The call's end (`closed`) settles whatever was still arriving.
 * Words typed are never in these events.
 *
 * What the studio told the persona (context, progress, answers,
 * instructions) is kept beside them as notes, so the person sees the
 * whole round trip.
 */

/** The most lines kept: a long call's earliest go first. */
export const MAX_LINES = 400;

/**
 * @typedef {object} Line
 * @property {"you" | "persona" | "note"} who  a note is what the studio told the persona
 * @property {string} text
 * @property {boolean} live  still arriving
 * @property {boolean} [cut]  a reply of the persona's that stopped short
 * @property {string} [id]  the event that settled one of the person's turns
 * @property {import("./calls.js").NoteKind} [kind]  a note's
 */

/**
 * The transcript with a note of what the studio told the persona.
 *
 * @param {Line[]} lines
 * @param {import("./calls.js").NoteKind} kind
 * @param {string} text
 * @returns {Line[]}
 */
export function withNote(lines, kind, text) {
    return text === "" ? lines : bounded([...lines, { who: "note", kind, text, live: false }]);
}

/**
 * @param {Line[]} lines
 * @param {"you" | "persona"} who
 */
function lastLive(lines, who) {
    for (let i = lines.length - 1; i >= 0; i--) {
        if (lines[i].who === who && lines[i].live) return i;
    }
    return -1;
}

/**
 * @param {Line[]} lines
 * @param {number} at
 * @param {Partial<Line>} patch
 */
function patched(lines, at, patch) {
    return lines.map((line, i) => (i === at ? { ...line, ...patch } : line));
}

/** @param {Line[]} lines */
function bounded(lines) {
    return lines.length > MAX_LINES ? lines.slice(lines.length - MAX_LINES) : lines;
}

/**
 * The transcript after `event`; the same array when the event changes
 * nothing in it.
 *
 * @param {Line[]} lines
 * @param {import("./calls.js").ChannelEvent} event
 * @returns {Line[]}
 */
export function applyEvent(lines, event) {
    switch (event.type) {
        case "you": {
            const delta = event.delta;
            if (delta === "") return lines;
            const at = lastLive(lines, "you");
            if (at >= 0) return patched(lines, at, { text: lines[at].text + delta });
            return bounded([...lines, { who: "you", text: delta, live: true }]);
        }
        case "you-done": {
            const text = event.text.trim();
            const id = event.id;
            const replaces = event.replaces;
            const earlier = replaces !== undefined ? lines.findIndex((line) => line.id === replaces) : -1;
            if (earlier >= 0) {
                // the later reading covers the whole turn, live chunks included
                const live = lastLive(lines, "you");
                const out = patched(lines, earlier, { text, id, live: false });
                return live >= 0 && live !== earlier ? out.filter((_, i) => i !== live) : out;
            }
            const at = lastLive(lines, "you");
            if (at >= 0) return text === "" ? lines.filter((_, i) => i !== at) : patched(lines, at, { text, id, live: false });
            return text === "" ? lines : bounded([...lines, { who: "you", text, id, live: false }]);
        }
        case "persona": {
            const delta = event.delta;
            if (delta === "") return lines;
            const at = lastLive(lines, "persona");
            if (at >= 0) return patched(lines, at, { text: lines[at].text + delta });
            return bounded([...lines, { who: "persona", text: delta, live: true }]);
        }
        case "persona-done": {
            const at = lastLive(lines, "persona");
            if (at < 0) return lines;
            return patched(lines, at, { live: false, ...(event.cut && { cut: true }) });
        }
        case "closed": {
            // whatever was arriving when the call ended is all there is of it
            return lines.some((line) => line.live) ? lines.map((line) => (line.live ? { ...line, live: false } : line)) : lines;
        }
        default:
            return lines;
    }
}
