// What the paperwork adds up to, on Home: what was paid out of what you invoiced, who has not paid yet, and the dates
// that come next. Each is part of a column of Home's sheet.
import { useRef, useState } from 'react'
import { Link } from 'react-router'

import { toast } from '@/components/ui/toast'
import { ApiError, api, type Missing as MissingItem, type Overview, type SuggestedMatch } from '@/lib/api'
import type { Copy } from '@/lib/copy'
import { useI18n } from '@/lib/i18n'
import type { Lang } from '@/lib/lang'
import { cn } from '@/lib/utils'
import { daysUntil, factCopy, fromNow, LOCALE, money, monthName, shortDay } from '@/lib/words'
import { useStore } from '@/store'

import { useWholeRows } from './parts'

/** What was paid, out of what you invoiced in the last twelve months. The bar is the lying glass of a client's page:
 *  it fills as Home opens. Nothing is called paid before a bank statement is read, so until then the figure is what
 *  you invoiced and there is no bar. */
export function Paid({ overview }: { overview: Overview }) {
  const { lang, t } = useI18n()
  const [main, ...others] = overview.totals
  const known = overview.statements
  const since = monthName(overview.since, lang)
  const figure = money(known ? main.paid : main.invoiced, main.currency, lang)
  // A sliver as soon as anything is paid, so a first payment shows.
  const share = main.paid > 0 && main.invoiced > 0 ? Math.min(100, Math.max(4, (main.paid / main.invoiced) * 100)) : 0
  return (
    <div>
      <h2 className="font-semibold">{known ? t.money.paid : t.money.invoiced}</h2>
      {/* A long amount gets smaller type rather than a second line. */}
      <p className={cn('mt-2 font-light leading-none tracking-tight tabular-nums', figure.length > 13 ? 'text-[1.5rem]' : 'text-[2rem]')}>{figure}</p>
      {known && <div aria-hidden className="tube mt-3.5 h-3"><i className="liquid pour" style={{ width: `${share}%` }} /></div>}
      <p className="mt-2 text-balance text-[13px] text-soft">{known ? t.money.of(money(main.invoiced, main.currency, lang), since) : t.money.since(since)}</p>
      {!known && <p className="mt-1.5 text-[13px] text-soft">{t.money.noStatement}</p>}
      {/* Per currency, never one mixed sum: the others are said in words. */}
      {known && others.map((other) => (
        <p key={other.currency} className="mt-1.5 text-[13px] text-soft">
          {t.money.also(money(other.invoiced, other.currency, lang), money(other.paid, other.currency, lang))}
        </p>
      ))}
    </div>
  )
}

const ROW = '-mx-2 grid gap-x-3 rounded-xl px-2 py-2 hover:bg-white/55'

/** Who has not paid yet, the oldest invoice first. Each line opens its invoice. Nothing is listed before a bank
 *  statement is read: without one, every invoice would look unpaid. */
export function Waiting({ overview }: { overview: Overview }) {
  const { lang, t } = useI18n()
  const all = overview.statements ? overview.waiting : []
  const rows = all.slice(0, 12)
  const [list, hidden] = useWholeRows()
  if (!rows.length) return overview.statements && overview.totals.length ? <p className="mt-5 text-[13px] font-medium text-leaf">{t.money.allPaid}</p> : null
  const more = all.length - rows.length + hidden
  const [main] = overview.totals
  return (
    <>
      <h3 className="mt-5 pb-1.5 text-[13px] font-semibold">{t.money.waitingTitle}</h3>
      <ul ref={list} className="rows">
        {rows.map((invoice) => {
          const label = invoice.number ? t.docs.invoiceN(invoice.number) : t.types.invoice
          return (
            <li key={invoice.id} className="border-t border-edge">
              <Link to={`/documents/${invoice.document_id}`} className={cn(ROW, 'grid-cols-[minmax(0,1fr)_auto] items-baseline')}>
                <span className="truncate font-medium">{invoice.counterparty_name ?? label}</span>
                <span className="font-medium tabular-nums">{money(invoice.remaining_amount, invoice.currency, lang)}</span>
                <span className="col-span-2 truncate text-[13px] text-soft">
                  {invoice.counterparty_name ? `${label}, ` : ''}{fromNow(invoice.occurred_at, lang)}
                </span>
              </Link>
            </li>
          )
        })}
      </ul>
      {more > 0 && (
        <Link to={`/chat?q=${encodeURIComponent(t.suggestions[0])}`} className="mt-1 block text-[13px] text-soft underline underline-offset-2">
          {/* In a window too low for even one line, the sum stands for the list. */}
          {hidden === rows.length && main ? t.money.waiting(money(main.invoiced - main.paid, main.currency, lang)) : t.money.more(more)}
        </Link>
      )}
    </>
  )
}

