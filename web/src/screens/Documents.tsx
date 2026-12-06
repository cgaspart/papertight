import { Check, Download } from 'lucide-react'
import { useEffect, useState, type ReactNode } from 'react'
import { Link, useLocation, useNavigate, useParams } from 'react-router'

import { HeldNotice } from '@/components/Plan'
import AiStatus from '@/components/ui/ai-status'
import { DeleteButton } from '@/components/ui/delete-button'
import { toast } from '@/components/ui/toast'
import { api, type DocDetail, type DocRecord, type Stage } from '@/lib/api'
import { useI18n } from '@/lib/i18n'
import { parseElementContent, type ElementPart, type ParsedTable, type TableRow } from '@/lib/tables'
import { cn } from '@/lib/utils'
import { day, money, settled, stageLabel, stageOf, what } from '@/lib/words'
import { useStore } from '@/store'

import { Payments } from './Payments'
import { Back, KindTile, secondsSince, STAGE_ICONS, State, Swap, Trouble, useLoad } from './parts'

/** A fresh screen for each document, so nothing of the last one shows while the next loads. */
export function DocumentView() {
  const { id } = useParams()
  return <OneDocument key={id} id={Number(id)} />
}

// The server sends PDFs and these images to be shown in the page; anything else comes as a download.
export const shows = (doc: { is_pdf: boolean; mime: string | null }) => doc.is_pdf || /^image\/(png|jpeg|webp)$/.test(doc.mime ?? '')

/** The file as the browser shows it: a PDF in its reader (at `page`, when one is given), an image as it is. `fill`:
 *  on a computer it is as tall as the place it is given (a pane, a pinned column), not as the window allows.
 *  `glance`: in a small pane the reader also keeps its tool bar away, where the browser allows. */
export function Paper({ doc, page, fill = false, glance = false }: { doc: DocDetail['document']; page?: number | null; fill?: boolean; glance?: boolean }) {
  const src = `/api/files/${doc.id}`
  // Chrome's reader paints its own dark backdrop, which the page cannot restyle: without the thumbnail strip and
  // with the page fitted to the width, the paper covers it.
  const at = [page && `page=${page}`, glance && 'toolbar=0', 'navpanes=0&view=FitH'].filter(Boolean).join('&')
  return doc.is_pdf
    ? <iframe title={doc.filename} src={at ? `${src}#${at}` : src} className={cn('h-[min(70dvh,46rem)] w-full rounded-xl bg-white', fill && 'xl:h-full')} />
    : <img src={src} alt={doc.filename} className={cn('max-h-[70dvh] max-w-full rounded-xl shadow-[0_18px_40px_-20px_rgb(0_20_60/0.5)]', fill && 'xl:mx-auto xl:max-h-full xl:min-h-0 xl:object-contain')} />
}

/** The file itself on its sky tray, with the way to the original under it. Only a file the browser can show has one. */
function Original({ doc, className }: { doc: DocDetail['document']; className?: string }) {
  const { t } = useI18n()
  return (
    <section className={cn('glass sky grid justify-items-center gap-3 p-4 sm:p-5 xl:grid-rows-[minmax(0,1fr)_auto]', className)}>
      <Paper doc={doc} fill />
      <a href={`/api/files/${doc.id}`} target="_blank" rel="noreferrer" className="btn-quiet text-sm">{t.docs.open}</a>
    </section>
  )
}

/** A file the browser cannot show gets no tray saying so: the way to it is this button, in the heading beside the bin.
 *  On a phone, and wherever it is `brief`, it is its sign alone, with its full name for screen readers. */
export function DownloadLink({ id, brief = false }: { id: number; brief?: boolean }) {
  const { t } = useI18n()
  return (
    <a href={`/api/files/${id}`} target="_blank" rel="noreferrer" aria-label={t.docs.download} title={t.docs.download}
      className={cn('btn-quiet h-12 shrink-0 text-sm', brief ? 'w-12 !p-0' : '!px-3.5 max-sm:w-12 max-sm:!p-0')}>
      <Download aria-hidden className="size-[18px]" strokeWidth={1.8} />
      <span className={brief ? 'sr-only' : 'max-sm:sr-only'}>{t.docs.downloadShort}</span>
    </a>
  )
}

