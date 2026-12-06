// The server's values in the words a guest reads: no status names, no file formats, no field names.
import type { Direction, Doc, Fact, Progress, Proposal, Stage, Status } from './api'
import type { Copy } from './copy'
import type { Lang } from './lang'

export const LOCALE: Record<Lang, string> = { en: 'en-GB', fr: 'fr-FR' }

/** "2026-11-20T00:00:00+00:00" → "20 November 2026", or "20 novembre 2026". A day is the date's first 10 characters (docs/api.md). */
export function day(iso: string | null | undefined, lang: Lang): string {
  if (!iso) return ''
  const date = new Date(`${iso.slice(0, 10)}T00:00:00Z`)
  return Number.isNaN(date.getTime()) ? '' : date.toLocaleDateString(LOCALE[lang], { day: 'numeric', month: 'long', year: 'numeric', timeZone: 'UTC' })
}

/** "21 Oct 2026", for a list where the long form would not fit. */
export function shortDay(iso: string | null | undefined, lang: Lang): string {
  if (!iso) return ''
  const date = new Date(`${iso.slice(0, 10)}T00:00:00Z`)
  return Number.isNaN(date.getTime()) ? '' : date.toLocaleDateString(LOCALE[lang], { day: 'numeric', month: 'short', year: 'numeric', timeZone: 'UTC' })
}

/** "2026-10" or a day of it → "October 2026". `short` and `narrow` give the month alone: "Oct", "O". */
export function monthName(iso: string, lang: Lang, form: 'long' | 'short' | 'narrow' = 'long'): string {
  const date = new Date(`${iso.slice(0, 7)}-01T00:00:00Z`)
  return date.toLocaleDateString(LOCALE[lang], form === 'long' ? { month: 'long', year: 'numeric', timeZone: 'UTC' } : { month: form, timeZone: 'UTC' })
}

/** Whole days from today to a day: 9, or -36 for one that has passed. */
export const daysUntil = (iso: string) => Math.round((Date.parse(`${iso.slice(0, 10)}T00:00:00Z`) - Date.parse(`${new Date().toLocaleDateString('en-CA')}T00:00:00Z`)) / 86_400_000)

/** "in 9 days", "tomorrow", "36 days ago", "in 13 months": the browser writes it in the visitor's language. */
export function fromNow(iso: string, lang: Lang): string {
  const days = daysUntil(iso)
  const say = new Intl.RelativeTimeFormat(LOCALE[lang], { numeric: 'auto' })
  if (Math.abs(days) < 60) return say.format(days, 'day')
  if (Math.abs(days) < 730) return say.format(Math.round(days / 30.44), 'month')
  return say.format(Math.round(days / 365.25), 'year')
}

/** French groups thousands with a narrow no-break space (U+202F) that the app's font does not draw: "31480,20 €" on
 *  screen. The ordinary no-break space keeps the digits apart and the number on one line. */
export const spaced = (text: string) => text.replace(/\u202f/g, '\u00a0')

/** An amount in its own currency, never converted. The grouping follows the visitor's language. */
export function money(amount: number | null | undefined, currency: string | null | undefined, lang: Lang): string {
  if (amount == null) return ''
  try {
    if (currency) return spaced(new Intl.NumberFormat(LOCALE[lang], { style: 'currency', currency }).format(amount))
  } catch {
    // not a currency code the browser knows: shown as written
  }
  return spaced(`${new Intl.NumberFormat(LOCALE[lang], { minimumFractionDigits: 2, maximumFractionDigits: 2 }).format(amount)} ${currency ?? ''}`.trim())
}

/** What the app calls you: the first word of your name ("Ana" for "Ana Morel"). A name that is an address (from
 *  before the invite page refused one) gives the part before the @. */
export const firstName = (name: string) => name.trim().split(/\s+/)[0].split('@')[0]

/** A whole number grouped the visitor's way: "1,500", or "1 500" with a narrow space. */
export const whole = (n: number, lang: Lang) => new Intl.NumberFormat(LOCALE[lang]).format(n)

/** A price in euros without cents: "€9", or "9 €". */
export const euros = (n: number, lang: Lang) =>
  new Intl.NumberFormat(LOCALE[lang], { style: 'currency', currency: 'EUR', maximumFractionDigits: 0 }).format(n)

/** The smallest amount a currency is typed in: 1 for the yen and the others without cents, 0.01 otherwise (amounts are
 *  kept to two decimals, see schema.sql). */
export function smallest(currency: string): string {
  try {
    return new Intl.NumberFormat('en', { style: 'currency', currency }).resolvedOptions().maximumFractionDigits ? '0.01' : '1'
  } catch {
    return '0.01' // not a currency code the browser knows
  }
}

const sentence = (text: string) => text.charAt(0).toUpperCase() + text.slice(1)
/** "payment_due" → "Payment due". Unknown names stay in this shape; known ones are translated. */
export const plain = (text: string) => sentence(text.replaceAll('_', ' ').trim())

