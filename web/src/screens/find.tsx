// Finding a document: one bar that takes the words and the period. The field searches as you type; "when" opens a
// year of months to pick from.
import { CalendarDays, ChevronLeft, ChevronRight, Search, X } from 'lucide-react'
import { type ReactNode, useEffect, useRef, useState } from 'react'

import { useI18n } from '@/lib/i18n'
import { cn } from '@/lib/utils'

import { Swap } from './parts'

/** Searches as you type, a moment after the last key; Enter searches at once. `value` is the search in force (the
 *  address bar's, on Documents): when it changes from outside, the field follows. With `slash`, pressing / anywhere
 *  on the screen brings the caret here. `aside` is one more control at the end of the bar (the period, on Documents). */
export function SearchField({ value, onSearch, label, slash = false, plain = false, autoFocus = false, maxLength = 255, aside, className }: {
  value: string; onSearch: (query: string) => void; label: string
  slash?: boolean; plain?: boolean; autoFocus?: boolean; maxLength?: number; aside?: ReactNode; className?: string
}) {
  const { t } = useI18n()
  const [text, setText] = useState(value)
  const [known, setKnown] = useState(value)
  if (value !== known) {
    setKnown(value)
    if (value !== text.trim()) setText(value) // cleared or restored from outside, not an echo of what was typed
  }
  const input = useRef<HTMLInputElement>(null)
  const pause = useRef<number | undefined>(undefined)
  const search = (query: string) => {
    clearTimeout(pause.current)
    if (query.trim() !== value) onSearch(query.trim())
  }
  const type = (next: string) => {
    setText(next)
    clearTimeout(pause.current)
    pause.current = window.setTimeout(() => search(next), 250)
  }
  useEffect(() => () => clearTimeout(pause.current), [])
  useEffect(() => {
    if (!slash) return
    const key = (e: KeyboardEvent) => {
      const typing = e.target instanceof HTMLElement && e.target.closest('input, textarea, select, [contenteditable]')
      if (e.key !== '/' || e.metaKey || e.ctrlKey || e.altKey || typing) return
      e.preventDefault()
      input.current?.focus()
    }
    window.addEventListener('keydown', key)
    return () => window.removeEventListener('keydown', key)
  }, [slash])

  return (
    <form
      role="search"
      onSubmit={(e) => { e.preventDefault(); search(text) }}
      className={cn(
        'relative flex h-12 items-center !rounded-full focus-within:border-sky focus-within:shadow-[0_0_0_3px_rgb(96_165_250/0.25)]',
        plain ? 'border border-ink/10 bg-white/80' : 'glass',
        aside && 'z-20', // what it opens lies over the rest of the screen
        className,
      )}
    >
      <Search aria-hidden className="pointer-events-none absolute left-4 top-1/2 size-[18px] -translate-y-1/2 text-soft" strokeWidth={1.8} />
      <input
        ref={input}
        type="search"
        name="q"
        value={text}
        maxLength={maxLength}
        autoFocus={autoFocus}
        enterKeyHint="search"
        aria-label={label}
        placeholder={label}
        onChange={(e) => type(e.target.value)}
        className="h-full w-0 min-w-0 flex-1 rounded-full bg-transparent pl-11 pr-2 text-base outline-none placeholder:text-soft/80 [&::-webkit-search-cancel-button]:hidden"
      />
      {/* The key that brings the caret here gives way to the cross that empties the field, in the same spot. */}
      <Swap id={text ? 'clear' : 'slash'} className="shrink-0">
        {text ? (
          <button
            type="button"
            aria-label={t.docs.clearSearch}
            className="mr-1 grid size-10 cursor-pointer place-items-center rounded-full text-soft hover:bg-white/80 hover:text-ink"
            onClick={() => { setText(''); search(''); input.current?.focus() }}
          >
            <X className="size-4" strokeWidth={2} />
          </button>
        ) : slash && (
          <kbd aria-hidden className="pointer-events-none mr-3 hidden rounded-md border border-ink/10 bg-white/70 px-1.5 font-sans text-xs text-soft sm:block">/</kbd>
        )}
      </Swap>
      {aside}
    </form>
  )
}