function Read({ record, directed }: { record: DocRecord; directed: string[] }) {
  const { lang, t } = useI18n()
  const sided = directed.includes(record.type) ? record.direction : null
  const rows: [string, ReactNode][] = [
    [sided === 'sent' ? t.docs.to : sided === 'received' ? t.docs.from : t.docs.with, record.counterparty_name && (record.counterparty ? <Link className="underline underline-offset-2" to={`/entities/${record.counterparty}`}>{record.counterparty_name}</Link> : record.counterparty_name)],
    [t.docs.date, day(record.occurred_at, lang)],
    [t.docs.number, record.fields.number],
    [t.docs.beforeTax, money(record.amount_net, record.currency, lang)],
    [t.docs.tax, money(record.amount_tax, record.currency, lang)],
  ]
  return (
    <div className="mt-3 border-t border-edge pt-3 first:mt-0 first:border-0 first:pt-0">
      <div className="flex items-center gap-3">
        <KindTile type={record.type} filename="" />
        <div className="min-w-0">
          <p className="font-medium">{what(record.type, record.direction, t, directed, record.fields.type_label)}</p>
          {typeof record.fields.summary === 'string' && <p className="text-sm text-soft">{record.fields.summary}</p>}
        </div>
      </div>
      <dl className="mt-3 grid grid-cols-[auto_minmax(0,1fr)] gap-x-4 gap-y-2">
        {rows.filter(([, value]) => value).map(([label, value]) => (
          <div key={label} className="contents">
            <dt className="text-soft">{label}</dt>
            <dd className="text-right font-medium tabular-nums">{value}</dd>
          </div>
        ))}
        {/* The total closes the list under a rule, in larger figures, as it does on the invoice itself. */}
        {record.amount_gross != null && (
          <div className="col-span-2 mt-1 flex items-baseline justify-between gap-4 border-t border-edge pt-3">
            <dt className="text-soft">{t.docs.total}</dt>
            <dd className="text-[1.6rem] font-light leading-none tracking-tight tabular-nums">{money(record.amount_gross, record.currency, lang)}</dd>
          </div>
        )}
      </dl>
      {record.counterparty_is_me && <p className="mt-3 text-sm text-soft">{t.docs.between(record.own_name ?? '', record.counterparty_name ?? '')}</p>}
      {!record.direction && directed.includes(record.type) && <p className="mt-3 text-sm text-soft">{t.docs.unknownWay}</p>}
      {record.fields.truncated && <p className="mt-3 text-sm text-soft">{t.docs.truncated}</p>}
    </div>
  )
}

