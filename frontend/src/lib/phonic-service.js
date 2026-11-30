/**
 * Phonic as a call service (`calls.js`), known without its channel: the
 * channel (`phonic-channel.js`) loads only as a call on it connects.
 *
 * Phonic's API answers only its own site's pages, so a page can't start
 * a call on a key: the studio's server holds the account's key
 * (`PHONIC_API_KEY`) and mints each call a session token, and the page
 * opens Phonic's socket with it.
 */

import { deferredChannel, voiceName } from "./calls.js";

/** Where the studio's server mints a Phonic session token. */
export const TOKEN_URL = "/api/calls/phonic/token";

/** The voice calls use unless the person picks another: Phonic's default. */
export const PHONIC_VOICE = "sabrina";
/** Voices to offer, its default first: English voices from Phonic's list
 *  (`GET /v1/voices`). A voice it doesn't know refuses the call as it
 *  starts. */
export const PHONIC_VOICES = ["sabrina", "grant", "shelby", "mason", "virginia", "eleanor", "nolan", "amelia", "william", "michelle"];

/** Phonic, or the studio's server, turned a call away, in words for the person. */
export class PhonicError extends Error {
    /** @param {string} message */
    constructor(message) {
        super(message);
        this.name = "PhonicError";
    }
}

/**
 * Why the server didn't mint, from its answer.
 *
 * @param {number} status
 * @param {any} body
 */
export function phonicRefusal(status, body) {
    const error = typeof body?.error === "string" ? body.error : body?.error?.code;
    if (error === "no_key") return "The studio's server has no Phonic key: set PHONIC_API_KEY where it runs, and restart it.";
    if (error === "too_many") return `Too many calls started in the last minute: try again in ${body.retry_after_seconds ?? 60}s.`;
    if (error === "timeout") return "Phonic didn't answer the studio's server in time: call again.";
    if (error === "unreachable") return "The studio's server couldn't reach Phonic.";
    if (error === "refused") {
        const said = body.phonic?.error?.message ?? (typeof body.phonic === "string" ? body.phonic : null);
        return `Phonic refused the studio's key (${body.status})${said ? `: ${said}` : "."}`;
    }
    if (status === 403) return "The studio's server only starts calls for its own page.";
    return `The studio's server answered ${status}${body?.detail ? `: ${body.detail}` : "."}`;
}

/**
 * A session token for one call, from the studio's server.
 *
 * @param {typeof fetch} [fetchImpl]
 * @returns {Promise<string>}
 * @throws {PhonicError}
 */
export async function mintPhonicToken(fetchImpl = (u, i) => fetch(u, i)) {
    let response;
    try {
        response = await fetchImpl(TOKEN_URL, {
            method: "POST",
            headers: { "content-type": "application/json" },
            body: "{}",
        });
    } catch {
        throw new PhonicError("The studio's server couldn't be reached to start the call.");
    }
    const body = await response.json().catch(() => null);
    if (!response.ok) throw new PhonicError(phonicRefusal(response.status, body));
    if (typeof body?.token !== "string") throw new PhonicError("The studio's server answered without a token.");
    return body.token;
}

/** Phonic, its tokens from the studio's server.
 *  @type {import("./calls.js").CallService} */
export const phonicService = {
    id: "phonic",
    label: "Phonic",
    voices: PHONIC_VOICES,
    open: ({ voice }) => {
        const chosen = voice || PHONIC_VOICE;
        return deferredChannel(
            async () => (await import("./phonic-channel.js")).phonicChannel({ voice: chosen, mint: () => mintPhonicToken() }),
            { name: voiceName(chosen), hasFace: false },
        );
    },
};
