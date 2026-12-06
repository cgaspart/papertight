import { Building2, UserRound } from 'lucide-react'
import { useEffect } from 'react'
import { Link, useLocation, useNavigate, useParams } from 'react-router'

import { DeleteButton } from '@/components/ui/delete-button'
import { toast } from '@/components/ui/toast'
import { api, type EntityDetail, type Sum } from '@/lib/api'
import { useI18n } from '@/lib/i18n'
import { day, DIRECTED, factCopy, fromNow, identifierLabel, money, plain, shortDay, typeLabel } from '@/lib/words'
import { useStore } from '@/store'

import { Back, KindTile, Title, Trouble, useLoad } from './parts'

const say = (e: Error) => toast.error(e.message)
// Someone removed on their own page and brought back by the toast's Undo: the list, if it is open, asks again.
const cameBack = new EventTarget()

export function People() {
  const { lang, t } = useI18n()
  const kindLabel = (kind: string) => (kind === 'company' ? t.people.company : kind === 'person' ? t.people.person : plain(kind))
  const { data, error, reload } = useLoad(api.entities, [])
  useEffect(() => {
    cameBack.addEventListener('back', reload)
    return () => cameBack.removeEventListener('back', reload)
  })

  // A reading width: the name and what they owe stay close. A line has no bin; they are removed from their own page.
  return (
    <div className="grid max-w-[58rem] gap-5">
      <Title>{t.people.title}</Title>
      <p className="-mt-2 max-w-[52ch] px-1 text-soft">{t.people.lead}</p>
      {error && !data ? (
        <Trouble onRetry={reload}>{error}</Trouble>
      ) : (
        <ul className="glass px-4 py-1">
          {data?.entities.length === 0 && <li className="py-6 text-center text-soft">{t.people.empty}</li>}
          {data?.entities.map((p, i) => {
            const Icon = p.kind === 'person' ? UserRound : Building2
            const owes = p.waiting > 0 && <span className="font-medium text-wait">{t.people.waiting(p.waiting)}</span>
            return (
              <li key={p.id} className={`relative grid grid-cols-[minmax(0,1fr)_auto] items-center gap-3 py-1.5 ${i ? 'border-t border-edge' : ''}`}>
                {/* The whole line opens them, and carries their name to the next screen. */}
                <Link to={`/entities/${p.id}`} state={{ name: p.name }} className="-ml-2 grid grid-cols-[2.25rem_minmax(0,1fr)] items-center gap-3 rounded-xl px-2 py-1.5 after:absolute after:inset-0 hover:bg-white/50">
                  <span className="grid size-9 place-items-center rounded-full border border-edge bg-sky/20 shadow-[inset_0_1px_0_white]"><Icon className="size-[18px]" strokeWidth={1.6} /></span>
                  <span className="min-w-0">
                    <span className="block truncate font-medium">{p.name}</span>
                    {/* On a phone the line says the one thing that matters most: an invoice of yours they have not paid. */}
                    <span className="block truncate text-[13px] text-soft">
                      <span className={owes ? 'max-sm:hidden' : undefined}>
                        {kindLabel(p.kind)}, {t.people.inDocs(p.records)}
                        {p.records > 0 && p.latest && <span className="hidden sm:inline">{t.people.latest(day(p.latest, lang))}</span>}
                      </span>
                      {owes && <span className="sm:hidden">{owes}</span>}
                    </span>
                  </span>
                </Link>
                <span className="hidden text-[13px] sm:inline">{owes}</span>
              </li>
            )
          })}
        </ul>
      )}
    </div>
  )
}

/** A fresh screen for each company or person. */
export function EntityView() {
  const { id } = useParams()
  return <OneEntity key={id} id={Number(id)} />
}

// The kinds of record that are summed (classeur/app.py, TOTALED): credit notes are listed, never added up.
const SUMMED = ['invoice', 'receipt']

/** What you invoiced them, or they you: the sum in each currency (never one mixed sum) and, once a bank statement is
 *  read, the glass lying down: filled with the share a payment was found for. */
