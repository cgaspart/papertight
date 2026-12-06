import { Check, Plus } from 'lucide-react'
import { startTransition, useEffect, useRef, useState, ViewTransition, type FormEvent, type ReactNode } from 'react'
import { Link, Navigate, useLocation, useNavigate, useParams, useSearchParams } from 'react-router'

import { GoogleButton } from '@/components/GoogleButton'
import { FoundingCard, Ticks, UsageBars } from '@/components/Plan'
import { DeleteButton } from '@/components/ui/delete-button'
import FluidOrb from '@/components/ui/fluid-orb'
import { PasswordInput } from '@/components/ui/password-input'
import { toast } from '@/components/ui/toast'
import { ApiError, api, type AuthConfig, type BillingInterval, type CheckoutSource, type Grant, type Me } from '@/lib/api'
import { LangSwitch, useI18n } from '@/lib/i18n'
import { usePageMeta } from '@/lib/meta'
import { withSupport } from '@/lib/support'
import { cn } from '@/lib/utils'
import { day, euros, shortDay } from '@/lib/words'
import { useSession, useStore } from '@/store'

import { Trail } from './first'
import { Credit, Grow, LegalConsent, LegalLinks, Title, Trouble, useLoad } from './parts'

/** The card a visitor meets before they are in. Coming from another page it rises in, and the bubble travels to it
 *  from wherever that page had one (the classes are in index.css). */
function Door({ title, lead, children }: { title: string; lead: string; children: ReactNode }) {
  return (
    <ViewTransition enter="door-in" exit="door-out">
    <div className="relative grid min-h-dvh place-items-center p-4 pt-16 sm:pt-4">
      <LangSwitch className="absolute right-4 top-4" />
      <div className="grid w-full max-w-[26rem] gap-5">
        <div className="glass grid justify-items-center gap-5 p-7 text-center sm:p-9">
          <ViewTransition name="bubble" default="none" share="bubble">
            <FluidOrb size={104} color="#60a5fa" className="shadow-[0_22px_36px_-16px_rgb(96_165_250/0.85)]" />
          </ViewTransition>
          <div>
            <h1 className="text-[2rem] font-light leading-tight tracking-tight">{title}</h1>
            <p className="mt-1.5 break-words text-soft">{lead}</p>
          </div>
          {children}
        </div>
        <div className="grid justify-items-center gap-2">
          <LegalLinks />
          <Credit />
        </div>
      </div>
    </div>
    </ViewTransition>
  )
}

const Refused = ({ children }: { children: ReactNode }) => (children ? <p role="alert" className="text-sm font-medium text-red-700">{children}</p> : null)

/** The thin "or" between Continue with Google and the email form. */
function Or() {
  const { t } = useI18n()
  return (
    <div className="flex w-full items-center gap-3 text-xs text-soft" aria-hidden="true">
      <span className="h-px flex-1 bg-black/10" />{t.account.or}<span className="h-px flex-1 bg-black/10" />
    </div>
  )
}

/** "Forgot your password?": one address, and the same answer whether or not it has an account. */
function ResetForm({ email: typed = '', label }: { email?: string; label: string }) {
  const { t } = useI18n()
  const [email, setEmail] = useState(typed)
  const [refused, setRefused] = useState('')
  const [busy, setBusy] = useState(false)
  const [sent, setSent] = useState(false)

  if (sent) return <p role="status" className="text-sm text-soft">{t.account.resetSent}</p>
  const send = (e: FormEvent) => {
    e.preventDefault()
    if (busy) return
    setRefused('')
    setBusy(true)
    api.forgotPassword(email).then(() => setSent(true), (err: ApiError) => { setBusy(false); setRefused(err.message) })
  }
  return (
    <form onSubmit={send} className="grid w-full gap-3 text-left">
      <input className="field" type="email" autoComplete="email" placeholder={t.account.email} aria-label={t.account.email} required value={email} onChange={(e) => setEmail(e.target.value)} />
      <Refused>{refused}</Refused>
      <button className="btn-lime w-full" aria-busy={busy}><span className="relative">{label}</span></button>
    </form>
  )
}

export function Invite() {
  const { t } = useI18n()
  usePageMeta({ title: t.meta.invite, noindex: true })
  const { token } = useParams()
  const navigate = useNavigate()
  const { setSession } = useSession()
  const who = useLoad(() => api.invite(token!), [token])
  const [name, setName] = useState('')
  const [password, setPassword] = useState('')
  const [refused, setRefused] = useState('')
  const [busy, setBusy] = useState(false)

  const open = (e: FormEvent) => {
    e.preventDefault()
    if (busy) return
    setBusy(true)
    api.acceptInvite(token!, password, name).then((session) => startTransition(() => {
      setSession(session)
      navigate(session.user.first_visit_done ? '/home' : '/welcome', { replace: true })
    }), (err: ApiError) => { setBusy(false); if (err.status === 404) who.reload(); else setRefused(err.message) })
  }

  // A link that was used, replaced or is too old gets its own plain screen.
  if (who.missing)
    return (
      <Door title={t.account.linkDead} lead={who.error!}>
        <Link to="/sign-in" className="btn-quiet w-full">{t.account.havePassword}</Link>
        <ResetForm label={t.account.newLink} />
      </Door>
    )
  if (who.error) return <Door title="papertight" lead={who.error}><button type="button" className="btn-quiet w-full" onClick={who.reload}>{t.common.tryAgain}</button></Door>
  if (!who.data) return null
  // An invite from the waiting list was made without a name, so the person gives theirs here. Someone who already has
  // a password (a "Forgot your password?" link) chooses a new one.
  const { reset } = who.data
  const nameless = !who.data.name
  const title = reset ? t.account.resetTitle : nameless ? t.account.welcome : t.account.welcomeName(who.data.name)
  const lead = reset ? t.account.resetLead : nameless ? t.account.leadName : t.account.leadPassword
  return (
    <Door title={title} lead={lead}>
      <form onSubmit={open} className="grid w-full gap-4 text-left">
        {/* The address the link was sent to, already filled in: it is the one to sign in with, and a password manager
            saves the new password under it. */}
        <input className="field text-soft" type="email" autoComplete="username" readOnly value={who.data.email} aria-label={t.account.email} />
        {nameless && <input className="field" autoComplete="name" required maxLength={120} placeholder={t.account.yourName} aria-label={t.account.yourName} value={name} onChange={(e) => setName(e.target.value)} />}
        <PasswordInput value={password} onChange={setPassword} strength autoComplete="new-password" aria-label={t.account.password} placeholder={t.account.passwordNew} className="max-w-none" />
        <Refused>{refused}</Refused>
        <button className="btn-lime w-full" aria-busy={busy}><span className="relative">{reset ? t.account.resetSave : t.account.open}</span></button>
        {!reset && <LegalConsent />}
      </form>
    </Door>
  )
}