const MONTH_WORDS =
  'jan(?:uary|vier|\\.)?|feb(?:ruary|\\.)?|f[eé]v(?:rier|\\.)?|mar(?:ch|s|\\.)?|apr(?:il|\\.)?|avr(?:il|\\.)?'
  + '|may|mai|jun(?:e|\\.)?|juin|jul(?:y|\\.)?|juil(?:let|\\.)?|aug(?:ust|\\.)?|ao[uû]t'
  + '|sep(?:t(?:ember|embre)?|\\.)?|oct(?:ober|obre|\\.)?|nov(?:ember|embre|\\.)?|dec(?:ember|\\.)?|d[eé]c(?:embre|\\.)?'

const BARE_DATE = new RegExp(
  '^(?:'
  + '\\d{4}-\\d{1,2}-\\d{1,2}(?:[T\\s]\\d{2}:\\d{2}(?::\\d{2})?(?:Z|[+-]\\d{2}:?\\d{2})?)?'
  + '|\\d{1,2}[/.\\-]\\d{1,2}[/.\\-]\\d{2,4}'
  + `|\\d{1,2}(?:st|nd|rd|th|er)?\\s+(?:${MONTH_WORDS})\\s+\\d{4}`
  + `|(?:${MONTH_WORDS})\\s+\\d{1,2}(?:st|nd|rd|th)?,?\\s+\\d{4}`
  + ')$',
  'i',
)

/** True when text is only a date ("2029-05-12", "1 September 2027", "31/01/2027"). */
export const isBareDate = (text: string | null | undefined) => !!text && BARE_DATE.test(text.trim())

export const predicateLabel = (predicate: string, t?: Copy) =>
  (t?.predicates as Record<string, string> | undefined)?.[predicate] ?? plain(predicate)

/** Display title and optional supporting description for a fact, avoiding bare-date titles and duplicate lines. */
export function factCopy(fact: Pick<Fact, 'title' | 'description' | 'value' | 'predicate'>, t?: Copy): { title: string; description: string | null } {
  const rawTitle = fact.title?.trim() || ''
  const rawDesc = fact.description?.trim() || ''
  const rawValue = fact.value?.trim() || ''
  const fallback = predicateLabel(fact.predicate, t)

  if (rawTitle && !isBareDate(rawTitle)) {
    const desc = rawDesc && !isBareDate(rawDesc) && rawDesc.toLowerCase() !== rawTitle.toLowerCase() ? rawDesc : null
    return { title: rawTitle, description: desc }
  }
  const body = rawDesc || rawValue
  if (body && !isBareDate(body)) {
    return { title: body, description: null }
  }
  return { title: fallback, description: null }
}

export const typeLabel = (type: string | null, t: Copy, custom?: string | null) =>
  type ? (t.types[type as keyof typeof t.types] ?? (custom?.trim() || plain(type))) : t.types.document

// The kinds of document that are sent or received (the server's `directed` list).
export const DIRECTED = ['invoice', 'credit_note', 'quote', 'receipt', 'email']

/** "Invoice you sent" / "Facture envoyée". */
export function what(type: string | null, direction: Direction, t: Copy, directed = DIRECTED, custom?: string | null): string {
  const label = typeLabel(type, t, custom)
  return type && direction && directed.includes(type) ? t.directed[direction](label, type) : label
}

/** The stage's name, with the page count during a deep read: "Deep read · page 37 of 112". */
export const stageLabel = (stage: Stage, progress: Progress | null, t: Copy) =>
  stage === 'deep_read' && progress ? t.stages.deepReadPage(progress.done, progress.total) : t.stages[stage].label

/** A stage is over when nothing more will happen to the file without you. */
export const settled = (stage: Stage) => stage === 'ready' || stage === 'failed' || stage === 'unsupported'

/** For a file found inside another, which the server lists with its status only. */
export const stageOf = (status: Status): Stage =>
  ({ done: 'ready', failed: 'failed', unsupported: 'unsupported', extracting: 'connecting', ocr: 'warming' } as const)[status as 'done'] ?? 'unboxing'

/** The line under a file's name in a list: what it is and who it is with, "Invoice you sent to Mme Lefèvre". */
export function docNote(doc: Doc, t: Copy): string {
  if (doc.stage === 'ready') {
    const label = what(doc.type, doc.direction, t)
    const way = doc.type && doc.direction && DIRECTED.includes(doc.type) ? doc.direction : 'none'
    return doc.counterparty_name ? t.docs.party[way](label, doc.counterparty_name) : label
  }
  if (doc.stage === 'failed') return t.stages.failedNote
  return t.stages[doc.stage].line
}

export const FOLDERS = ['Invoices', 'Quotes', 'Statements', 'Contracts', 'Receipts', 'Other'] as const

/** A correction's field name, as a label. */
export const fieldLabel = (field: string, t: Copy) => (t.fields as Record<string, string>)[field] ?? plain(field)

// The fields that hold an amount (_AMOUNT_FIELDS in classeur/corrections.py).
const AMOUNTS = ['amount_net', 'amount_tax', 'amount_gross']