function Tally({ label, sums, invoices, way }: { label: string; sums: Sum[]; invoices: EntityDetail['invoices']; way: 'sent' | 'received' }) {
  const { lang, t } = useI18n()
  const known = useStore().overview?.statements
  if (!sums.length) return null
  return (
    <section className="glass grid gap-4 p-5">
      <h2 className="text-[13px] font-semibold">{label}</h2>
      {sums.map(({ currency, total }) => {
        const paid = invoices.reduce((sum, i) => sum + (i.seen === way && i.currency === currency && SUMMED.includes(i.type) ? i.paid_amount : 0), 0)
        const open = total - paid
        return (
          <div key={currency} className="-mt-2.5">
            <p className="text-[2rem] font-light leading-tight tracking-tight tabular-nums">{money(total, currency, lang)}</p>
            {known && total > 0 && (
              <>
                <div aria-hidden className="tube mt-2 h-3.5"><i className="liquid" style={{ width: `${Math.min(100, Math.max(0, (paid / total) * 100))}%` }} /></div>
                <p className="mt-2 text-[13px] text-soft">
                  {t.money.paidAmount(money(paid, currency, lang))}{open > 0.004 && <>, <span className="font-medium text-wait">{t.money.waiting(money(open, currency, lang))}</span></>}
                </p>
              </>
            )}
          </div>
        )
      })}
    </section>
  )
}

