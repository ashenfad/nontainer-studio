/**
 * A call with a voice in front of a session, whatever service carries
 * it: what the studio needs of the service (a channel, one per call),
 * and what the service tells the studio (its events). The call, the
 * bridge and the views speak in these terms only; an adapter per service
 * turns them into the service's own (GPT-Live's, `live-channel.js`, and
 * Phonic's, `phonic-channel.js`), and `call-services.js` lists the
 * services.
 */

import { errorText } from "./errors.js";

/**
 * A voice's name, from what its service calls it (`marin` is Marin). A
 * name belongs to one call: the next may be another voice, so none is
 * kept in a session, which says `Voice` for whichever it was.
 *
 * @param {string} voice
 */
export function voiceName(voice) {
    const name = voice.trim();
    return name === "" ? "the voice" : name.charAt(0).toUpperCase() + name.slice(1);
}

/**
 * What the studio tells the voice:
 *
 * - `context`: quiet, about no hand-off (a recap, the person stepped
 *   away, what they typed)
 * - `progress`: quiet, about a hand-off still open
 * - `answer`: a hand-off's answer, which closes it
 * - `tell`: something for the person, about no hand-off
 * - `instruct`: something to act on now, in a turn of its own
 *
 * @typedef {"context" | "progress" | "answer" | "tell" | "instruct"} NoteKind
 */

/**
 * What a service tells the studio.
 *
 * The words: the person's arriving (`you`) and settled (`you-done`, which
 * may replace an earlier reading, by its id), the voice's arriving
 * (`persona`) and ended (`persona-done`, cut when it was spoken over or
 * revised); and a hand-off of the person's request, by its id.
 *
 * The call: connected; waiting for room (`queued`); its face getting
 * ready (`preparing`); ready to talk (`ready`: its face in view, or
 * connected, for a voice alone); who is speaking; the time left when it
 * is capped; slow to join; a microphone that is on but silent; the
 * network's quality; its end, with words for the person (`ended`); and
 * over (`closed`).
 *
 * @typedef {(
 *   | { type: "you", delta: string }
 *   | { type: "you-done", text: string, id?: string, replaces?: string }
 *   | { type: "persona", delta: string }
 *   | { type: "persona-done", cut: boolean }
 *   | { type: "hand-off", id: string }
 *   | { type: "connected" }
 *   | { type: "queued" }
 *   | { type: "preparing" }
 *   | { type: "ready" }
 *   | { type: "speaking", who: "you" | "persona", speaking: boolean }
 *   | { type: "time-left", seconds: number }
 *   | { type: "slow" }
 *   | { type: "mic-silent", silent: boolean }
 *   | { type: "network", quality: "good" | "poor" | "lost" }
 *   | { type: "ended", why: string }
 *   | { type: "closed" }
 * )} ChannelEvent
 */

/**
 * One call on a service.
 *
 * @typedef {object} Channel
 * @property {string} name  the voice's name on this call, as the person hears it
 * @property {boolean} hasFace  whether the voice comes with video
 * @property {(handler: (event: ChannelEvent) => void) => () => void} listen  subscribed before `connect`, it sees the call's first events
 * @property {() => Promise<void>} connect  rejects when the call can't start (`explain` says why)
 * @property {() => Promise<void>} disconnect
 * @property {(kind: NoteKind, text: string, handOff?: string | null) => Promise<void>} note
 * @property {(instructions: string) => Promise<void>} respond  has the voice speak now, on these instructions
 * @property {(muted: boolean) => Promise<boolean>} setMuted  the microphone; whether it is muted after
 * @property {(media: { video: HTMLVideoElement | null, audio: HTMLAudioElement | null }) => void} show  plays the voice (and face) in these elements, from when they can
 * @property {() => { you: MediaStream | null, persona: MediaStream | null }} [streams]  the audio both ways, for a voice without a face to move with
 * @property {(error: unknown) => string} explain  why a start failed, in words for the person
 */

/**
 * A service calls can be made on.
 *
 * @typedef {object} CallService
 * @property {string} id  as the studio's server names it (`GET /api/calls`)
 * @property {string} label
 * @property {string[]} voices  the voices it offers, its default first
 * @property {(options: { voice: string }) => Channel} open  a channel for one call
 */

/**
 * A channel whose service's code loads as the call connects, so a page
 * that makes no call never loads it: its name and whether it has a face
 * are known at once, and the rest is `load`'s channel's, once it has
 * come. What is shown or listened to before then reaches it as it comes;
 * a note before then has no call to go to. Hung up while it loads, the
 * call never starts.
 *
 * @param {() => Promise<Channel>} load
 * @param {{ name: string, hasFace: boolean }} known
 * @returns {Channel}
 */
export function deferredChannel(load, { name, hasFace }) {
    /** @type {Channel | null} */
    let inner = null;
    /** Each listener, and how to stop it on the loaded channel.
     *  @type {Map<(event: ChannelEvent) => void, (() => void) | null>} */
    const listeners = new Map();
    /** @type {Parameters<Channel["show"]>[0] | null} */
    let media = null;
    let hungUp = false;
    return {
        name,
        hasFace,
        listen(handler) {
            listeners.set(handler, inner?.listen(handler) ?? null);
            return () => {
                listeners.get(handler)?.();
                listeners.delete(handler);
            };
        },
        async connect() {
            const loaded = await load();
            if (hungUp) throw new Error("The call was hung up before it connected.");
            inner = loaded;
            for (const handler of listeners.keys()) listeners.set(handler, loaded.listen(handler));
            if (media !== null) loaded.show(media);
            await loaded.connect();
        },
        async disconnect() {
            hungUp = true;
            await inner?.disconnect();
        },
        async note(kind, text, handOff = null) {
            await inner?.note(kind, text, handOff);
        },
        async respond(instructions) {
            await inner?.respond(instructions);
        },
        async setMuted(muted) {
            return inner === null ? muted : inner.setMuted(muted);
        },
        show(next) {
            media = next;
            inner?.show(next);
        },
        streams: () => inner?.streams?.() ?? { you: null, persona: null },
        explain: (error) => (inner === null ? errorText(error) : inner.explain(error)),
    };
}
