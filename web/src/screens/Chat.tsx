import { ArrowRight, Check, Download, FileArchive, FileSpreadsheet, FileText, Flag, Plus } from 'lucide-react'
import { useEffect, useRef, useState, type FormEvent, type MouseEvent } from 'react'
import { Link, useLocation, useNavigate, useSearchParams } from 'react-router'

import { ChatChart } from '@/components/ChatChart'
import AiStatus from '@/components/ui/ai-status'
import StreamingResponse from '@/components/ui/streaming-response'
import { toast } from '@/components/ui/toast'
import { api, reportCitation, type ExportFile } from '@/lib/api'
import type { Copy } from '@/lib/copy'
import { useI18n } from '@/lib/i18n'
import { parseElementContent } from '@/lib/tables'
import { cn } from '@/lib/utils'
import { day, fieldLabel, fieldValue, predicateLabel, proposalLinkLabel, proposalNote, proposalTitle } from '@/lib/words'
import { useStore, type Card, type Turn } from '@/store'

import { ElementBody, Paper, shows } from './Documents'
import { QuestionsLeft, QuestionsUsedUp } from '@/components/Plan'

import { AskBox, Chips, Grow, Title, useLoad, useMedia } from './parts'

type Answer = NonNullable<Turn['answer']>
type Source = { document: number; name: string; href: string; passages: Set<number> }

const CITATION = /\[([ed]\d+(?:\s*,\s*[ed]\d+)*)\]/g

/** The answer's own text with each real citation as a numbered link, and the documents it cites in the order they come.
 *  Only the ids the server lists become links; any other bracket, and any link the model wrote itself, stays text. */
function cite(answer: Answer, unnamed: string): { text: string; sources: Source[] } {
  const elements = new Set(answer.cited_elements ?? [])
  const documents = new Set(answer.cited_documents ?? [])
  const sources: Source[] = []
  const numbered = (document: number, element?: number) => {
    const href = `/documents/${document}${element ? `#e${element}` : ''}`
    let source = sources.find((s) => s.document === document)
    if (!source) {
      source = { document, name: answer.document_names[document] ?? unnamed, href, passages: new Set() }
      sources.push(source)
    }
    if (element) {
      if (!source.passages.size) source.href = href // the card opens at the first passage cited
      source.passages.add(element)
    }
    return `[${sources.indexOf(source) + 1}](${href})`
  }
  const text = answer.text
    .replaceAll('](', ']\u200b(')
    .replace(CITATION, (whole, list: string) => {
      const ids = list.split(/\s*,\s*/)
      const links = ids.map((id) => {
        const n = Number(id.slice(1))
        if (id[0] === 'd') return documents.has(n) ? numbered(n) : null
        const document = answer.element_documents[n]
        return elements.has(n) && document ? numbered(document, n) : null
      })
      return links.some(Boolean) ? links.map((link, i) => link ?? `[${ids[i]}]`).join('') : whole
    })
    // Several citations of one document side by side show as one chip, opening at the first passage: "1 1 1" reads
    // as a mistake, and the source card already says how many passages were cited.
    .replace(/\[(\d+)\]\(\/documents\/[^)]*\)(?:\s*\[\1\]\(\/documents\/[^)]*\))+/g, (run) => {
      const chips = [...new Set(run.match(/\[\d+\]\([^)]*\)/g))]
      const passages = chips.filter((chip) => chip.includes('#'))
      return (passages.length ? passages : chips)[0]
    })
  return { text, sources }
}

const CORRECTING = ['correct_record', 'state_fact', 'retract_fact', 'merge_entities', 'confirm_payment']

/** What papertight is doing right now, in plain words. */
function doing(step: Turn['step'], t: Copy): { label: string; detail?: string } {
  if (!step) return { label: t.chat.thinking }
  if (step.tool === 'search') return { label: t.chat.searching }
  if (step.tool === 'sql') return { label: t.chat.records }
  if (step.tool === 'open') return step.document ? { label: t.chat.reading, detail: step.document.filename } : { label: t.chat.readingOne }
  if (step.tool === 'make_xlsx' || step.tool === 'make_custom_xlsx') return { label: t.chat.making }
  if (step.tool === 'make_zip') return { label: t.chat.zipping }
  if (step.tool === 'show_chart') return { label: t.chat.drawing }
  return { label: CORRECTING.includes(step.tool) ? t.chat.preparing : t.chat.working }
}

