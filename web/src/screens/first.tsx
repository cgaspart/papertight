// A new account's first minutes, on Home. Home keeps its layout and each of its parts starts in its first state: the
// greeting asks for one paper, the sheet says what the papers will tell (as examples, until they do), and once a file
// is in, a card shows it being read, then what was found in it, a line at a time. It is over once the person has seen
// what their first paper said and left Home: from then on Home is the usual one.
import { CalendarClock, Check, FileQuestion, Landmark, type LucideIcon } from 'lucide-react'
import { useReducedMotion } from 'motion/react'
import { useEffect, useState, type CSSProperties, type ReactNode } from 'react'
import { Link } from 'react-router'

import { useFoundingSeats } from '@/components/FoundingCard'
import AiStatus from '@/components/ui/ai-status'
import { api, type Doc, type Stage } from '@/lib/api'
import type { Copy } from '@/lib/copy'
import { useI18n } from '@/lib/i18n'
import { cn } from '@/lib/utils'
import { day, docNote, firstName, fromNow, money, predicateLabel, settled, stageLabel, what, whole } from '@/lib/words'
import { useSession, useStore } from '@/store'

import { AddFiles, KindTile, secondsSince, STAGE_ICONS, Swap, turn, useLoad } from './parts'

function MiniPaper({ label, lines, accent }: { label: string; lines: number[]; accent: string }) {
  return (
    <div className="aspect-[1/1.38] w-full rounded-md border border-edge bg-white/95 p-2.5 shadow-[0_12px_24px_-12px_rgb(15_23_42/0.35),inset_0_1px_0_white]">
      <div className={cn('mb-2 h-1.5 w-10 rounded-full', accent)} />
      <p className="text-[9px] font-semibold tracking-wide text-soft uppercase">{label}</p>
      <div className="mt-2 grid gap-1.5">
        {lines.map((w, i) => (
          <span key={i} className="block h-1 rounded-full bg-ink/12" style={{ width: `${w}%` }} />
        ))}
      </div>
    </div>
  )
}

const MiniInvoice = () => <MiniPaper label="Invoice" lines={[85, 65, 90, 50, 70]} accent="bg-sky" />
const MiniContract = () => <MiniPaper label="Contract" lines={[92, 88, 76, 90, 62]} accent="bg-leaf" />
const MiniReceipt = () => <MiniPaper label="Receipt" lines={[70, 55, 80, 45]} accent="bg-amber-400" />

export type First =
  | { phase: 'invite' }
  /** `lead`: the file the card follows. `others`: how many more are on their way. */
  | { phase: 'reading' | 'read' | 'stuck'; lead: Doc; others: number }
type Paper = Extract<First, { lead: Doc }>

// Whose first minutes these are, kept by this browser so that someone who leaves while their file is read finds what
// it said when they come back. A private window keeps nothing: the tab then remembers on its own.
const KEY = 'papertight.first'
let kept: string | null = null
const recall = () => { try { return localStorage.getItem(KEY) ?? kept } catch { return kept } }
const keep = (who: string | null) => {
  kept = who
  try { if (who) localStorage.setItem(KEY, who); else localStorage.removeItem(KEY) } catch { /* kept above */ }
}

// How far along a file is. The card follows the one furthest along, and stays on the first one read.
const FAR: Record<Stage, number> = { ready: 5, connecting: 4, deep_read: 3, in_line: 2, warming: 2, first_glance: 1, unboxing: 1, held: 0, failed: 0, unsupported: 0 }
const waits = (stage: Stage) => !settled(stage) && stage !== 'held'

/** Where a new account's first minutes stand, or null once they are over (and for every account that was here before). */
export function useFirst(): First | null {
  const { list } = useStore()
  const me = String(useSession().session!.user.id)
  const [open, setOpen] = useState(() => recall() === me)
  const [leadId, setLeadId] = useState<number>()
  // Nothing read yet: every account starts here, on any device.
  const fresh = !!list && list.read === 0
  if (fresh && !open) setOpen(true)
  useEffect(() => { if (fresh) keep(me) }, [fresh, me])
  const docs = list?.documents ?? []
  // Newest first, so on a tie the older file (the first one added) leads.
  const lead = docs.find((d) => d.id === leadId) ?? docs.reduce<Doc | undefined>((best, d) => (!best || FAR[d.stage] >= FAR[best.stage] ? d : best), undefined)
  const read = lead?.stage === 'ready'
  if (read && leadId !== lead.id) setLeadId(lead.id)
  // Seen: leaving Home ends it.
  useEffect(() => (read && open ? () => keep(null) : undefined), [read, open])
  if (!list) return null
  if (list.total === 0) return { phase: 'invite' }
  if (!(open || fresh) || !lead) return null
  return { phase: read ? 'read' : waits(lead.stage) ? 'reading' : 'stuck', lead, others: docs.filter((d) => d !== lead && waits(d.stage)).length }
}

