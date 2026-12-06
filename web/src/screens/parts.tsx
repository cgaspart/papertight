import { Ban, ChevronLeft, CircleAlert, FilePenLine, Hourglass, Landmark, Mail, Plus, Receipt, ReceiptText, Signature, type LucideIcon } from 'lucide-react'
import { AnimatePresence, motion, useReducedMotion } from 'motion/react'
import { useEffect, useRef, useState, useSyncExternalStore, ViewTransition, type CSSProperties, type ReactNode } from 'react'
import { Link, type To } from 'react-router'

import AiStatus from '@/components/ui/ai-status'
import { AnimatedCounter } from '@/components/ui/animated-counter'
import PromptBox from '@/components/ui/prompt-box'
import { ApiError, QUESTION_MAX, type ArchiveDoc, type Doc, type Progress, type Stage } from '@/lib/api'
import { useI18n } from '@/lib/i18n'
import { cn } from '@/lib/utils'
import { day, docNote, money, settled, shortDay } from '@/lib/words'
import { useStore } from '@/store'

import { Bubble, Credit, iconFor, LegalConsent, LegalLinks, Logo, STAGE_ICONS, Trust, working } from './chrome'
import { Marked } from './find'

export { Bubble, Credit, iconFor, LegalConsent, LegalLinks, Logo, STAGE_ICONS, Trust, working }

// Once a document is read, what it is gives it a sign of its own, on sky. Until then the file's format has to do, on
// plain glass: the colour arriving is the reading done.
const KINDS: Record<string, LucideIcon> = {
  invoice: ReceiptText,
  credit_note: ReceiptText,
  quote: FilePenLine,
  receipt: Receipt,
  bank_statement: Landmark,
  statement: Landmark,
  contract: Signature,
  email: Mail,
}

/** Whether the window answers a media query right now: `useMedia('(min-width: 80rem)')`. */
export const useMedia = (query: string) =>
  useSyncExternalStore(
    (notify) => {
      const media = matchMedia(query)
      media.addEventListener('change', notify)
      return () => media.removeEventListener('change', notify)
    },
    () => matchMedia(query).matches,
  )

/** A part's place in the order a screen's parts arrive in (`.rise` in index.css). */
export const turn = (i: number) => ({ '--i': i }) as CSSProperties

/** For a list that shows whole rows only (`.rows` in index.css): how many of its rows are out of sight. Those are
 *  taken out of reach of the keyboard too, so Tab never lands on a line nobody can see. `on` false leaves a list
 *  that shows everything alone. */
export function useWholeRows(on = true) {
  const list = useRef<HTMLUListElement>(null)
  const [hidden, setHidden] = useState(0)
  // After every render: rows come and go with the data.
  useEffect(() => {
    const el = list.current
    if (!el || !on) return
    const sort = () => {
      const rows = [...el.children] as HTMLElement[]
      // Out of sight: not laid out at all, sent to the cut-off column, or (a first row) taller than the list.
      for (const row of rows) {
        row.inert = row.offsetParent === null || row.offsetLeft !== rows[0].offsetLeft
          || row.offsetTop + row.offsetHeight > el.offsetTop + el.clientHeight + 1
      }
      setHidden(rows.filter((row) => row.inert).length)
    }
    // The rows are watched as well as the list: a row that opens into place (a new upload) pushes the last one out
    // without the list changing size.
    const watch = new ResizeObserver(sort)
    for (const part of [el, ...el.children]) watch.observe(part)
    return () => watch.disconnect()
  })
  return [list, hidden] as const
}

/** One thing in the place of another: the old one blurs out as the new one blurs in, so it reads as a change of state
 *  and not as a glitch. `id` names what is shown; nothing moves when it is first drawn. The parent must be positioned. */
export function Swap({ id, children, className }: { id: string; children?: ReactNode; className?: string }) {
  return (
    <AnimatePresence mode="popLayout" initial={false}>
      <motion.span
        key={id}
        className={cn('inline-grid place-items-center', className)}
        initial={{ opacity: 0, scale: 0.6, filter: 'blur(4px)' }}
        animate={{ opacity: 1, scale: 1, filter: 'blur(0px)' }}
        exit={{ opacity: 0, scale: 0.6, filter: 'blur(4px)' }}
        transition={{ duration: 0.22, ease: 'easeOut' }}
      >
        {children}
      </motion.span>
    </AnimatePresence>
  )
}

/** What a press opens grows out of the place it was pressed, and what is under it moves down to make room. Once
 *  open it stops clipping, so a field's focus ring is whole. */
