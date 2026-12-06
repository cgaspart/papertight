import type { ReactNode } from 'react'
import { SUPPORT } from '@/content/public'

/** Turns a configured support email address inside a translated sentence into a mailto link. */
export function withSupport(text: string, className = 'underline underline-offset-2'): ReactNode {
  if (!SUPPORT) return text
  const [before, after] = text.split(SUPPORT)
  if (after === undefined) return text
  return <>{before}<a href={`mailto:${SUPPORT}`} className={className}>{SUPPORT}</a>{after}</>
}
