/** The small Markdown the chat answers are written in: paragraphs, headings, lists, quotes, code, tables, rules, and
 *  bold, italic, struck, code and link inline. While an answer streams, half-written markers already count as closed. */

export type Inline =
    | { type: 'text'; text: string }
    | { type: 'strong'; children: Inline[] }
    | { type: 'em'; children: Inline[] }
    | { type: 'del'; children: Inline[] }
    | { type: 'code'; text: string }
    | { type: 'link'; href?: string; children: Inline[] }

export type Block =
    | { type: 'p'; text: string }
    | { type: 'quote'; text: string }
    | { type: 'h'; level: number; text: string }
    | { type: 'ul'; start: number; items: string[]; depths: number[] }
    | { type: 'ol'; start: number; items: string[]; depths: number[] }
    | { type: 'code'; lang: string; text: string }
    | { type: 'hr' }
    | { type: 'table'; align: Align[]; head: string[]; rows: string[][] }

export type Align = 'left' | 'center' | 'right' | undefined

const FENCE = /^\s*```(.*)$/
const HEADING = /^(#{1,6})\s+(.*)$/
const QUOTE = /^>\s?(.*)$/
const BULLET = /^\s*[-*+]\s+(.*)$/
const ORDERED = /^\s*(\d+)[.)]\s+(.*)$/
const SAFE_HREF = /^(?:https?:\/\/|mailto:|\/(?![/\\])|#)/i
const RULE = /^\s*([-*_])(\s*\1){2,}\s*$/
const ROW = /^\s*\|/
// the line under a table's head, like |---|:--:|---:|
const DIVIDER = /^\s*\|?\s*:?-+:?\s*(\|\s*:?-+:?\s*)*\|?\s*$/
// a divider still arriving while the answer streams
const PARTIAL_DIVIDER = /^\s*\|?[\s:|-]*$/

const startsBlock = (line: string) =>
    FENCE.test(line) || HEADING.test(line) || QUOTE.test(line) || BULLET.test(line) || ORDERED.test(line) || RULE.test(line) || ROW.test(line)

// a cell's own pipes are written \| (an even run of backslashes before | leaves the pipe unescaped)
export function cells(line: string): string[] {
    const s = line.trim()
    const out: string[] = []
    const start = s.startsWith('|') ? 1 : 0
    let end = s.length
    if (end > start && s[end - 1] === '|') {
        let bs = 0
        for (let k = end - 2; k >= start && s[k] === '\\'; k -= 1) bs += 1
        if (bs % 2 === 0) end -= 1
    }
    let cur = ''
    for (let i = start; i < end; i += 1) {
        if (s[i] === '\\') {
            let j = i
            while (j < end && s[j] === '\\') j += 1
            if (j < end && s[j] === '|') {
                const bs = j - i
                if (bs % 2 === 1) {
                    cur += '\\'.repeat(bs - 1) + '|'
                    i = j
                } else {
                    cur += '\\'.repeat(bs)
                    i = j - 1
                }
            } else {
                cur += s.slice(i, j)
                i = j - 1
            }
        } else if (s[i] === '|') {
            out.push(cur.trim())
            cur = ''
        } else {
            cur += s[i]
        }
    }
    out.push(cur.trim())
    return out
}

const indent = (line: string) => Math.min(3, Math.floor(line.replace(/\t/g, '    ').search(/\S|$/) / 2))

export function parseBlocks(src: string, final = true): Block[] {
    const lines = src.split('\n')
    const blocks: Block[] = []
    let i = 0
    while (i < lines.length) {
        const line = lines[i]
        const fence = line.match(FENCE)
        if (fence) {
            const body: string[] = []
            i += 1
            while (i < lines.length && !/^\s*```\s*$/.test(lines[i])) {
                body.push(lines[i])
                i += 1
            }
            i += 1
            blocks.push({ type: 'code', lang: fence[1].trim(), text: body.join('\n') })
            continue
        }
        if (!line.trim()) {
            i += 1
            continue
        }
        if (RULE.test(line)) {
            blocks.push({ type: 'hr' })
            i += 1
            continue
        }
        // a table needs its divider line; while the answer streams, a head row with its divider still to come counts too,
        // so the head never shows as text and then jumps into a table
        const next = lines[i + 1]
        if (ROW.test(line) && (next !== undefined ? DIVIDER.test(next) || (!final && i + 2 === lines.length && PARTIAL_DIVIDER.test(next)) : !final)) {
            const head = cells(line)
            const align: Align[] = next !== undefined && DIVIDER.test(next)
                ? cells(next).map((c) => (c.startsWith(':') && c.endsWith(':') ? 'center' : c.endsWith(':') ? 'right' : c.startsWith(':') ? 'left' : undefined))
                : []
            i += next === undefined ? 1 : 2
            const rows: string[][] = []
            while (i < lines.length && ROW.test(lines[i])) {
                rows.push(cells(lines[i]))
                i += 1
            }
            blocks.push({ type: 'table', align, head, rows })
            continue
        }
        const heading = line.match(HEADING)
        if (heading) {
            blocks.push({ type: 'h', level: heading[1].length, text: heading[2] })
            i += 1
            continue
        }
        const list = BULLET.test(line) ? BULLET : ORDERED.test(line) ? ORDERED : QUOTE.test(line) ? QUOTE : null
        if (list) {
            const items: string[] = []
            const depths: number[] = []
            const start = Number.parseInt(line.match(ORDERED)?.[1] ?? '1', 10)
            const base = indent(line)
            while (i < lines.length && list.test(lines[i]) && !RULE.test(lines[i])) {
                const match = lines[i].match(list)!
                items.push(match[match.length - 1])
                depths.push(Math.max(0, indent(lines[i]) - base))
                i += 1
            }
            if (list === QUOTE) {
                blocks.push({ type: 'quote', text: items.join('\n') })
            } else {
                blocks.push({ type: list === BULLET ? 'ul' : 'ol', start, items, depths })
            }
            continue
        }
        const body = [line]
        i += 1
        while (i < lines.length && lines[i].trim() && !startsBlock(lines[i])) {
            body.push(lines[i])
            i += 1
        }
        blocks.push({ type: 'p', text: body.join('\n') })
    }
    return blocks
}