export function SignIn() {
  const { t } = useI18n()
  usePageMeta({ title: t.meta.signIn, noindex: true })
  const navigate = useNavigate()
  const location = useLocation()
  const { session, setSession } = useSession()
  const typed = (location.state as { email?: string } | null)?.email ?? ''
  const [email, setEmail] = useState(typed)
  const [password, setPassword] = useState('')
  const [refused, setRefused] = useState('')
  // Checking a password takes the server a moment: the button says it is on it from the first instant.
  const [busy, setBusy] = useState(false)
  const [forgot, setForgot] = useState(false)
  const [authConfig, setAuthConfig] = useState<AuthConfig | null>(null)
  const from = (location.state as { from?: string } | null)?.from ?? '/home'
  // Back from Google without an account opened: ?google=<reason> (classeur/app.py, google_callback).
  const google = useSearchParams()[0].get('google')
  const googleRefused = google ? t.account.googleRefused[google] ?? t.account.googleRefused.failed : ''

  useEffect(() => {
    let active = true
    api.authConfig().then((cfg) => { if (active) setAuthConfig(cfg) }, () => {})
    return () => { active = false }
  }, [])

  if (session) return <Navigate to={from} replace />
  if (session === undefined) return null
  const signIn = (e: FormEvent) => {
    e.preventDefault()
    if (busy) return
    setRefused('')
    setBusy(true)
    // As a transition, so the card sinks away and the bubble travels on to the next screen.
    api.login(email, password).then((s) => {
      // Came here from an AI app's authorization or the Mac app's sign-in: back to its consent, with a full load (the
      // server serves it). Only these two places, never an address from elsewhere.
      if (s.next?.startsWith('/oauth/authorize?req=') || s.next === '/auth/app/consent') { window.location.assign(s.next); return }
      startTransition(() => { setSession(s); navigate(from, { replace: true }) })
    }, (err: ApiError) => { setBusy(false); setRefused(err.message) })
  }
  return (
    <Door title="papertight" lead={t.account.signInLead}>
      {authConfig?.google_enabled && <>
        <GoogleButton />
        <Or />
      </>}
      <form onSubmit={signIn} className="grid w-full gap-3 text-left">
        <input className="field" type="email" autoComplete="username" placeholder={t.account.email} aria-label={t.account.email} required value={email} onChange={(e) => setEmail(e.target.value)} />
        <PasswordInput value={password} onChange={setPassword} strength={false} autoComplete="current-password" aria-label={t.account.password} placeholder={t.account.password} className="max-w-none" />
        <Refused>{refused || googleRefused}</Refused>
        <button className="btn-lime mt-1 w-full" aria-busy={busy}><span className="relative">{t.account.signIn}</span></button>
      </form>
      {authConfig?.mail_out_enabled && (forgot
        ? <Grow className="w-full"><div className="border-t border-black/5 pt-5"><ResetForm email={email} label={t.account.resetSend} /></div></Grow>
        : <button type="button" className="cursor-pointer text-sm text-soft underline underline-offset-2" onClick={() => setForgot(true)}>{t.account.forgot}</button>)}
      {/* An address already typed here goes along to the sign-up card. */}
      {authConfig?.signups_enabled && (
        <p className="text-sm text-soft">{t.account.noAccount} <Link to="/sign-up" state={{ email: email.trim() }} className="underline underline-offset-2">{t.account.signUp}</Link></p>
      )}
    </Door>
  )
}