const size = (bytes: number | null) => (bytes == null ? '' : bytes < 1_000_000 ? `${Math.max(1, Math.round(bytes / 1000))} KB` : `${(bytes / 1_000_000).toFixed(1)} MB`)

/** A file the chat made: an Excel file with the documents it read beside it, or a zip of the documents themselves.
 *  Plain links: the server sends both as attachments, through the team's own rule. */
function FileCard({ file }: { file: ExportFile }) {
  const { lang, t } = useI18n()
  const zip = file.kind === 'zip'
  const facts = [zip ? t.chat.file.docs(file.documents) : file.rows != null ? t.chat.file.rows(file.rows) : '', size(file.bytes), t.chat.file.kept(day(file.expires_at, lang))].filter(Boolean)
  return (
    <section className="glass flex max-w-[30rem] flex-wrap items-center gap-3 p-4">
      <span aria-hidden className="grid size-10 shrink-0 place-items-center rounded-xl bg-lime/60">{zip ? <FileArchive className="size-5" /> : <FileSpreadsheet className="size-5" />}</span>
      <span className="grid min-w-0 flex-1 basis-48">
        <span className="truncate font-medium" title={file.filename}>{file.filename}</span>
        <span className="text-[13px] text-soft">{facts.join(' · ')}</span>
      </span>
      <span className="flex flex-wrap gap-2">
        <a href={`/api/exports/${file.id}`} download className="btn-lime inline-flex items-center gap-1.5 !py-1.5 text-sm"><Download aria-hidden className="relative size-4" /><span className="relative">{t.chat.file.download}</span></a>
        {!zip && file.documents > 0 && <a href={`/api/exports/${file.id}/documents.zip`} download className="btn-quiet !py-1.5 text-sm">{t.chat.file.documents(file.documents)}</a>}
      </span>
      {file.kind === 'custom' && <p className="basis-full text-[13px] text-wait">{t.chat.file.custom}</p>}
    </section>
  )
}

