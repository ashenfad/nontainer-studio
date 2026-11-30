/**
 * The services calls can be made on (`calls.js`), and which of them the
 * studio's server can start calls on: it holds each one's key.
 */

import { api } from './api.js'
import { liveService } from './live-channel.js'
import { phonicService } from './phonic-service.js'

/** @type {import("./calls.js").CallService[]} */
export const SERVICES = [liveService, phonicService]

/**
 * The service `id` names; the first, for one this studio doesn't know.
 *
 * @param {string} id
 */
export function serviceOf(id) {
    return SERVICES.find((service) => service.id === id) ?? SERVICES[0]
}

/**
 * Each service, and whether the studio's server has its key, as it says
 * (`GET /api/calls`); none ready when it can't be asked.
 *
 * @param {typeof api} [ask]
 * @returns {Promise<{ service: import("./calls.js").CallService, ready: boolean }[]>}
 */
export async function servicesNow(ask = api) {
    /** @type {Record<string, boolean>} */
    const ready = {}
    try {
        for (const s of (await ask('/api/calls')).services ?? []) ready[s.id] = s.ready === true
    } catch (e) {
        console.warn("couldn't ask the studio which call services it has:", e)
    }
    return SERVICES.map((service) => ({ service, ready: ready[service.id] === true }))
}