export function SignUpPage() {
  const { t } = useI18n()
  usePageMeta({ title: t.meta.signUp, noindex: true })
  const location = useLocation()
  const { session } = useSession()
  const typed = (location.state as { email?: string } | null)?.email ?? ''
  const [email, setEmail] = useState(typed)
  const [refused, setRefused] = useState('')
  const [busy, setBusy] = useState(false)
  const [done, setDone] = useState(false)
  const [authConfig, setAuthConfig] = useState<AuthConfig | null>(null)
  const from = (location.state as { from?: string } | null)?.from ?? '/home'

  useEffect(() => {
    let active = true
    api.authConfig().then((cfg) => { if (active) setAuthConfig(cfg) }, () => {})
    return () => { active = false }
  }, [])

  if (session) return <Navigate to={from} replace />
  if (session === undefined) return null
  const join = (e: FormEvent) => {
    e.preventDefault()
    if (busy) return
    setRefused('')
    setBusy(true)
    api.signUp(email).then(() => setDone(true), (err: ApiError) => { setBusy(false); setRefused(err.message) })
  }
  if (authConfig && !authConfig.signups_enabled) {
    return (
      <Door title="papertight" lead={t.account.signUpClosed}>
        <p className="text-sm text-soft">{t.landing.already} <Link to="/sign-in" state={{ email: email.trim() }} className="underline underline-offset-2">{t.landing.signIn}</Link></p>
      </Door>
    )
  }
  return (
    <Door title="papertight" lead={t.account.signUpLead}>
      {done ? (
        <p role="status" className="flex items-center gap-2.5 rounded-2xl border border-edge bg-white/70 px-4 py-3 text-left text-sm font-medium">
          <span className="grid size-7 shrink-0 place-items-center rounded-full bg-leaf text-white"><Check className="size-4" strokeWidth={3} /></span>
          {t.landing.checkInbox}
        </p>
      ) : (
        <>
          {authConfig?.google_enabled && <>
            <GoogleButton />
            <Or />
          </>}
          <form onSubmit={join} className="grid w-full gap-3 text-left">
            <input className="field" type="email" maxLength={254} autoComplete="email" placeholder={t.account.email} aria-label={t.account.email} required value={email} onChange={(e) => setEmail(e.target.value)} />
            <Refused>{refused}</Refused>
            <button className="btn-lime mt-1 w-full" aria-busy={busy}><span className="relative">{t.account.signUp}</span></button>
          </form>
          <LegalConsent />
        </>
      )}
      <p className="text-sm text-soft">{t.landing.already} <Link to="/sign-in" state={{ email: email.trim() }} className="underline underline-offset-2">{t.landing.signIn}</Link></p>
    </Door>
  )
}

/** One entry of "Who I am" as the form holds it. Whatever the form does not edit (owned_by, a person's other names and
 *  identifiers) rides along untouched and goes back to the server as it came. */
type Entry = Me & { key: string; was: string; other: string }
// A key only tells the form's rows apart, so a count does it. crypto.randomUUID is missing where the page is not served
// over HTTPS and on old iPhones, and the first visit crashed on it there.
let entries = 0
const entry = (me: Me): Entry => ({ ...me, key: String(++entries), was: me.name, other: me.aliases.join(', ') })
const blank = (kind: string, name = '') => entry({ kind, name, aliases: [], identifiers: '', owned_by: null })

/** You first, then your companies. An empty profile starts with two rows: you and one company. */
/** With no "you" saved yet, the form starts from the account's name (the one given at sign-up, or Google's). */
function entriesOf(entities: Me[], name = ''): Entry[] {
  const you = entities.find((e) => e.kind === 'person')
  const rest = entities.filter((e) => e !== you).map(entry)
  return [you ? entry(you) : blank('person', name), ...(entities.length ? rest : [blank('company')])]
}

function Row({ label, hint, children }: { label: string; hint?: string; children: ReactNode }) {
  return <label className="grid gap-1 text-sm"><span className="text-soft">{label}</span>{children}{hint && <span className="text-[13px] text-soft">{hint}</span>}</label>
}

