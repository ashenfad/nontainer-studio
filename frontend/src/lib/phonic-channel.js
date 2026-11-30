/**
 * Phonic as a call channel (`calls.js`): a speech-to-speech model over a
 * WebSocket, its session token minted by the studio's server
 * (`phonic-service.js`).
 *
 * Phonic has no delegation protocol and no media tracks, so this adapter
 * does what GPT-Live's service does for it:
 *
 * - A hand-off is a call to the voice's one tool, `hand_off`, which runs
 *   in the background (`async`): the studio answers it at once with
 *   "the builder has it", and the voice says so once, before the call
 *   (`require_speech_before_tool_call`), never again after it.
 * - Quiet context and progress are system messages
 *   (`add_system_message`), which the voice keeps without speaking.
 *   An answer, something to tell and an instruction ask for a reply
 *   (`generate_reply`), held until the voice and the person are quiet:
 *   one sent while the voice speaks cuts it off mid-sentence.
 * - A reply the studio asks for can't hand off: the tool is taken away
 *   for it (`update_tools_subset`) and given back as the person speaks.
 *   Asked to greet with a recap of a request that failed, the voice
 *   otherwise handed it off again on its own, whatever its prompt said.
 * - The page captures the microphone (an AudioWorklet, PCM16 at 16 kHz
 *   in 20-ms chunks, sent all the time, silence while muted: Phonic
 *   closes a socket that goes quiet) and plays the voice (PCM16 at
 *   24 kHz, queued, the queue cleared on `interrupted_response`).
 *
 * The person's words arrive word by word (`input_text`) and settle as
 * they stop speaking; the voice's arrive with its audio, paced as it
 * speaks. A connection that drops is resumed on a new token, the same
 * conversation, within the 30 seconds Phonic holds it.
 */

import { voiceName } from "./calls.js";
import { errorText } from "./errors.js";
import { base64Of, playback, startCapture } from "./pcm-audio.js";
import { PHONIC_VOICE, PhonicError } from "./phonic-service.js";

const PHONIC_WS = "wss://api.phonic.ai/v1/sts/ws";
/** The microphone's rate, as Phonic takes it. */
export const IN_RATE = 16_000;
/** The voice's rate, as Phonic sends it. */
export const OUT_RATE = 24_000;
/** How much audio each message carries: Phonic refuses more than 40 ms. */
const CHUNK_MS = 20;
/** How long after the person stops speaking their words settle: the
 *  last word can come just after Phonic says they stopped. */
export const SETTLE_YOU_MS = 400;
/** How long a call may take to start. */
const START_MS = 20_000;
/** How long a goodbye may play before a call the voice ended closes. */
const GOODBYE_MS = 10_000;
/** How many times in a row a dropped connection is resumed. */
const RESUMES = 3;
/** How long a reply asked for may take to start before the next may be asked. */
const REPLY_MS = 8_000;
/** How long the voice may take to start its own reply, once the person
 *  has spoken or a hand-off has come, before a reply is asked for over
 *  it: one asked for then cuts off the line it was about to say. */
const DUE_MS = 2_000;
/** How long a call may sit silent before Phonic ends it: long, since the
 *  builder can work for many minutes (and silence past 10 s bills at a
 *  twentieth). */
const QUIET_SECONDS = 3600;

/**
 * What the voice is told it is, by the name of its voice, and how to work
 * with the studio: GPT-Live's prompt, with the builder as a tool whose
 * progress and answers come later as system messages.
 *
 * @param {string} name
 */