function CorrectionCard({ turn, card }: { turn: Turn; card: Card }) {
  const { lang, t } = useI18n()
  const { settle, refreshOverview, reload } = useStore()
  const { proposal } = card
  const values: Record<string, string> = { sent: t.chat.sent, received: t.chat.received, '(removed)': t.chat.removed }
  const shown = (field: string, value: string) => {
    if (value in values) return values[value]
    if (field === 'predicate') return predicateLabel(value, t)
    if (field === 'entity') {
      return value
        .replace(/ \(company\)(?=$| · )/, ` (${t.people.company.toLowerCase()})`)
        .replace(/ \(person\)(?=$| · )/, ` (${t.people.person.toLowerCase()})`)
    }
    // Amounts and days as the rest of the app writes them: "€2,208.00", "2 September 2026".
    return fieldValue(field, value, lang)
  }
  const note = proposalNote(proposal, t)
  const [busy, setBusy] = useState(false)
  // Applied just now, on this screen: its tick arrives with a ring. A card met again later simply says so.
  const [felt, setFelt] = useState(false)
  const act = (work: Promise<Partial<Card>>, done?: string, changed = false) =>
    void work.finally(() => setBusy(false)).then((change) => {
      setFelt(change.outcome === 'applied')
      settle(turn.id, proposal.id, change)
      if (changed) {
        refreshOverview()
        void reload()
      }
      if (done) toast.success(done)
    }, (e: Error) => toast.error(e.message))

  return (
    <section className="glass max-w-[30rem] p-4">
      <p className="text-[13px] text-soft">{t.chat.check}</p>
      <h3 className="font-semibold">{proposalTitle(proposal, t)}</h3>
      <ul className="mt-2 grid gap-2 text-sm">
        {proposal.rows.map((row) => (
          <li key={row.field} className="flex flex-wrap items-center gap-2">
            <span className="w-24 shrink-0 text-soft">{fieldLabel(row.field, t)}</span>
            <span className="rounded-lg bg-white/70 px-2 py-1 text-soft line-through decoration-soft/50">{shown(row.field, row.before)}</span>
            <span className="inline-flex items-center gap-2">
              <ArrowRight className="size-4 shrink-0 text-soft" />
              <span className="rounded-lg bg-sky/25 px-2 py-1 font-medium">{shown(row.field, row.after)}</span>
            </span>
          </li>
        ))}
      </ul>
      {note && <p className="mt-2 text-sm text-soft">{note}</p>}
      {proposal.links.length > 0 && (
        <p className="mt-2 flex flex-wrap gap-x-3 gap-y-1 text-sm">
          {proposal.links.map((link) => <Link key={link.href} to={link.href} className="underline underline-offset-2">{proposalLinkLabel(link.label, t)}</Link>)}
        </p>
      )}
      {card.outcome === 'applied' ? (
        <p className="mt-3 flex flex-wrap items-center gap-x-3 gap-y-2 text-sm font-medium text-leaf">
          <span className="flex items-center gap-1.5"><span aria-hidden className={felt ? 'confirm grid size-5 place-items-center rounded-full bg-leaf text-white' : 'grid size-5 place-items-center rounded-full bg-leaf text-white'}><Check className="size-3" strokeWidth={3.2} /></span>{t.chat.applied}</span>
          <button type="button" className="btn-quiet !py-1 text-sm text-ink" onClick={() => act(api.undo(card.correctionId!).then(() => ({ outcome: 'undone' as const })), t.common.undone, true)}>{t.common.undo}</button>
        </p>
      ) : card.outcome ? (
        <p className="mt-3 text-sm font-medium text-soft">{card.outcome === 'undone' ? t.chat.undone : t.chat.dismissed}</p>
      ) : (
        <div className="mt-3 flex gap-2">
          <button type="button" className="btn-lime !py-1.5 text-sm" aria-busy={busy} onClick={() => { setBusy(true); act(api.apply(proposal.id).then((r) => ({ outcome: 'applied' as const, correctionId: r.correction_id })), t.chat.appliedToast, true) }}><span className="relative">{t.chat.apply}</span></button>
          <button type="button" className="btn-quiet !py-1.5 text-sm" onClick={() => act(api.dismiss(proposal.id).then(() => ({ outcome: 'dismissed' as const })))}>{t.chat.dismiss}</button>
        </div>
      )}
    </section>
  )
}

function FeedbackAction({ turn }: { turn: Turn }) {
  const { t } = useI18n()
  const { flagTurn } = useStore()
  const [open, setOpen] = useState(false)
  const [note, setNote] = useState('')
  const [sending, setSending] = useState(false)

  if (turn.flagged) {
    return <p className="inline-flex items-center gap-1.5 text-xs text-soft"><Check className="size-3.5 text-leaf" />{t.chat.flagged}</p>
  }
  if (!open) {
    return (
      <div>
        <button type="button" className="-my-2.5 inline-flex cursor-pointer items-center gap-1.5 py-2.5 pr-3 text-xs text-soft underline underline-offset-2 hover:text-ink" onClick={() => setOpen(true)}>
          <Flag className="size-3" />{t.chat.flag}
        </button>
      </div>
    )
  }
  const submit = (e: FormEvent) => {
    e.preventDefault()
    setSending(true)
    void flagTurn(turn, note).catch((err: Error) => toast.error(err.message)).finally(() => { setSending(false); setOpen(false) })
  }
  return (
    <Grow className="max-w-[30rem]"><form onSubmit={submit} className="glass flex flex-wrap items-center gap-2 p-2.5 text-sm">
      <input
        className="field min-w-0 flex-1 !py-1.5 text-sm"
        value={note}
        onChange={(e) => setNote(e.target.value)}
        placeholder={t.chat.wrong}
        aria-label={t.chat.wrongLabel}
      />
      <button type="submit" className="btn-lime !px-3.5 !py-1 text-xs" disabled={sending}><span className="relative">{t.common.send}</span></button>
      <button type="button" className="btn-quiet !px-3 !py-1 text-xs" onClick={() => setOpen(false)}>{t.common.cancel}</button>
    </form></Grow>
  )
}

