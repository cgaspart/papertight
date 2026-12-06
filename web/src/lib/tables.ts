// Safe structured parser for extracted table elements (HTML tables from GPU OCR engines and pipe tables from Docling).
// Returns plain data structures rendered via React JSX, never raw HTML, so untrusted file contents cannot inject markup.

export type TableAlign = 'left' | 'center' | 'right'

export type TableCell = {
  text: string
  header: boolean
  colSpan: number
  rowSpan: number
  align?: TableAlign
}

export type TableRow = {
  cells: TableCell[]
}

export type ParsedTable = {
  caption?: string
  head: TableRow[]
  body: TableRow[]
  foot: TableRow[]
}

export type ElementPart =
  | { type: 'text'; text: string }
  | { type: 'table'; table: ParsedTable }

const MAX_SPAN = 50

const NAMED_ENTITIES: Record<string, string> = {
  amp: '&', lt: '<', gt: '>', quot: '"', apos: "'", nbsp: '\u00a0',
  euro: '\u20ac', pound: '\u00a3', yen: '\u00a5', cent: '\u00a2',
  copy: '\u00a9', reg: '\u00ae', trade: '\u2122', deg: '\u00b0',
  plusmn: '\u00b1', times: '\u00d7', divide: '\u00f7',
  frac12: '\u00bd', frac14: '\u00bc', frac34: '\u00be',
  mdash: '\u2014', ndash: '\u2013', hellip: '\u2026', minus: '\u2212',
  lsquo: '\u2018', rsquo: '\u2019', ldquo: '\u201c', rdquo: '\u201d',
  laquo: '\u00ab', raquo: '\u00bb', bull: '\u2022', middot: '\u00b7',
  sect: '\u00a7', para: '\u00b6', le: '\u2264', ge: '\u2265', ne: '\u2260', approx: '\u2248',
  sup2: '\u00b2', sup3: '\u00b3', ordm: '\u00ba', ordf: '\u00aa',
  agrave: '\u00e0', aacute: '\u00e1', acirc: '\u00e2', atilde: '\u00e3', auml: '\u00e4', aring: '\u00e5', aelig: '\u00e6',
  ccedil: '\u00e7',
  egrave: '\u00e8', eacute: '\u00e9', ecirc: '\u00ea', euml: '\u00eb',
  igrave: '\u00ec', iacute: '\u00ed', icirc: '\u00ee', iuml: '\u00ef',
  ntilde: '\u00f1',
  ograve: '\u00f2', oacute: '\u00f3', ocirc: '\u00f4', otilde: '\u00f5', ouml: '\u00f6', oslash: '\u00f8', oelig: '\u0153',
  ugrave: '\u00f9', uacute: '\u00fa', ucirc: '\u00fb', uuml: '\u00fc',
  yacute: '\u00fd', yuml: '\u00ff', szlig: '\u00df',
  Agrave: '\u00c0', Aacute: '\u00c1', Acirc: '\u00c2', Atilde: '\u00c3', Auml: '\u00c4', Aring: '\u00c5', AElig: '\u00c6',
  Ccedil: '\u00c7',
  Egrave: '\u00c8', Eacute: '\u00c9', Ecirc: '\u00ca', Euml: '\u00cb',
  Igrave: '\u00cc', Iacute: '\u00cd', Icirc: '\u00ce', Iuml: '\u00cf',
  Ntilde: '\u00d1',
  Ograve: '\u00d2', Oacute: '\u00d3', Ocirc: '\u00d4', Otilde: '\u00d5', Ouml: '\u00d6', Oslash: '\u00d8', OElig: '\u0152',
  Ugrave: '\u00d9', Uacute: '\u00da', Ucirc: '\u00db', Uuml: '\u00dc',
  Yacute: '\u00dd', Yuml: '\u0178',
}