export const phonicInstructions = (name) => `You are ${name}, the voice of nontainer studio: a calm, friendly voice assistant in a workbench where a builder, an AI agent, makes apps and does tasks in the person's workspace while they watch a live preview. You talk with the person; the builder does the work.
Speak warmly and naturally, at an unhurried pace. Be clear and direct, not overly cheerful. Keep replies short: the person is building, not chatting.

The builder is reached through one tool, hand_off. It makes, changes, checks, fixes and explains anything in the app or the workspace (its pages, code, files and data), runs and tests the app, and looks things up.
Call hand_off when:
- The person asks to make, change, check, fix, explain or look into anything in the app or the workspace.
- A correction or an addition changes work already requested: hand it off as a request of its own.
- The person answers a question the builder asked.
Don't call it when:
- The person greets you, chats, or asks what the builder is doing: answer from what you know.
- You need a brief clarification to understand the request: ask one short question first.
- The person hasn't asked. Never hand off on your own, from a recap or an answer, even to try again something that didn't work: offer, and wait for them to say yes.
Each request you hand off is its own task: call hand_off for a new one as soon as you know it, even while earlier ones are still running.
A hand_off runs in the background and takes minutes. Its progress and its answer come back later as system messages starting "[studio]". Keep talking with the person meanwhile.

While the builder works:
- As you hand off, say you're passing it on, as in "I'll get the builder on that", never that it's done. Then stay mostly quiet.
- System messages starting "[studio]" (progress, where the session stands, what the person typed) are for you, not the person's words. Mention one now and then when it helps; don't narrate every step.
- Each answer you get is about one request. Never say a request is done until its own answer comes, and tell each answer briefly in your own words, without adding to it.
- When the builder asks a question, put it to the person and hand their answer back. Never answer for them, and never guess what they want.

Report only what the builder said. Don't claim to see the app or the files.
Never ask the person to say a key, a password or a code out loud.
Exact things, like a web address, a file name or a long number, are easier typed: suggest the text box for those. If an important name or number is unclear, ask about that part; don't guess.
Keep listening while the person pauses to think. Don't treat a cough, music, typing or nearby conversation as a request.
Use an answer the builder already gave when it still answers the question.`;

/** The voice's one tool, defined inline. Its argument is a hint: the
 *  bridge sends the person's own lines. */
export const HAND_OFF = {
    type: "custom_websocket",
    execution_mode: "async",
    require_speech_before_tool_call: true,
    forbid_speech_after_tool_call: true,
    tool_call_output_timeout_ms: 5000,
    tool_schema: {
        type: "function",
        function: {
            name: "hand_off",
            description: "Hand the person's request to the builder, the agent that does the work. It runs in the background: its progress and its answer come back later as [studio] system messages.",
            parameters: {
                type: "object",
                properties: { request: { type: "string", description: "the request, in the person's words" } },
                required: ["request"],
                additionalProperties: false,
            },
            strict: true,
        },
    },
};

/** What a reply the studio asks for ends with: the voice can't hand off
 *  in it, and without being told so it says it will anyway. */
const NO_HAND_OFF = "You can't hand anything off in this reply. If something should be done, ask the person whether they want it: their yes is handed off.";

/** What a hand-off is answered with at once. */
const HANDED_OFF = "The builder has the request and is working on it. Its progress and answer come later as [studio] system messages: don't guess the result.";

/**
 * The first message on a connection: the voice, the persona, the tool,
 * the audio's formats, and silence that never ends the call.
 *
 * @param {{ voice: string, model?: string }} options
 */
export function configOf({ voice, model = "" }) {
    return {
        type: "config",
        ...(model !== "" && { model }),
        system_prompt: phonicInstructions(voiceName(voice)),
        voice_id: voice,
        input_format: `pcm_${IN_RATE}`,
        output_format: `pcm_${OUT_RATE}`,
        no_input_end_conversation_sec: QUIET_SECONDS,
        tools: [HAND_OFF],
    };
}

/** A note for the voice, marked as the studio's. @param {string} text */
export const studioLine = (text) => `[studio] ${text}`;

/**
 * Why Phonic closed a connection, from its close code and reason.
 *
 * @param {number} code
 * @param {string} reason
 */
