/**
 * What went wrong, as text: an error's message, or anything else thrown
 * as a string.
 *
 * @param {unknown} e
 * @returns {string}
 */
export function errorText(e) {
    return e instanceof Error ? e.message : String(e);
}

/**
 * Error text in parts, its `https://` links apart so they can be shown
 * as links (a ChatGPT plan's usage limit names where to manage it). A
 * sentence's closing punctuation stays out of the link.
 *
 * @param {string} text
 * @returns {{ text: string, url?: string }[]}
 */
export function linkedParts(text) {
    /** @type {{ text: string, url?: string }[]} */
    const parts = [];
    let at = 0;
    for (const match of text.matchAll(/https:\/\/[^\s<>"')]+[^\s<>"').,;:!?]/g)) {
        const index = match.index ?? 0;
        if (index > at) parts.push({ text: text.slice(at, index) });
        parts.push({ text: match[0], url: match[0] });
        at = index + match[0].length;
    }
    if (at < text.length) parts.push({ text: text.slice(at) });
    return parts;
}
