// The visitor's language. English unless they chose French, or their browser asks for it first.
export type Lang = 'en' | 'fr'

const KEY = 'papertight.lang'

function stored(): Lang | null {
  try {
    const value = localStorage.getItem(KEY)
    return value === 'en' || value === 'fr' ? value : null
  } catch {
    return null // private mode
  }
}

/** A shared `?lang=fr` wins, then the last choice, then the browser. English while prerendering (no browser). */
export function detectLang(): Lang {
  if (typeof window === 'undefined') return 'en'
  const fromUrl = new URLSearchParams(location.search).get('lang')
  if (fromUrl === 'en' || fromUrl === 'fr') return fromUrl
  return stored() ?? (navigator.language?.toLowerCase().startsWith('fr') ? 'fr' : 'en')
}

let current: Lang = detectLang()

// Without a cookie the server keeps the account's default 'en' and its emails go out in English (classeur/app.py,
// session). Written once, before the first request; a later EN/FR click replaces it.
if (typeof document !== 'undefined' && !/(^|; )papertight_lang=/.test(document.cookie)) {
  document.cookie = `papertight_lang=${current}; path=/; max-age=31536000; samesite=lax`
}

/** For code that throws a sentence outside a component, such as a failed request. */
export const getLang = () => current

export function setLangCurrent(lang: Lang) {
  current = lang
  // For the server, so the next visit's first page is already in this language (classeur/app.py, _lang).
  document.cookie = `papertight_lang=${lang}; path=/; max-age=31536000; samesite=lax`
  try {
    localStorage.setItem(KEY, lang)
  } catch {
    // the choice still holds for this visit
  }
}
