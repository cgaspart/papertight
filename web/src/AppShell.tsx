// Everything behind the sign-in: loaded lazily as its own route tree so visitors on public pages do not download the
// workspace shell, store, GooeyNav, PromptBox, or document screens.
import { FolderOpen, Gauge, Home as HomeIcon, IdCard, LogOut, Menu, MessageCircle, Users } from 'lucide-react'
import { lazy, Suspense, useEffect, useLayoutEffect, useState, ViewTransition } from 'react'
import { Link, Navigate, Outlet, Route, Routes, useLocation } from 'react-router'

import { UsageMeter } from './components/Plan'
import { GooeyNav } from './components/ui/gooey-nav'
import { LangSwitch, useI18n } from './lib/i18n'
import { cn } from './lib/utils'
import { firstName } from './lib/words'
import { Logo } from './screens/chrome'
import { Uploads } from './screens/uploads'
import { StoreProvider, useSession } from './store'

const WhoIAm = lazy(() => import('./screens/Account').then((m) => ({ default: m.WhoIAm })))
const Home = lazy(() => import('./screens/Home').then((m) => ({ default: m.Home })))
const Documents = lazy(() => import('./screens/Archive').then((m) => ({ default: m.Documents })))
const DocumentView = lazy(() => import('./screens/Documents').then((m) => ({ default: m.DocumentView })))
const Chat = lazy(() => import('./screens/Chat').then((m) => ({ default: m.Chat })))
const People = lazy(() => import('./screens/People').then((m) => ({ default: m.People })))
const EntityView = lazy(() => import('./screens/People').then((m) => ({ default: m.EntityView })))
const Corrections = lazy(() => import('./screens/Corrections').then((m) => ({ default: m.Corrections })))

// `under` lists the paths of screens that have no entry of their own and count as part of this one.
const NAV = [
  { href: '/home', icon: <HomeIcon />, under: [] },
  { href: '/documents', icon: <FolderOpen />, under: [] },
  { href: '/chat', icon: <MessageCircle />, under: ['/corrections'] },
  { href: '/people', icon: <Users />, under: ['/entities'] },
  { href: '/me', icon: <IdCard />, under: [] },
] as const
// On a computer, Who I am is the card with your name at the bottom of the side bar.
const SIDE_NAV = NAV.filter((n) => n.href !== '/me')
// One line of the side bar: its icon stands at the same place whether the bar is open or folded down to its icons,
// so nothing jumps under the pointer and the name beside it is simply cut off.
const SIDE_ITEM = 'relative flex h-10 cursor-pointer items-center gap-3 overflow-hidden whitespace-nowrap rounded-full px-[13px] text-[15px] transition-colors'
const SIDE_ICON = 'relative shrink-0 [&>svg]:size-[18px] [&>svg]:stroke-[1.8]'

// The parts of the app already shown since it was opened ("documents", "people"...).
const shown = new Set<string>()

/** One screen of the app. The first time a part of the app is shown, its parts arrive one after another for two
 *  seconds, those that come late with their data too (`.screen[data-arriving]` in index.css). After that a part that
 *  appears, like the results of a search, is simply there. Coming back to a part already seen, nothing performs
 *  again: what is done twenty times a day gets the quick fade between screens and no more. */