// A conversation is read, so it keeps a reading width: in a wide window it sits in the middle, the ask box with it.
const COLUMN = 'mx-auto w-full max-w-[58rem]'
// The panel beside the conversation on a computer. It stands there from the start, so the conversation never moves
// over to make room for it when the first answer citing a document comes in.
const PANEL = 'glass sky rise sticky top-8 col-start-2 row-span-3 row-start-1 flex h-[calc(100dvh-4rem)] min-w-0 flex-col gap-3 overflow-hidden self-start p-4'

/** Beside the conversation, on a computer: the documents an answer cites and, for the one picked, the passages it
 *  cites and the paper itself, open at the page of the passage whose citation was pressed (else the first). The
 *  answer and its proof are read side by side. */
function Sources({ sources, source, pressed, onPick, turn }: { sources: Source[]; source: Source; pressed?: number; onPick: (document: number) => void; turn: Turn }) {
  const { lang, t } = useI18n()
  const { data } = useLoad(() => api.document(source.document, lang), [source.document, lang])
  const detail = data?.document.id === source.document ? data : undefined
  const passages = detail?.elements.filter((element) => source.passages.has(element.id)) ?? []
  const shown = passages.find((passage) => passage.id === pressed) ?? passages[0]
  const hasPassages = passages.length > 0
  const hasPaper = !(detail && !shows(detail.document))
  // When a citation picks a document outside the visible slice of the list, scroll just enough to bring it into view.
  const docs = useRef<HTMLOListElement>(null)
  useEffect(() => {
    const container = docs.current
    const at = container?.querySelector('[aria-pressed="true"]')
    if (!container || !at) return
    const pad = parseFloat(getComputedStyle(container).paddingTop) || 0
    const box = container.getBoundingClientRect()
    const item = at.getBoundingClientRect()
    if (item.top < box.top + pad) container.scrollTop -= box.top + pad - item.top
    else if (item.bottom > box.bottom - pad) container.scrollTop += item.bottom - (box.bottom - pad)
  }, [source.document, sources.length, hasPassages])
  // The list turns to the passage shown, so a citation pressed reads as that one even when the paper has no page.
  const list = useRef<HTMLUListElement>(null)
  useEffect(() => {
    const at = list.current?.querySelector('[aria-current]')
    if (list.current && at) list.current.scrollTop += at.getBoundingClientRect().top - list.current.getBoundingClientRect().top
  }, [shown?.id])
  return (
    <aside aria-label={t.chat.sources} className={PANEL}>
      <h2 className="shrink-0 px-1 font-semibold">
        {t.chat.sources}
        {sources.length > 1 && <> <span className="ml-1 font-normal text-soft">{sources.length}</span></>}
      </h2>
      <ol
        ref={docs}
        className={cn(
          '-m-1 grid content-start gap-1 overflow-y-auto overscroll-contain p-1',
          !hasPaper && !hasPassages
            ? 'min-h-0 flex-1'
            : !hasPaper
              ? 'max-h-[40%] shrink-0'
              : hasPassages
                ? 'max-h-[24%] shrink-0'
                : 'max-h-[36%] shrink-0',
        )}
      >
        {sources.map((one, i) => (
          <li key={one.document}>
            <button type="button" aria-pressed={one === source} onClick={() => { onPick(one.document); reportCitation(turn, one.document, 'panel') }}
              className={cn('grid w-full cursor-pointer grid-cols-[auto_minmax(0,1fr)] items-center gap-x-2.5 rounded-2xl px-2.5 py-2 text-left', one === source ? 'bg-white/80 shadow-[inset_0_1px_0_white]' : 'hover:bg-white/45')}>
              <span className="row-span-2 grid size-7 place-items-center rounded-lg bg-sky/25 text-xs font-semibold">{i + 1}</span>
              <span className="flex min-w-0 items-center gap-1 text-sm font-medium"><FileText className="size-3.5 shrink-0" /><span className="truncate">{one.name}</span></span>
              <span className="truncate text-xs text-soft">{one.passages.size ? t.chat.passages(one.passages.size) : t.chat.whole}</span>
            </button>
          </li>
        ))}
      </ol>
      {hasPassages && (
        <ul
          ref={list}
          className={cn(
            'grid content-start gap-2 overflow-y-auto overscroll-contain',
            !hasPaper ? 'min-h-0 flex-1' : sources.length > 2 ? 'max-h-[26%] shrink-0' : 'max-h-[38%] shrink-0',
          )}
        >
          {passages.map((passage) => (
            <li key={passage.id} aria-current={passage === shown || undefined}
              className={cn('min-w-0 rounded-xl border-l-2 border-sky px-3 py-2 text-sm', passage === shown ? 'bg-white ring-2 ring-inset ring-sky' : 'bg-white/55')}>
              {passage.page != null && <span className="mb-0.5 block text-xs text-soft">{t.docs.page(passage.page)}</span>}
              <ElementBody parts={parseElementContent(passage.text, passage.kind)} highlighted />
            </li>
          ))}
        </ul>
      )}
      {hasPaper && (
        <div className="min-h-0 flex-1">{detail && shows(detail.document) && <Paper key={shown?.page} doc={detail.document} page={shown?.page} fill glance />}</div>
      )}
      <Link to={shown ? `/documents/${source.document}#e${shown.id}` : source.href} className="btn-quiet shrink-0 self-start text-sm">{t.docs.openDoc}</Link>
    </aside>
  )
}

