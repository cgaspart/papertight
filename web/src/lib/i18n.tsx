import { createContext, useContext, useLayoutEffect, useState, type ReactNode } from 'react'

import type { Copy } from './copy-en'
import { getLang, setLangCurrent, type Lang } from './lang'
import { cn } from './utils'

type I18n = { lang: Lang; setLang: (lang: Lang) => void; t: Copy }
const Ctx = createContext<I18n | null>(null)

const loaded: Partial<Record<Lang, Copy>> = {}
let activeCopy: Copy | null = null

export async function loadCopy(lang: Lang): Promise<Copy> {
  if (!loaded[lang]) {
    loaded[lang] = lang === 'fr' ? (await import('./copy-fr')).fr : (await import('./copy-en')).en
  }
  activeCopy = loaded[lang]!
  return activeCopy
}

/** Active language copy for imperative callers outside React (api.ts, store.tsx). */
export function getCopy(lang: Lang = getLang()): Copy {
  return loaded[lang] ?? activeCopy!
}

function remember(lang: Lang) {
  const url = new URL(location.href)
  if (!url.searchParams.has('lang')) return
  url.searchParams.set('lang', lang)
  history.replaceState(null, '', `${url.pathname}${url.search}${url.hash}`)
}

/** `lang` and `initialCopy` are passed when prerendering or after `loadCopy` resolves in main.tsx. */
export function LangProvider({ lang: fixed, initialCopy, children }: { lang?: Lang; initialCopy?: Copy; children: ReactNode }) {
  const initialLang = fixed ?? getLang()
  if (initialCopy) {
    loaded[initialLang] = initialCopy
    activeCopy = initialCopy
  }
  const [state, setState] = useState<{ lang: Lang; t: Copy }>(() => ({
    lang: initialLang,
    t: initialCopy ?? getCopy(initialLang),
  }))
  const setLang = (next: Lang) => {
    setLangCurrent(next)
    remember(next)
    const cached = loaded[next]
    if (cached) {
      activeCopy = cached
      setState({ lang: next, t: cached })
      return
    }
    void loadCopy(next).then((t) => setState({ lang: next, t }))
  }
  // Each page sets its own title and description (usePageMeta).
  useLayoutEffect(() => { document.documentElement.lang = state.lang }, [state.lang])
  return <Ctx.Provider value={{ lang: state.lang, setLang, t: state.t }}>{children}</Ctx.Provider>
}

export function useI18n() {
  const value = useContext(Ctx)
  if (!value) throw new Error('useI18n outside LangProvider')
  return value
}

/** EN | FR. The choice is kept for the next visit. */
export function LangSwitch({ className }: { className?: string }) {
  const { lang, setLang, t } = useI18n()
  return (
    <div role="group" aria-label={t.lang.label} className={cn('relative flex rounded-full border border-edge bg-white/70 p-0.5 text-[13px] font-medium backdrop-blur-md', className)}>
      {(['en', 'fr'] as const).map((code) => (
        <button
          key={code}
          type="button"
          aria-pressed={lang === code}
          onClick={() => setLang(code)}
          className={cn('cursor-pointer rounded-full px-2.5 py-1 pointer-coarse:px-3.5 pointer-coarse:py-2', lang === code ? 'bg-lime text-ink' : 'text-soft')}
        >
          {code.toUpperCase()}
        </button>
      ))}
    </div>
  )
}