/** A day as a calendar leaf shows it. Within the year it is the day and its month; further off, the month and its
 *  year, which is as close as anyone plans that far ahead. The whole date is the leaf's tooltip. */
function Leaf({ iso }: { iso: string }) {
  const { lang } = useI18n()
  const far = Math.abs(daysUntil(iso)) > 300
  return (
    <time dateTime={iso.slice(0, 10)} title={shortDay(iso, lang)}
      className="grid size-10 shrink-0 content-center justify-items-center gap-0.5 rounded-xl border border-edge bg-white/60 leading-none shadow-[inset_0_1px_0_white]">
      <span className={cn('font-semibold tabular-nums', far ? 'text-[12.5px]' : 'text-[15px]')}>{far ? iso.slice(0, 4) : Number(iso.slice(8, 10))}</span>
      <span className="text-[10.5px] text-soft">{monthName(iso, lang, 'short')}</span>
    </time>
  )
}

/** Formats sorted YYYY-MM months into human runs: "June and July", "May to July", "February, June and July". */
function formatMonths(months: string[], lang: Lang, t: Copy): string {
  const parsed = months
    .map((m) => {
      const [y, mo] = m.split('-').map(Number)
      return { raw: m, idx: y * 12 + (mo - 1), label: new Date(`${m}-01T00:00:00Z`).toLocaleDateString(LOCALE[lang], { month: 'long', timeZone: 'UTC' }) }
    })
    .sort((a, b) => a.idx - b.idx)

  const runs: typeof parsed[] = []
  for (const item of parsed) {
    const last = runs.at(-1)
    if (last && item.idx === last.at(-1)!.idx + 1) last.push(item)
    else runs.push([item])
  }

  const parts: string[] = []
  for (const run of runs) {
    if (run.length === 1) parts.push(run[0].label)
    else if (run.length === 2) parts.push(run[0].label, run[1].label)
    else parts.push(t.money.monthRange(run[0].label, run.at(-1)!.label))
  }
  if (parts.length <= 1) return parts[0] ?? ''
  if (parts.length === 2) return `${parts[0]} ${t.common.and} ${parts[1]}`
  return `${parts.slice(0, -1).join(', ')} ${t.common.and} ${parts.at(-1)}`
}