function Screen() {
  const part = useLocation().pathname.split('/')[1]
  const [arriving, setArriving] = useState(() => !shown.has(part))
  useEffect(() => {
    shown.add(part)
    const timer = setTimeout(() => setArriving(false), 2000)
    return () => clearTimeout(timer)
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [])
  return <div className="screen" data-arriving={arriving || undefined}><Suspense fallback={null}><Outlet /></Suspense></div>
}

function Shell() {
  const { session, signOut } = useSession()
  const { t } = useI18n()
  const { pathname } = useLocation()
  const { user } = session!
  const called = firstName(user.name)
  // The side bar folds down to its icons, and this computer remembers how it was left.
  const [folded, setFolded] = useState(() => { try { return localStorage.getItem('papertight.side') === 'folded' } catch { return false } })
  const fold = () => {
    setFolded(!folded)
    try { localStorage.setItem('papertight.side', folded ? 'open' : 'folded') } catch { /* a private window: it is forgotten */ }
  }
  // The app has its own sky and its three colours (`html.app` in index.css); the pages outside keep theirs.
  useLayoutEffect(() => {
    document.documentElement.classList.add('app')
    return () => document.documentElement.classList.remove('app')
  }, [])
  const labels = [
    [t.nav.home, t.nav.homeShort],
    [t.nav.documents, t.nav.documentsShort],
    [t.nav.chat, t.nav.chatShort],
    [t.nav.people, t.nav.peopleShort],
    [t.nav.me, t.nav.meShort],
  ]
  if (!user.first_visit_done) return <Navigate to="/welcome" replace />
  const onMe = pathname.startsWith('/me')
  const active = Math.max(0, NAV.findLastIndex((n) => [n.href, ...n.under].some((p) => pathname.startsWith(p))))
  return (
    <div className="mx-auto flex min-h-dvh max-w-[105rem] gap-5 p-4 pb-24 sm:p-5">
      {/* For the keyboard, the first stop: past the side bar, to the screen itself. It shows only while it has the focus. */}
      <a href="#main" className="btn-quiet fixed left-4 top-4 z-50 -translate-y-[200%] bg-white text-sm focus:translate-y-0"
        onClick={(e) => { e.preventDefault(); document.getElementById('main')?.focus() }}>{t.nav.skip}</a>
      <aside className={cn('glass sky rise sticky top-5 hidden h-[calc(100dvh-2.5rem)] shrink-0 flex-col overflow-hidden p-4 transition-[width] duration-300 ease-out sm:flex', folded ? 'w-[4.75rem]' : 'w-56')}>
        {/* The burger folds the bar down to its icons and back. It does not move, so it can be pressed twice in a row. */}
        <div className="flex items-center gap-1.5">
          <button type="button" aria-expanded={!folded} aria-label={folded ? t.nav.unfold : t.nav.fold} title={folded ? t.nav.unfold : t.nav.fold} onClick={fold}
            className={cn(SIDE_ITEM, 'w-11 shrink-0 hover:bg-white/55')}>
            <Menu aria-hidden className="size-[18px]" strokeWidth={1.8} />
          </button>
          <Link to="/home" tabIndex={folded ? -1 : undefined} aria-hidden={folded || undefined}
            className={cn('flex items-center gap-2 text-xl font-medium tracking-wide transition-opacity duration-200', folded && 'pointer-events-none opacity-0')}><Logo className="size-7" />papertight</Link>
        </div>
        {/* Where you are is the lime pill: one pill, slid to the link you press by a CSS transform in 200ms, so it
            keeps its pace while the next screen is put together. A link and the gap under it are 2.75rem. Each link
            has its sign, which is all that is left of it when the bar is folded. */}
        <nav className="relative mt-5 grid gap-1">
          {active < SIDE_NAV.length && (
            <span aria-hidden className="absolute inset-x-0 top-0 h-10 rounded-full bg-lime shadow-[inset_0_1px_0_var(--color-edge),0_8px_16px_-10px_rgb(170_205_60/0.9)] transition-transform duration-200 ease-out"
              style={{ transform: `translateY(${active * 2.75}rem)` }} />
          )}
          {SIDE_NAV.map(({ href, icon }, i) => (
            <Link key={href} to={href} aria-current={active === i ? 'page' : undefined} title={folded ? labels[i][0] : undefined}
              className={cn(SIDE_ITEM, active === i ? 'font-medium' : 'text-ink/80 hover:bg-white/55 hover:text-ink')}>
              <span className={SIDE_ICON}>{icon}</span>
              <span className={cn('relative transition-opacity duration-200', folded && 'opacity-0')}>{labels[i][0]}</span>
            </Link>
          ))}
        </nav>
        <div className="mt-auto grid grid-cols-1 gap-2">
          {/* This month's documents and questions against the plan, and the way up: it leads to the plan card. */}
          <UsageMeter folded={folded} />
          {/* The owner's unified admin console (telemetry + GPU): a guest never gets this link. Folded, a dot on its
              sign says whether telemetry is on. */}
          {user.is_admin && (
            <a href="/admin/telemetry" title={folded ? t.nav.admin : undefined} className={cn(SIDE_ITEM, 'text-sm text-soft hover:bg-white/55 hover:text-ink')}>
              <span className={SIDE_ICON}>
                <Gauge aria-hidden />
                {folded && <i className={cn('absolute -right-1 -top-1 size-2 rounded-full', session!.telemetry_enabled ? 'bg-leaf' : 'bg-wait')} />}
              </span>
              <span className={cn('flex flex-1 items-center justify-between gap-2 transition-opacity duration-200', folded && 'opacity-0')}>
                {t.nav.admin}
                <span className={cn('inline-flex items-center gap-1.5 text-xs font-medium', session!.telemetry_enabled ? 'text-leaf' : 'text-wait')}>
                  <i className="size-2 rounded-full bg-current shadow-[0_0_8px_currentColor]" />
                  {session!.telemetry_enabled ? t.nav.on : t.nav.off}
                </span>
              </span>
            </a>
          )}
          {/* Folded, the languages keep their place out of sight, so what is under them does not move. */}
          <LangSwitch className={cn('mx-2 w-fit', folded && 'invisible')} />
          {/* Who I am lives here on a computer, on the card with your name; the phone's bar keeps its own tab. Folded,
              the card is your initial, with the way out under it. */}
          {folded ? (
            <div className="grid justify-items-center gap-1">
              <Link to="/me" aria-current={onMe ? 'page' : undefined} aria-label={`${called}, ${t.nav.me}`} title={`${called}, ${t.nav.me}`}
                className={cn('grid size-11 place-items-center rounded-2xl border transition-colors', onMe ? 'border-sky/50 bg-white' : 'border-edge bg-white/55 hover:bg-white/80')}>
                <span className="grid size-7 place-items-center rounded-full border border-edge bg-sky/25 text-sm font-semibold shadow-[inset_0_1px_0_white]">{called[0]}</span>
              </Link>
              <button type="button" aria-label={t.nav.signOut} title={t.nav.signOut} onClick={signOut} className={cn(SIDE_ITEM, 'w-11 text-soft hover:bg-white/55 hover:text-ink')}>
                <LogOut aria-hidden className="size-[18px]" strokeWidth={1.8} />
              </button>
            </div>
          ) : (
            <div className={`grid grid-cols-[auto_minmax(0,1fr)] items-center gap-x-2.5 rounded-2xl border p-2 transition-colors ${onMe ? 'border-sky/50 bg-white' : 'border-edge bg-white/55 hover:bg-white/80'}`}>
              <Link to="/me" aria-current={onMe ? 'page' : undefined} className="col-span-2 grid grid-cols-subgrid items-center">
                <span className="row-span-2 grid size-7 place-items-center rounded-full border border-edge bg-sky/25 text-sm font-semibold shadow-[inset_0_1px_0_white]">{called[0]}</span>
                <span className="truncate font-medium">{called}</span>
                <span className="truncate text-[13px] text-soft">{t.nav.me}</span>
              </Link>
              <button type="button" className="col-start-2 w-fit cursor-pointer whitespace-nowrap text-[13px] text-soft underline underline-offset-2" onClick={signOut}>{t.nav.signOut}</button>
            </div>
          )}
        </div>
      </aside>

      {/* On a phone the languages are on Who I am (the Me tab), so every screen starts with its own title. */}
      <main id="main" tabIndex={-1} className="min-w-0 flex-1 py-1 outline-none sm:py-3">
        {/* From one screen to the next: the one you leave fades away, and the next one's parts arrive one after
            another (`.screen` in index.css). The side bar stays where it is. */}
        <ViewTransition key={pathname} default="none" enter="screen-in" exit="screen-out">
          <Screen />
        </ViewTransition>
      </main>
      <Uploads />

      {/* The phone's bar. What scrolls behind it fades out first, so the bar never sits on half-hidden text. */}
      <div aria-hidden className="pointer-events-none fixed inset-x-0 bottom-0 z-10 h-28 bg-linear-to-t from-[#deeeff] from-60% to-transparent sm:hidden" />
      <GooeyNav
        className="fixed inset-x-3 bottom-3 z-20 mx-auto max-w-md drop-shadow-[0_10px_14px_rgb(0_20_60/0.22)] sm:hidden"
        size="tab"
        activeColor="#dcf26c"
        activeLabelColor="#1e293b"
        items={NAV.map(({ href, icon }, i) => ({ label: labels[i][1], href, icon }))}
        value={active}
      />
    </div>
  )
}

function NotHere() {
  const { t } = useI18n()
  return <p className="glass p-6 text-soft">{t.missing.body} <Link className="underline" to="/home">{t.missing.back}</Link></p>
}

export default function AppShell() {
  const { session } = useSession()
  const { pathname, search, hash } = useLocation()
  if (session === undefined) return null
  if (!session) return <Navigate to="/sign-in" replace state={{ from: pathname + search + hash }} />
  // Coming in from the sign-in card, the app fades in. Going from screen to screen inside it is the shell's doing.
  return (
    <StoreProvider key={session.user.id}>
      <ViewTransition default="none" enter="page-in">
        <Routes>
          <Route path="/welcome" element={<Suspense fallback={null}><WhoIAm firstVisit /></Suspense>} />
          <Route element={<Shell />}>
            <Route path="/home" element={<Home />} />
            <Route path="/documents" element={<Documents />} />
            <Route path="/documents/:id" element={<DocumentView />} />
            <Route path="/chat" element={<Chat />} />
            <Route path="/people" element={<People />} />
            <Route path="/entities/:id" element={<EntityView />} />
            <Route path="/account" element={<Navigate to={`/me${search}`} replace />} />
            <Route path="/me" element={<WhoIAm />} />
            <Route path="/corrections" element={<Corrections />} />
            <Route path="*" element={<NotHere />} />
          </Route>
        </Routes>
      </ViewTransition>
    </StoreProvider>
  )
}