/** The three steps of a first visit, and where you are in them. */
export function Trail({ at, className }: { at: 0 | 1 | 2; className?: string }) {
  const { t } = useI18n()
  return (
    <ol aria-label={t.first.trailLabel} className={cn('flex flex-wrap items-center gap-x-1.5 gap-y-1.5 text-[13px] font-medium text-soft sm:gap-x-2.5', className)}>
      {t.first.trail.map((step, i) => (
        <li key={step} aria-current={i === at ? 'step' : undefined} className={cn('flex items-center gap-1.5 sm:gap-2', i === at && 'text-ink')}>
          {i > 0 && <i aria-hidden className={cn('h-px w-3 sm:w-6', i <= at ? 'bg-sky/70' : 'bg-ink/15')} />}
          <span aria-hidden className={cn('grid size-5 place-items-center rounded-full border text-[11px] tabular-nums transition-colors duration-500',
            i < at ? 'border-sky/40 bg-sky/15 text-leaf' : i === at ? 'border-edge bg-lime text-ink shadow-[0_4px_10px_-4px_rgb(170_205_60/0.9)]' : 'border-ink/15')}>
            {i < at ? <Check className="size-3" strokeWidth={3} /> : i + 1}
          </span>
          {/* On a phone only the step you are at is written out; the others keep their sign. */}
          <span className={cn(i !== at && 'max-sm:sr-only')}>{step}</span>
        </li>
      ))}
    </ol>
  )
}

/** Home's heading during the first minutes: what to do now, or what is happening. Its parts arrive again each time
 *  the first paper moves on (`.again` in index.css). */
export function FirstHead({ first }: { first: First }) {
  const { t } = useI18n()
  const { session } = useSession()
  const { tryAgain } = useStore()
  const f = t.first
  const [title, lead] = first.phase === 'invite' ? [f.invite(firstName(session!.user.name)), f.inviteLead]
    : first.phase === 'reading' ? [f.reading(first.others + 1), f.readingLead]
    : first.phase === 'read' ? [f.read, f.readLead]
    : [f.stuck, t.stages[first.lead.stage].line]
  // Before the first file the heading is the page: larger, and on a phone in the middle, under the bubble.
  const invite = first.phase === 'invite'
  return (
    <>
      <Trail at={first.phase === 'read' ? 2 : 1} className={cn(invite && 'max-lg:justify-center')} />
      <h1 key={first.phase} style={turn(1)}
        className={cn('again mt-3 text-balance text-[1.9rem] font-light leading-[1.1] tracking-tight sm:text-[2.7rem] low:text-[2.1rem]', invite && 'lg:mt-4 lg:text-[3.4rem] low:!text-[2.6rem]')}>{title}</h1>
      <p key={`${first.phase}-lead`} style={turn(2)}
        className={cn('again mt-2 max-w-[60ch] text-pretty text-soft low:mt-1', invite ? 'max-lg:mx-auto lg:mt-3 lg:text-lg' : 'low:hidden')}>{lead}</p>
      {invite && (
        <div className="again mt-5 flex flex-wrap items-center gap-x-4 gap-y-2 max-lg:justify-center low:mt-3" style={turn(3)}>
          <AddFiles label={f.choose} />
          {/* Nothing is dropped with a finger: a touch screen is told a photo will do. */}
          <span className="text-sm text-soft">
            <span className="pointer-coarse:hidden">{f.orDrop}</span>
            <span className="hidden pointer-coarse:inline">{f.orPhoto}</span>
          </span>
        </div>
      )}
      {first.phase === 'stuck' && (
        <div className="again mt-5 flex flex-wrap items-center gap-2" style={turn(3)}>
          <AddFiles label={f.another} />
          {first.lead.stage === 'failed' && <button type="button" className="btn-quiet" onClick={() => tryAgain(first.lead.id)}>{t.common.tryAgain}</button>}
        </div>
      )}
    </>
  )
}

// The paper while its words are not known: a heading, an address, lines, a sum at the foot (widths in % of the page,
// the last two set to the right; 0 is a blank line).
const BARS = [44, 26, 0, 60, 74, 66, 40, 0, 36, 24]
// Those that turn sky as what was found is said: the heading, a line, the sum.
const FOUND = [0, 3, 8]
const SHOWN = /\.(jpe?g|png|webp)$/i