/** Plan & billing card on /me: only rendered when Polar billing is enabled on the server. */
function PlanCard() {
  const { t, lang } = useI18n()
  const { session, setSession } = useSession()
  const navigate = useNavigate()
  const [searchParams] = useSearchParams()
  const billing = session?.billing
  const b = t.account.billing
  const [interval, setInterval] = useState<BillingInterval>('month')
  const [busy, setBusy] = useState<'essential' | 'pro' | 'founding' | 'portal' | 'sync' | null>(null)
  const [refused, setRefused] = useState('')
  const syncedRef = useRef(false)

  const returnFlag = searchParams.get('billing')
  const checkoutId = searchParams.get('checkout_id')

  useEffect(() => {
    if (!billing || returnFlag !== 'success' || syncedRef.current) return
    syncedRef.current = true
    setBusy('sync')
    setRefused('')
    api.syncBilling(checkoutId).then(
      (fresh) => {
        setSession(fresh)
        if (fresh.billing && fresh.billing.plan !== 'free') {
          toast.success(b.synced(fresh.billing.founding ? b.founding : b.plans[fresh.billing.plan]))
        }
        navigate('/me', { replace: true })
      },
      (err: ApiError) => {
        setRefused(err.message)
        navigate('/me', { replace: true })
      },
    ).finally(() => setBusy(null))
  }, [billing, returnFlag, checkoutId, setSession, navigate, b])

  if (!billing) return null

  const planName = billing.founding ? b.founding : b.plans[billing.plan]
  const p = t.landing.pricing
  // A Free account while the Founding plan is offered: its plan beside the offer, as on the landing.
  const founding = billing.source === 'free' && billing.offer === 'founding'
  const rawSource = searchParams.get('source')
  const validSources: CheckoutSource[] = ['plan', 'meter', 'held', 'chat', 'nudge', 'landing', 'weekly_email']
  const checkoutSource: CheckoutSource = rawSource && validSources.includes(rawSource as CheckoutSource) ? (rawSource as CheckoutSource) : 'plan'

  const startCheckout = (plan: 'essential' | 'pro' | 'founding') => {
    if (busy) return
    setBusy(plan)
    setRefused('')
    api.createCheckout(plan, plan === 'founding' ? 'year' : interval, checkoutSource).then(
      ({ url }) => window.location.assign(url),
      (err: ApiError) => {
        setRefused(err.message)
        setBusy(null)
      },
    )
  }
  const openPortal = () => {
    if (busy) return
    setBusy('portal')
    setRefused('')
    api.createBillingPortal().then(
      ({ url }) => window.location.assign(url),
      (err: ApiError) => {
        setRefused(err.message)
        setBusy(null)
      },
    )
  }

  let badge: { text: string; tone: string } | null = null
  if (billing.source === 'override') {
    badge = { text: b.included, tone: 'bg-sky/20 text-ink' }
  } else if (billing.status === 'past_due') {
    badge = { text: b.pastDue, tone: 'bg-red-100 text-red-700' }
  } else if (billing.source === 'polar' && billing.cancel_at_period_end) {
    badge = { text: b.canceling, tone: 'bg-sky/15 text-ink' }
  } else if (billing.source === 'polar') {
    badge = { text: billing.status === 'trialing' ? b.trialing : b.active, tone: 'bg-leaf/15 text-leaf' }
  }

  const paidPrice =
    billing.founding || billing.plan === 'essential'
      ? euros(billing.interval === 'year' ? 90 : 9, lang)
      : billing.plan === 'pro'
        ? euros(billing.interval === 'year' ? 190 : 19, lang)
        : null

  return (
    <section id="billing" className="glass grid gap-4 p-5">
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div>
          <h2 className="font-semibold">{b.section}</h2>
          {!founding && <p className="mt-0.5 text-sm text-soft">{b.current(planName)}</p>}
        </div>
        {badge && (
          <span className={cn('rounded-full px-2.5 py-0.5 text-xs font-medium', badge.tone)}>
            {badge.text}
          </span>
        )}
      </div>

      {busy === 'sync' && <p className="text-sm text-soft">{b.syncing}</p>}
      {!founding && <UsageBars />}
      {billing.founding && <p className="text-sm text-soft">{t.plan.paidThanks}</p>}

      {founding && (
        <div className="grid gap-4 md:grid-cols-2">
          <article className="flex flex-col gap-5 rounded-[1.5rem] border border-edge bg-white/45 p-6 md:my-6">
            <div className="flex items-start justify-between gap-3">
              <div>
                <h3 className="text-lg font-medium">{p.freeName}</h3>
                <p className="mt-1 text-sm text-soft">{p.freeBlurb}</p>
              </div>
              <span className="shrink-0 rounded-full bg-ink/8 px-2.5 py-0.5 text-xs font-medium">{b.yourPlan}</span>
            </div>
            <UsageBars />
            <Ticks lines={p.freeLines} />
          </article>
          <FoundingCard busy={busy === 'founding'} onChoose={() => startCheckout('founding')} />
        </div>
      )}

      {billing.source === 'free' && billing.offer !== 'founding' && (
        <>
          <p className="text-sm text-soft">{b.freeSummary}</p>
          <div className="flex flex-wrap items-center justify-between gap-3 border-t border-black/5 pt-3">
            <p className="text-[13px] text-soft">{b.pitch}</p>
            <div className="inline-flex items-center gap-1 rounded-full border border-edge bg-white/60 p-0.5 text-xs">
              {(['month', 'year'] as const).map((cycle) => (
                <button
                  key={cycle}
                  type="button"
                  aria-pressed={interval === cycle}
                  onClick={() => setInterval(cycle)}
                  className={cn(
                    'cursor-pointer rounded-full px-3 py-1 font-medium transition-colors',
                    interval === cycle ? 'bg-ink text-white' : 'text-soft hover:text-ink',
                  )}
                >
                  {cycle === 'year' ? b.yearly : b.monthly}
                  {cycle === 'year' && (
                    <span className={cn('ml-1.5 text-[11px]', interval === 'year' ? 'text-lime' : 'text-ink/70')}>
                      {b.saving}
                    </span>
                  )}
                </button>
              ))}
            </div>
          </div>
          <div className="grid gap-3 sm:grid-cols-2">
            {([
              { id: 'essential' as const, name: b.plans.essential, price: interval === 'year' ? 90 : 9, lines: b.essentialLines, cta: b.upgradeEssential, featured: true },
              { id: 'pro' as const, name: b.plans.pro, price: interval === 'year' ? 190 : 19, lines: b.proLines, cta: b.upgradePro, featured: false },
            ]).map((tier) => (
              <div
                key={tier.id}
                className={cn(
                  'relative flex flex-col gap-3 rounded-2xl border bg-white/65 p-4',
                  tier.featured ? 'border-sky/60 ring-1 ring-sky/40' : 'border-edge',
                )}
              >
                <div className="flex items-center justify-between gap-2">
                  <span className="font-semibold">{tier.name}</span>
                  {tier.featured && (
                    <span className="rounded-full bg-ink px-2.5 py-0.5 text-[11px] font-medium text-white">
                      {b.recommended}
                    </span>
                  )}
                </div>
                <p className="flex items-baseline gap-1.5">
                  <span className="text-2xl font-light tracking-tight">{euros(tier.price, lang)}</span>
                  <span className="text-xs text-soft">{interval === 'year' ? b.perYear : b.perMonth}</span>
                </p>
                <ul className="grid gap-1.5 text-[13px] text-soft">
                  {tier.lines.map((line) => (
                    <li key={line} className="flex gap-2">
                      <Check aria-hidden className="mt-0.5 size-3.5 shrink-0 text-ink/60" />
                      <span>{line}</span>
                    </li>
                  ))}
                </ul>
                <button
                  type="button"
                  disabled={busy !== null}
                  onClick={() => startCheckout(tier.id)}
                  className={cn('mt-auto w-full justify-center text-sm', tier.featured ? 'btn-lime' : 'btn-quiet')}
                >
                  <span className="relative">{busy === tier.id ? b.redirecting : tier.cta}</span>
                </button>
              </div>
            ))}
          </div>
          {billing.has_portal && (
            <div className="flex justify-end">
              <button type="button" disabled={busy !== null} onClick={openPortal} className="btn-quiet text-sm">
                {busy === 'portal' ? b.openingPortal : b.manage}
              </button>
            </div>
          )}
        </>
      )}

      {billing.source === 'polar' && (
        <div className="grid gap-3 border-t border-black/5 pt-3">
          {paidPrice && (
            <p className="text-sm">
              <span className="font-medium">{paidPrice}</span>{' '}
              <span className="text-soft">{billing.interval === 'year' ? b.perYear : b.perMonth}</span>
            </p>
          )}
          {billing.founding && <p className="text-sm text-soft">{withSupport(b.foundingPromise)}</p>}
          {billing.status === 'past_due' && (
            <p role="alert" className="rounded-xl border border-red-200 bg-red-50/80 px-3 py-2 text-sm text-red-700">
              {b.pastDueNote}
            </p>
          )}
          {billing.current_period_end && (
            <p className="text-sm text-soft">
              {billing.cancel_at_period_end
                ? b.endsOn(day(billing.current_period_end, lang))
                : b.renewsOn(day(billing.current_period_end, lang))}
            </p>
          )}
          <div className="flex flex-wrap items-center justify-between gap-3">
            <p className="text-[13px] text-soft">{b.portalHint}</p>
            {billing.has_portal && (
              <button type="button" disabled={busy !== null} onClick={openPortal} className="btn-quiet text-sm">
                {busy === 'portal' ? b.openingPortal : b.manage}
              </button>
            )}
          </div>
        </div>
      )}

      {billing.source === 'override' && (
        <div className="flex flex-wrap items-center justify-between gap-3 border-t border-black/5 pt-3">
          <p className="text-sm text-soft">
            {billing.override_until ? b.overrideUntil(day(billing.override_until, lang)) : b.overrideNote}
          </p>
          {billing.has_portal && (
            <button type="button" disabled={busy !== null} onClick={openPortal} className="btn-quiet text-sm">
              {busy === 'portal' ? b.openingPortal : b.manage}
            </button>
          )}
        </div>
      )}

      <Refused>{refused}</Refused>
    </section>
  )
}

