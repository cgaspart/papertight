// The month's allowance and the one offer, where they matter: the meter in the side bar, the bars on the plan card,
// and the card shown where something waits for an upgrade (documents over the cap, a question over it). The allowance
// runs in 30-day periods from the account's creation (classeur/usage.py). Each way to
// pay names itself (`source`), so the funnel shows which offer sold.
import { ArrowUpRight } from 'lucide-react'
import type { ReactNode } from 'react'
import { Link } from 'react-router'

import { FoundingCard, Ticks, useFoundingSeats, useUpgrade } from '@/components/FoundingCard'
import type { CheckoutSource, Meter, Usage } from '@/lib/api'
import { useI18n } from '@/lib/i18n'
import { cn } from '@/lib/utils'
import { day, whole } from '@/lib/words'
import { useSession, useStore } from '@/store'

export { FoundingCard, Ticks, useFoundingSeats, useUpgrade }

/** The allowance shown at all: billing is on and this plan has caps. `free` is who gets offered more. */
function useAllowance(): { usage: Usage; free: boolean; planName: string } | null {
  const { usage } = useStore()
  const { session } = useSession()
  const { t } = useI18n()
  const billing = session?.billing
  if (!usage || !billing || usage.documents.limit == null) return null
  const b = t.account.billing
  return { usage, free: billing.source === 'free', planName: b.current(billing.founding ? b.founding : b.plans[usage.plan]) }
}

const share = (m: Meter) => (m.limit ? Math.min(1, m.used / m.limit) : 0)
const NEAR = 0.8

function Bar({ label, meter }: { label: string; meter: Meter }) {
  const { t, lang } = useI18n()
  const full = share(meter)
  return (
    <div className="grid gap-1">
      <div className="flex items-baseline justify-between gap-2 text-[13px]">
        <span>{label}</span>
        <span className={cn('tabular-nums', full >= NEAR ? 'font-medium text-ink' : 'text-soft')}>
          {t.plan.used(whole(meter.used, lang), whole(meter.limit!, lang))}
        </span>
      </div>
      <div className="h-1.5 overflow-hidden rounded-full bg-ink/10" role="meter" aria-label={label} aria-valuemin={0} aria-valuemax={meter.limit!} aria-valuenow={meter.used}>
        <div className={cn('h-full rounded-full transition-[width] duration-500', full >= NEAR ? 'bg-ink' : 'bg-sky')} style={{ width: `${Math.max(full * 100, meter.used ? 4 : 0)}%` }} />
      </div>
    </div>
  )
}

/** Documents and questions this month, and when they start again: on the plan card. */
export function UsageBars() {
  const allowance = useAllowance()
  const { t, lang } = useI18n()
  if (!allowance) return null
  const { usage } = allowance
  return (
    <div className="grid gap-2.5">
      <Bar label={t.plan.documents} meter={usage.documents} />
      <Bar label={t.plan.questions} meter={usage.questions} />
      <p className="text-xs text-soft">{t.plan.resets(day(usage.resets_at, lang))}</p>
    </div>
  )
}

/** The side bar's meter. Open, the plan and both bars, and on Free the way up; folded, a ring as full as the fuller
 *  of the two. Either way it leads to the plan card. */