/** A passage a search found, with the words that were searched for marked in it. */
export function Marked({ text, words }: { text: string; words: string }) {
  const tokens = words.split(/[^\p{L}\p{N}]+/u).filter((w) => w.length > 1)
  if (!tokens.length) return <>{text}</>
  const found = new RegExp(`(${tokens.map((w) => w.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')).join('|')})`, 'giu')
  return <>{text.split(found).map((part, i) => (i % 2 ? <mark key={i} className="rounded bg-sky/35 px-0.5 text-ink">{part}</mark> : part))}</>
}

type Period = { year: number; month: number; count: number }

/** When: the period the list is held to, said on a button at the end of the search bar. It opens one year at a time,
 *  twelve months filled as high as what each holds, so the busy months show before anything is picked. A month, the
 *  whole year or "any time" is one press, and the press closes it. The counts are those of the search and the folder
 *  in force; only years that hold something are stepped through. */
export function When({ periods, year, month, onPick }: {
  periods: Period[]; year: string; month: string; onPick: (year: string, month: string) => void
}) {
  const { lang, t } = useI18n()
  const [open, setOpen] = useState(false)
  const [turnedTo, setTurnedTo] = useState(0)
  const box = useRef<HTMLSpanElement>(null)
  const trigger = useRef<HTMLButtonElement>(null)
  useEffect(() => {
    if (!open) return
    const sheet = box.current?.querySelector('[role=dialog]')
    ;(sheet?.querySelector<HTMLElement>('[aria-pressed=true]') ?? sheet?.querySelector<HTMLElement>('[data-month]:enabled'))?.focus()
    const away = (e: PointerEvent) => { if (!box.current?.contains(e.target as Node)) setOpen(false) }
    const key = (e: KeyboardEvent) => {
      if (e.key !== 'Escape') return
      setOpen(false)
      trigger.current?.focus()
    }
    document.addEventListener('pointerdown', away)
    document.addEventListener('keydown', key)
    return () => { document.removeEventListener('pointerdown', away); document.removeEventListener('keydown', key) }
  }, [open])

  const perYear = new Map<number, number>()
  for (const period of periods) perYear.set(period.year, (perYear.get(period.year) ?? 0) + period.count)
  if (year && !perYear.has(Number(year))) perYear.set(Number(year), 0)
  const years = [...perYear.keys()].sort((a, b) => a - b)
  if (!years.length) return null
  // The year on show: the one turned to, else the one picked, else the latest that holds anything.
  const shown = years.includes(turnedTo) ? turnedTo : Number(year) || years.at(-1)!
  const earlier = years[years.indexOf(shown) - 1]
  const later = years[years.indexOf(shown) + 1]
  const counts = Array.from({ length: 12 }, (_, i) => periods.find((p) => p.year === shown && p.month === i + 1)?.count ?? 0)
  const most = Math.max(...counts, 1)
  const name = (style: 'short' | 'long', withYear: boolean, y: number, m: number) =>
    new Intl.DateTimeFormat(lang, { month: style, year: withYear ? 'numeric' : undefined, timeZone: 'UTC' }).format(Date.UTC(y, m))
  const pick = (y: string, m: string) => {
    onPick(y, m)
    setOpen(false)
    trigger.current?.focus()
  }
  const step = 'grid size-10 cursor-pointer place-items-center rounded-full text-soft hover:bg-sky/15 hover:text-ink disabled:cursor-default disabled:opacity-30 disabled:hover:bg-transparent'

  return (
    <span ref={box} className="flex shrink-0 items-center">
      <span aria-hidden className="h-6 w-px bg-ink/10" />
      <button
        ref={trigger}
        type="button"
        aria-haspopup="dialog"
        aria-expanded={open}
        onClick={() => { setTurnedTo(Number(year) || years.at(-1)!); setOpen(!open) }}
        className={cn(
          'mx-1 flex h-10 cursor-pointer items-center gap-1.5 whitespace-nowrap rounded-full px-3 text-sm',
          year ? 'bg-sky/25 font-semibold text-ink shadow-[inset_0_1px_0_white]' : 'text-soft hover:bg-white/80 hover:text-ink',
        )}
      >
        <CalendarDays aria-hidden className="size-4" strokeWidth={1.8} />
        {!year ? <span className="max-sm:sr-only">{t.docs.anyTime}</span>
          : !month ? year
          : <><span className="sm:hidden">{name('short', true, Number(year), Number(month) - 1)}</span>
            <span className="max-sm:hidden">{name('long', true, Number(year), Number(month) - 1)}</span></>}
      </button>

      {open && (
        <div role="dialog" aria-label={t.docs.when}
          className="wipe absolute right-0 top-full mt-2 w-[min(21rem,100%)] rounded-3xl border border-ink/5 bg-white p-3 shadow-[0_24px_50px_-22px_rgb(0_20_60/0.5)]">
          <div className="flex h-10 items-center justify-between">
            {years.length > 1 && <button type="button" className={step} aria-label={t.docs.earlierYear} disabled={!earlier} onClick={() => setTurnedTo(earlier)}>
              <ChevronLeft className="size-4" strokeWidth={2} />
            </button>}
            <strong aria-live="polite" className="flex-1 text-center text-base tabular-nums">{shown}</strong>
            {years.length > 1 && <button type="button" className={step} aria-label={t.docs.laterYear} disabled={!later} onClick={() => setTurnedTo(later)}>
              <ChevronRight className="size-4" strokeWidth={2} />
            </button>}
          </div>

          <div role="group" aria-label={`${t.docs.month}, ${shown}`} className="mt-2 grid grid-cols-4 gap-1.5">
            {counts.map((count, i) => {
              const on = String(shown) === year && String(i + 1) === month
              const said = `${name('long', true, shown, i)}, ${t.docs.files(count)}`
              return (
                <button
                  key={i}
                  type="button"
                  data-month
                  aria-pressed={on}
                  aria-label={said}
                  disabled={!count && !on}
                  // Pressing the month in force lets it go, back to its whole year.
                  onClick={() => pick(String(shown), on ? '' : String(i + 1))}
                  className={cn(
                    'relative grid h-14 cursor-pointer content-center overflow-hidden rounded-2xl border text-center leading-tight disabled:cursor-default',
                    on ? 'border-sky bg-sky/30 font-semibold shadow-[inset_0_1px_0_white]'
                      : count ? 'border-sky/30 bg-white hover:border-sky' : 'border-transparent text-soft/55',
                  )}
                >
                  {!on && <i aria-hidden className="absolute inset-x-0 bottom-0 bg-gradient-to-t from-sky/40 to-sky/15 transition-[height] duration-300 motion-reduce:transition-none"
                    style={{ height: count ? `${Math.max(12, (count / most) * 100)}%` : 0 }} />}
                  <span className="relative text-sm">{name('short', false, shown, i)}</span>
                  {count > 0 && <span className={cn('relative text-xs tabular-nums', on ? 'font-normal text-ink/70' : 'text-soft')}>{count}</span>}
                </button>
              )
            })}
          </div>

          <div className="mt-2 flex gap-1.5">
            <button type="button" aria-pressed={String(shown) === year && !month} onClick={() => pick(String(shown), '')}
              className={cn('flex h-10 min-w-0 flex-1 cursor-pointer items-center justify-between gap-2 rounded-full border px-4 text-sm',
                String(shown) === year && !month ? 'border-sky bg-sky/30 font-semibold shadow-[inset_0_1px_0_white]' : 'border-ink/10 hover:border-sky')}>
              <span className="truncate">{t.docs.allOf(shown)}</span>
              <span className="text-xs font-normal tabular-nums text-soft">{perYear.get(shown)}</span>
            </button>
            {year && <button type="button" onClick={() => pick('', '')}
              className="h-10 shrink-0 cursor-pointer rounded-full border border-ink/10 px-4 text-sm hover:border-sky">{t.docs.anyTime}</button>}
          </div>
        </div>
      )}
    </span>
  )
}