/** The host a client names, or "this device" for an app on the person's own computer (server sends that string). */
const hostName = (host: string, thisDevice: string) => (host === 'this device' ? thisDevice : host)

/** An AI app asks to read the team's documents (the server redirects here with ?req=). Authorize or Cancel send the
 *  browser back to the app, so it is a full page load. */
export function OAuthConsent() {
  const { t } = useI18n()
  usePageMeta({ title: t.mcp.authorize, noindex: true })
  const req = useSearchParams()[0].get('req') ?? ''
  const loaded = useLoad(() => api.oauthRequest(req), [req])
  const [write, setWrite] = useState(false)
  const [busy, setBusy] = useState(false)
  const [refused, setRefused] = useState('')
  const r = loaded.data
  if (loaded.error) return <Door title="papertight" lead={t.mcp.cardTitle}><Refused>{loaded.missing ? t.mcp.expired : loaded.error}</Refused></Door>
  if (!r) return null
  const host = hostName(r.client_host, t.mcp.thisDevice)
  if (r.refused) return <Door title={r.client_name} lead={host}><Refused>{r.refused === 'team' ? t.mcp.refusedTeam : t.mcp.refusedApps}</Refused></Door>
  const go = (send: Promise<{ redirect: string }>) => {
    setBusy(true)
    setRefused('')
    send.then(({ redirect }) => window.location.assign(redirect), (err: ApiError) => { setBusy(false); setRefused(err.message) })
  }
  return (
    <Door title={r.client_name} lead={`${host} · ${r.email}`}>
      <p className="text-sm">{t.mcp.wants(r.client_name)}</p>
      <div className="grid w-full gap-3 text-left text-sm">
        <label className="flex items-start gap-3">
          <input type="checkbox" checked disabled className="mt-1 accent-[#9fc02e]" />
          <span><span className="font-medium">{t.mcp.read}</span><span className="block text-soft">{t.mcp.readBody}</span></span>
        </label>
        {r.write_offered && (
          <label className="flex cursor-pointer items-start gap-3">
            <input type="checkbox" checked={write} onChange={(e) => setWrite(e.target.checked)} className="mt-1 accent-[#9fc02e]" />
            <span><span className="font-medium">{t.mcp.write}</span><span className="block text-soft">{t.mcp.writeBody}</span></span>
          </label>
        )}
      </div>
      <p className="text-xs text-soft">{t.mcp.privacy}</p>
      <Refused>{refused}</Refused>
      <div className="grid w-full gap-2">
        <button type="button" className="btn-lime w-full" aria-busy={busy} onClick={() => go(api.approveOAuth(req, r.write_offered && write))}><span className="relative">{t.mcp.authorizeAction}</span></button>
        <button type="button" className="btn-quiet w-full" disabled={busy} onClick={() => go(api.denyOAuth(req))}>{t.mcp.cancel}</button>
      </div>
    </Door>
  )
}

