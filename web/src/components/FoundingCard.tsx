// The Founding offer card and its helpers, kept free of signed-in Store/toast imports so the landing bundle stays small.
import { Check } from 'lucide-react'
import { useEffect, useRef, useState, type RefObject } from 'react'
import { useNavigate } from 'react-router'

import { api, type ApiError, type CheckoutSource } from '@/lib/api'
import { useI18n } from '@/lib/i18n'
import { cn } from '@/lib/utils'
import { useSession } from '@/session'

/** Straight to the Founding checkout while it is the offer; otherwise to the plan card, which shows what there is. */
export function useUpgrade() {
  const { session } = useSession()
  const navigate = useNavigate()
  const [busy, setBusy] = useState(false)
  const go = (source: CheckoutSource) => {
    if (busy) return
    if (session?.billing?.offer !== 'founding') return void navigate('/me#billing')
    setBusy(true)
    api.createCheckout('founding', 'year', source).then(
      ({ url }) => window.location.assign(url),
      (e: ApiError) => {
        setBusy(false)
        void import('@/components/ui/toast').then(({ toast }) => toast.error(e.message))
      },
    )
  }
  return { go, busy }
}

/** Founding seats still open: null until known, and null when the plan is not offered. When `target` is given, waits
 *  until the card comes near the viewport so the landing page does not chain /api/founding onto initial load. */
export function useFoundingSeats(target?: RefObject<HTMLElement | null>, skip = false) {
  const [left, setLeft] = useState<number | null>(null)
  useEffect(() => {
    if (skip) return
    let cancelled = false
    const load = () => {
      api.founding().then((r) => { if (!cancelled) setLeft(r.left) }, () => {})
    }
    const el = target?.current
    if (!el || typeof IntersectionObserver === 'undefined') {
      load()
      return () => { cancelled = true }
    }
    const observer = new IntersectionObserver(
      (entries) => {
        if (!entries.some((e) => e.isIntersecting)) return
        observer.disconnect()
        load()
      },
      { rootMargin: '400px' },
    )
    observer.observe(el)
    return () => { cancelled = true; observer.disconnect() }
  }, [target, skip])
  return left
}

/** The Founding plan, the same card on the landing and on a Free account's plan card: the price, what it gives, and
 *  the seats left inside the button. `seats`: the count when the page already has it (the landing). */
export function FoundingCard({ onChoose, busy, hint, className, seats }: { onChoose: () => void; busy?: boolean; hint?: string; className?: string; seats?: number | null }) {
  const { t } = useI18n()
  const p = t.landing.pricing
  const { session } = useSession()
  const cardRef = useRef<HTMLElement>(null)
  const own = useFoundingSeats(cardRef, seats !== undefined)
  const left = seats !== undefined ? seats : own
  return (
    <article ref={cardRef} className={cn('glass flex flex-col gap-5 p-6 ring-2 ring-sky', className)}>
      <div>
        <h3 className="text-lg font-medium">{p.foundingName}</h3>
        <p className="mt-1 text-sm text-soft">{p.foundingBlurb}</p>
      </div>
      <div>
        <p className="flex items-baseline gap-2">
          <span className="text-[2.4rem] font-light leading-none tracking-tight">{p.price}</span>
          <s className="text-lg text-soft">{p.was}</s>
          <span className="text-sm text-soft">{p.unit}</span>
        </p>
        <p className="mt-1.5 text-sm text-soft">{p.perMonth}</p>
      </div>
      <Ticks lines={p.foundingLines} />
      {left === 0 ? <p className="mt-auto text-center text-sm font-medium text-soft">{p.soldOut}</p> : (
        <div className="mt-auto grid gap-2">
          <button type="button" className="btn-lime w-full justify-center" disabled={busy} onClick={onChoose}>
            <span className="relative grid justify-items-center leading-tight">
              {busy ? t.account.billing.redirecting : session ? p.claim : p.foundingCta}
              {!busy && left != null && <span className="text-xs font-medium opacity-85">{p.left(left)}</span>}
            </span>
          </button>
          {hint && <p className="text-center text-xs text-soft">{hint}</p>}
        </div>
      )}
    </article>
  )
}

export function Ticks({ lines }: { lines: readonly string[] }) {
  return (
    <ul className="grid gap-2.5 text-[15px]">
      {lines.map((line) => <li key={line} className="flex gap-2.5"><Check aria-hidden className="mt-0.5 size-4 shrink-0 text-ink/60" /><span>{line}</span></li>)}
    </ul>
  )
}
