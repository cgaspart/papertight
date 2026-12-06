import { Check } from 'lucide-react'
import { useEffect, useRef, useState } from 'react'
import { Link } from 'react-router'

import { toast } from '@/components/ui/toast'
import { api, ApiError, type InvoicePayments, type PaymentLine } from '@/lib/api'
import { useI18n } from '@/lib/i18n'
import { cn } from '@/lib/utils'
import { day, money, smallest } from '@/lib/words'

import { useStore } from '@/store'

import { SearchField } from './find'
import { Grow, Trouble, useLoad } from './parts'

function statementPath(line: { document_id: number; bank_line_id: number | null }) {
  return `/documents/${line.document_id}${line.bank_line_id ? `#bank-${line.bank_line_id}` : ''}`
}

function CandidatePage({ invoice, balance, currency, query, offset, page, choose }: {
  invoice: number; balance: number; currency: string; query: string; offset: number
  page: (offset: number) => void; choose: (line: PaymentLine) => void
}) {
  const { lang, t } = useI18n()
  const { data, error, reload } = useLoad(() => api.paymentCandidates(invoice, query, offset), [invoice, query, offset])
  if (error) return <Trouble onRetry={reload}>{error}</Trouble>
  if (!data) return <p role="status" className="text-sm text-soft">{t.payments.loading}</p>
  return <>
    {data.lines.length ? <ul className="divide-y divide-edge">
      {data.lines.map((line) => <li key={line.bank_line_id}>
        <button type="button" className="w-full rounded-lg px-2 py-2 text-left hover:bg-white/70 focus-visible:outline" onClick={() => choose(line)}>
          <span className="flex flex-wrap items-baseline justify-between gap-x-3">
            <strong className="break-words">{line.label || line.filename}</strong>
            <span>{money(line.bank_amount, line.bank_currency, lang)}</span>
          </span>
          <span className="block text-sm text-soft">{[day(line.occurred_at, lang), line.filename].filter(Boolean).join(', ')}</span>
          {line.available_amount < Math.abs(line.bank_amount) && <span className="block text-sm">{t.payments.available(money(line.available_amount, line.bank_currency, lang))}</span>}
          {/* The server lists these first: the likely payment, when the label was not enough to match it alone. */}
          {line.bank_currency === currency && line.available_amount === balance && <span className="block text-sm font-medium text-leaf">{t.payments.exact}</span>}
        </button>
      </li>)}
    </ul> : <p role="status" className="text-sm text-soft">{t.payments.empty}</p>}
    {(offset > 0 || data.has_more) && <div className="flex gap-2">
      {offset > 0 && <button type="button" className="btn-quiet text-sm" onClick={() => page(Math.max(0, offset - 20))}>{t.payments.previous}</button>}
      {data.has_more && <button type="button" className="btn-quiet text-sm" onClick={() => page(offset + data.lines.length)}>{t.payments.next}</button>}
    </div>}
  </>
}

const quiet = '-my-2 px-1.5 py-2 text-sm text-soft underline underline-offset-2 hover:text-ink disabled:opacity-50'

function MatchPayment({ invoice, balance, currency, busy, confirm, cancel }: {
  invoice: number; balance: number; currency: string; busy: boolean
  confirm: (line: number, amount: string | null) => void; cancel: () => void
}) {
  const { lang, t } = useI18n()
  const [query, setQuery] = useState('')
  const [offset, setOffset] = useState(0)
  const [selected, setSelected] = useState<PaymentLine | null>(null)
  // The amount is worked out, in the invoice's own currency whatever it is, and only typed when it is wrong.
  const [amount, setAmount] = useState<string | null>(null)
  const input = useRef<HTMLInputElement>(null)
  const typing = amount !== null
  useEffect(() => { if (typing) input.current?.focus() }, [typing])
  const same = selected?.bank_currency === currency
  // A line in the invoice's currency pays what it has left, up to what the invoice still lacks. A line in another
  // currency is taken to settle the invoice: no rate is made up, and the amount can be changed.
  const proposed = selected && same ? Math.min(balance, selected.available_amount) : balance
  const said = (value: number) => money(value, currency, lang)
  function choose(line: PaymentLine | null) {
    setSelected(line)
    setAmount(null)
  }
  return <div className="grid gap-3 border-t border-edge pt-3">
    {selected ? <form className="grid gap-3" onSubmit={(e) => {
      e.preventDefault()
      if (!busy) confirm(selected.bank_line_id, amount ?? (same ? String(proposed) : null))
    }}>
      <div>
        <Link className="font-medium underline underline-offset-2" to={statementPath(selected)}>{selected.label || selected.filename}</Link>
        <p className="text-sm text-soft">{[day(selected.occurred_at, lang), selected.filename, money(selected.bank_amount, selected.bank_currency, lang)].filter(Boolean).join(', ')}</p>
      </div>
      {amount === null ? (
        <p>{!same ? t.payments.settlesFx(money(Math.abs(selected.bank_amount), selected.bank_currency, lang), said(balance))
          : proposed < balance ? t.payments.covers(said(proposed), said(balance - proposed)) : t.payments.settles(said(balance))}</p>
      ) : <>
        <label className="grid gap-1 text-sm font-medium">
          {t.payments.amount(currency)}
          <input ref={input} className="field" type="number" min={smallest(currency)} step={smallest(currency)} inputMode="decimal" max={proposed} required
            aria-describedby={same ? undefined : `payment-fx-${invoice}`}
            value={amount} disabled={busy} onChange={(e) => setAmount(e.target.value)} />
        </label>
        {!same && <p id={`payment-fx-${invoice}`} className="text-sm text-soft">{t.payments.fx}</p>}
      </>}
      <div className="flex flex-wrap items-center gap-2">
        <button className="btn-lime mr-1 text-sm" aria-busy={busy} disabled={amount !== null && (!(Number(amount) > 0) || Number(amount) > proposed)}><span className="relative">{t.payments.confirm}</span></button>
        {/* One button to press. The two ways to change something are words beside it. */}
        {amount === null && <button type="button" className={quiet} disabled={busy} onClick={() => setAmount(String(proposed))}>{t.payments.changeAmount}</button>}
        <button type="button" className={quiet} disabled={busy} onClick={() => choose(null)}>{t.payments.change}</button>
      </div>
    </form> : <>
      <SearchField plain autoFocus value={query} label={t.payments.search} maxLength={200} onSearch={(next) => { setQuery(next); setOffset(0) }} />
      <CandidatePage key={JSON.stringify([query, offset])} invoice={invoice} balance={balance} currency={currency} query={query} offset={offset} page={setOffset} choose={choose} />
    </>}
    {/* With a line chosen there are already two ways back; Cancel waits on the list. */}
    {!selected && <button type="button" className={cn(quiet, 'justify-self-start')} disabled={busy} onClick={cancel}>{t.common.cancel}</button>}
  </div>
}