function OneEntity({ id }: { id: number }) {
  const { lang, t } = useI18n()
  const kindLabel = (kind: string) => (kind === 'company' ? t.people.company : kind === 'person' ? t.people.person : plain(kind))
  const { data, error, missing, reload } = useLoad(() => api.entity(id, lang), [id, lang])
  const { state } = useLocation()
  const navigate = useNavigate()
  const { refreshOverview, reload: reloadList } = useStore()
  if (missing) return <p className="glass p-6 text-soft">{t.people.gone} <Link className="underline" to="/people">{t.people.backTo}</Link></p>
  if (error && !data) return <Trouble onRetry={reload}>{error}</Trouble>
  // As on a document's screen: the way back and the name stand before the server replies.
  const name: string | undefined = data?.entity.name ?? state?.name
  // The removal is recorded on the server, so it holds when documents are read again, and this screen is left for the
  // list. Undo takes the record back; they return under a new id, so the list is asked for again.
  const remove = () => data && void api.removeEntity(id).then(({ correction_id }) => {
    const gone = data.entity.name
    refreshOverview()
    void reloadList()
    navigate('/people', { replace: true })
    toast.success(t.people.removed(gone), {
      description: t.people.stay,
      action: {
        label: t.common.undo,
        onClick: () => void api.undo(correction_id).then(() => {
          refreshOverview()
          void reloadList()
          cameBack.dispatchEvent(new Event('back'))
          toast.success(t.people.back(gone))
        }, say),
      },
    })
  }, say)
  const head = (
    <header className="px-1">
      <Back to="/people">{t.people.title}</Back>
      <div className="mt-1 flex min-h-12 items-start justify-between gap-3">
        {name && <h1 className="min-w-0 break-words text-[1.6rem] font-light leading-tight tracking-tight sm:text-[2rem]">{name}</h1>}
        {data && <DeleteButton aria-label={t.people.remove(data.entity.name)} className="shrink-0" onConfirm={remove} />}
      </div>
      {data && <p className="mt-1 text-soft">{data.entity.is_me ? t.people.yours(kindLabel(data.entity.kind)) : kindLabel(data.entity.kind)}</p>}
    </header>
  )
  if (!data) return <div className="grid gap-5" aria-busy>{head}<p role="status" className="late glass p-5 text-soft">{t.common.opening}</p></div>
  const { entity, totals, invoices, upcoming, others } = data
  const identifiers = Object.entries(entity.identifiers).filter(([, value]) => value.length)
  // One story, the newest first: the invoices with what became of them, and every other document between you.
  const history = [...invoices.map((invoice) => ({ ...invoice, direction: invoice.seen, bill: true as const })), ...others.map((other) => ({ ...other, paid_on: null, bill: false as const }))]
    .sort((a, b) => (b.occurred_at ?? '').localeCompare(a.occurred_at ?? ''))

  return (
    <div className="grid gap-5">
      {head}

      <div className="grid items-start gap-5 lg:grid-cols-[minmax(0,1fr)_21rem]">
        <section className="glass px-5 pb-2 pt-4">
          <h2 className="font-semibold">{t.people.history}</h2>
          {history.length === 0 && <p className="py-3 text-soft">{t.people.noInvoice}</p>}
          <ul className="mt-1">
            {history.map((record) => (
              <li key={record.id} className="grid grid-cols-[2.25rem_minmax(0,1fr)_auto] items-center gap-x-3 border-t border-edge py-2.5 first:border-0">
                <KindTile type={record.type} filename="" />
                <span className="min-w-0">
                  <Link className="block truncate font-medium underline-offset-2 hover:underline" to={`/documents/${record.document_id}`}>
                    {typeLabel(record.type, t)}{record.fields.number ? ` ${record.fields.number}` : ''}
                  </Link>
                  <span className="block truncate text-[13px] text-soft">
                    {/* A contract is with someone; only what is sent or received says which way it went. */}
                    {[DIRECTED.includes(record.type) && (record.direction === 'sent' ? t.people.sent : record.direction === 'received' ? t.people.received : ''), day(record.occurred_at, lang)].filter(Boolean).join(', ')}
                  </span>
                </span>
                <span className="text-right">
                  {record.amount_gross != null && <span className="block font-medium tabular-nums">{money(record.amount_gross, record.currency, lang)}</span>}
                  {record.bill && record.payment_status && (
                    <Link to={`/documents/${record.document_id}#payments-${record.id}`} className="block text-[13px] font-medium underline underline-offset-2">
                      {record.payment_status === 'paid' ? (record.paid_on ? t.people.paid(day(record.paid_on, lang)) : t.payments.paid)
                        : record.payment_status === 'partial' ? t.payments.partial : t.people.unmatched}
                      <span className="sr-only">. {t.payments.review}</span>
                    </Link>
                  )}
                </span>
              </li>
            ))}
          </ul>
        </section>

        {/* Beside the story on a wide screen, before it on a phone: what it adds up to, what comes next, who they are. */}
        <aside className="grid gap-5 max-lg:order-first">
          {/* Per direction and per currency, never one mixed sum. */}
          <Tally label={t.people.invoicedThem.trim()} sums={totals.sent} invoices={invoices} way="sent" />
          <Tally label={t.people.invoicedYou.trim()} sums={totals.received} invoices={invoices} way="received" />

          {upcoming.length > 0 && (
            <section className="glass px-5 pb-2 pt-4">
              <h2 className="font-semibold">{t.people.coming}</h2>
              <ul className="mt-1">
                {upcoming.map((fact) => {
                  const { title, description } = factCopy(fact, t)
                  return (
                    <li key={fact.id} className="border-t border-edge py-2.5 first:border-0">
                      {fact.document_id ? <Link className="font-medium underline underline-offset-2" to={`/documents/${fact.document_id}${fact.source ? `#e${fact.source}` : ''}`}>{title}</Link> : <span className="font-medium">{title}</span>}
                      {description && <span className="mt-0.5 block line-clamp-2 text-[13px] leading-snug text-ink/75">{description}</span>}
                      <span className={description ? 'mt-0.5 block text-xs text-soft' : 'block text-[13px] text-soft'}>{shortDay(fact.happens_at, lang)}{fact.happens_at && `, ${fromNow(fact.happens_at, lang)}`}</span>
                    </li>
                  )
                })}
              </ul>
            </section>
          )}

          <section className="glass p-5">
            <h2 className="font-semibold">{t.people.who}</h2>
            {entity.aliases.length + identifiers.length === 0 && <p className="mt-2 text-soft">{t.people.nameOnly}</p>}
            <dl className="mt-2 grid grid-cols-[auto_minmax(0,1fr)] gap-x-4 gap-y-2">
              {entity.aliases.length > 0 && <div className="contents"><dt className="text-soft">{t.people.also}</dt><dd className="break-words text-right font-medium">{entity.aliases.join(', ')}</dd></div>}
              {identifiers.map(([key, value]) => (
                <div key={key} className="contents">
                  <dt className="text-soft">{identifierLabel(key, t)}</dt>
                  <dd className="break-words text-right font-medium">{Array.isArray(value) ? value.join(', ') : value}</dd>
                </div>
              ))}
            </dl>
          </section>
        </aside>
      </div>
    </div>
  )
}
