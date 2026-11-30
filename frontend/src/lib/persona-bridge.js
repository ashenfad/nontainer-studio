/**
 * The bridge between a call with the live persona and the studio's
 * sessions: a hand-off becomes a message to the call's session (the one
 * it was started in, or moved to), the turn that takes it is told to the
 * persona quietly as it runs, and its answer is given to the persona to
 * say. A hand-off made before the call moved is still answered, named by
 * its session's title.
 *
 * It speaks to the call through its channel (`calls.js`), whatever the
 * service. The persona hands off with no task named, so the
 * message is what was said on the call since the previous hand-off, each
 * line labelled with who said it, under a first line marking it as
 * spoken. The person's words settle once the persona opens its reply,
 * which may come just after the hand-off, so a hand-off waits briefly
 * for them. The persona's reply to the hand-off ("I'll get the builder
 * on it") comes as it goes or just after, and is sent with it, not with
 * the next: a hand-off waits a moment for that reply to begin, then for
 * it to end, a while at most. A turn running already takes the message
 * as a note.
 *
 * Whichever turn takes it (the one it starts, the one it reaches as a
 * note, or the next when it came too late for that one) reports back
 * under the hand-off's id: progress notes while it runs, at most one
 * per `PROGRESS_EVERY_MS`, and an answer when it ends, which closes the
 * hand-off.
 *
 * While a call runs, the agent of the call's session can say something
 * itself (its `say` tool, which the studio's server publishes on the
 * session's feed): it answers the hand-offs its turn has taken, which
 * then end; with none open it is told to the person all the same. A turn that ends without saying
 * anything answers with its reply's first lines.
 *
 * The call's own session is followed from the start, not only once a
 * hand-off goes to it: what the person types to it during the call is
 * told to the persona, quietly, and a turn of it that answered no
 * hand-off and said nothing (one already running when the call began,
 * one the person typed, one its delegates' answers woke) is told when it
 * ends, as its reply's first lines. So work that outlives one call is
 * told on the next.
 */

import { errorText } from "./errors.js";
import { applyEvent } from "./persona-transcript.js";

/** The first line of a message that came by voice. */
export const MARKER = "[via: voice call]";
/** The least time between two progress reports for one hand-off. */
export const PROGRESS_EVERY_MS = 20_000;
/** How long a hand-off waits for the person's words to settle. */
export const SETTLE_MS = 2_000;
/** How long a hand-off waits for the persona to begin its reply to it,
 *  and the most it waits for that reply, all told. */
export const REPLY_WAIT = { startMs: 1_500, maxMs: 8_000 };
/** The most an append may hold. */
export const APPEND_MAX = 2_000;
/** The most of an answer given to the persona to say. */
export const SPOKEN_MAX = 600;
/** The most lines of the call a hand-off sends. */
export const WINDOW_LINES = 40;

export const NO_SESSION = "There's no session open in the studio to pass this to. Ask the person to open one, or start a new one, and then ask again.";
export const TOGETHER = "The builder took this request together with the one after it, and answers both there.";
/**
 * What a session's turn did, as the bridge reads it: the person's or the
 * mechanism's notes delivered on a tool result, the agent's words, and a
 * tool call starting.
 *
 * @typedef {(
 *   | { kind: "Delivered", notes: { text: string, kind: "principal" | "mechanism" }[] }
 *   | { kind: "TextDelta", text: string }
 *   | { kind: "ToolStarted", name: string, args?: Record<string, unknown> }
 * )} TurnEvent
 */

/**
 * What a watcher of a session's turns is told: a turn started (with the
 * prompt that opened it: empty for a turn its delegates' answers woke),
 * one of its events, what its agent said for the call (its `say` tool,
 * made speakable by the studio's server), and its end (how it ended, and
 * the agent's last words, whole).
 *
 * @typedef {(
 *   | { type: "started", prompt: string }
 *   | { type: "event", event: TurnEvent }
 *   | { type: "said", text: string }
 *   | { type: "ended", status: string, reply: string, error: string | null }
 * )} TurnHappening
 * @typedef {import("./persona-transcript.js").Line} Line
 */