/** The file on the card. A photo is shown as it is; anything else is a page whose lines are still to be known. While
 *  it is being read a beam goes down it; it stands still while it only waits for the reader. */
function Sheet({ doc, found }: { doc: Doc; found: number }) {
  const [broken, setBroken] = useState(false)
  const photo = SHOWN.test(doc.filename) && !broken
  const beam = doc.stage === 'unboxing' || doc.stage === 'deep_read' || doc.stage === 'connecting'
  const read = doc.stage === 'ready'
  return (
    <div className={cn('relative w-24 shrink-0 self-start rounded-[3px] sm:row-span-2 sm:w-[7.5rem] lg:w-36 low:!w-[7.5rem]', read && 'confirm')}>
      <div aria-hidden className={cn('sheet relative transition-opacity duration-500', !beam && !read && 'opacity-70')}>
        {photo ? <img src={`/api/files/${doc.id}`} alt="" className="absolute inset-0 size-full object-cover" onError={() => setBroken(true)} /> : (
          <div className="grid content-start gap-[5.2cqw] !p-[11cqw]">
            {BARS.map((width, i) => (
              <i key={i} className={cn('h-[3.4cqw] rounded-full transition-colors duration-500', i > 7 && 'justify-self-end', FOUND.indexOf(i) >= 0 && FOUND.indexOf(i) < found ? 'bg-sky' : 'bg-ink/10')}
                style={{ width: `${width}%` }} />
            ))}
          </div>
        )}
        {beam && <i className="absolute inset-0 border-b-2 border-sky bg-linear-to-t from-sky/35 via-sky/5 via-20% to-transparent motion-safe:animate-[scan_1.8s_linear_infinite] motion-reduce:hidden" />}
      </div>
      <KindTile type={read ? doc.type : null} filename={doc.filename} className="absolute -bottom-2.5 -right-2.5 !bg-white shadow-[0_8px_16px_-8px_rgb(0_20_60/0.5)]" />
    </div>
  )
}

type Row = { label: string; value?: ReactNode; big?: boolean }
// The questions a first paper is asked, by what it turned out to be.
const ASKS: Record<string, keyof Copy['first']['questions']> = {
  invoice: 'invoice', credit_note: 'invoice', quote: 'quote', receipt: 'receipt', bank_statement: 'statement', statement: 'statement',
  contract: 'contract', lease: 'contract', subscription: 'contract', insurance: 'contract', amendment: 'contract',
}

/** The first paper: being read, then what was found in it. The three lines wait empty while it is read and fill one
 *  after another when it is, so the person watches their own paper being understood. Then the one thing to do next: ask. */