/** One connected app on /me. */
function GrantRow({ grant, onChange, onGone }: { grant: Grant; onChange: (g: Grant) => void; onGone: () => void }) {
  const { t, lang } = useI18n()
  const [refused, setRefused] = useState('')
  const writes = grant.scopes.includes('mcp:write')
  const dropWrite = () => api.setGrantWrite(grant.id, false).then(onChange, (err: ApiError) => setRefused(err.message))
  const revoke = () => api.revokeGrant(grant.id).then(onGone, (err: ApiError) => setRefused(err.message))
  return (
    <li className="grid gap-1.5 py-3 first:pt-0 last:pb-0">
      <div className="flex flex-wrap items-center justify-between gap-x-3 gap-y-1">
        <div className="min-w-0">
          <p className="truncate font-medium">{grant.client_name} <span className="font-normal text-soft">· {hostName(grant.client_host, t.mcp.thisDevice)}</span></p>
          <p className="text-sm text-soft">{t.mcp.connectedOn(shortDay(grant.created_at, lang))}, {grant.last_used_at ? t.mcp.lastUsed(shortDay(grant.last_used_at, lang)) : t.mcp.neverUsed}</p>
        </div>
        <div className="flex items-center gap-2">
          <span className="rounded-full bg-black/5 px-2.5 py-0.5 text-xs font-medium">{writes ? t.mcp.pillWrite : t.mcp.pillRead}</span>
          <DeleteButton aria-label={t.mcp.revoke(grant.client_name)} onConfirm={() => void revoke()} />
        </div>
      </div>
      {writes && (
        <label className="flex cursor-pointer items-center gap-2 text-sm">
          <input type="checkbox" checked onChange={() => void dropWrite()} className="accent-[#9fc02e]" aria-label={t.mcp.writeOff} />
          {t.mcp.writeToggle}
        </label>
      )}
      <Refused>{refused}</Refused>
    </li>
  )
}

/** /me: the address to paste into an AI app, and the apps already allowed in. Only when MCP is on for the team,
 *  so the grants are never asked for while it is off (they would answer 404). */
function McpCard() {
  const url = useSession().session?.mcp_url
  return url ? <McpCardBody url={url} /> : null
}

function McpCardBody({ url }: { url: string }) {
  const { t } = useI18n()
  const loaded = useLoad(api.listGrants, [])
  const [grants, setGrants] = useState<Grant[]>()
  useEffect(() => { if (loaded.data) setGrants(loaded.data.grants) }, [loaded.data])
  const copy = () => navigator.clipboard.writeText(url).then(() => toast.success(t.mcp.copied), () => toast.error(t.common.couldNotCopy))
  return (
    <section className="glass grid gap-3 p-5">
      <div>
        <h2 className="font-semibold">{t.mcp.cardTitle}</h2>
        <p className="text-sm text-soft">{t.mcp.cardLead}</p>
      </div>
      <div className="flex flex-wrap items-center gap-2">
        <code className="min-w-0 flex-1 break-all rounded-xl bg-black/5 px-3 py-2 font-mono text-sm" aria-label={t.mcp.urlLabel}>{url}</code>
        <button type="button" className="btn-quiet text-sm" onClick={copy}>{t.common.copy}</button>
      </div>
      <div className="border-t border-black/5 pt-3">
        <h3 className="mb-2 text-sm font-semibold">{t.mcp.connected}</h3>
        {loaded.error && !grants ? <Trouble onRetry={loaded.reload}>{loaded.error}</Trouble>
          : !grants ? null
          : grants.length === 0 ? <p className="text-sm text-soft">{t.mcp.none}</p>
          : (
            <ul className="divide-y divide-black/5">
              {grants.map((g) => (
                <GrantRow key={g.id} grant={g}
                  onChange={(next) => setGrants((all) => all?.map((x) => (x.id === next.id ? next : x)))}
                  onGone={() => setGrants((all) => all?.filter((x) => x.id !== g.id))} />
              ))}
            </ul>
          )}
      </div>
    </section>
  )
}

/** The summary email on /me: monthly (the default), weekly, or off. */
function WeeklyEmailCard() {
  const { t } = useI18n()
  const { session, setSession } = useSession()
  const [busy, setBusy] = useState(false)

  if (!session || !session.weekly_email_enabled) return null
  const choice = session.weekly_email ? session.digest_every : 'off'
  const options = [['month', t.account.summaryMonthly], ['week', t.account.summaryWeekly], ['off', t.account.summaryOff]] as const

  const pick = (next: 'month' | 'week' | 'off') => {
    if (busy || next === choice) return
    setBusy(true)
    ;(next === 'off' ? api.setWeeklyEmail(false) : api.setWeeklyEmail(true, next)).then(
      (fresh) => setSession(fresh),
      (err: ApiError) => toast.error(err.message),
    ).finally(() => setBusy(false))
  }

  return (
    <section className="glass flex flex-wrap items-center justify-between gap-4 p-5">
      <div className="min-w-0">
        <h2 className="font-semibold">{t.account.summaryEmail}</h2>
        <p className="text-sm text-soft">{session.digest_every === 'week' ? t.account.summaryWeekHint : t.account.summaryMonthHint}</p>
      </div>
      <div role="group" aria-label={t.account.summaryEmail} className="inline-flex shrink-0 items-center gap-1 rounded-full border border-edge bg-white/60 p-0.5 text-xs">
        {options.map(([value, label]) => (
          <button
            key={value}
            type="button"
            aria-pressed={choice === value}
            disabled={busy}
            onClick={() => pick(value)}
            className={cn(
              'cursor-pointer rounded-full px-3 py-1 font-medium transition-colors disabled:cursor-default',
              choice === value ? 'bg-ink text-white' : 'text-soft hover:text-ink',
            )}
          >
            {label}
          </button>
        ))}
      </div>
    </section>
  )
}

/** Self-serve account deletion on /me: collapsed by default. Confirmed with the current password, or by typing the
 *  address back for someone who came in with Google and has none. */