const READING = new Set(['queued', 'parsing', 'ocr', 'extracting'])

/** Over the ask box: how many files are still being read, since an answer can only use what is read so far. When the
 *  last of them is read after a question was asked, it offers to ask that question again. */
function StillReading() {
  const { t } = useI18n()
  const { list, turns, busy, send } = useStore()
  const reading = list?.documents.filter((doc) => READING.has(doc.status)).length ?? 0
  const last = turns.at(-1)
  const [askedWhileReading, setAskedWhileReading] = useState<number>()
  // Noted while rendering (React's way to adjust state to what changed), not in an effect.
  if (reading > 0 && last && askedWhileReading !== last.id) setAskedWhileReading(last.id)

  if (reading > 0) return (
    <p role="status" className="mb-2 flex flex-wrap items-center gap-x-2 px-4 text-[13px] text-soft">
      <span className="size-1.5 shrink-0 animate-pulse rounded-full bg-sky" aria-hidden />
      {t.chat.stillReading(reading)}
      <Link to="/documents" className="font-medium text-ink underline underline-offset-2">{t.chat.seeProgress}</Link>
    </p>
  )
  if (!last?.answer || busy || askedWhileReading !== last.id) return null
  return (
    <p role="status" className="glass mb-2 flex flex-wrap items-center justify-between gap-3 px-4 py-2.5 text-sm">
      <span>{t.chat.allRead}</span>
      <button type="button" className="btn-quiet !py-1.5 text-sm" onClick={() => send(last.question)}>{t.chat.again}</button>
    </p>
  )
}