export function Payments({ invoice, number, knownDirection, className }: { invoice: number; number?: string; knownDirection: boolean; className?: string }) {
  const { lang, t } = useI18n()
  const { data, error, reload } = useLoad(() => api.payments(invoice), [invoice])
  const [updated, setUpdated] = useState<InvoicePayments | null>(null)
  const [editing, setEditing] = useState(false)
  const [busy, setBusy] = useState(false)
  const [failure, setFailure] = useState<string | null>(null)
  const { refreshOverview } = useStore()
  const detail = updated || data

  async function save(request: () => Promise<InvoicePayments>, message: string) {
    if (busy) return
    setBusy(true)
    setFailure(null)
    try {
      setUpdated(await request())
      refreshOverview()
      setEditing(false)
      toast.success(message)
    } catch (err) {
      setFailure(err instanceof Error ? err.message : t.api.generic)
      if (err instanceof ApiError && [404, 409].includes(err.status)) {
        setEditing(false)
        setUpdated(null)
        reload()
      }
    } finally { setBusy(false) }
  }

  return <section id={`payments-${invoice}`} className={cn('glass grid min-w-0 scroll-mt-24 gap-3 p-5', className)}>
    <h2 className="font-semibold">{t.payments.title}{number && <span className="ml-2 font-normal text-soft">{number}</span>}</h2>
    {!detail && !error && <p role="status" className="text-sm text-soft">{t.payments.loadingDetails}</p>}
    {!detail && error && <Trouble onRetry={reload}>{error}</Trouble>}
    {failure && <p role="alert" className="text-sm text-red-700">{failure}</p>}
    {detail && <>
      <div role="status">
        <p className="flex items-center gap-2 font-medium">
          {/* Settled just now, here: the tick arrives with a ring. Found paid on opening the page, it simply stands. */}
          {detail.status === 'paid' && <span aria-hidden className={cn('grid size-5 place-items-center rounded-full bg-leaf text-white', updated && 'confirm')}><Check className="size-3" strokeWidth={3.2} /></span>}
          {detail.status === 'paid' ? t.payments.paid : detail.status === 'partial' ? t.payments.partial : t.people.unmatched}
        </p>
        {detail.remaining_amount != null && <p className="text-sm text-soft">
          {t.payments.applied} {money(detail.paid_amount, detail.currency, lang)}, {t.payments.remaining.toLowerCase()} {money(detail.remaining_amount, detail.currency, lang)}
        </p>}
      </div>
      {detail.payments.length > 0 && <ul className="divide-y divide-edge border-t border-edge">
        {detail.payments.map((payment) => <li key={payment.confirmation_id != null ? `manual-${payment.confirmation_id}` : `auto-${payment.bank_line_id}`} className="flex flex-wrap items-center justify-between gap-2 py-2">
          <div className="min-w-0">
            <Link className="break-words font-medium underline underline-offset-2" to={statementPath(payment)}>{payment.label || payment.filename}</Link>
            <p className="text-sm text-soft">{[payment.filename, day(payment.occurred_at, lang), money(payment.bank_amount, payment.bank_currency, lang)].filter(Boolean).join(', ')}</p>
            <p className="text-sm">{payment.applies ? (payment.source === 'manual' ? t.payments.manual : t.payments.automatic) : t.payments.needsReview}, {money(payment.invoice_amount, payment.invoice_currency, lang)}</p>
          </div>
          {payment.confirmation_id != null && <button type="button" className="btn-quiet text-sm" disabled={busy}
            aria-label={`${t.payments.undo}, ${payment.label || payment.filename}`}
            onClick={() => void save(() => api.undoPayment(invoice, payment.confirmation_id!), t.payments.undone)}>{t.payments.undo}</button>}
        </li>)}
      </ul>}
      {!knownDirection && detail.status !== 'paid' && <p className="text-sm text-soft">{t.payments.direction}</p>}
      {knownDirection && detail.currency && detail.remaining_amount != null && detail.remaining_amount > 0 && (editing
        ? <Grow><MatchPayment invoice={invoice} balance={detail.remaining_amount} currency={detail.currency} busy={busy}
            cancel={() => setEditing(false)} confirm={(line, amount) => void save(() => api.confirmPayment(invoice, line, amount), t.payments.saved)} /></Grow>
        : <button type="button" className="btn-lime justify-self-start text-sm" disabled={busy} onClick={() => { setEditing(true); setFailure(null) }}><span className="relative">{t.payments.link}</span></button>)}
    </>}
  </section>
}