function DeleteAccountCard() {
  const { t } = useI18n()
  const { session } = useSession()
  const [open, setOpen] = useState(false)
  const [password, setPassword] = useState('')
  const [refused, setRefused] = useState('')
  const [busy, setBusy] = useState(false)

  if (!session || !session.weekly_email_enabled) return null
  const byEmail = !session.user.has_password

  const close = () => {
    setOpen(false)
    setPassword('')
    setRefused('')
  }

  const submit = (e: FormEvent) => {
    e.preventDefault()
    if (!password || busy) return
    setBusy(true)
    setRefused('')
    // Full page load on success so no documents, chat turns or cached state remain in memory.
    api.deleteAccount(byEmail ? { email: password } : { password }).then(
      () => window.location.assign('/'),
      (err: ApiError) => {
        setRefused(err.message)
        setBusy(false)
      },
    )
  }

  return (
    <section className="glass grid gap-3 p-5">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div className="min-w-0">
          <h2 className="font-semibold">{t.account.accountSection}</h2>
          <p className="truncate text-sm text-soft">{session.user.email}</p>
          <p className="text-sm text-soft">{withSupport(t.account.help)}</p>
        </div>
        {!open && (
          <button
            type="button"
            className="btn-quiet text-sm text-red-700 hover:border-red-200 hover:bg-red-50/80"
            onClick={() => setOpen(true)}
          >
            {t.account.closeAction}
          </button>
        )}
      </div>
      {open && (
        <Grow><form onSubmit={submit} className="grid gap-3 border-t border-black/5 pt-3">
          <p className="text-sm text-soft">
            {session.shared_team ? t.account.closeWarningUser : t.account.closeWarningTeam}
          </p>
          {byEmail ? (
            <input
              className="field" type="email" autoComplete="off" value={password} onChange={(e) => setPassword(e.target.value)}
              aria-label={t.account.closeEmail} placeholder={t.account.closeEmail}
            />
          ) : (
            <PasswordInput
              value={password}
              onChange={setPassword}
              strength={false}
              autoComplete="current-password"
              aria-label={t.account.closePassword}
              placeholder={t.account.closePassword}
              className="max-w-none"
            />
          )}
          <Refused>{refused}</Refused>
          <div className="flex flex-wrap items-center justify-end gap-2">
            <button type="button" className="btn-quiet text-sm" disabled={busy} onClick={close}>{t.common.cancel}</button>
            <button
              type="submit"
              disabled={!password || busy}
              className="inline-flex cursor-pointer items-center justify-center rounded-full bg-red-600 px-4 py-2 text-sm font-semibold text-white shadow-xs transition hover:bg-red-700 disabled:cursor-not-allowed disabled:opacity-50"
            >
              {busy ? t.account.closeBusy : t.account.closeConfirm}
            </button>
          </div>
        </form></Grow>
      )}
    </section>
  )
}