export function endWords(code, reason) {
    const why = reason ? `: ${reason}` : ".";
    if (code === 1000) return "The call ended.";
    if (code === 4001) return "The call was cancelled.";
    if (code === 4500) return "The call ended after a long silence.";
    if (code === 4505) return "The call reached its time limit.";
    if (code === 4506) return "The call ended: no audio reached Phonic for a while.";
    if (code === 4800) return "The call couldn't be resumed: Phonic had let it go.";
    if (code === 4004) return "Phonic has no room for a call right now: try again later.";
    if (code === 4010) return "Too many calls at once on this Phonic account: try again later.";
    if (code === 4429) return "Phonic turned the call away: too many requests. Try again later.";
    if (code === 1008) return `Phonic refused the call's token${why}`;
    if ((code >= 4100 && code <= 4108) || (code >= 4300 && code <= 4323)) return `Phonic refused the call's settings${why}`;
    if ((code >= 4501 && code <= 4504) || code === 4206) return `The call ended on Phonic's side${why}`;
    return "The connection was lost.";
}

/** Whether a close can be resumed: severed, or Phonic's edge restarting.
 *  @param {number} code @param {string} reason */
export const resumable = (code, reason) => code === 1006 || code === 1012 || (code === 1001 && /restarting/i.test(reason));

/**
 * Why a call couldn't start, in words for the person.
 *
 * @param {unknown} error
 */
export function startFailure(error) {
    if (error instanceof PhonicError) return error.message;
    const name = /** @type {{ name?: unknown }} */ (error)?.name;
    if (name === "NotAllowedError" || name === "SecurityError") return "The browser didn't allow the microphone: allow it for this site and call again.";
    if (name === "NotFoundError") return "No microphone found.";
    if (name === "NotReadableError") return "The microphone is in use by another app.";
    return errorText(error);
}

/**
 * Reads Phonic's messages as the channel's events, and tells the channel
 * what only it acts on (audio to play, an interruption, a hand-off's
 * words, the voice going quiet). The person's words settle shortly after
 * they stop speaking, or as the voice starts or a hand-off comes; the
 * voice's end with its turn, cut when it was spoken over.
 *
 * @param {(event: import("./calls.js").ChannelEvent) => void} emit
 * @param {{
 *   audio?: (base64: string) => void,
 *   interrupted?: () => void,
 *   handOff?: (id: string, request: string) => void,
 *   quiet?: () => void,
 *   ended?: () => void,
 * }} [hooks]
 * @param {{ setTimer?: typeof setTimeout, clearTimer?: typeof clearTimeout }} [timers]
 */
export function phonicReader(emit, hooks = {}, { setTimer = setTimeout, clearTimer = clearTimeout } = {}) {
    let you = "";
    let youOn = false;
    /** Whether Phonic said the person stopped: words after it settle soon. */
    let youStopped = false;
    /** @type {ReturnType<typeof setTimeout> | null} */
    let youTimer = null;
    let persona = false;
    const settleYou = () => {
        if (youTimer !== null) clearTimer(youTimer);
        youTimer = null;
        youStopped = false;
        if (!youOn) return;
        if (you.trim() !== "") emit({ type: "you-done", text: you.trim() });
        emit({ type: "speaking", who: "you", speaking: false });
        you = "";
        youOn = false;
    };
    const startYou = () => {
        if (youOn) return;
        youOn = true;
        emit({ type: "speaking", who: "you", speaking: true });
    };
    const startPersona = () => {
        if (persona) return;
        settleYou();
        persona = true;
        emit({ type: "speaking", who: "persona", speaking: true });
    };
    /** @param {boolean} cut */
    const endPersona = (cut) => {
        if (!persona) return;
        emit({ type: "persona-done", cut });
        emit({ type: "speaking", who: "persona", speaking: false });
        persona = false;
    };
    /** @param {any} m  a server message */
    const read = (m) => {
        switch (m?.type) {
            case "user_started_speaking":
                if (youTimer !== null) clearTimer(youTimer);
                youTimer = null;
                youStopped = false;
                startYou();
                break;
            case "input_text": {
                const text = String(m.text ?? "");
                if (text === "") break;
                startYou();
                const delta = you !== "" && !/\s$/.test(you) && !/^\s/.test(text) ? ` ${text}` : text;
                you += delta;
                emit({ type: "you", delta });
                if (youStopped) {
                    if (youTimer !== null) clearTimer(youTimer);
                    youTimer = setTimer(settleYou, SETTLE_YOU_MS);
                }
                break;
            }
            case "user_finished_speaking":
                youStopped = true;
                if (youTimer !== null) clearTimer(youTimer);
                youTimer = setTimer(settleYou, SETTLE_YOU_MS);
                break;
            case "tool_call":
                settleYou();
                if (m.tool_name === HAND_OFF.tool_schema.function.name && typeof m.tool_call_id === "string") {
                    hooks.handOff?.(m.tool_call_id, String(m.parameters?.request ?? ""));
                    emit({ type: "hand-off", id: m.tool_call_id });
                }
                break;
            case "assistant_started_speaking":
                startPersona();
                break;
            case "audio_chunk":
                if (typeof m.audio === "string" && m.audio !== "") hooks.audio?.(m.audio);
                if (typeof m.text === "string" && m.text !== "") {
                    startPersona();
                    emit({ type: "persona", delta: m.text });
                }
                break;
            case "assistant_finished_speaking":
                endPersona(false);
                hooks.quiet?.();
                break;
            case "interrupted_response":
                hooks.interrupted?.();
                endPersona(true);
                break;
            case "assistant_chose_not_to_respond":
                hooks.quiet?.();
                break;
            case "assistant_ended_conversation":
                hooks.ended?.();
                break;
            case "warning":
                console.warn("Phonic:", m.warning?.message ?? m);
                break;
            case "tool_call_interrupted":
                console.warn("Phonic interrupted a hand-off:", m.tool_call_id);
                break;
        }
    };
    /** Settles whatever was arriving: the call is ending. */
    read.flush = () => {
        settleYou();
        endPersona(false);
    };
    return read;
}