/** The reading so far, a step per stage: done ones ticked, the current one at work, the rest still to come. */
function Steps({ doc }: { doc: DocDetail['document'] }) {
  const { t } = useI18n()
  const line = (stage: Stage) => t.stages[stage].line
  const current = doc.stage === 'in_line' ? 'warming' : doc.stage  // waiting its turn sits where warming up would
  const at = doc.steps.indexOf(current)
  if (at < 0) return <p className="text-soft">{line(doc.stage)}</p>
  const percent = doc.progress ? Math.round((doc.progress.done / Math.max(1, doc.progress.total)) * 100) : 0
  return (
    <>
      <ol className="grid">
        {doc.steps.filter((step) => step !== 'ready').map((step, i, shown) => {
          const done = i < at
          const now = i === at
          return (
            <li key={step} className="relative grid grid-cols-[1.75rem_minmax(0,1fr)] gap-x-3 pb-4 last:pb-0">
              {i < shown.length - 1 && <i aria-hidden className={cn('absolute bottom-0 left-[0.8125rem] top-7 w-px', done ? 'bg-sky/60' : 'bg-soft/20')} />}
              <span aria-hidden className={cn('relative grid size-7 place-items-center rounded-full border transition-colors duration-500',
                done ? 'border-sky/40 bg-sky/15 text-leaf' : now ? 'border-sky/50 bg-white shadow-[0_0_14px_rgb(96_165_250/0.55)]' : 'border-white bg-white/45')}>
                {/* A step that ends: its dot turns into the tick where it stands. */}
                <Swap id={done ? 'done' : now ? 'now' : 'next'}>
                  {done ? <Check className="size-3.5" strokeWidth={2.6} /> : now ? <i className="size-2.5 animate-pulse rounded-full bg-sky" /> : <i className="size-1.5 rounded-full bg-soft/35" />}
                </Swap>
              </span>
              <div className={cn('min-w-0 pt-0.5', !done && !now && 'text-soft/70')}>
                {now ? (
                  <AiStatus
                    className="h-6 font-sans text-[15px] text-ink"
                    state={doc.stage}
                    states={{ [doc.stage]: { icon: STAGE_ICONS[doc.stage], active: true } }}
                    label={stageLabel(doc.stage, doc.progress, t)}
                    timer={doc.stage === 'warming'}
                    elapsed={doc.stage === 'warming' ? secondsSince(doc.stage_since) : undefined}
                  />
                ) : (
                  <p className={cn('font-medium', done && 'text-ink')}>{t.stages[step].label}</p>
                )}
                {(now || step === 'first_glance') && <p className="text-sm text-soft">{line(now ? doc.stage : step)}</p>}
                {now && doc.stage === 'deep_read' && doc.progress && (
                  <span className="mt-2 block h-1.5 overflow-hidden rounded-full bg-white/90" role="progressbar" aria-valuenow={percent} aria-valuemin={0} aria-valuemax={100}>
                    <i className="block h-full rounded-full bg-sky transition-[width] duration-700" style={{ width: `${percent}%` }} />
                  </span>
                )}
              </div>
            </li>
          )
        })}
      </ol>
      {doc.steps.includes('first_glance') && (
        <Link to="/chat" state={{ draft: t.docs.about(doc.filename) }} className="btn-quiet mt-5 w-full text-sm">{t.docs.askNow}</Link>
      )}
    </>
  )
}

/** What papertight read in a document, or where its reading stands. */
export function WhatWasRead({ data, onRetry }: { data: DocDetail; onRetry: () => void }) {
  const { t } = useI18n()
  const { document: doc, records } = data
  if (doc.stage === 'held') return <><p className="text-soft">{t.stages.held.line}</p><HeldNotice className="mt-4" /></>
  if (doc.stage === 'failed' || doc.stage === 'unsupported')
    return (
      <>
        <p className="text-soft">{t.stages[doc.stage].line}</p>
        {doc.stage === 'failed' && <button type="button" className="btn-lime mt-4 w-full" onClick={onRetry}><span className="relative">{t.common.tryAgain}</span></button>}
      </>
    )
  if (doc.stage !== 'ready') return <Steps doc={doc} />
  if (!records.length) return <p className="text-soft">{t.docs.nothing}</p>
  return records.map((record) => <Read key={record.id} record={record} directed={data.directed} />)
}

function TableRows({ rows, section }: { rows: TableRow[]; section: 'head' | 'body' | 'foot' }) {
  return rows.map((row, r) => (
    <tr
      key={r}
      className={cn(
        section === 'head'
          ? 'border-b border-ink/10'
          : 'border-t border-ink/10 first:border-t-0',
        section === 'body' && 'even:bg-ink/[0.02]',
      )}
    >
      {row.cells.map((cell, c) => {
        const isHeader = section === 'head' || cell.header
        const Tag = isHeader ? 'th' : 'td'
        return (
          <Tag
            key={c}
            scope={section === 'head' ? 'col' : cell.header ? 'row' : undefined}
            colSpan={cell.colSpan > 1 ? cell.colSpan : undefined}
            rowSpan={cell.rowSpan > 1 ? cell.rowSpan : undefined}
            className={cn(
              'border-r border-ink/[0.07] px-3 py-2 align-top whitespace-pre-line break-words last:border-r-0',
              cell.text.length > 24 && 'min-w-[9rem]',
              cell.align === 'right' && !cell.text.includes('\n') && cell.text.length <= 20 && 'whitespace-nowrap',
              section === 'head' ? 'font-semibold' : cell.header && 'bg-ink/[0.03] font-medium',
              cell.align === 'right' && 'text-right',
              cell.align === 'center' && 'text-center',
            )}
          >
            {cell.text}
          </Tag>
        )
      })}
    </tr>
  ))
}