// urls like wikipedia's carry their own parentheses
function closingParen(src: string, from: number) {
    let depth = 0
    for (let i = from; i < src.length; i += 1) {
        if (src[i] === '(') {
            depth += 1
        } else if (src[i] === ')') {
            if (!depth) {
                return i
            }
            depth -= 1
        }
    }
    return -1
}

// while streaming, an unclosed marker counts as closed so text never flashes raw asterisks and then reflows
export function parseInline(src: string, final: boolean): Inline[] {
    const out: Inline[] = []
    let text = ''
    let i = 0
    const flush = () => {
        if (text) {
            out.push({ type: 'text', text })
            text = ''
        }
    }
    const close = (marker: string, from: number) => {
        const end = src.indexOf(marker, from)
        return end < 0 && final ? -2 : end
    }
    while (i < src.length) {
        const c = src[i]
        const next = src[i + 1] ?? ''
        if (c === '`') {
            const end = close('`', i + 1)
            if (end !== -2) {
                flush()
                out.push({ type: 'code', text: src.slice(i + 1, end < 0 ? undefined : end) })
                i = end < 0 ? src.length : end + 1
                continue
            }
        } else if (c === '~' && next === '~' && src[i + 2] && !/\s/.test(src[i + 2])) {
            const end = close('~~', i + 2)
            if (end !== -2) {
                flush()
                out.push({ type: 'del', children: parseInline(src.slice(i + 2, end < 0 ? undefined : end), final) })
                i = end < 0 ? src.length : end + 2
                continue
            }
        } else if (c === '*' && next === '*' && src[i + 2] && !/\s/.test(src[i + 2])) {
            const end = close('**', i + 2)
            if (end !== -2) {
                flush()
                out.push({ type: 'strong', children: parseInline(src.slice(i + 2, end < 0 ? undefined : end), final) })
                i = end < 0 ? src.length : end + 2
                continue
            }
        } else if ((c === '*' || (c === '_' && !/\w/.test(src[i - 1] ?? ''))) && next && !/\s/.test(next)) {
            const end = close(c, i + 1)
            if (end !== -2) {
                flush()
                out.push({ type: 'em', children: parseInline(src.slice(i + 1, end < 0 ? undefined : end), final) })
                i = end < 0 ? src.length : end + 1
                continue
            }
        } else if (c === '[') {
            const bracket = src.indexOf(']', i + 1)
            const after = src[bracket + 1]
            const pending = bracket < 0 || after === undefined
            if ((pending && !final) || after === '(') {
                const paren = after === '(' ? closingParen(src, bracket + 2) : -1
                if (!(final && after === '(' && paren < 0)) {
                    const href = paren >= 0 ? src.slice(bracket + 2, paren) : undefined
                    flush()
                    out.push({
                        type: 'link',
                        href: href && SAFE_HREF.test(href) ? href : undefined,
                        children: parseInline(src.slice(i + 1, bracket < 0 ? undefined : bracket), final),
                    })
                    i = paren >= 0 ? paren + 1 : after === '(' || bracket < 0 ? src.length : bracket + 1
                    continue
                }
            }
        }
        text += c
        i += 1
    }
    flush()
    return out
}
