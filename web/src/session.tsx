// Who is signed in: kept apart from StoreProvider so public pages do not pull in the signed-in workspace store or toast
// library.
import { createContext, useContext, useEffect, useState, type ReactNode } from 'react'

import { api, onSignedOut, type Session } from './lib/api'

/** undefined while the first answer is on its way, null when nobody is signed in. */
type SessionStore = { session: Session | null | undefined; setSession: (session: Session | null) => void; signOut: () => void }
const SessionContext = createContext<SessionStore | null>(null)
export const useSession = () => useContext(SessionContext)!

export function SessionProvider({ children }: { children: ReactNode }) {
  // On "/", the server marks #root with data-anon="1" when no session cookie was sent, so the landing page mounts on
  // the very first render without waiting for a guaranteed-401 /api/session roundtrip.
  const serverAnon = typeof document !== 'undefined' && document.getElementById('root')?.dataset.anon === '1' && window.location.pathname === '/'
  const [session, setSession] = useState<Session | null | undefined>(() => (serverAnon ? null : undefined))
  useEffect(() => {
    onSignedOut(() => setSession(null))
    if (!serverAnon) api.session().then(setSession, () => setSession(null))
  }, [serverAnon])
  // A full page load, so nothing of this person's (the conversation, the list) is left in memory for the next.
  const signOut = () => void api.logout().catch(() => {}).then(() => window.location.assign('/sign-in'))
  return <SessionContext.Provider value={{ session, setSession, signOut }}>{children}</SessionContext.Provider>
}