function ExtractedTable({ table, highlighted }: { table: ParsedTable; highlighted: boolean }) {
  return (
    <div className={cn(
      'max-w-full overflow-x-auto rounded-xl border',
      highlighted ? 'border-ink/15 bg-white/65' : 'border-ink/10 bg-white/60',
    )}>
      <table className="w-full border-collapse text-left text-[13px] leading-snug tabular-nums">
        {table.caption && (
          <caption className="border-b border-ink/10 px-3 py-1.5 text-left text-xs font-medium text-soft">
            {table.caption}
          </caption>
        )}
        {table.head.length > 0 && (
          <thead className="bg-ink/[0.04] text-ink">
            <TableRows rows={table.head} section="head" />
          </thead>
        )}
        {table.body.length > 0 && (
          <tbody>
            <TableRows rows={table.body} section="body" />
          </tbody>
        )}
        {table.foot.length > 0 && (
          <tfoot className="border-t border-ink/15 bg-ink/[0.03] font-medium">
            <TableRows rows={table.foot} section="foot" />
          </tfoot>
        )}
      </table>
    </div>
  )
}

export function ElementBody({ parts, highlighted }: { parts: ElementPart[]; highlighted: boolean }) {
  return (
    <div className="grid min-w-0 gap-2">
      {parts.map((part, i) => (part.type === 'table'
        ? <ExtractedTable key={i} table={part.table} highlighted={highlighted} />
        : <p key={i} className="whitespace-pre-wrap break-words">{part.text}</p>))}
    </div>
  )
}