export function FirstPaper({ first, onAsk }: { first: Paper; onAsk: (question: string) => void }) {
  const { t, lang } = useI18n()
  const { overview } = useStore()
  const { session } = useSession()
  const still = useReducedMotion()
  const f = t.first
  const { lead, others } = first
  const read = first.phase === 'read'
  const loaded = useLoad(() => (read ? api.document(lead.id, lang) : Promise.resolve(undefined)), [lead.id, read, lang])
  const detail = loaded.data
  const record = detail?.records[0]
  // What was read did not come: the lines are left out rather than left waiting, and the questions are still offered.
  const lost = read && !!loaded.error

  // What was found, in the order it is said. Until then, the three things it is looking for.
  let rows: Row[] = [{ label: f.slots.what }, { label: f.slots.who }, { label: f.slots.matters }]
  if (detail) {
    const sided = record && detail.directed.includes(record.type) ? record.direction : null
    const kind = record?.type ?? lead.type
    const dates = (overview?.upcoming ?? []).filter((fact) => fact.document_id === lead.id && fact.happens_at).slice(0, 2)
    rows = [
      ...(kind && (record || detail.lines.length) ? [{ label: f.slots.what, value: what(kind, record?.direction ?? lead.direction, t, detail.directed, record?.fields.type_label) }] : []),
      ...(record?.counterparty_name ? [{
        label: sided === 'sent' ? t.docs.to : sided === 'received' ? t.docs.from : t.docs.with,
        value: record.counterparty ? <Link className="underline underline-offset-2" to={`/entities/${record.counterparty}`}>{record.counterparty_name}</Link> : record.counterparty_name,
      }] : []),
      ...(record?.occurred_at ? [{ label: t.docs.date, value: day(record.occurred_at, lang) }] : []),
      ...(record?.amount_gross != null ? [{ label: t.docs.total, value: money(record.amount_gross, record.currency, lang), big: true }] : []),
      // A bank statement is its lines, each one a payment papertight can match to an invoice.
      ...(detail.lines.length ? [{ label: t.docs.lines, value: whole(detail.lines.length, lang) }] : []),
      // The dates this paper sets: what would have been missed. Each says how far off it is, on lime.
      ...dates.map((fact) => ({
        label: predicateLabel(fact.predicate, t),
        value: <span className="inline-flex flex-wrap items-baseline justify-end gap-x-2">{day(fact.happens_at, lang)}<span className="rounded-full bg-lime px-2 py-0.5 text-[13px] font-semibold">{fromNow(fact.happens_at!, lang)}</span></span>,
      })),
    ]
  }
  // One line more every 380 ms, the first after half a second: the sheet's ring has had its moment by then.
  // With less motion they are all there at once.
  const [counted, setCounted] = useState(0)
  const all = detail ? rows.length : 0
  useEffect(() => {
    if (still || counted >= all) return
    const timer = setTimeout(() => setCounted((n) => n + 1), counted ? 380 : 500)
    return () => clearTimeout(timer)
  }, [counted, all, still])
  const said = still ? all : counted
  const told = lost || (!!detail && said >= all)

  const steps: Stage[] = lead.steps.filter((step) => step !== 'ready')
  const at = Math.max(0, steps.indexOf(lead.stage === 'in_line' ? 'warming' : lead.stage))
  const part = lead.progress ? lead.progress.done / Math.max(1, lead.progress.total) : 0.35
  const glance = lead.steps.includes('first_glance') && FAR[lead.stage] >= FAR.warming
  const questions = f.questions[(read && lead.type && ASKS[lead.type]) || 'other']
  // The launch offer is said once, here, to someone on the Free plan while seats are left.
  const offered = session?.billing?.offer === 'founding' && session.billing.source === 'free'
  const seats = useFoundingSeats(undefined, !offered || !read)

  return (
    <section aria-labelledby="first-paper" className="glass again grid grid-cols-[auto_minmax(0,1fr)] gap-x-5 gap-y-4 p-4 sm:gap-x-7 sm:p-5" style={turn(3)}>
      <Sheet doc={lead} found={said} />
      <div className="min-w-0 self-center sm:self-start">
        <h2 id="first-paper" className="line-clamp-2 font-semibold [overflow-wrap:anywhere]">{lead.filename}</h2>
        {read ? (
          <>
            <p className="mt-1 flex items-center gap-1.5 text-[15px] font-medium text-leaf"><Check aria-hidden className="size-4" strokeWidth={2.6} />{t.stages.ready.label}</p>
            <p className="text-sm text-soft">{(typeof record?.fields.summary === 'string' && record.fields.summary) || docNote(lead, t)}</p>
          </>
        ) : (
          <>
            <AiStatus
              // On a phone the stage's name has the line to itself: the time it has taken is in the list below.
              className="mt-1 h-6 max-w-full font-sans text-[15px] text-ink max-sm:[&_[data-slot=ai-status-timer]]:hidden"
              state={lead.stage}
              states={{ [lead.stage]: { icon: STAGE_ICONS[lead.stage], active: true } }}
              label={stageLabel(lead.stage, lead.progress, t)}
              timer={lead.stage === 'warming'}
              elapsed={lead.stage === 'warming' ? secondsSince(lead.stage_since) : undefined}
            />
            <p className="text-sm text-soft">{t.stages[lead.stage].line}</p>
            {/* How far the reading is, as the liquid of the app's other glasses. */}
            <div aria-hidden className="tube mt-3 h-2.5 max-w-[22rem]"><i className="liquid" style={{ width: `${Math.max(6, ((at + part) / steps.length) * 100)}%` }} /></div>
          </>
        )}
      </div>

      {/* On a phone the lines take the card's whole width, under the sheet. A long one goes onto two lines. */}
      {lost ? null : detail && !rows.length ? <p className="col-span-2 border-t border-edge pt-3 text-sm text-soft sm:col-span-1 sm:col-start-2">{f.nothing} {f.passages(detail.elements.length)}.</p> : (
        <dl aria-live="polite" aria-busy={read && !told} className="col-span-2 grid sm:col-span-1 sm:col-start-2">
          {rows.map((row, i) => (
            <div key={i} className={cn('flex flex-wrap items-baseline justify-between gap-x-4 border-t border-edge py-2 low:py-1.5', i > 2 && 'again')}>
              <dt className="text-sm text-soft">{row.label}</dt>
              <dd className={cn('relative ml-auto text-right font-medium tabular-nums', row.big && 'text-[1.6rem] font-light leading-none tracking-tight')}>
                <Swap id={i < said ? 'said' : 'blank'}>
                  {i < said ? row.value : <i aria-hidden className="my-1.5 block h-2.5 w-20 rounded-full bg-ink/10 motion-safe:animate-pulse sm:w-28" />}
                </Swap>
              </dd>
            </div>
          ))}
        </dl>
      )}

      {!read && (
        <div className="col-span-2 flex flex-wrap items-center gap-x-4 gap-y-2 border-t border-edge pt-4">
          <AddFiles label={f.addMore} />
          {glance && <Link to="/chat" state={{ draft: t.docs.about(lead.filename) }} className="btn-quiet text-sm">{t.docs.askNow}</Link>}
          {others > 0 && <Link to="/documents" className="text-sm text-soft underline underline-offset-2">{f.more(others)}</Link>}
        </div>
      )}
      {told && (
        <div className="again col-span-2 grid gap-3 border-t border-edge pt-4">
          <h3 className="text-[13px] font-semibold">{f.askTitle}</h3>
          <div className="flex flex-wrap gap-2">
            {questions.map((question, i) => (
              <button key={question} type="button" onClick={() => onAsk(t.docs.about(lead.filename) + question)}
                className={cn('text-left text-sm pointer-coarse:min-h-11', i ? 'btn-quiet !px-3.5 !py-1.5 !font-normal' : 'btn-lime !py-2')}>
                <span className="relative">{question}</span>
              </button>
            ))}
          </div>
          <p className="flex flex-wrap items-center gap-x-5 gap-y-1 text-[13px] text-soft">
            <Link to={`/documents/${lead.id}`} state={{ filename: lead.filename }} className="underline underline-offset-2">{f.open}</Link>
            {others > 0 && <Link to="/documents" className="underline underline-offset-2">{f.more(others)}</Link>}
            {offered && !!seats && (
              <span className="sm:ml-auto">
                {f.seats(seats, t.landing.pricing.price, t.landing.pricing.was)}{' '}
                <Link to="/me#billing" className="font-medium text-ink underline underline-offset-2">{f.seeOffer}</Link>
              </span>
            )}
          </p>
        </div>
      )}
    </section>
  )
}