export function UsageMeter({ folded }: { folded: boolean }) {
  const allowance = useAllowance()
  const { go, busy } = useUpgrade()
  const { t, lang } = useI18n()
  if (!allowance) return null
  const { usage, free, planName } = allowance
  const fullest = Math.max(share(usage.documents), share(usage.questions), usage.held ? 1 : 0)
  const tight = fullest >= NEAR
  if (folded) {
    const r = 9, around = 2 * Math.PI * r
    return (
      <Link to="/me#billing" title={`${planName} · ${t.plan.seePlan}`} aria-label={`${planName}, ${t.plan.seePlan}`}
        className="mx-auto grid size-11 place-items-center rounded-full hover:bg-white/55">
        <svg viewBox="0 0 24 24" className="size-6 -rotate-90" aria-hidden>
          <circle cx="12" cy="12" r={r} fill="none" strokeWidth="3" className="stroke-ink/10" />
          <circle cx="12" cy="12" r={r} fill="none" strokeWidth="3" strokeLinecap="round" strokeDasharray={`${fullest * around} ${around}`}
            className={tight ? 'stroke-ink' : 'stroke-sky'} />
        </svg>
      </Link>
    )
  }
  return (
    <div className="grid gap-2.5 rounded-2xl border border-edge bg-white/55 p-3">
      <Link to="/me#billing" title={t.plan.resets(day(usage.resets_at, lang))} className="block truncate text-[13px] font-medium hover:underline">
        {planName}
      </Link>
      <Bar label={t.plan.documents} meter={usage.documents} />
      <Bar label={t.plan.questions} meter={usage.questions} />
      {free && (
        <button type="button" disabled={busy} onClick={() => go('meter')}
          className={cn('w-full justify-center text-sm', tight ? 'btn-lime' : 'btn-quiet')}>
          <span className="relative inline-flex items-center gap-1">{busy ? t.account.billing.redirecting : t.plan.upgrade}<ArrowUpRight aria-hidden className="size-3.5" /></span>
        </button>
      )}
    </div>
  )
}

/** What waits for an upgrade, and the offer beside it. */
export function Offer({ source, title, children, cta, className }: { source: CheckoutSource; title: string; children: ReactNode; cta: string; className?: string }) {
  const { go, busy } = useUpgrade()
  const { t } = useI18n()
  const { session } = useSession()
  return (
    <div role="status" className={cn('glass grid gap-2 p-4 ring-1 ring-lime', className)}>
      <p className="font-semibold">{title}</p>
      <p className="text-sm text-soft">{children}</p>
      <p className="text-[13px]">{session?.billing?.offer === 'founding' ? t.plan.offer : t.plan.offerPlans}</p>
      <button type="button" disabled={busy} onClick={() => go(source)} className="btn-lime mt-1 w-fit text-sm">
        <span className="relative">{busy ? t.account.billing.redirecting : cta}</span>
      </button>
    </div>
  )
}

/** Documents kept over the month's cap: how many, when they will be read, and how to have them read now. */
export function HeldNotice({ className }: { className?: string }) {
  const allowance = useAllowance()
  const { t, lang } = useI18n()
  if (!allowance?.usage.held) return null
  const { usage, free } = allowance
  const date = day(usage.resets_at, lang)
  if (!free) return <p role="status" className={cn('glass px-4 py-3 text-sm', className)}>{t.plan.heldTitle(usage.held)}. {t.plan.resets(date)}.</p>
  return (
    <Offer source="held" title={t.plan.heldTitle(usage.held)} cta={t.plan.heldCta} className={className}>
      {t.plan.heldBody(usage.documents.limit!, date)}
    </Offer>
  )
}

/** In the chat: the turn whose question went over the month's cap. */
export function QuestionsUsedUp() {
  const allowance = useAllowance()
  const { t, lang } = useI18n()
  if (!allowance) return null
  const { usage, free } = allowance
  const date = day(usage.resets_at, lang)
  if (!free) return <p role="status" className="glass max-w-[30rem] px-4 py-3 text-sm">{t.plan.chatTitle}. {t.plan.resets(date)}.</p>
  return (
    <Offer source="chat" title={t.plan.chatTitle} cta={t.plan.chatCta} className="max-w-[34rem]">
      {t.plan.chatBody(usage.questions.limit!, date)}
    </Offer>
  )
}

/** Under the chat's box on Free, once few questions are left. */
export function QuestionsLeft() {
  const allowance = useAllowance()
  const { go, busy } = useUpgrade()
  const { t } = useI18n()
  if (!allowance?.free) return null
  const { used, limit } = allowance.usage.questions
  const n = Math.max(0, limit! - used)
  if (n === 0 || n > 5) return null
  return (
    <p className="mt-2 flex flex-wrap items-center justify-center gap-x-2 text-[13px] text-soft">
      {t.plan.nearly(n, 'questions')}
      <button type="button" disabled={busy} onClick={() => go('nudge')} className="cursor-pointer font-medium text-ink underline underline-offset-2">{t.plan.upgrade}</button>
    </p>
  )
}