function OneDocument({ id }: { id: number }) {
  const { lang, t } = useI18n()
  const { hash, state } = useLocation()
  const archive = { pathname: '/documents', search: state?.archiveSearch ?? '' }
  const archiveState = { previous: state?.previous ?? [] }
  const navigate = useNavigate()
  const { reload: reloadList, remove: removeDocument } = useStore()
  const { data, error, missing, reload } = useLoad(() => api.document(id, lang), [id, lang])
  const stage = data?.document.stage
  // An answer cites a piece of text as /documents/4#e12: the list of everything read opens at that piece.
  const cited = /^#e(\d+)$/.exec(hash)?.[1]
  const paymentAnchor = /^#((?:bank|payments)-\d+)$/.exec(hash)?.[1]
  const [open, setOpen] = useState(!!cited)
  const loaded = !!data

  useEffect(() => {
    if (!stage || settled(stage)) return
    const timer = setInterval(reload, 3000)
    return () => clearInterval(timer)
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [stage])
  // Braces matter: newer browsers return a Promise from scrollIntoView, and an effect may only return a clean-up function.
  useEffect(() => {
    if (open && cited && loaded) { document.getElementById(`e${cited}`)?.scrollIntoView({ block: 'center' }) }
  }, [open, cited, loaded])
  useEffect(() => {
    if (paymentAnchor && loaded) document.getElementById(paymentAnchor)?.scrollIntoView({ block: 'center' })
  }, [paymentAnchor, loaded])

  if (missing) return <p className="glass p-6 text-soft">{t.docs.missing} <Link className="underline" to={archive} state={archiveState}>{t.docs.back}</Link></p>
  if (error && !data) return <Trouble onRetry={reload}>{error}</Trouble>
  // The press is answered at once: the way back and the name the line carried stand before the server replies, and
  // they are the same elements once it has, so nothing is drawn twice.
  const name: string | undefined = data?.document.filename ?? state?.filename
  const remove = () => data && void removeDocument(data.document).then((gone) => { if (gone) navigate(archive, { replace: true, state: archiveState }) })
  const head = (
    <header className="px-1">
      <Back to={archive} state={archiveState}>{t.docs.title}</Back>
      <div className="mt-1 flex min-h-12 items-start justify-between gap-3">
        {name && <h1 className="min-w-0 break-words text-[1.6rem] font-light leading-tight tracking-tight sm:text-[2rem]">{name}</h1>}
        {data && (
          <span className="flex shrink-0 items-center gap-2">
            {!shows(data.document) && <DownloadLink id={data.document.id} />}
            <DeleteButton aria-label={t.docs.delete(data.document.filename)} onConfirm={remove} />
          </span>
        )}
      </div>
      {data?.parent && <p className="mt-1 text-sm text-soft">{t.docs.inside} <Link className="underline underline-offset-2" to={`/documents/${data.parent.id}`}>{data.parent.filename}</Link></p>}
    </header>
  )
  if (!data || !stage) return <div className="grid min-w-0 gap-5" aria-busy>{head}<p role="status" className="late glass p-5 text-soft">{t.common.opening}</p></div>
  const { document: doc, records, lines, elements } = data
  const inside = [...data.children.map((c) => ({ id: c.id, filename: c.filename, status: c.status })), ...data.linked.map((l) => ({ id: l.document_id, filename: l.filename, status: undefined }))]
  const tryAgain = () => void api.retry(doc.id).then(() => { reload(); void reloadList() }, (e: Error) => toast.error(e.message))

  // A paper that can be shown gets half of a wide window and stays in view, while everything read from it scrolls
  // beside it; narrower, the parts lie one under the other. A file that cannot be shown has no tray (its download is
  // in the heading): what was read takes the width, one part under the other, at a reading width.
  const beside = shows(doc)
  const under = beside ? 'lg:max-xl:col-span-2' : undefined

  return (
    <div className={cn('grid min-w-0 gap-5', !beside && 'max-w-[58rem]')}>
      {head}

      <div className={cn('grid items-start gap-5', beside && 'lg:grid-cols-[minmax(0,1fr)_21rem] xl:grid-cols-[minmax(0,1.1fr)_minmax(0,1fr)]')}>
        {/* As tall as the window less what stands around it: 9.75rem, the shell's and main's padding top and bottom
            (2 x 2rem), the heading (4.5rem: the way back, then the name beside the bin) and the gap under it (1.25rem). */}
        {beside && <Original doc={doc} className="xl:sticky xl:top-5 xl:h-[calc(100dvh-9.75rem)] xl:min-h-[26rem]" />}

        <div className={cn('grid min-w-0 gap-5', beside ? 'max-xl:contents' : 'contents')}>
        {/* On a phone, what was read comes before the file itself: it is what the visit is for. */}
        <section className="glass p-5 max-lg:order-first">
          <h2 className="mb-3 font-semibold">{t.docs.read}</h2>
          <WhatWasRead data={data} onRetry={tryAgain} />
          {stage === 'ready' && <Link to="/chat" state={{ draft: t.docs.about(doc.filename) }} className="btn-quiet mt-5 w-full text-sm">{t.docs.wrong}</Link>}
        </section>

      {records.filter((record) => record.payment_status).map((record) => (
        <Payments key={record.id} invoice={record.id} number={record.fields.number} knownDirection={!!record.direction} className={under} />
      ))}

      {lines.length > 0 && (
        <section className={cn('glass min-w-0 p-5', under)}>
          <h2 className="font-semibold">{t.docs.lines}</h2>
          {/* On a phone the date and the invoice go under the description, so the amount stays on screen. */}
          <table className="mt-2 w-full text-left text-sm">
            <thead className="text-soft">
              <tr>
                <th className="hidden py-1.5 pr-3 font-normal sm:table-cell">{t.docs.date}</th>
                <th className="py-1.5 pr-3 font-normal">{t.docs.description}</th>
                <th className="py-1.5 text-right font-normal sm:pr-3">{t.docs.amount}</th>
                <th className="hidden py-1.5 font-normal sm:table-cell">{t.docs.pays}</th>
              </tr>
            </thead>
            <tbody>
              {lines.map((line) => {
                const pays = line.invoices?.length ? line.invoices.map((invoice) => <Link key={invoice.document_id}
                  className="mr-2 inline-block underline underline-offset-2" to={`/documents/${invoice.document_id}`}>{invoice.number ? t.docs.invoiceN(invoice.number) : t.docs.openInvoice}</Link>) : null
                const when = day(line.occurred_at, lang)
                return (
                  <tr id={`bank-${line.id}`} key={line.id} className={cn('scroll-mt-24 border-t border-edge align-top', paymentAnchor === `bank-${line.id}` && 'bg-sky/25')}>
                    <td className="hidden whitespace-nowrap py-2 pr-3 sm:table-cell">{when}</td>
                    <td className="break-words py-2 pr-3">
                      {line.fields.label}
                      <span className="block text-[13px] text-soft sm:hidden">{when}{pays && <>, {t.docs.paysWord} {pays}</>}</span>
                    </td>
                    <td className="whitespace-nowrap py-2 text-right font-medium sm:pr-3">{money(line.amount_gross, line.currency, lang)}</td>
                    <td className="hidden py-2 sm:table-cell">{pays}</td>
                  </tr>
                )
              })}
            </tbody>
          </table>
        </section>
      )}

      {inside.length > 0 && (
        <section className={cn('glass px-5 pb-2 pt-4', under)}>
          <h2 className="font-semibold">{t.docs.children}</h2>
          <ul className="mt-1">
            {inside.map((file) => (
              <li key={file.id} className="flex items-center justify-between gap-3 border-t border-edge py-2.5 first:border-0">
                <Link className="min-w-0 truncate font-medium underline-offset-2 hover:underline" to={`/documents/${file.id}`}>{file.filename}</Link>
                {file.status ? <State stage={stageOf(file.status)} /> : <span className="text-[13px] text-soft">{t.docs.already}</span>}
              </li>
            ))}
          </ul>
        </section>
      )}

      {elements.length > 0 && (
        // ponytail: every piece is in the page, folded away; show them in slices if a document has tens of thousands.
        <details className={cn('glass min-w-0 p-5', under)} open={open} onToggle={(e) => setOpen(e.currentTarget.open)}>
          <summary className="-my-2 cursor-pointer py-2 font-semibold">{t.docs.everything} <span className="font-normal text-soft">{t.docs.pieces(elements.length)}</span></summary>
          <ol className="mt-3 grid min-w-0 gap-1 text-sm">
            {elements.map((element) => {
              const isCited = String(element.id) === cited
              const parts = parseElementContent(element.text, element.kind)
              const hasTable = parts.some((part) => part.type === 'table')
              return (
                <li key={element.id} id={`e${element.id}`} className={cn('min-w-0 scroll-mt-24 rounded-lg px-2 py-1.5', isCited && 'bg-sky/25')}>
                  {doc.is_pdf && element.page != null && (
                    <a className={cn('text-xs text-soft underline underline-offset-2', hasTable ? 'mb-1.5 inline-block' : 'mr-2')} href={`/api/files/${doc.id}#page=${element.page}`} target="_blank" rel="noreferrer">{t.docs.page(element.page)}</a>
                  )}
                  {hasTable
                    ? <ElementBody parts={parts} highlighted={isCited} />
                    : <span className="whitespace-pre-wrap break-words">{element.text}</span>}
                </li>
              )
            })}
          </ol>
        </details>
      )}
        </div>
      </div>
    </div>
  )
}