/** The dates the documents speak of, the nearest first. Each line opens its document at the sentence that says so. */
export function ComingUp({ overview }: { overview: Overview }) {
  const { lang, t } = useI18n()
  const { refreshOverview } = useStore()
  const [busyKey, setBusyKey] = useState<string | null>(null)
  const rows = overview.upcoming.filter((fact) => fact.happens_at).slice(0, 8)
  const [list] = useWholeRows()

  const done = (factKey: string) => {
    if (busyKey) return
    setBusyKey(factKey)
    api.comingDone(factKey).then(
      () => refreshOverview(),
      (err: unknown) => toast.error(err instanceof ApiError ? err.message : t.api.generic),
    ).finally(() => setBusyKey(null))
  }

  return (
    <>
      <h2 className="pb-2.5 font-semibold">{t.money.coming}</h2>
      <ul ref={list} className="rows">
        {rows.map((fact) => {
          const { title, description } = factCopy(fact, t)
          const line = (
            <>
              <Leaf iso={fact.happens_at!} />
              <span className="min-w-0">
                <span className="line-clamp-2 text-pretty font-medium leading-snug">{title}</span>
                {description && <span className="mt-0.5 line-clamp-1 text-[13px] text-ink/75">{description}</span>}
                <span className="mt-0.5 block truncate text-[13px] text-soft">{[fromNow(fact.happens_at!, lang), fact.who_name].filter(Boolean).join(', ')}</span>
              </span>
            </>
          )
          const row = cn(ROW, 'grid-cols-[2.5rem_minmax(0,1fr)] py-2.5')
          return (
            <li key={fact.id} className="flex items-start justify-between gap-2 border-t border-edge">
              <div className="min-w-0 flex-1">
                {fact.document_id
                  ? <Link to={`/documents/${fact.document_id}${fact.source ? `#e${fact.source}` : ''}`} className={row}>{line}</Link>
                  : <div className={row}>{line}</div>}
              </div>
              {fact.stable_key && (
                <button
                  type="button"
                  disabled={busyKey === fact.stable_key}
                  onClick={() => done(fact.stable_key!)}
                  className="mt-2.5 shrink-0 cursor-pointer rounded-full border border-edge bg-white/65 px-2.5 py-1 text-xs font-medium text-soft transition hover:bg-white hover:text-ink disabled:opacity-50"
                >
                  {t.money.done}
                </button>
              )}
            </li>
          )
        })}
      </ul>
    </>
  )
}

/** Monthly series with holes: invoices or statements missing from the archive, with quick actions. */
export function Missing({ overview }: { overview: Overview }) {
  const { lang, t } = useI18n()
  const { addFiles, refreshOverview } = useStore()
  const picker = useRef<HTMLInputElement>(null)
  const [busy, setBusy] = useState<string | null>(null)
  const [list] = useWholeRows()

  const dismiss = (item: MissingItem, key: string) => {
    if (busy) return
    setBusy(key)
    api.dismissMissing(item.series, item.months).then(
      () => refreshOverview(),
      (err: unknown) => toast.error(err instanceof ApiError ? err.message : t.api.generic),
    ).finally(() => setBusy(null))
  }

  const ended = (item: MissingItem, key: string) => {
    if (busy) return
    setBusy(key)
    api.endedMissing(item.series).then(
      () => refreshOverview(),
      (err: unknown) => toast.error(err instanceof ApiError ? err.message : t.api.generic),
    ).finally(() => setBusy(null))
  }

  return (
    <>
      <h2 className="pb-2.5 font-semibold">{t.money.missing}</h2>
      <input
        ref={picker}
        type="file"
        multiple
        className="sr-only"
        onChange={(e) => {
          addFiles(e.target.files)
          e.target.value = ''
        }}
      />
      <ul ref={list} className="rows">
        {overview.missing.map((item, idx) => {
          const key = `${item.name}:${item.series.kind}:${idx}`
          const monthsText = formatMonths(item.months, lang, t)
          const single = item.months.length === 1
          const detail = item.series.kind === 'statement'
            ? (single ? t.money.missingStatement(monthsText) : t.money.missingStatements(monthsText))
            : (single ? t.money.missingInvoice(monthsText) : t.money.missingInvoices(monthsText))
          const isBusy = busy === key
          return (
            <li key={key} className="grid gap-2 border-t border-edge py-2.5">
              <div className="min-w-0">
                <p className="truncate font-medium">{item.name}</p>
                <p className="text-[13px] text-soft">{detail}</p>
              </div>
              <div className="flex flex-wrap items-center gap-1.5">
                <button
                  type="button"
                  onClick={() => picker.current?.click()}
                  className="cursor-pointer rounded-full border border-edge bg-white/80 px-2.5 py-1 text-xs font-medium text-ink transition hover:bg-white"
                >
                  {t.money.upload}
                </button>
                <button
                  type="button"
                  disabled={isBusy}
                  onClick={() => dismiss(item, key)}
                  className="cursor-pointer rounded-full border border-edge bg-white/55 px-2.5 py-1 text-xs font-medium text-soft transition hover:bg-white hover:text-ink disabled:opacity-50"
                >
                  {t.money.wasntOne}
                </button>
                {item.series.kind === 'invoice' && (
                  <button
                    type="button"
                    disabled={isBusy}
                    onClick={() => ended(item, key)}
                    className="cursor-pointer rounded-full border border-edge bg-white/55 px-2.5 py-1 text-xs font-medium text-soft transition hover:bg-white hover:text-ink disabled:opacity-50"
                  >
                    {item.series.direction === 'sent' ? t.money.noLongerClient : t.money.noLongerSupplier}
                  </button>
                )}
              </div>
            </li>
          )
        })}
      </ul>
    </>
  )
}

/** Proactive payment reconciliation matches detected between invoices/receipts and bank statement lines. */
export function SuggestedMatches({ overview }: { overview: Overview }) {
  const { lang, t } = useI18n()
  const { refreshOverview } = useStore()
  const [busyKey, setBusyKey] = useState<string | null>(null)
  const [expanded, setExpanded] = useState(false)
  const items = overview.suggested_matches ?? []
  if (!items.length) return null
  const shown = expanded ? items : items.slice(0, 3)

  const confirm = (item: SuggestedMatch) => {
    if (busyKey) return
    setBusyKey(item.key)
    const amt = item.confirm_amount === null ? null : String(item.confirm_amount)
    api.confirmPayment(item.invoice_id, item.bank_line_id, amt).then(
      () => {
        toast.success(t.home.matchConfirmed)
        refreshOverview()
      },
      (err: unknown) => toast.error(err instanceof ApiError ? err.message : t.api.generic),
    ).finally(() => setBusyKey(null))
  }

  const dismiss = (item: SuggestedMatch) => {
    if (busyKey) return
    setBusyKey(item.key)
    api.dismissPaymentSuggestion(item.key).then(
      () => {
        toast.success(t.home.matchDismissed)
        refreshOverview()
      },
      (err: unknown) => toast.error(err instanceof ApiError ? err.message : t.api.generic),
    ).finally(() => setBusyKey(null))
  }

  return (
    <section aria-labelledby="home-suggested-matches" className="glass grid gap-2.5 px-4 py-3.5">
      <div className="flex flex-wrap items-baseline justify-between gap-x-3 gap-y-1">
        <h2 id="home-suggested-matches" className="text-sm font-semibold text-ink">
          {t.home.suggestedMatchesTitle(items.length)}
        </h2>
        <p className="text-[12.5px] text-soft">{t.home.suggestedMatchesNote}</p>
      </div>
      <ul className="divide-y divide-edge">
        {shown.map((item) => {
          const invLabel = [
            item.counterparty ?? item.invoice_filename,
            item.invoice_number ? `#${item.invoice_number}` : null,
          ].filter(Boolean).join(' · ')
          const bankLabel = item.bank_label || item.bank_filename
          const isBusy = busyKey === item.key
          return (
            <li key={item.key} className="flex flex-wrap items-center justify-between gap-x-3 gap-y-2 py-2.5 first:pt-1 last:pb-0.5">
              <div className="min-w-0 flex-1 basis-56">
                <div className="flex flex-wrap items-baseline gap-x-2 text-sm">
                  <Link to={`/documents/${item.invoice_doc_id}`} className="truncate font-medium text-ink underline-offset-2 hover:underline">
                    {invLabel}
                  </Link>
                  <span className="shrink-0 font-medium tabular-nums text-ink">
                    {money(item.invoice_amount, item.invoice_currency, lang)}
                  </span>
                  {item.invoice_date && (
                    <span className="shrink-0 text-xs text-soft">{shortDay(item.invoice_date, lang)}</span>
                  )}
                </div>
                <p className="mt-0.5 truncate text-[13px] text-soft">
                  <Link
                    to={`/documents/${item.bank_doc_id}#bank-${item.bank_line_id}`}
                    className="underline-offset-2 hover:text-ink hover:underline"
                    title={bankLabel}
                  >
                    {bankLabel}
                  </Link>
                  {' · '}
                  <span className="tabular-nums">{money(item.bank_amount, item.bank_currency, lang)}</span>
                  {item.bank_date ? ` · ${shortDay(item.bank_date, lang)}` : ''}
                </p>
                <p className="mt-0.5 text-xs text-soft">{item.reason}</p>
              </div>
              <div className="flex shrink-0 items-center gap-1.5">
                <button
                  type="button"
                  disabled={isBusy}
                  onClick={() => confirm(item)}
                  className="btn-lime cursor-pointer !px-3 !py-1 text-xs disabled:opacity-50"
                >
                  <span className="relative">{t.home.confirmMatch}</span>
                </button>
                <button
                  type="button"
                  disabled={isBusy}
                  onClick={() => dismiss(item)}
                  className="cursor-pointer rounded-full border border-edge bg-white/55 px-2.5 py-1 text-xs font-medium text-soft transition hover:bg-white hover:text-ink disabled:opacity-50"
                >
                  {t.home.notAMatch}
                </button>
              </div>
            </li>
          )
        })}
      </ul>
      {items.length > 3 && (
        <button
          type="button"
          onClick={() => setExpanded((v) => !v)}
          className="justify-self-start cursor-pointer text-xs font-medium text-soft underline underline-offset-2 hover:text-ink"
        >
          {expanded ? t.home.showFewerMatches : t.home.showAllMatches(items.length)}
        </button>
      )}
    </section>
  )
}