/** The same editor serves the first visit and the Who I am screen. Each company stays its own entry. */
export function WhoIAm({ firstVisit = false }: { firstVisit?: boolean }) {
  const { t } = useI18n()
  const navigate = useNavigate()
  const { session, setSession, signOut } = useSession()
  const { reload, refreshOverview } = useStore()
  const loaded = useLoad(api.identity, [])
  const [entries, setEntries] = useState<Entry[]>()
  const [refused, setRefused] = useState<ApiError>()
  const [unsaved, setUnsaved] = useState(false)
  const [conflicts, setConflicts] = useState(0)
  const [saving, setSaving] = useState(false)
  // How many times it was saved: the button's ring plays at each (`.confirm` in index.css).
  const [saves, setSaves] = useState(0)

  // eslint-disable-next-line react-hooks/exhaustive-deps -- the name only seeds a first visit; it is not watched
  useEffect(() => { if (loaded.data) setEntries(entriesOf(loaded.data.entities, session?.user.name)) }, [loaded.data])

  const edit = (key: string, change: Partial<Entry>) => setEntries((all) => all!.map((e) => (e.key === key ? { ...e, ...change } : e)))
  // Removing takes effect when the form is saved, like every other edit here. The delay lets the button finish.
  const remove = (key: string) => setTimeout(() => { setEntries((all) => all!.filter((e) => e.key !== key)); setUnsaved(true) }, 650)
  const done = () => setSession({ ...session!, user: { ...session!.user, first_visit_done: true } })

  const save = (e: FormEvent) => {
    e.preventDefault()
    if (saving) return
    setSaving(true)
    // "Owned by" names another entry: when that entry is renamed here, the link follows it.
    const renamed = new Map(entries!.filter((x) => x.was && x.was !== x.name.trim()).map((x) => [x.was, x.name.trim()]))
    const body = entries!.map((x): Me => ({
      kind: x.kind,
      name: x.name,
      // other names are sent as they came unless this field was edited
      aliases: x.other === x.aliases.join(', ') ? x.aliases : x.other.split(',').map((a) => a.trim()).filter(Boolean),
      identifiers: x.identifiers,
      owned_by: x.owned_by && (renamed.get(x.owned_by) ?? x.owned_by),
    }))
    api.saveIdentity(body).finally(() => setSaving(false)).then((saved) => {
      setSaves((n) => n + 1)
      void reload()
      refreshOverview()
      setRefused(undefined)
      setUnsaved(false)
      setConflicts(saved.conflicts ?? 0)
      setEntries(entriesOf(saved.entities))
      // At the first visit the next screen is the answer: a toast there would lie over the bubble that asks for a file.
      if (!firstVisit) toast.success(t.common.saved)
      done()
      if (firstVisit) navigate('/home')
    }, setRefused)
  }
  const skip = () => void api.firstVisitDone().then((s) => { setSession(s); navigate('/home') }, (err: ApiError) => toast.error(err.message))

  const companies = entries?.slice(1) ?? []
  const form = entries && (
    <form onSubmit={save} className="grid gap-4">
      <section className="glass grid gap-3 p-5">
        <h2 className="font-semibold">{t.account.you}</h2>
        <Row label={t.account.yourName}><input className="field" value={entries[0].name} onChange={(e) => edit(entries[0].key, { name: e.target.value })} placeholder={t.account.nameAs} /></Row>
      </section>

      {/* The first visit asks for two names and no more. Other names, numbers and more companies wait for Who I am.
          What is hidden is still sent as it came, so nothing saved before is lost; a company left without a name is
          not saved at all (the server drops it), so it needs no bin here. */}
      {companies.map((c, i) => (
        <section key={c.key} className="glass grid gap-3 p-5">
          <div className={cn('flex items-center justify-between gap-3', !firstVisit && '-my-1.5')}>
            <h2 className="font-semibold">{c.kind === 'person' ? t.account.another : companies.length > 1 ? t.account.companyN(i + 1) : t.account.yourCompany}</h2>
            {!firstVisit && <DeleteButton aria-label={t.account.remove(c.name)} onConfirm={() => remove(c.key)} />}
          </div>
          <Row label={t.account.name} hint={firstVisit ? t.account.later : undefined}><input className="field" value={c.name} onChange={(e) => edit(c.key, { name: e.target.value })} /></Row>
          {!firstVisit && <>
            <Row label={t.account.otherNames}><input className="field" value={c.other} onChange={(e) => edit(c.key, { other: e.target.value })} placeholder={t.account.commas} /></Row>
            <Row label={t.account.ids} hint={t.account.idsHint}>
              <textarea className="field min-h-[5.5rem] font-mono text-[13px]" rows={3} value={c.identifiers} onChange={(e) => edit(c.key, { identifiers: e.target.value })} placeholder={'vat: FR45987654321\nsiren: 987654321'} />
            </Row>
          </>}
        </section>
      ))}

      {refused && (
        <div role="alert" className="glass border-red-200 p-4 text-sm">
          <p className="font-medium text-red-700">{refused.message}</p>
          {refused.errors.length > 0 && <ul className="mt-2 grid list-disc gap-1 pl-5 text-soft">{refused.errors.map((line) => <li key={line}>{line}</li>)}</ul>}
        </div>
      )}
      {conflicts > 0 && (
        <p className="glass flex flex-wrap items-center justify-between gap-3 px-4 py-3 text-sm">
          <span className="text-soft">{t.account.stale(conflicts)}</span>
          <Link to="/corrections" className="btn-quiet text-sm">{t.account.look}</Link>
        </p>
      )}

      <div className="flex flex-wrap items-center gap-2">
        {!firstVisit && <button type="button" className="btn-quiet text-sm" onClick={() => setEntries((all) => [...all!, blank('company')])}><Plus className="size-4" />{companies.length ? t.account.addAnother : t.account.addOne}</button>}
        <span className="flex-1 text-right text-[13px] text-soft">{unsaved && t.account.removal}</span>
        {firstVisit && <button type="button" className="btn-quiet text-sm" onClick={skip}>{t.account.skip}</button>}
        <button key={saves} className={saves ? 'btn-lime confirm' : 'btn-lime'} aria-busy={saving}><span className="relative">{firstVisit ? t.account.continue : t.account.save}</span></button>
      </div>
    </form>
  )
  // Never an empty form over a profile that failed to load: saving it would wipe the profile.
  const body = loaded.error && !entries ? <Trouble onRetry={loaded.reload}>{loaded.error}</Trouble> : form

  const why = t.account.why
  if (!firstVisit)
    return (
      <div className="grid max-w-[44rem] gap-5">
        {/* On a phone the languages are here, by the title: a computer keeps them in the side bar. */}
        <Title aside={<LangSwitch className="sm:hidden" />}>{t.account.title}</Title>
        <p className="-mt-2 px-1 text-soft">{why}</p>
        {body}
        <PlanCard />
        <McpCard />
        <WeeklyEmailCard />
        <DeleteAccountCard />
        {/* Each is a thumb's height (44px) to press, and takes no more room in the line than its words. */}
        <p className="flex flex-wrap items-center gap-x-5 gap-y-2 px-1 text-sm text-soft">
          <Link to="/corrections" className="-my-3 inline-flex min-h-11 items-center underline underline-offset-2">{t.account.corrections}</Link>
          {session!.user.is_admin && (
            <a href="/admin/telemetry" className="-my-3 inline-flex min-h-11 items-center gap-1.5 sm:hidden">
              <span className="underline underline-offset-2">{t.nav.admin}</span>
              <span className={session!.telemetry_enabled ? 'inline-flex items-center gap-1 text-xs font-medium text-leaf' : 'inline-flex items-center gap-1 text-xs font-medium text-wait'}>
                <i className="size-2 rounded-full bg-current shadow-[0_0_8px_currentColor]" />
                {session!.telemetry_enabled ? t.nav.on : t.nav.off}
              </span>
            </a>
          )}
          <button type="button" className="-my-3 min-h-11 cursor-pointer underline underline-offset-2 sm:hidden" onClick={signOut}>{t.nav.signOut}</button>
        </p>
        <div className="grid justify-items-center gap-2">
          <LegalLinks />
          <Credit />
        </div>
      </div>
    )
  return (
    <div className="mx-auto grid min-h-dvh max-w-[40rem] content-center gap-5 p-4 py-10">
      <header className="px-1">
        {/* The first of three steps; Home takes the next two (first.tsx). */}
        <div className="mb-4 flex flex-wrap items-center justify-between gap-3"><Trail at={0} /><LangSwitch /></div>
        <h1 className="text-[2.2rem] font-light leading-tight tracking-tight">{t.account.first}</h1>
        <p className="mt-1.5 text-soft">{why}</p>
      </header>
      {body}
    </div>
  )
}