const GHOSTS: Record<'paid' | 'coming' | 'missing', LucideIcon> = { paid: Landmark, coming: CalendarClock, missing: FileQuestion }

/** A column of Home's sheet before its papers are in: what it will say, as an example, and which papers it takes. */
export function Ghost({ kind }: { kind: keyof typeof GHOSTS }) {
  const { t } = useI18n()
  const Icon = GHOSTS[kind]
  const title = { paid: t.money.waitingTitle, coming: t.money.coming, missing: t.money.missing }[kind]
  return (
    <>
      <h2 className="flex items-center gap-2.5 font-semibold">
        {/* Dashed, as the ring round the bubble: a place that waits for something. */}
        <span aria-hidden className="grid size-8 shrink-0 place-items-center rounded-xl border border-dashed border-sky/60 text-sky"><Icon className="size-4" strokeWidth={1.8} /></span>
        {title}
      </h2>
      <p className="mt-2.5 text-pretty leading-snug text-soft">
        <span className="mr-1.5 rounded-full border border-edge bg-white/60 px-2 py-0.5 text-xs font-medium">{t.first.example}</span>
        {t.first.ghosts[kind].say}
      </p>
      <p className="mt-2 text-[13px] text-soft">{t.first.ghosts[kind].needs}</p>
    </>
  )
}

// The papers under the bubble while it waits for a first one: the landing's own, small and adrift.
const FAN: [paper: () => ReactNode, place: string, tilt: number][] = [
  [MiniInvoice, 'left-0 top-3', -7],
  [MiniContract, 'left-1/2 top-0 -ml-[3.2rem]', 3],
  [MiniReceipt, 'right-0 top-4', 8],
]

/** In Home's panel, where the last files will lie: the kinds of paper that can go in. */
export function Samples() {
  const { t } = useI18n()
  return (
    <section className="justify-center gap-5 max-lg:hidden">
      <div aria-hidden className="relative mx-auto h-[10.5rem] w-full max-w-[17.5rem]">
        {FAN.map(([Paper, place, tilt], i) => (
          <div key={i} className={cn('absolute w-[6.4rem]', place)} style={{ rotate: `${tilt}deg` }}>
            <div className="adrift" style={{ '--wait': `${0.3 + i * 0.12}s`, '--bob': `${7 + i * 1.5}s` } as CSSProperties}><Paper /></div>
          </div>
        ))}
      </div>
      <p className="text-center text-[13px] text-soft">{t.first.kinds}</p>
    </section>
  )
}