// HTML5 Windows-1252 C1 replacements (0x80-0x9F) for numeric character references.
const CP1252: Record<number, number> = {
  0x80: 0x20ac, 0x82: 0x201a, 0x83: 0x0192, 0x84: 0x201e, 0x85: 0x2026, 0x86: 0x2020, 0x87: 0x2021,
  0x88: 0x02c6, 0x89: 0x2030, 0x8a: 0x0160, 0x8b: 0x2039, 0x8c: 0x0152, 0x8e: 0x017d,
  0x91: 0x2018, 0x92: 0x2019, 0x93: 0x201c, 0x94: 0x201d, 0x95: 0x2022, 0x96: 0x2013, 0x97: 0x2014,
  0x98: 0x02dc, 0x99: 0x2122, 0x9a: 0x0161, 0x9b: 0x203a, 0x9c: 0x0153, 0x9e: 0x017e, 0x9f: 0x0178,
}

const ENTITY_RE = /&(?:#x([0-9a-f]+)|#(\d+)|([a-z][a-z0-9]+));/gi

/** Single-pass HTML entity decoding so double-encoded entities never decode twice. */
export function decodeHtmlEntities(input: string): string {
  if (!input.includes('&')) return input
  return input.replace(ENTITY_RE, (whole, hex?: string, dec?: string, named?: string) => {
    if (hex || dec) {
      const raw = hex ? Number.parseInt(hex, 16) : Number.parseInt(dec!, 10)
      if (!Number.isFinite(raw) || raw <= 0 || raw > 0x10ffff || (raw >= 0xd800 && raw <= 0xdfff)) return whole
      return String.fromCodePoint(CP1252[raw] ?? raw)
    }
    if (named) {
      return NAMED_ENTITIES[named] ?? NAMED_ENTITIES[named.toLowerCase()] ?? whole
    }
    return whole
  })
}

const VALUE_NUMBER_RE = /^[+-]?(?:(?:EUR|USD|GBP|CHF|CAD)\s*)?[$€£]?[\d\s\u00a0\u202f.,']+(?:€|EUR|\$|USD|£|GBP|CHF|%|HT|TTC)?$/i
const VALUE_DATE_RE = /^\d{1,4}[/.-]\d{1,2}[/.-]\d{1,4}(?:[ T]\d{1,2}:\d{2}(?::\d{2})?)?$/

function isValueCell(text: string): boolean {
  const s = text.trim()
  if (!s) return false
  return (/\d/.test(s) && VALUE_NUMBER_RE.test(s)) || VALUE_DATE_RE.test(s)
}

/** True when a headerless table's first row reads like column titles rather than data or key-value totals. */
function looksLikeHeaderRow(first: TableRow, rest: TableRow[]): boolean {
  if (rest.length === 0 || first.cells.length < 2) return false
  if (first.cells.some((c) => c.rowSpan > 1)) return false
  const filled = first.cells.filter((c) => c.text.length > 0)
  if (filled.length < 2) return false
  for (const cell of filled) {
    if (cell.text.length > 80) return false
    if (isValueCell(cell.text)) return false
    if (cell.text.length > 40 && /[.!?]$/.test(cell.text)) return false
  }
  // A 2-column table without <th> is often a key-value block (Client / Acme SAS). Promote row 0 only when the
  // second column holds values on every remaining row (e.g. Poste / Montant).
  if (first.cells.length === 2) {
    if (rest.length < 2) return false
    const secondCol = rest.map((r) => r.cells[1]?.text ?? '').filter(Boolean)
    return secondCol.length > 0 && secondCol.every(isValueCell)
  }
  return true
}

function finalizeTable(raw: ParsedTable): ParsedTable | null {
  const head = raw.head.filter((r) => r.cells.length > 0)
  let body = raw.body.filter((r) => r.cells.length > 0)
  const foot = raw.foot.filter((r) => r.cells.length > 0)
  if (head.length + body.length + foot.length === 0) return null

  if (head.length === 0 && body.length > 0) {
    const anyHeaderCell = body.some((r) => r.cells.some((c) => c.header))
    if (anyHeaderCell) {
      let lead = 0
      while (lead < body.length && body[lead].cells.every((c) => c.header)) {
        lead += 1
      }
      if (lead > 0 && lead < body.length) {
        // HTML forbids rowspan crossing from <thead> into <tbody>; keep rows together if any header cell spans past `lead`.
        const crosses = body.slice(0, lead).some((row, idx) => row.cells.some((c) => idx + c.rowSpan > lead))
        if (!crosses) {
          head.push(...body.slice(0, lead))
          body = body.slice(lead)
        }
      }
    } else if (looksLikeHeaderRow(body[0], body.slice(1))) {
      head.push({ cells: body[0].cells.map((c) => ({ ...c, header: true })) })
      body = body.slice(1)
    }
  }

  return { caption: raw.caption, head, body, foot }
}

type HtmlToken =
  | { type: 'text'; value: string }
  | { type: 'open'; tag: string; attrs: string; selfClosing: boolean }
  | { type: 'close'; tag: string }

function isAsciiLetter(code: number): boolean {
  return (code >= 65 && code <= 90) || (code >= 97 && code <= 122)
}

function isTagNameChar(code: number): boolean {
  return isAsciiLetter(code) || (code >= 48 && code <= 57) || code === 45 || code === 58 || code === 95
}

/** Linear-time scanner for HTML tags and text; unescaped `< 50 €` stays plain text. */
function tokenizeHtml(src: string): HtmlToken[] {
  const tokens: HtmlToken[] = []
  let i = 0
  let textStart = 0
  const flushText = (end: number) => {
    if (end > textStart) tokens.push({ type: 'text', value: src.slice(textStart, end) })
  }

  while (i < src.length) {
    const lt = src.indexOf('<', i)
    if (lt < 0) {
      flushText(src.length)
      break
    }
    if (src.startsWith('<!--', lt)) {
      flushText(lt)
      const end = src.indexOf('-->', lt + 4)
      i = end < 0 ? src.length : end + 3
      textStart = i
      continue
    }
    const next = src.charCodeAt(lt + 1)
    if (next === 33 || next === 63) {
      // <!DOCTYPE ...> or <?...?>
      flushText(lt)
      const end = src.indexOf('>', lt + 2)
      i = end < 0 ? src.length : end + 1
      textStart = i
      continue
    }
    const closing = next === 47
    const nameStart = closing ? lt + 2 : lt + 1
    if (nameStart >= src.length || !isAsciiLetter(src.charCodeAt(nameStart))) {
      i = lt + 1
      continue
    }
    let nameEnd = nameStart + 1
    while (nameEnd < src.length && isTagNameChar(src.charCodeAt(nameEnd))) nameEnd += 1
    // Find closing `>`, respecting quoted attribute values.
    let j = nameEnd
    let quote = 0
    while (j < src.length) {
      const ch = src.charCodeAt(j)
      if (quote) {
        if (ch === quote) quote = 0
      } else if (ch === 34 || ch === 39) {
        quote = ch
      } else if (ch === 62) {
        break
      }
      j += 1
    }
    if (j >= src.length) {
      // Truncated tag at EOF: drop the partial tag so broken OCR tail markup does not leak.
      flushText(lt)
      textStart = src.length
      break
    }
    flushText(lt)
    const tag = src.slice(nameStart, nameEnd).toLowerCase()
    const rawAttrs = src.slice(nameEnd, j)
    const selfClosing = !closing && /\/\s*$/.test(rawAttrs)
    const attrs = selfClosing ? rawAttrs.replace(/\/\s*$/, '') : rawAttrs
    tokens.push(closing ? { type: 'close', tag } : { type: 'open', tag, attrs, selfClosing })
    i = j + 1
    // Raw-text elements (<script>, <style>) must not parse inner quotes as HTML attributes.
    if (!closing && !selfClosing && (tag === 'script' || tag === 'style')) {
      const closeRe = tag === 'script' ? /<\/script\s*>/gi : /<\/style\s*>/gi
      closeRe.lastIndex = i
      const m = closeRe.exec(src)
      if (m) {
        tokens.push({ type: 'close', tag })
        i = m.index + m[0].length
      } else {
        i = src.length
      }
    }
    textStart = i
  }
  return tokens
}

const ATTR_RE = /\b(colspan|rowspan|align)\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s"'=<>`]+))/gi

function parseCellAttrs(attrs: string): { colSpan: number; rowSpan: number; align?: TableAlign } {
  let colSpan = 1
  let rowSpan = 1
  let align: TableAlign | undefined
  ATTR_RE.lastIndex = 0
  let m: RegExpExecArray | null
  while ((m = ATTR_RE.exec(attrs)) !== null) {
    const name = m[1].toLowerCase()
    const val = (m[2] ?? m[3] ?? m[4] ?? '').trim().toLowerCase()
    if (name === 'colspan' || name === 'rowspan') {
      const n = Number.parseInt(val, 10)
      if (Number.isFinite(n) && n >= 1) {
        const clamped = Math.min(n, MAX_SPAN)
        if (name === 'colspan') colSpan = clamped
        else rowSpan = clamped
      }
    } else if (val === 'left' || val === 'center' || val === 'right') {
      align = val
    }
  }
  return { colSpan, rowSpan, align }
}

function cleanCellText(parts: string[]): string {
  const joined = decodeHtmlEntities(parts.join(''))
  const lines = joined
    .split('\n')
    .map((line) => line.replace(/^[ \t\u00a0]+|[ \t\u00a0]+$/g, '').replace(/[ \t]{2,}/g, ' '))
  while (lines.length && !lines[0]) lines.shift()
  while (lines.length && !lines[lines.length - 1]) lines.pop()
  return lines.join('\n')
}

const IGNORED_TAGS = new Set(['script', 'style', 'noscript', 'template', 'head'])
const CELL_BREAK_TAGS = new Set(['p', 'div', 'li', 'h1', 'h2', 'h3', 'h4', 'h5', 'h6'])
const WRAPPER_TAGS = new Set(['html', 'body'])

function parseHtmlTables(src: string): ElementPart[] | null {
  if (!/<table(?:\s|>|\/)/i.test(src)) return null
  const tokens = tokenizeHtml(src)
  const parts: ElementPart[] = []
  let outerText: string[] = []
  let ignoredTag: string | null = null

  let inTable = false
  let nestedTableDepth = 0
  let nestedCells = 0
  let section: 'head' | 'body' | 'foot' = 'body'
  let table: ParsedTable | null = null
  let currentRow: TableRow | null = null
  let currentCell: { header: boolean; colSpan: number; rowSpan: number; align?: TableAlign; buf: string[] } | null = null
  let inCaption = false
  let captionBuf: string[] = []

  const flushOuterText = () => {
    const text = decodeHtmlEntities(outerText.join('')).trim()
    if (text) parts.push({ type: 'text', text })
    outerText = []
  }

  const closeCell = () => {
    if (!currentCell || !currentRow) return
    currentRow.cells.push({
      text: cleanCellText(currentCell.buf),
      header: currentCell.header,
      colSpan: currentCell.colSpan,
      rowSpan: currentCell.rowSpan,
      align: currentCell.align,
    })
    currentCell = null
  }

  const closeRow = () => {
    closeCell()
    if (currentRow && currentRow.cells.length > 0 && table) {
      table[section].push(currentRow)
    }
    currentRow = null
  }

  const closeCaption = () => {
    if (inCaption && table) {
      const cap = cleanCellText(captionBuf)
      if (cap) table.caption = cap
    }
    inCaption = false
    captionBuf = []
  }

  const closeTable = () => {
    closeCaption()
    closeRow()
    if (table) {
      const done = finalizeTable(table)
      if (done) parts.push({ type: 'table', table: done })
    }
    table = null
    inTable = false
    nestedTableDepth = 0
    section = 'body'
  }

  const pushBreak = (buf: string[]) => {
    const last = buf[buf.length - 1]
    if (buf.length > 0 && last !== '\n') buf.push('\n')
  }

  for (const tok of tokens) {
    if (ignoredTag) {
      if (tok.type === 'close' && tok.tag === ignoredTag) ignoredTag = null
      continue
    }
    if (tok.type === 'open' && IGNORED_TAGS.has(tok.tag) && !tok.selfClosing) {
      ignoredTag = tok.tag
      continue
    }

    if (!inTable) {
      if (tok.type === 'open' && tok.tag === 'table') {
        flushOuterText()
        inTable = true
        section = 'body'
        table = { head: [], body: [], foot: [] }
      } else if (tok.type === 'text') {
        outerText.push(tok.value)
      } else if (tok.type === 'open' && tok.tag === 'br') {
        outerText.push('\n')
      } else if ((tok.type === 'open' || tok.type === 'close') && !WRAPPER_TAGS.has(tok.tag)) {
        if (CELL_BREAK_TAGS.has(tok.tag)) outerText.push('\n')
      }
      continue
    }

    // Inside a table.
    if (tok.type === 'text') {
      const normalized = tok.value.replace(/[\r\n\t ]+/g, ' ')
      if (currentCell) currentCell.buf.push(normalized)
      else if (inCaption) captionBuf.push(normalized)
      continue
    }

    if (tok.type === 'open') {
      if (tok.tag === 'table') {
        nestedTableDepth += 1
        nestedCells = 0
        continue
      }
      if (nestedTableDepth > 0) {
        if (currentCell) {
          if (tok.tag === 'tr') {
            pushBreak(currentCell.buf)
            nestedCells = 0
          } else if (tok.tag === 'td' || tok.tag === 'th') {
            if (nestedCells > 0) currentCell.buf.push(' | ')
            nestedCells += 1
          } else if (tok.tag === 'br') {
            currentCell.buf.push('\n')
          }
        }
        continue
      }
      if (tok.tag === 'thead') {
        closeCaption(); closeRow(); section = 'head'
      } else if (tok.tag === 'tbody') {
        closeCaption(); closeRow(); section = 'body'
      } else if (tok.tag === 'tfoot') {
        closeCaption(); closeRow(); section = 'foot'
      } else if (tok.tag === 'caption') {
        closeRow(); inCaption = true; captionBuf = []
      } else if (tok.tag === 'tr') {
        closeCaption(); closeRow(); currentRow = { cells: [] }
      } else if (tok.tag === 'td' || tok.tag === 'th') {
        closeCaption(); closeCell()
        if (!currentRow) currentRow = { cells: [] }
        const { colSpan, rowSpan, align } = parseCellAttrs(tok.attrs)
        currentCell = { header: tok.tag === 'th' || section === 'head', colSpan, rowSpan, align, buf: [] }
      } else if (tok.tag === 'br') {
        if (currentCell) currentCell.buf.push('\n')
        else if (inCaption) captionBuf.push('\n')
      } else if (CELL_BREAK_TAGS.has(tok.tag) && currentCell) {
        pushBreak(currentCell.buf)
      }
      continue
    }

    // Closing tag inside table.
    if (tok.tag === 'table') {
      if (nestedTableDepth > 0) nestedTableDepth -= 1
      else closeTable()
    } else if (nestedTableDepth > 0) {
      if (tok.tag === 'tr' && currentCell) pushBreak(currentCell.buf)
    } else if (tok.tag === 'thead' || tok.tag === 'tbody' || tok.tag === 'tfoot') {
      closeRow(); section = 'body'
    } else if (tok.tag === 'caption') {
      closeCaption()
    } else if (tok.tag === 'tr') {
      closeRow()
    } else if (tok.tag === 'td' || tok.tag === 'th') {
      closeCell()
    } else if (CELL_BREAK_TAGS.has(tok.tag) && currentCell) {
      pushBreak(currentCell.buf)
    }
  }

  if (inTable) closeTable()
  flushOuterText()
  return parts.some((p) => p.type === 'table') ? parts : null
}

function splitPipeRow(line: string): string[] {
  const trimmed = line.trim()
  let start = 0
  let end = trimmed.length
  if (trimmed.startsWith('|')) start = 1
  if (end > start && trimmed[end - 1] === '|' && trimmed[end - 2] !== '\\') end -= 1
  const cells: string[] = []
  let cur = ''
  for (let i = start; i < end; i += 1) {
    if (trimmed[i] === '\\' && trimmed[i + 1] === '|') {
      cur += '|'
      i += 1
    } else if (trimmed[i] === '|') {
      cells.push(cur)
      cur = ''
    } else {
      cur += trimmed[i]
    }
  }
  cells.push(cur)
  return cells.map((cell) => {
    const withBreaks = cell.replace(/<br\s*\/?>/gi, '\n')
    return cleanCellText([withBreaks])
  })
}

function parseGfmDelimiter(line: string): TableAlign[] | null {
  if (!line.includes('|')) return null
  const cells = splitPipeRow(line)
  if (cells.length === 0) return null
  const aligns: TableAlign[] = []
  for (const raw of cells) {
    const cell = raw.trim()
    if (!/^:?-{1,}:?$/.test(cell)) return null
    if (cells.length === 1 && !/^:?-{2,}:?$/.test(cell)) return null
    const left = cell.startsWith(':')
    const right = cell.endsWith(':')
    aligns.push(left && right ? 'center' : right ? 'right' : 'left')
  }
  return aligns
}

function hasUnescapedPipe(line: string): boolean {
  for (let i = 0; i < line.length; i += 1) {
    if (line[i] === '\\') { i += 1; continue }
    if (line[i] === '|') return true
  }
  return false
}

function parsePipeTables(src: string, kind?: string): ElementPart[] | null {
  if (!src.includes('|')) return null
  const lines = src.split(/\r?\n/)
  const parts: ElementPart[] = []
  let textBuf: string[] = []

  const flushText = () => {
    const text = textBuf.join('\n').trim()
    if (text) parts.push({ type: 'text', text })
    textBuf = []
  }

  let i = 0
  while (i < lines.length) {
    const aligns = i + 1 < lines.length && hasUnescapedPipe(lines[i]) ? parseGfmDelimiter(lines[i + 1]) : null
    if (aligns) {
      flushText()
      const headerCells = splitPipeRow(lines[i])
      const head: TableRow[] = headerCells.some((c) => c.length > 0)
        ? [{ cells: headerCells.map((text, idx) => ({ text, header: true, colSpan: 1, rowSpan: 1, align: aligns[idx] })) }]
        : []
      const body: TableRow[] = []
      i += 2
      while (i < lines.length && lines[i].trim() && hasUnescapedPipe(lines[i])) {
        const rowCells = splitPipeRow(lines[i])
        body.push({
          cells: rowCells.map((text, idx) => ({ text, header: false, colSpan: 1, rowSpan: 1, align: aligns[idx] })),
        })
        i += 1
      }
      const done = finalizeTable({ head, body, foot: [] })
      if (done) parts.push({ type: 'table', table: done })
      continue
    }
    textBuf.push(lines[i])
    i += 1
  }
  flushText()
  if (parts.some((p) => p.type === 'table')) return parts

  // Fallback for Docling's coordinate-rebuilt tables (`cell1 | cell2` per line, no `---` separator row).
  if (kind !== 'table') return null
  const nonEmpty = lines.map((l) => l.trim()).filter(Boolean)
  if (nonEmpty.length < 2 || !nonEmpty.every(hasUnescapedPipe)) return null
  const rows = nonEmpty.map((line) => splitPipeRow(line))
  if (!rows.every((r) => r.length >= 2)) return null
  const body: TableRow[] = rows.map((cells) => ({
    cells: cells.map((text) => ({ text, header: false, colSpan: 1, rowSpan: 1 })),
  }))
  const done = finalizeTable({ head: [], body, foot: [] })
  return done ? [{ type: 'table', table: done }] : null
}

/** Splits an extracted element into plain-text and structured-table parts for safe rendering. */
export function parseElementContent(text: string, kind?: string): ElementPart[] {
  const html = parseHtmlTables(text)
  if (html) return html
  const pipe = parsePipeTables(text, kind)
  if (pipe) return pipe
  return [{ type: 'text', text }]
}