/** A correction's value as the rest of the app writes it: an amount with `money`, a day with `day`, anything else as
 *  the server wrote it. The server writes amounts "1230.00" in a summary and "2,208.00 EUR" on a card, and days
 *  "2026-09-02", with the time in a summary. `currency` is for an amount written without its own. */
export function fieldValue(field: string, value: string, lang: Lang, currency?: string): string {
  const amount = AMOUNTS.includes(field) && /^(-?[\d,]*\d(?:\.\d+)?)(?: ([A-Z]{3}))?$/.exec(value)
  if (amount) return money(Number(amount[1].replaceAll(',', '')), amount[2] ?? currency, lang)
  return field.endsWith('_at') && /^\d{4}-\d{2}-\d{2}/.test(value) ? day(value, lang) : value
}

export const identifierLabel = (key: string, t: Copy) => (t.ids as Record<string, string>)[key] ?? plain(key)

/** Localizes server-generated correction proposal titles (classeur/corrections.py). */
export function proposalTitle(proposal: Pick<Proposal, 'kind' | 'title'>, t: Copy): string {
  const { kind, title } = proposal
  if (kind === 'retract_fact') {
    const match = /^Retract fact on (.+)$/.exec(title)
    if (match) return t.chat.proposal.retractFact(match[1])
  } else if (kind === 'state_fact') {
    const match = /^Add fact on (.+)$/.exec(title)
    if (match) return t.chat.proposal.addFact(match[1])
  } else if (kind === 'correct_record') {
    const match = /^Correct (\S+) on (.+)$/.exec(title)
    if (match) return t.chat.proposal.correctRecord(match[1], typeLabel(match[1], t), match[2])
  } else if (kind === 'merge_entities') {
    const match = /^Merge (.+) into (.+)$/.exec(title)
    if (match) return t.chat.proposal.mergeEntities(match[1], match[2])
  } else if (kind === 'confirm_payment') {
    const match = /^Confirm payment for (.+)$/.exec(title)
    if (match) return t.chat.proposal.confirmPayment(match[1])
  }
  return title.replaceAll('_', ' ')
}

/** Localizes server-generated correction proposal notes (classeur/corrections.py). */
export function proposalNote(proposal: Pick<Proposal, 'kind' | 'note'>, t: Copy): string | null {
  if (!proposal.note) return null
  if (proposal.kind === 'retract_fact') return t.chat.retract
  if (proposal.kind === 'confirm_payment') return t.chat.proposal.confirmPaymentNote
  if (proposal.note === 'Appends a new fact to the timeline.') return t.chat.proposal.appendsFact
  const latest = /^Current latest in DB: (.*) \(stated ([^)]+)\); stays in timeline\.$/.exec(proposal.note)
  if (latest) return t.chat.proposal.latestFact(latest[1], latest[2])
  const merged = /^(\d+) record\(s\), (\d+) fact\(s\), and (\d+) link\(s\) will move to (.+)\.$/.exec(proposal.note)
  if (merged) return t.chat.proposal.mergeNote(Number(merged[1]), Number(merged[2]), Number(merged[3]), merged[4])
  return proposal.note
}

/** Localizes server-generated correction link labels like "document d19". */
export function proposalLinkLabel(label: string, t: Copy): string {
  const doc = /^document d(\d+)$/i.exec(label)
  return doc ? t.chat.proposal.documentN(doc[1]) : label
}

/** Localizes server-generated correction ledger summaries (classeur/corrections.py). */
export function correctionSummary(summary: string, t: Copy, lang: Lang): string {
  const merged = /^Merge (.+) → (.+)$/.exec(summary)
  if (merged) return t.corrections.merge(merged[1], merged[2])
  const removed = /^Remove (.+)$/.exec(summary)
  if (removed) return t.corrections.remove(removed[1])
  const confirmed = /^Confirm payment: (.+) \(([^)]+)\)$/.exec(summary)
  if (confirmed) return t.corrections.confirmPayment(confirmed[1], confirmed[2])
  const stated = /^Fact on (.+?): (\S+) = (.*)$/.exec(summary)
  if (stated) return t.corrections.stateFact(stated[1], predicateLabel(stated[2], t), stated[3])
  const retracted = /^Retract on (.+?): (\S+) = (.*)$/.exec(summary)
  if (retracted) return t.corrections.retractFact(retracted[1], predicateLabel(retracted[2], t), retracted[3])
  // "Record (…): amount_gross=1230.00, occurred_at=2026-09-02T00:00:00+00:00" → "Changed: total 1,230.00, date 2 September 2026".
  const record = /^Record \([^)]*\): (.*)$/.exec(summary)
  if (!record) return summary
  const currency = /(?:^|, )currency=([A-Z]{3})(?=, |$)/.exec(record[1])?.[1]
  const changes = record[1].replace(/([a-z]+(?:_[a-z]+)*)=(.*?)(?=, [a-z]+(?:_[a-z]+)*=|$)/g,
    (_, field: string, value: string) => `${fieldLabel(field, t).toLowerCase()} ${fieldValue(field, value, lang, currency)}`)
  return `${t.corrections.changed} ${changes}`
}