export function Grow({ children, className }: { children: ReactNode; className?: string }) {
  const [open, setOpen] = useState(false)
  return (
    <motion.div
      className={cn(!open && 'overflow-hidden', className)}
      initial={{ height: 0, opacity: 0 }}
      animate={{ height: 'auto', opacity: 1 }}
      transition={{ type: 'spring', bounce: 0, visualDuration: 0.3 }}
      onAnimationComplete={() => setOpen(true)}
    >
      {children}
    </motion.div>
  )
}

/** The way back, at the top of a screen that was opened from a list: a target a thumb finds, not a line of small type.
 *  A block of its own, so it takes exactly its 20px in the page (inline, its line was 26px tall). */
export function Back({ to, state, children }: { to: To; state?: unknown; children: ReactNode }) {
  return (
    <Link to={to} state={state} className="-my-3 -ml-2 flex min-h-11 w-fit items-center gap-1 rounded-lg px-2 text-sm text-soft hover:text-ink">
      <ChevronLeft className="size-4" />{children}
    </Link>
  )
}

/** The small tile at the start of a document's line. When the reading ends, its sign and its tint change in place. */
export function KindTile({ type, filename, className }: { type: string | null; filename: string; className?: string }) {
  const Icon = (type && KINDS[type]) || iconFor(filename)
  return (
    <span className={cn('relative grid size-9 shrink-0 place-items-center rounded-xl border border-edge shadow-[inset_0_1px_0_white] transition-colors duration-500', type && KINDS[type] ? 'bg-sky/25' : 'bg-white/55', className)}>
      <Swap id={(type && KINDS[type] && type) || 'file'}><Icon className="size-[18px]" strokeWidth={1.6} /></Swap>
    </span>
  )
}

export function Title({ children, aside }: { children: ReactNode; aside?: ReactNode }) {
  return (
    <header className="flex items-center justify-between gap-4 px-1">
      <h1 className="text-[1.9rem] font-light leading-tight tracking-tight sm:text-[2.3rem]">{children}</h1>
      {aside}
    </header>
  )
}

