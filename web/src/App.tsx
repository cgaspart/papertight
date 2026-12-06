import { createElement, lazy, Suspense, useEffect, useLayoutEffect, useRef, type ComponentProps, type ComponentType } from 'react'
import { Route, Routes, useLocation } from 'react-router'

import { newBuildWaiting } from './lib/api'
import { SessionProvider, useSession } from './session'

/** Lazy route component that can also be preloaded before initial mount so direct visits render synchronously without a
 *  blank Suspense frame after `#boot` lifts. */
// eslint-disable-next-line @typescript-eslint/no-explicit-any
function routeLazy<C extends ComponentType<any>>(load: () => Promise<{ default: C }>) {
  let resolved: C | null = null
  const Lazy = lazy(() => load().then((mod) => { resolved = mod.default; return mod }))
  const Component = (props: ComponentProps<C>) => (resolved ? createElement(resolved, props) : createElement(Lazy, props))
  const preload = () => (resolved ? Promise.resolve() : load().then((mod) => { resolved = mod.default }))
  return Object.assign(Component, { preload })
}

const AppShell = routeLazy(() => import('./AppShell'))
const SignIn = routeLazy(() => import('./screens/Account').then((m) => ({ default: m.SignIn })))
const OAuthConsent = routeLazy(() => import('./screens/Account').then((m) => ({ default: m.OAuthConsent })))
const SignUpPage = routeLazy(() => import('./screens/Account').then((m) => ({ default: m.SignUpPage })))
const Invite = routeLazy(() => import('./screens/Account').then((m) => ({ default: m.Invite })))
const Action = routeLazy(() => import('./screens/Action').then((m) => ({ default: m.Action })))
const Toaster = lazy(() => import('./components/ui/toast').then((m) => ({ default: m.Toaster })))

/** Preloads only the chunk for the initial URL before first render. */
export function preloadRoute(pathname: string): Promise<unknown> {
  if (pathname === '/sign-in') return SignIn.preload()
  if (pathname === '/sign-up') return SignUpPage.preload()
  if (pathname.startsWith('/invite/')) return Invite.preload()
  if (pathname.startsWith('/w/')) return Action.preload()
  return AppShell.preload()
}

/** Mounts toasts only once signed in, so signed-out visitors do not download sonner. */
function SignedInToaster() {
  const { session } = useSession()
  if (!session) return null
  return <Suspense fallback={null}><Toaster position="top-center" /></Suspense>
}

/** Resets the window scroll to the top whenever the visitor changes page (or jumps to a hash target if present). */
function ScrollToTop() {
  const { pathname, search, hash, key } = useLocation()
  const prev = useRef({ pathname, search, hash, key })
  useLayoutEffect(() => {
    const samePath = prev.current.pathname === pathname
    const sameHash = prev.current.hash === hash
    const sameKey = prev.current.key === key
    const searchChanged = prev.current.search !== search
    prev.current = { pathname, search, hash, key }
    if (samePath && sameHash && (sameKey || searchChanged)) return
    if (hash) {
      const target = document.getElementById(hash.slice(1))
      if (target) {
        target.scrollIntoView()
        return
      }
      if (samePath) return
    }
    window.scrollTo({ top: 0, left: 0, behavior: 'instant' })
  }, [pathname, search, hash, key])
  return null
}

/** After a deploy, an open tab is still the old app: the next change of page loads the new one (lib/api.ts says when). */
function NewBuild() {
  const { pathname } = useLocation()
  const moved = useRef(false)
  useEffect(() => {
    if (moved.current && newBuildWaiting()) location.reload()
    moved.current = true
  }, [pathname])
  return null
}

export default function App() {
  return (
    <SessionProvider>
      <ScrollToTop />
      <NewBuild />
      <Suspense fallback={null}>
        <Routes>
          <Route path="/invite/:token" element={<Invite />} />
          <Route path="/w/:token" element={<Action />} />
          <Route path="/sign-in" element={<SignIn />} />
          <Route path="/oauth/authorize" element={<OAuthConsent />} />
          <Route path="/sign-up" element={<SignUpPage />} />
          <Route path="*" element={<AppShell />} />
        </Routes>
      </Suspense>
      <SignedInToaster />
    </SessionProvider>
  )
}