/**
 * A call on Phonic.
 *
 * @param {object} options
 * @param {() => Promise<string>} options.mint  a session token, minted by the studio's server
 * @param {string} [options.voice]
 * @param {string} [options.model]  Phonic's default unless named
 * @param {(constraints: MediaStreamConstraints) => Promise<MediaStream>} [options.getUserMedia]
 * @param {(url: string) => WebSocket} [options.socket]
 * @returns {import("./calls.js").Channel}
 */
export function phonicChannel({
    mint,
    voice = PHONIC_VOICE,
    model = "",
    getUserMedia = (constraints) => navigator.mediaDevices.getUserMedia(constraints),
    socket = (url) => new WebSocket(url),
}) {
    /** @type {Set<(event: import("./calls.js").ChannelEvent) => void>} */
    const handlers = new Set();
    /** @param {import("./calls.js").ChannelEvent} event */
    const emit = (event) => {
        for (const handler of handlers) handler(event);
    };
    /** @type {ReturnType<typeof playback> | null} */
    let player = null;
    /** @type {{ stop: () => void } | null} */
    let capture = null;
    /** @type {MediaStream | null} */
    let mic = null;
    /** @type {WebSocket | null} */
    let ws = null;
    /** @type {string | null} */
    let conversation = null;
    let muted = false;
    let over = false;
    let resumes = 0;
    /** Each open hand-off's request, in the voice's words, by its id. */
    const requests = new Map();
    /** What should be said, held until the voice and the person are quiet. */
    const held = /** @type {string[]} */ ([]);
    let youSpeaking = false;
    let personaSpeaking = false;
    /** A reply asked for and not yet begun, with when it was asked. */
    let asked = 0;
    /** The voice's own reply due (the person spoke, or handed off), and since when. */
    let due = 0;
    /** Whether the voice can hand off now: not in a reply the studio asked for. */
    let canHandOff = true;

    /** @param {Record<string, unknown>} message */
    const send = (message) => {
        if (ws?.readyState === WebSocket.OPEN) ws.send(JSON.stringify(message));
    };
    /** @param {boolean} on */
    const handOffs = (on) => {
        if (on === canHandOff) return;
        canHandOff = on;
        send({ type: "update_tools_subset", tools: on ? [HAND_OFF.tool_schema.function.name] : [] });
    };
    /** @type {ReturnType<typeof setTimeout> | null} */
    let retry = null;
    const speakHeld = () => {
        if (retry !== null) clearTimeout(retry);
        retry = null;
        // either speaking: its end asks again
        if (held.length === 0 || over || youSpeaking || personaSpeaking) return;
        // the voice's last words still playing, its own reply due, or one asked for and not yet begun: ask again after
        const now = Date.now();
        const wait = player?.busy() ? 150 : Math.max(due !== 0 ? DUE_MS - (now - due) : 0, asked !== 0 ? REPLY_MS - (now - asked) : 0);
        if (wait > 0) {
            retry = setTimeout(speakHeld, wait);
            return;
        }
        asked = Date.now();
        // only the person's words are handed off: the studio's reply can't
        handOffs(false);
        send({ type: "generate_reply", system_message: [...held.splice(0), studioLine(NO_HAND_OFF)].join("\n\n") });
    };
    /** Asks again once what is queued has played. */
    const speakSoon = () => setTimeout(speakHeld, 300);

    const read = phonicReader(
        (event) => {
            if (event.type === "speaking" && event.who === "you") {
                youSpeaking = event.speaking;
                if (event.speaking) handOffs(true);
            }
            if (event.type === "speaking" && event.who === "persona") {
                personaSpeaking = event.speaking;
                if (event.speaking) asked = due = 0;
            }
            if (event.type === "you-done" || event.type === "hand-off") due = Date.now();
            emit(event);
            if (event.type === "you-done") speakSoon();
        },
        {
            audio: (b64) => player?.push(b64),
            interrupted: () => player?.clear(),
            handOff: (id, request) => {
                requests.set(id, request);
                send({ type: "tool_call_output", tool_call_id: id, output: HANDED_OFF });
            },
            quiet: () => {
                asked = due = 0;
                speakSoon();
            },
            // Phonic leaves the socket open for the page to close, once the goodbye has played
            ended: () => {
                const finish = (waited = 0) => {
                    if (over) return;
                    if (player?.busy() && waited < GOODBYE_MS) {
                        setTimeout(() => finish(waited + 150), 150);
                        return;
                    }
                    emit({ type: "ended", why: `${voiceName(voice)} ended the call.` });
                    close();
                };
                finish();
            },
        },
    );

    const close = () => {
        if (over) return;
        over = true;
        if (retry !== null) clearTimeout(retry);
        read.flush();
        ws?.close(1000);
        capture?.stop();
        player?.close();
        for (const track of mic?.getTracks() ?? []) track.stop();
        emit({ type: "closed" });
    };

    /**
     * Opens a connection on a new token: a new conversation, or `resume`'s.
     *
     * @param {string | null} resume
     */
    const connectSocket = async (resume) => {
        const token = await mint();
        if (over) return;
        await new Promise((resolve, reject) => {
            const query = `session_token=${encodeURIComponent(token)}${resume === null ? "" : `&reconnect_conv_id=${encodeURIComponent(resume)}`}`;
            const s = socket(`${PHONIC_WS}?${query}`);
            ws = s;
            let ready = false;
            let refusal = "";
            const timer = setTimeout(() => {
                reject(new PhonicError("Phonic didn't start the call in time."));
                s.close();
            }, START_MS);
            const begin = () => {
                if (ready) return;
                ready = true;
                resumes = 0;
                clearTimeout(timer);
                resolve(undefined);
            };
            s.addEventListener("open", () => {
                if (resume === null) s.send(JSON.stringify(configOf({ voice, model })));
            });
            s.addEventListener("message", (e) => {
                let m;
                try {
                    m = JSON.parse(String(e.data));
                } catch {
                    console.warn("Phonic: a message the studio couldn't read");
                    return;
                }
                if (m.type === "conversation_created" && typeof m.conversation_id === "string") conversation = m.conversation_id;
                if (m.type === "ready_to_start_conversation" || m.type === "conversation_reconnected") begin();
                if (m.type === "error") {
                    const params = m.param_errors ? Object.entries(m.param_errors).map(([k, v]) => `${k}: ${v}`).join("; ") : "";
                    refusal = `${m.error?.message ?? "an error"}${params ? ` (${params})` : ""}`;
                    console.warn("Phonic error:", refusal);
                }
                read(m);
            });
            s.addEventListener("close", (e) => {
                clearTimeout(timer);
                if (!ready) {
                    reject(new PhonicError(refusal !== "" ? `Phonic refused the call: ${refusal}` : endWords(e.code, e.reason)));
                    return;
                }
                if (ws !== s || over) return;
                if (conversation !== null && resumable(e.code, e.reason) && resumes < RESUMES) void resumeCall();
                else {
                    emit({ type: "ended", why: endWords(e.code, e.reason) });
                    close();
                }
            });
        });
    };

    /** The same conversation on another connection, after a pause that grows. */
    const resumeCall = async () => {
        if (over || conversation === null) return;
        resumes++;
        emit({ type: "network", quality: "lost" });
        await new Promise((r) => setTimeout(r, 500 * 2 ** (resumes - 1)));
        try {
            await connectSocket(conversation);
            if (!over) emit({ type: "network", quality: "good" });
        } catch (error) {
            if (resumes < RESUMES && !over) return resumeCall();
            emit({ type: "ended", why: errorText(error) });
            close();
        }
    };

    const start = async () => {
        // made now, while the click that started the call still counts
        player = playback(OUT_RATE);
        void player.resume();
        const opened = await getUserMedia({ audio: { channelCount: 1, echoCancellation: true, noiseSuppression: true, autoGainControl: true } });
        mic = opened;
        if (over) {
            for (const track of opened.getTracks()) track.stop();
            return;
        }
        await connectSocket(null);
        if (over) return;
        // sent all the time, silence while muted: Phonic closes a socket that goes quiet
        const silence = base64Of(new ArrayBuffer(Math.round((IN_RATE * CHUNK_MS) / 1000) * 2));
        const started = await startCapture(opened, (chunk) => send({ type: "audio_chunk", audio: muted ? silence : chunk }), { rate: IN_RATE, chunkMs: CHUNK_MS });
        // hung up while the capture started: the call's close has run, so this stops it
        if (over) {
            started.stop();
            return;
        }
        capture = started;
        emit({ type: "connected" });
        emit({ type: "ready" });
    };

    return {
        name: voiceName(voice),
        hasFace: false,
        listen(handler) {
            handlers.add(handler);
            return () => {
                handlers.delete(handler);
            };
        },
        async connect() {
            try {
                await start();
            } catch (error) {
                close();
                throw error;
            }
        },
        async disconnect() {
            if (!over) emit({ type: "ended", why: "You hung up." });
            close();
        },
        async note(kind, text, handOff = null) {
            const request = handOff !== null ? requests.get(handOff) : undefined;
            const about = request ? ` the request "${request}"` : " a request";
            if (kind === "context") send({ type: "add_system_message", system_message: studioLine(text) });
            else if (kind === "progress") send({ type: "add_system_message", system_message: studioLine(handOff === null ? text : `Progress on${about}: ${text}`) });
            else {
                if (kind === "answer" && handOff !== null) requests.delete(handOff);
                if (kind === "answer") held.push(studioLine(`The builder's answer to${about}: ${text}\nTell the person briefly, in your own words.`));
                else if (kind === "tell") held.push(studioLine(`${text}\nTell the person briefly, in your own words.`));
                else held.push(studioLine(text));
                speakHeld();
            }
        },
        async respond(instructions) {
            held.push(studioLine(instructions));
            speakHeld();
        },
        async setMuted(next) {
            muted = next;
            // muted, the chunks still go, as silence: Phonic closes a socket that goes quiet
            for (const track of mic?.getAudioTracks() ?? []) track.enabled = !next;
            return muted;
        },
        show() {
            // the voice plays through the Web Audio API, not a media element
        },
        streams: () => ({ you: mic, persona: player?.stream ?? null }),
        explain: startFailure,
    };
}