/**
 * What the bridge needs of a session (`call-sessions.js` makes one).
 *
 * @typedef {object} BridgeSession
 * @property {string} name
 * @property {string} [title]
 * @property {(text: string) => Promise<void>} say
 * @property {(watcher: (happening: TurnHappening) => void) => () => void} watchTurns
 */

/**
 * A hand-off on its way to an answer.
 *
 * @typedef {object} HandOff
 * @property {string} id  the delegation's
 * @property {BridgeSession} session
 * @property {string} message
 * @property {boolean} taken  a turn has the message
 * @property {string} doing  what that turn is doing, in words for the persona
 * @property {string} said  the agent's words since its last tool call
 * @property {string} sent  the progress last reported
 * @property {number} sentAt  when, or when the turn took it
 * @property {ReturnType<typeof setTimeout> | null} timer  a report held back
 */

/**
 * Text as it may be spoken: no code, links' words without their
 * addresses, no markdown, no phone-like numbers (one in an append can
 * end the call), and no longer than `SPOKEN_MAX`, cut at a sentence.
 *
 * @param {unknown} text
 * @returns {string}
 */
export function speakable(text) {
    let s = String(text ?? "");
    s = s.replace(/```[\s\S]*?(```|$)/g, " ");
    s = s.replace(/!\[[^\]]*\]\([^)]*\)/g, " ");
    s = s.replace(/\[([^\]]+)\]\([^)]*\)/g, "$1");
    s = s.replace(/`([^`]*)`/g, "$1");
    s = s.replace(/^[ \t]{0,3}(#{1,6}|[-*+]|\d+[.)])[ \t]+/gm, "");
    s = s.replace(/(\*\*|__)(.+?)\1/g, "$2");
    s = s.replace(/(^|[\s(])[*_]([^*_\n]+)[*_](?=[\s).,;:!?]|$)/g, "$1$2");
    s = s.replace(/\+?\(?\d[\d\s().-]{5,}\d/g, (run) => {
        const digits = run.replace(/\D/g, "").length;
        return digits < 7 || /^\d{4}-\d{2}-\d{2}$/.test(run) ? run : "a number shown on screen";
    });
    s = s.replace(/\s+/g, " ").trim();
    if (s.length <= SPOKEN_MAX) return s;
    const cut = s.slice(0, SPOKEN_MAX);
    const end = Math.max(cut.lastIndexOf(". "), cut.lastIndexOf("! "), cut.lastIndexOf("? "));
    return end > SPOKEN_MAX / 3 ? cut.slice(0, end + 1) : `${cut.trimEnd()}…`;
}

/** @param {string} text */
function firstSentence(text) {
    const sentence = text.match(/^.*?[.!?](\s|$)/)?.[0].trim() ?? text;
    return sentence.length > 200 ? `${sentence.slice(0, 199)}…` : sentence;
}

/** How a hand-off's message labels the person's lines. */
const PERSON = "Person: ";
/** How it labels the voice's: by role, not name, since the next call's
 *  voice may have another. */
const VOICE = "Voice: ";

/** Sounds a speaker makes while finding words, whole words only: uh,
 *  um, er, erm, hmm, mm, and their drawn-out spellings. */
const FILLER = /(^|[\s(])(?:u+h+|u+m+|e+r+m*|h+m+|m+h*m+)\b[,.…]*(?=\s|$)/gi;

/**
 * Spoken words without their fillers ("Uh, no, I'd like…" is "No, I'd
 * like…"): nothing else is changed, so the words stay the person's.
 *
 * @param {string} text
 */
export function withoutFillers(text) {
    const kept = text.replace(FILLER, "$1").replace(/\s{2,}/g, " ").trim();
    // a line that began with a filler begins with the next word, capitalized as it would have been
    const led = kept !== "" && text.trimStart().charAt(0).toLowerCase() !== kept.charAt(0).toLowerCase();
    return led ? kept.charAt(0).toUpperCase() + kept.slice(1) : kept;
}

/**
 * The message a hand-off sends: the marker, then what was said, each
 * line labelled with who said it, the person's without their fillers.
 *
 * @param {Line[]} lines
 * @returns {string}
 */
export function handOffMessage(lines) {
    const said = lines
        .filter((line) => line.who !== "note")
        .map((line) => ({ ...line, text: line.who === "you" ? withoutFillers(line.text) : line.text.trim() }))
        .filter((line) => line.text !== "")
        .map((line) => `${line.who === "you" ? PERSON : VOICE}${line.text}${line.cut ? "…" : ""}`);
    if (said.length === 0) said.push("(The voice passed this on with nothing new said since the last request.)");
    return `${MARKER}\n${said.join("\n")}`;
}

/**
 * A message that came by voice, line by line, for the chat to show: the
 * person's and the voice's (one an earlier message names, too). Null for
 * a message that was typed.
 *
 * @param {string} text
 * @returns {{ who: "person" | "voice", text: string }[] | null}
 */
export function voiceLines(text) {
    if (!text.startsWith(`${MARKER}\n`)) return null;
    return text
        .split("\n")
        .slice(1)
        .filter((line) => line.trim() !== "")
        .map((line) => {
            if (line.startsWith(PERSON)) return { who: /** @type {const} */ ("person"), text: line.slice(PERSON.length) };
            // the voice's, by role or by the name an earlier call gave it
            const spoken = /^[A-Z][\w' -]{0,30}: /.exec(line);
            return { who: /** @type {const} */ ("voice"), text: spoken ? line.slice(spoken[0].length) : line };
        });
}

/**
 * What the person said in a hand-off's message, their lines joined;
 * a message that didn't come by voice, as it is.
 *
 * @param {string} text
 * @returns {string}
 */
export function personWords(text) {
    if (!text.startsWith(`${MARKER}\n`)) return text;
    return text
        .split("\n")
        .filter((line) => line.startsWith(PERSON))
        .map((line) => line.slice(PERSON.length))
        .join(" ");
}

/** What each tool is doing, said plainly. @type {Record<string, string>} */
const DOING = {
    run_python: "running code",
    terminal: "running commands",
    test_app: "trying the app",
    view_image: "looking at an image",
    file_read: "reading the code",
    sessions: "handing part of the work to a helper",
};

/** @param {unknown} path */
function fileWords(path) {
    const ext = typeof path === "string" && path.includes(".") ? path.split(".").pop()?.toLowerCase() : "";
    if (ext === "css") return "the styles";
    if (ext === "html") return "the page";
    if (ext === "md") return "some notes";
    if (ext === "json") return "a data file";
    return "the code";
}

/**
 * What a tool call is doing, said plainly: no paths, no code.
 *
 * @param {string} name
 * @param {Record<string, unknown> | undefined} args
 * @returns {string}
 */
export function doingWords(name, args) {
    if (name === "file_write") return `writing ${fileWords(args?.path)}`;
    if (name === "file_edit") return `editing ${fileWords(args?.path)}`;
    return DOING[name] ?? "working";
}

/**
 * What the persona is given to say when a turn ends.
 *
 * @param {string} status  the turn's
 * @param {string} reply  the agent's last words
 * @param {string | null} error
 * @returns {string}
 */
export function outcome(status, reply, error) {
    if (status === "cancelled") return "The builder was stopped before it finished.";
    if (status === "interrupted") return "The builder was cut off before it finished; the person can resume it on screen.";
    if (status !== "completed") return `The builder stopped before finishing${error ? `: ${speakable(error)}` : "."}`;
    const words = speakable(reply);
    return words ? `The builder says: ${words}` : "The builder finished without a word about it; the preview shows what changed.";
}

/** @param {string} content */
function clip(content) {
    return content.length > APPEND_MAX ? `${content.slice(0, APPEND_MAX - 1)}…` : content;
}

export class PersonaBridge {
    #channel;
    #current;
    #home;
    /** What was said since the last hand-off. @type {Line[]} */
    #lines = [];
    /** Hand-offs waiting for the person's words to settle. @type {string[]} */
    #arrived = [];
    /** @type {ReturnType<typeof setTimeout> | null} */
    #settle = null;
    /** @type {HandOff[]} */
    #open = [];
    /** @type {Map<BridgeSession, () => void>} */
    #watching = new Map();
    /** Sessions whose turn running now has said something itself.
     *  @type {Set<BridgeSession>} */
    #spoke = new Set();
    /** Hand-offs waiting for the persona's reply to them: each looks
     *  again as the call's events come. @type {Set<(why: "event" | "start" | "max") => void>} */
    #replyWaits = new Set();
    #replyWait;
    #closed = false;

    /**
     * @param {object} deps
     * @param {Pick<import("./calls.js").Channel, "note">} deps.channel  the call's, to tell the persona through
     * @param {() => BridgeSession | null | Promise<BridgeSession | null>} deps.current  the call's session, where hand-offs go
     * @param {() => string | null} [deps.home]  the call's session's name now: news from any other is named
     * @param {{ startMs: number, maxMs: number }} [deps.replyWait]  how long a hand-off waits for the persona's reply to it (`REPLY_WAIT`); a most of 0 waits for none
     */
    constructor({ channel, current, home = () => null, replyWait = REPLY_WAIT }) {
        this.#channel = channel;
        this.#current = current;
        this.#home = home;
        this.#replyWait = replyWait;
    }

    /**
     * Quiet context for the persona, about no hand-off: the person
     * stepped away, came back, moved the call.
     *
     * @param {string} text
     */
    context(text) {
        if (!this.#closed) void this.#note("context", text);
    }

    /**
     * Something for the persona to act on in a turn of its own, about no
     * hand-off: tell the person where the session stands.
     *
     * @param {string} text
     */
    instruct(text) {
        if (!this.#closed) void this.#note("instruct", text);
    }

    /**
     * Follows `session`, the call's: its turns are told whatever started
     * them.
     *
     * @param {BridgeSession} session
     */
    attend(session) {
        if (!this.#closed) this.#watch(session);
    }

    /** The hand-offs not yet answered, oldest first. */
    get open() {
        return this.#open.map((handOff) => handOff.id);
    }

    /**
     * One of the call's events.
     *
     * @param {import("./calls.js").ChannelEvent} event
     */
    event(event) {
        if (this.#closed) return;
        this.#lines = applyEvent(this.#lines, event);
        if (event.type === "hand-off") this.#arrived.push(event.id);
        this.#takeArrived(false);
        for (const look of [...this.#replyWaits]) look("event");
    }

    /**
     * Words of `session`'s agent for the person (made speakable by the
     * studio's server, a `say` event on its feed): they answer the
     * hand-offs its turn has taken, which end, or, with none open, are
     * told all the same.
     *
     * @param {BridgeSession} session
     * @param {string} words
     */
    speak(session, words) {
        if (this.#closed) return;
        this.#spoke.add(session);
        const taken = this.#open.filter((handOff) => handOff.session === session && handOff.taken);
        if (taken.length > 0) this.#answer(taken, words);
        else void this.#note("tell", this.#named(session, words));
    }

    /** The call is over: nothing more is sent, and no session watched. */
    close() {
        this.#closed = true;
        for (const stop of this.#watching.values()) stop();
        this.#watching.clear();
        for (const handOff of this.#open) if (handOff.timer !== null) clearTimeout(handOff.timer);
        this.#open = [];
        this.#arrived = [];
        if (this.#settle !== null) clearTimeout(this.#settle);
        this.#settle = null;
        for (const look of [...this.#replyWaits]) look("max");
    }

    /** @param {boolean} force  without waiting for the person's words */
    #takeArrived(force) {
        if (this.#arrived.length === 0) return;
        if (!force && this.#lines.some((line) => line.who === "you" && line.live)) {
            this.#settle ??= setTimeout(() => {
                this.#settle = null;
                this.#takeArrived(true);
            }, SETTLE_MS);
            return;
        }
        if (this.#settle !== null) clearTimeout(this.#settle);
        this.#settle = null;
        for (const id of this.#arrived.splice(0)) void this.#handOff(id, this.#window());
    }

    /** What was said since the last hand-off, taken; a reply of the
     *  persona's still arriving stays for the next. */
    #window() {
        const taken = this.#lines.filter((line) => !(line.who === "persona" && line.live));
        this.#lines = this.#lines.filter((line) => line.who === "persona" && line.live);
        return taken.slice(-WINDOW_LINES);
    }

    /**
     * The persona's reply to a hand-off just made, once said: what it
     * said from the hand-off on, up to the person's next words (which
     * stay for the next hand-off). It waits for the reply to begin, a
     * moment, then for it to end, a while at most; a reply still going
     * when the wait ends stays for the next hand-off too.
     *
     * @returns {Promise<Line[]>}
     */
    #replyTo() {
        const { startMs, maxMs } = this.#replyWait;
        if (maxMs <= 0) return Promise.resolve([]);
        return new Promise((resolve) => {
            let began = false;
            /** @type {ReturnType<typeof setTimeout>[]} */
            const timers = [];
            /** @param {"event" | "start" | "max"} why */
            const look = (why) => {
                const replying = this.#lines.some((line) => line.who === "persona" && line.live);
                if (replying) began = true;
                const done = why === "max" || this.#closed || (began ? !replying : why === "start");
                if (!done) return;
                this.#replyWaits.delete(look);
                for (const timer of timers) clearTimeout(timer);
                resolve(this.#takeReply());
            };
            this.#replyWaits.add(look);
            timers.push(setTimeout(() => look("max"), maxMs));
            if (startMs > 0) timers.push(setTimeout(() => look("start"), startMs));
            look(startMs > 0 ? "event" : "start");
        });
    }

    /** The persona's settled lines at the head of what was said, taken. */
    #takeReply() {
        const end = this.#lines.findIndex((line) => line.who !== "persona" || line.live);
        const upTo = end === -1 ? this.#lines.length : end;
        const reply = this.#lines.slice(0, upTo);
        this.#lines = this.#lines.slice(upTo);
        return reply;
    }

    /** @param {string} id @param {Line[]} said */
    async #handOff(id, said) {
        // the persona's reply to the hand-off goes with it, not with the next
        const reply = await this.#replyTo();
        if (this.#closed) return;
        const lines = [...said, ...reply];
        const session = await this.#current();
        if (this.#closed) return;
        if (session === null) return this.#note("answer", NO_SESSION, id);
        /** @type {HandOff} */
        const handOff = { id, session, message: handOffMessage(lines), taken: false, doing: "", said: "", sent: "", sentAt: 0, timer: null };
        this.#open.push(handOff);
        this.#watch(session);
        try {
            await session.say(handOff.message);
        } catch (e) {
            if (!this.#open.includes(handOff)) return;
            this.#drop(handOff);
            await this.#note("answer", `The request couldn't be passed on: ${errorText(e)}`, id);
        }
    }

    /** @param {BridgeSession} session */
    #watch(session) {
        if (this.#watching.has(session)) return;
        this.#watching.set(
            session,
            session.watchTurns((happening) => this.#turn(session, happening)),
        );
    }

    /** @param {BridgeSession} session @param {TurnHappening} happening */
    #turn(session, happening) {
        if (this.#closed) return;
        const mine = this.#open.filter((handOff) => handOff.session === session);
        if (happening.type === "started") {
            this.#spoke.delete(session);
            const handed = mine.filter((handOff) => happening.prompt.includes(handOff.message));
            for (const handOff of handed) if (!handOff.taken) this.#take(handOff);
            if (handed.length === 0) this.#typed(session, happening.prompt);
        } else if (happening.type === "event") {
            this.#progress(session, mine, happening.event);
        } else if (happening.type === "said") {
            this.speak(session, happening.text);
        } else {
            const answered = this.#ended(mine, happening);
            // a turn of the call's session that no hand-off started, and that said nothing, is told as it ends
            if (!answered && !this.#spoke.has(session) && this.#home() === session.name) {
                void this.#note("tell", outcome(happening.status, happening.reply, happening.error));
            }
            this.#spoke.delete(session);
        }
    }

    /**
     * Words the person typed to `session` during the call, told to the
     * persona if it is the call's session (a woken turn opens on none).
     *
     * @param {BridgeSession} session
     * @param {string} text
     */
    #typed(session, text) {
        if (this.#home() !== session.name) return;
        // the files and tabs a message names, on its first lines, aren't words
        const words = speakable(text.replace(/^(\[[^\n]*\]\n)+/, "")).slice(0, 300);
        if (words !== "") void this.#note("context", `The person typed to the builder, not aloud: "${words}"`);
    }

    /** @param {HandOff} handOff */
    #take(handOff) {
        handOff.taken = true;
        handOff.sentAt = Date.now();
    }

    /**
     * @param {BridgeSession} session
     * @param {HandOff[]} mine
     * @param {TurnEvent} event
     */
    #progress(session, mine, event) {
        if (event.kind === "Delivered") {
            for (const note of event.notes) {
                const handed = mine.filter((handOff) => note.text.includes(handOff.message));
                for (const handOff of handed) if (!handOff.taken) this.#take(handOff);
                if (handed.length === 0 && note.kind === "principal") this.#typed(session, note.text);
            }
            return;
        }
        // a turn that took several reports under the latest
        const handOff = mine.filter((h) => h.taken).at(-1);
        if (handOff === undefined) return;
        if (event.kind === "TextDelta") {
            handOff.said += event.text;
            return;
        }
        if (event.kind !== "ToolStarted") return;
        const said = firstSentence(speakable(handOff.said));
        handOff.said = "";
        handOff.doing = `The builder is ${doingWords(event.name, event.args)}.${said ? ` It said: ${said}` : ""}`;
        this.#report(handOff);
    }

    /** @param {HandOff} handOff */
    #report(handOff) {
        if (handOff.doing === handOff.sent) return;
        const wait = handOff.sentAt + PROGRESS_EVERY_MS - Date.now();
        if (wait > 0) {
            handOff.timer ??= setTimeout(() => {
                handOff.timer = null;
                if (this.#open.includes(handOff)) this.#report(handOff);
            }, wait);
            return;
        }
        handOff.sent = handOff.doing;
        handOff.sentAt = Date.now();
        void this.#note("progress", this.#named(handOff.session, handOff.doing), handOff.id);
    }

    /**
     * `text` about `session`, named when the call has moved on from it.
     *
     * @param {BridgeSession} session
     * @param {string} text
     */
    #named(session, text) {
        const home = this.#home();
        return home === null || home === session.name ? text : `In the session "${session.title || session.name}": ${text}`;
    }

    /**
     * Answers the hand-offs a turn's end settles; whether there were any.
     *
     * @param {HandOff[]} mine
     * @param {Extract<TurnHappening, { type: "ended" }>} ended
     */
    #ended(mine, { status, reply, error }) {
        // a turn that didn't complete leaves what it missed with the person,
        // to edit: every hand-off to the session ends with it
        const done = status === "completed" ? mine.filter((handOff) => handOff.taken) : mine;
        if (done.length > 0) this.#answer(done, outcome(status, reply, error));
        return done.length > 0;
    }

    /**
     * End `done`, oldest first: the last with `content`, the rest with a
     * line saying it answers them too.
     *
     * @param {HandOff[]} done
     * @param {string} content
     */
    #answer(done, content) {
        for (const handOff of done) this.#drop(handOff);
        for (const handOff of done.slice(0, -1)) void this.#note("answer", this.#named(handOff.session, TOGETHER), handOff.id);
        const last = done.at(-1);
        if (last !== undefined) void this.#note("answer", this.#named(last.session, content), last.id);
    }

    /** @param {HandOff} handOff */
    #drop(handOff) {
        if (handOff.timer !== null) clearTimeout(handOff.timer);
        handOff.timer = null;
        this.#open = this.#open.filter((h) => h !== handOff);
    }

    /**
     * @param {import("./calls.js").NoteKind} kind
     * @param {string} text
     * @param {string | null} [handOff]  the hand-off it reports on
     */
    async #note(kind, text, handOff = null) {
        try {
            await this.#channel.note(kind, clip(text), handOff);
        } catch (e) {
            // a call that has ended takes nothing more
            console.warn(`couldn't tell the persona (${kind}):`, e);
        }
    }
}