export function Chat() {
  const { t } = useI18n()
  const location = useLocation()
  const navigate = useNavigate()
  const { turns, busy, send, askAgain, startOver } = useStore()
  const wide = useMedia('(min-width: 80rem)')
  const started = useRef(false)
  const end = useRef<HTMLDivElement>(null)
  const draft = (location.state as { draft?: string } | null)?.draft
  const [params, setParams] = useSearchParams()

  // A question typed on Home arrives as ?q=…; ask it once and tidy the address.
  useEffect(() => {
    const question = params.get('q')
    if (question && !started.current) {
      started.current = true
      setParams({}, { replace: true })
      send(question)
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [])

  // Braces matter: newer browsers return a Promise from scrollIntoView, and an effect may only return a clean-up function.
  useEffect(() => {
    end.current?.scrollIntoView({ behavior: 'smooth', block: 'end' })
  }, [turns])

  // Each answer with the documents it cites. On a computer the sources of one answer stand beside the conversation:
  // those of the answer whose citation was last pressed, else of the last answer that cites anything. A press is
  // forgotten when a newer answer brings sources of its own.
  const answers = turns.map((turn) => ({ turn, cited: turn.answer && cite(turn.answer, t.chat.aDocument) }))
  const citing = answers.filter(({ cited }) => cited && cited.sources.length > 0)
  const [picked, setPicked] = useState<{ turn: number; document: number; element?: number; among: number } | null>(null)
  const pick = picked?.among === citing.length ? picked : null
  const beside = wide ? (citing.find(({ turn }) => turn.id === pick?.turn) ?? citing.at(-1)) : undefined
  const source = beside?.cited!.sources.find((one) => one.document === pick?.document) ?? beside?.cited!.sources[0]

  // Citations are links to the app's own pages: follow them inside the app, not in a new tab. Beside the
  // conversation, a citation shows its source there and does not leave the answer.
  const follow = (e: MouseEvent, turn: Turn, sources: Source[]) => {
    const href = (e.target as HTMLElement).closest('a')?.getAttribute('href')
    if (!href?.startsWith('/')) return
    e.preventDefault()
    const document = Number(/^\/documents\/(\d+)/.exec(href)?.[1])
    if (document) reportCitation(turn, document, 'inline')
    const element = Number(/#e(\d+)$/.exec(href)?.[1]) || undefined
    if (wide && sources.some((one) => one.document === document)) setPicked({ turn: turn.id, document, element, among: citing.length })
    else navigate(href)
  }

  return (
    <div className={wide
      ? 'grid min-h-[calc(100dvh-4rem)] grid-cols-[minmax(0,1fr)_clamp(20rem,36%,30rem)] grid-rows-[auto_1fr_auto] gap-5'
      : 'flex min-h-[calc(100dvh-8rem)] flex-col gap-5 sm:min-h-[calc(100dvh-4rem)]'}>
      <Title
        aside={
          // Each is a thumb's height (44px) to press, and takes no more room in the line than its words.
          <span className="flex flex-wrap justify-end gap-x-4 gap-y-1 text-sm text-soft">
            <Link to="/corrections" className="-my-3 inline-flex min-h-11 items-center underline underline-offset-2">{t.chat.corrections}</Link>
          </span>
        }
      >
        {t.chat.title}
      </Title>

      {/* The screen keeps the same three rows (title, conversation, ask box) whatever is in it. */}
      <div className={`${COLUMN} grid content-start gap-6`}>
        {answers.map(({ turn, cited }) => {
          const { answer } = turn
          const now = doing(turn.step, t)
          return (
            <article key={turn.id} className="grid gap-3">
              <p className="ml-auto max-w-[85%] whitespace-pre-wrap break-words rounded-3xl rounded-br-lg border border-edge bg-white/80 px-4 py-2.5 shadow-[inset_0_1px_0_white]">{turn.question}</p>

              {turn.limited && <QuestionsUsedUp />}
              {!turn.limited && <AiStatus
                className="max-w-full font-sans text-ink"
                state={answer ? 'done' : turn.failed ? 'error' : 'researching'}
                label={answer ? t.chat.worked(Math.round(answer.seconds)) : turn.failed ? t.chat.noAnswer : now.label}
                detail={answer || turn.failed ? undefined : now.detail}
              />}

              {/* Mounted while the answer is on its way, so the text then writes itself in; an earlier turn shows at once.
                  On a touch screen each citation answers a thumb (44px) all around it: 12px of room on every side, so
                  two citations side by side, or one above the other on wrapped lines, never share a press. */}
              {!turn.failed && !turn.limited && (
                <div onClick={(e) => follow(e, turn, cited?.sources ?? [])} className="max-w-[62ch] text-[15.5px] leading-relaxed [&_a]:relative [&_a]:ml-0.5 [&_a]:inline-grid [&_a]:size-5 [&_a]:place-items-center [&_a]:rounded-md [&_a]:bg-sky/25 [&_a]:align-[0.1em] [&_a]:text-xs [&_a]:font-semibold [&_a]:no-underline hover:[&_a]:bg-sky/45 pointer-coarse:[&_a]:m-3 pointer-coarse:[&_a]:after:absolute pointer-coarse:[&_a]:after:-inset-3">
                  <StreamingResponse text={cited?.text ?? ''} status={answer ? 'done' : 'streaming'} actions={false} />
                </div>
              )}
              {answer?.cut && <p className="max-w-[62ch] text-sm text-soft">{t.chat.cut}</p>}

              {turn.failed && (
                <p role="alert" className="glass flex max-w-[30rem] flex-wrap items-center justify-between gap-3 px-4 py-3">
                  <span className="text-soft">{t.chat.failed}</span>
                  <button type="button" className="btn-quiet !py-1.5 text-sm" disabled={busy} onClick={() => askAgain(turn)}>{t.chat.again}</button>
                </p>
              )}

              {/* Beside the conversation the sources have their own panel; elsewhere each answer carries its cards. */}
              {!wide && cited && cited.sources.length > 0 && (
                <ol className="flex flex-wrap gap-2">
                  {cited.sources.map((source, i) => (
                    <li key={source.document} className="min-w-0 max-w-full sm:max-w-[17rem]">
                      <Link to={source.href} onClick={() => reportCitation(turn, source.document, 'card')} className="glass grid grid-cols-[auto_minmax(0,1fr)] gap-x-2.5 rounded-2xl px-3 py-2 hover:bg-white/80">
                        <span className="row-span-2 grid size-7 place-items-center rounded-lg bg-sky/20 text-xs font-semibold">{i + 1}</span>
                        <span className="flex min-w-0 items-center gap-1 text-sm font-medium"><FileText className="size-3.5 shrink-0" /><span className="truncate">{source.name}</span></span>
                        <span className="truncate text-xs text-soft">{source.passages.size ? t.chat.passages(source.passages.size) : t.chat.whole}</span>
                      </Link>
                    </li>
                  ))}
                </ol>
              )}

              {turn.charts.map((chart, i) => <ChatChart key={`${turn.id}-chart-${i}`} chart={chart} />)}

              {turn.files.map((file) => <FileCard key={file.id} file={file} />)}

              {turn.cards.map((card) => <CorrectionCard key={card.proposal.id} turn={turn} card={card} />)}

              {answer && <FeedbackAction turn={turn} />}
            </article>
          )
        })}
        {/* The margin keeps the newest lines clear of the ask box, which stays at the bottom of the window. */}
        <div ref={end} className="scroll-mb-44" />
      </div>

      {/* The ask box stays at the foot of the window, on the sky that what scrolls under it fades into (`.ask-fade`),
          once there is a conversation to scroll. Before the first question, what to ask stands just above it, on the
          page itself, with no box around it. */}
      <div className={cn(COLUMN, turns.length > 0 && 'ask-fade', 'sticky bottom-20 z-20 mt-auto self-end sm:bottom-5')}>
        {turns.length === 0 && (
          <div className="grid gap-3 px-1 pb-4">
            <p className="max-w-[46ch] text-soft">{t.chat.empty}</p>
            <Chips items={[...t.suggestions, t.chat.file.suggest]} onPick={send} />
          </div>
        )}
        <StillReading />
        {/* Beside the ask box, so a long conversation never hides the way to start a fresh one. */}
        {turns.length > 0 && (
          <div className="mb-2 flex justify-end">
            <button type="button" disabled={busy} onClick={startOver}
              className="glass flex cursor-pointer items-center gap-1.5 rounded-full px-3 py-1.5 text-sm text-soft hover:bg-white/80 hover:text-ink disabled:cursor-default disabled:opacity-50 pointer-coarse:min-h-11">
              <Plus className="size-3.5" />{t.chat.new}
            </button>
          </div>
        )}
        <AskBox onAsk={send} busy={busy} draft={draft} />
        <QuestionsLeft />
      </div>

      {wide && (beside && source ? (
        <Sources turn={beside.turn} sources={beside.cited!.sources} source={source} pressed={pick?.element} onPick={(document) => setPicked({ turn: beside.turn.id, document, among: citing.length })} />
      ) : (
        <aside aria-label={t.chat.sources} className={PANEL}>
          <h2 className="px-1 font-semibold">{t.chat.sources}</h2>
          <p className="max-w-[34ch] px-1 text-sm text-soft">{t.chat.sourcesLater}</p>
        </aside>
      ))}
    </div>
  )
}