/** Loads something for a screen. `data` is undefined while loading; `error` is a sentence to show. */
export function useLoad<T>(load: () => Promise<T>, deps: unknown[]) {
  const [state, setState] = useState<{ data?: T; error?: string; missing?: boolean }>({})
  const [again, setAgain] = useState(0)
  useEffect(() => {
    let current = true
    load().then(
      (data) => current && setState({ data }),
      (e: ApiError) => current && setState({ error: e.message, missing: e.status === 404 }),
    )
    return () => { current = false }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [...deps, again])
  return { ...state, reload: () => setAgain((n) => n + 1) }
}

/** What a screen shows when its data did not come. */
export function Trouble({ children, onRetry }: { children: ReactNode; onRetry?: () => void }) {
  const { t } = useI18n()
  return (
    <p role="alert" className="glass flex flex-wrap items-center justify-between gap-3 p-5 text-soft">
      <span>{children}</span>
      {onRetry && <button type="button" className="btn-quiet text-sm" onClick={onRetry}>{t.common.tryAgain}</button>}
    </p>
  )
}

/** Whole seconds since an ISO time, for "Warming up the reader 3m 05s". */
export const secondsSince = (iso: string | null) => (iso ? Math.max(0, Math.floor((Date.now() - Date.parse(iso)) / 1000)) : undefined)

/** `slim` is for a short line (Home's column, the pane): the stage is named under the file's name. `compact` is for a
 *  list's line, short or not: its state is its sign, so the room goes to the file's name, and the state's words stay
 *  for screen readers (the note under the file's name says it too). A short state (Filed, Could not be read) is
 *  written out again from 1440px wide; a long one ("Format non pris en charge") never fits beside a name. Try again
 *  stays. */
export function State({ stage, progress = null, since = null, onRetry, slim = false, compact = false }: { stage: Stage; progress?: Progress | null; since?: string | null; onRetry?: () => void; slim?: boolean; compact?: boolean }) {
  const { t } = useI18n()
  const words = cn(compact && 'max-[90rem]:sr-only')
  if (stage === 'ready')
    return <span className="flex items-center gap-1.5 text-[13px] font-medium text-soft"><i className="size-2 rounded-full bg-sky" /><span className={words}>{t.stages.ready.label}</span></span>
  if (stage === 'unsupported')
    return compact
      ? <span className="text-soft"><Ban aria-hidden className="size-4" strokeWidth={1.8} /><span className="sr-only">{t.stages.unsupported.label}</span></span>
      : <span className="text-[13px] font-medium text-soft">{t.stages.unsupported.label}</span>
  if (stage === 'held')
    return <span className="flex items-center gap-1.5 text-[13px] font-medium text-soft"><Hourglass aria-hidden className="size-4" strokeWidth={1.8} /><span className={cn((slim || compact) && 'sr-only')}>{t.stages.held.label}</span></span>
  if (stage === 'failed')
    return (
      <span className="grid justify-items-end gap-1 text-[13px] font-medium text-red-700">
        <span className="flex items-center gap-1.5">
          {compact && <CircleAlert aria-hidden className="size-4 min-[90rem]:hidden" strokeWidth={1.8} />}
          <span className={words}>{t.stages.failed.label}</span>
        </span>
        {onRetry && <button type="button" className="btn-quiet relative z-10 !px-2.5 !py-0.5 text-[13px] text-ink pointer-coarse:!px-3.5 pointer-coarse:!py-2" onClick={onRetry}>{t.common.tryAgain}</button>}
      </span>
    )
  return (
    <span className="grid justify-items-end text-[13px]">
      <AiStatus
        // On a list's line and on a phone only the icon shows; its name stays for screen readers, so the status (a
        // live region) still says something.
        className={cn('h-6 font-sans text-[13px] text-ink', slim || compact
          ? '[&_[data-slot=ai-status-label]]:sr-only [&_[data-slot=ai-status-timer]]:hidden'
          : 'max-sm:[&_[data-slot=ai-status-label]]:sr-only max-sm:[&_[data-slot=ai-status-timer]]:hidden')}
        state={stage}
        states={working(t)}
        timer={stage === 'warming'}
        elapsed={stage === 'warming' ? secondsSince(since) : undefined}
      />
      {stage === 'deep_read' && progress && (
        <span className="text-xs tabular-nums text-soft">
          {t.docs.pageWord} <AnimatedCounter value={progress.done} className="font-semibold text-ink" /> {t.docs.of} {progress.total}
        </span>
      )}
    </span>
  )
}

/** The end of a filed document's line: its total when it has one, its own date under it. */
function Filed({ doc, slim }: { doc: Doc; slim: boolean }) {
  const { lang, t } = useI18n()
  const when = 'archive_date' in doc ? null : shortDay(doc.occurred_at, lang)
  return (
    <span className="grid justify-items-end">
      {doc.amount_gross == null
        ? <State stage="ready" slim={slim} compact />
        : <span className="font-medium tabular-nums"><span className="sr-only">{t.stages.ready.label}, </span>{money(doc.amount_gross, doc.currency, lang)}</span>}
      {when && <span className={cn('text-[13px] text-soft', slim ? 'hidden' : 'max-sm:hidden')}>{when}</span>}
    </span>
  )
}

// No line has a bin: on a phone one bin a line took the room the names need, and a bin opened on a cut name did not
// say which file it would delete. A document is deleted from its own screen, or from the pane beside the list.
export function DocList({ title, docs, action, empty, linkState, marked = '', column = false, picked, onPick }: {
  title: string; docs: (Doc | ArchiveDoc)[]; action?: ReactNode; empty?: ReactNode; linkState?: { archiveSearch: string; previous: string[] }
  /** The search in force: its words are marked in the passages found. */
  marked?: string
  /** As a column of Home's sheet: no glass of its own, and only the rows that fit the height it is given. */
  column?: boolean
  /** In a pane beside the document itself (Documents on a computer): no glass of its own, a press picks the file
   *  instead of opening it, and the one picked lies on sky. */
  picked?: number
  onPick?: (id: number) => void
}) {
  const { tryAgain, fresh } = useStore()
  const { lang, t } = useI18n()
  const [list] = useWholeRows(column)
  // A row opens and closes in a quarter of a second, without bounce: a bounce on its height shakes every row under it.
  // With less motion it only fades, at its own height (Motion's reduced motion stops transforms, not height).
  const fold = useReducedMotion() ? {} : { height: 0 }
  // A short line (Home's column, a pane): the stage is named under the file's name and keeps its icon alone at the end.
  const short = column || !!onPick
  // What lies under a line (the mark of the file picked, the glow of a new one) needs the line's whole box: a line
  // cuts off what leaves it, so in a pane the line itself reaches 8px out on both sides and the mark fills it,
  // round at its four corners with the same room at each end.
  const under = onPick ? 'inset-x-0' : '-left-2 right-0'
  const body = (
    <>
      <header className={cn('flex items-baseline justify-between gap-3', column ? 'pb-2.5' : 'py-2.5')}>
        <h2 className="font-semibold">{title}</h2>
        {action}
      </header>
      {docs.length === 0 && <p className="border-t border-edge py-6 text-center text-soft">{empty ?? t.upload.nothing}</p>}
      <ul ref={list} className={column ? 'rows' : undefined}>
        {/* A row that arrives (an upload, a folder picked) opens into place; one the last upload created glows sky. */}
        <AnimatePresence initial={false}>
        {docs.map((doc) => {
          const match = 'match' in doc ? doc.match : null
          return (
            <motion.li
              key={doc.id}
              className={cn('relative grid grid-cols-[minmax(0,1fr)_auto] items-center gap-x-3 overflow-hidden border-t border-edge', onPick && '-mx-2 px-2')}
              initial={{ ...fold, opacity: 0 }}
              animate={{ height: 'auto', opacity: 1 }}
              exit={{ ...fold, opacity: 0 }}
              transition={{ type: 'spring', bounce: 0, duration: 0.25 }}
            >
              {fresh.includes(doc.id) && (
                <motion.span
                  aria-hidden
                  className={cn('pointer-events-none absolute inset-y-1 rounded-xl bg-sky/30', under)}
                  initial={{ opacity: 1 }}
                  animate={{ opacity: 0 }}
                  transition={{ duration: 2.4, delay: 0.4, ease: 'easeIn' }}
                />
              )}
              {/* The whole line opens the document, its total and its state included (the link's ::after covers the
                  line). The name goes with it, so the next screen can say it before the server answers. */}
              {picked === doc.id && <span aria-hidden className={cn('pointer-events-none absolute inset-y-1 rounded-xl bg-sky/20', under)} />}
              <Link to={`/documents/${doc.id}`} state={{ ...linkState, filename: doc.filename }} aria-current={picked === doc.id || undefined}
                // In a pane a plain press picks the file; with a key held it opens as any link does.
                onClick={onPick && ((e) => { if (!e.metaKey && !e.ctrlKey && !e.shiftKey) { e.preventDefault(); onPick(doc.id) } })}
                className="-ml-2 grid grid-cols-[2.25rem_minmax(0,1fr)] items-center gap-3 rounded-xl px-2 py-2.5 after:absolute after:inset-0 hover:bg-white/50">
                <KindTile type={doc.stage === 'ready' ? doc.type : null} filename={doc.filename} />
                <span className="min-w-0">
                  {/* The name is what tells two files apart: on any line it takes a second line rather than be cut. */}
                  <span className="line-clamp-2 font-medium [overflow-wrap:anywhere]">{doc.filename}</span>
                  {/* A short line (a phone, a column, a pane) names the stage here, and keeps its icon alone at the end. */}
                  {!short && <span className="block truncate text-[13px] text-soft max-sm:hidden">{docNote(doc, t)}</span>}
                  <span className={cn('block truncate text-[13px] text-soft', !short && 'sm:hidden')}>{settled(doc.stage) ? docNote(doc, t) : t.stages[doc.stage].label}</span>
                  {'archive_date' in doc && <time className="block truncate text-xs text-soft" dateTime={doc.archive_date}>
                    {doc.date_source === 'upload' ? t.docs.uploadedOn(day(doc.archive_date, lang)) : day(doc.archive_date, lang)}
                  </time>}
                </span>
              </Link>
              {doc.stage === 'ready'
                ? <Filed doc={doc} slim={short} />
                : <State slim={short} compact stage={doc.stage} progress={doc.progress} since={doc.stage_since} onRetry={() => tryAgain(doc.id)} />}
              {match && <Link to={`/documents/${match.document_id}#e${match.element_id}`} state={linkState}
                className="relative z-10 col-span-full mb-3 ml-3 border-l-2 border-sky/60 pl-3 text-sm underline-offset-2 hover:underline sm:ml-12">
                <span className="sr-only">{t.docs.openMatch}. </span>
                <span className="break-words"><Marked text={match.text} words={marked} /></span>
              </Link>}
            </motion.li>
          )
        })}
        </AnimatePresence>
      </ul>
    </>
  )
  return column || onPick ? body : <section className="glass px-4 pb-1.5 pt-1">{body}</section>
}

/** Clicking the bubble opens the file picker; on a phone that offers the camera. Files dragged over the window are
 * taken by the drop screen (`Uploads`), wherever they are let go. `calling`: before an account's first file, rings
 * leave the bubble, slowly, so the one thing to do is the one thing that moves. */
export function DropOrb({ size = 124, calling = false }: { size?: number; calling?: boolean }) {
  const { addFiles } = useStore()
  const { t } = useI18n()
  return (
    <label className="group grid shrink-0 cursor-pointer justify-items-center gap-3 text-[13px] font-medium text-soft">
      <input type="file" multiple className="sr-only" onChange={(e) => { addFiles(e.target.files); e.target.value = '' }} />
      {/* The ring closes in on the bubble as the screen opens. The bubble itself is not moved: arriving from the
          sign-in card it is already travelling here, and nothing else sets that off. */}
      <span className="halo relative rounded-full outline-dashed outline-[1.5px] outline-offset-[7px] outline-sky/45 transition-transform duration-300 group-hover:scale-105">
        {calling && [0, 1.6].map((delay) => (
          <i key={delay} aria-hidden className="absolute inset-0 animate-[call_3.2s_cubic-bezier(0.2,0.6,0.3,1)_infinite] rounded-full border-2 border-white opacity-0 shadow-[0_0_24px_rgb(96_165_250/0.4)]" style={{ animationDelay: `${delay}s` }} />
        ))}
        <ViewTransition name="bubble" default="none" share="bubble"><Bubble size={size} /></ViewTransition>
      </span>
      {/* Nothing is dropped with a finger: a touch screen is told what a press does. */}
      <span className="rise" style={turn(2)}>
        <span className="pointer-coarse:hidden">{t.upload.here}</span>
        <span className="hidden pointer-coarse:inline">{t.upload.add}</span>
      </span>
    </label>
  )
}

export function AddFiles({ label }: { label?: string }) {
  const { addFiles } = useStore()
  const { t } = useI18n()
  return (
    <label className="btn-lime has-[:focus-visible]:outline-2 has-[:focus-visible]:outline-offset-2">
      <input type="file" multiple className="sr-only" onChange={(e) => { addFiles(e.target.files); e.target.value = '' }} />
      <Plus className="relative size-4" strokeWidth={2.4} />
      <span className="relative">{label ?? t.upload.add}</span>
    </label>
  )
}

/** The design's one line on where files go, under every place they are added. */
export function UploadNotice({ className, style }: { className?: string; style?: CSSProperties }) {
  const { t } = useI18n()
  return (
    <p className={cn('px-1 text-[13px] text-soft', className)} style={style}>
      {t.upload.notice}
    </p>
  )
}

export function AskBox({ onAsk, busy, draft }: { onAsk: (question: string) => void; busy?: boolean; draft?: string }) {
  const { t } = useI18n()
  const [length, setLength] = useState(draft?.trim().length ?? 0)
  return (
    <>
    <PromptBox
      className="w-full rounded-[26px] border-edge bg-white/60 font-sans text-ink shadow-[inset_0_1px_0_white,0_14px_34px_-22px_rgb(0_20_60/0.55)] backdrop-blur-xl"
      defaultValue={draft}
      efforts={[{ id: 'ask', label: t.ask.label }]}
      hint={t.ask.hold}
      placeholder={[t.upload.placeholder, ...t.suggestions]}
      status={busy ? 'streaming' : 'idle'}
      maxLength={QUESTION_MAX}
      onValueChange={(value) => setLength(value.trim().length)}
      onSubmit={(question) => onAsk(question)}
    />
    {/* Said only near the limit; past it the text stays in the box and the send button does nothing. */}
    {length > QUESTION_MAX * 0.9 && (
      <p role="status" className={cn('mt-2 px-4 text-[13px]', length > QUESTION_MAX ? 'font-medium text-ink' : 'text-soft')}>
        {t.ask.length(length, QUESTION_MAX)}
      </p>
    )}
    </>
  )
}

/** `from` is the first chip's turn when the screen's parts arrive one by one; without it they come with their row. */
export function Chips({ items, onPick, from }: { items: string[]; onPick: (item: string) => void; from?: number }) {
  return (
    <div className="flex flex-wrap gap-2">
      {items.map((item, i) => (
        <button key={item} type="button" onClick={() => onPick(item)} style={from === undefined ? undefined : turn(from + i)}
          className={cn('btn-quiet !px-3.5 !py-1.5 text-sm !font-normal pointer-coarse:min-h-11', from !== undefined && 'rise')}>
          {item}
        </button>
      ))}
    </div>
  )
}
