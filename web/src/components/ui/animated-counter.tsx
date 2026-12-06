// Smooth numeric counter using motion springs and honoring reduced-motion preferences.
import { animate, useReducedMotion } from 'motion/react'
import { useEffect, useRef, useState, type ComponentProps } from 'react'

import { cn } from '@/lib/utils'

export type Grouping = 'western' | 'indian'

export type AnimatedCounterProps = Omit<ComponentProps<'span'>, 'children'> & {
  value: number
  duration?: number
  decimals?: number
  prefix?: string
  suffix?: string
  separator?: string
  grouping?: Grouping
}

function groupDigits(whole: string, separator: string, grouping: Grouping): string {
  if (!separator) return whole
  const negative = whole.startsWith('-')
  const digits = negative ? whole.slice(1) : whole
  let out: string
  if (grouping === 'indian' && digits.length > 3) {
    const tail = digits.slice(-3)
    const head = digits.slice(0, -3).replace(/\B(?=(\d{2})+(?!\d))/g, separator)
    out = `${head}${separator}${tail}`
  } else {
    out = digits.replace(/\B(?=(\d{3})+(?!\d))/g, separator)
  }
  return negative ? `-${out}` : out
}

function formatNumber(n: number, decimals: number, separator: string, grouping: Grouping): string {
  const safe = Number.isFinite(n) ? n : 0
  const fixed = decimals > 0 ? safe.toFixed(decimals) : String(Math.round(safe))
  const [whole, frac] = fixed.split('.')
  const grouped = groupDigits(whole, separator, grouping)
  return frac !== undefined ? `${grouped}.${frac}` : grouped
}

export function AnimatedCounter({
  value,
  duration = 0.5,
  decimals = 0,
  prefix = '',
  suffix = '',
  separator = '',
  grouping = 'western',
  className,
  ...props
}: AnimatedCounterProps) {
  const reduced = useReducedMotion() ?? false
  const [shown, setShown] = useState(value)
  const prevRef = useRef(value)

  useEffect(() => {
    const from = prevRef.current
    prevRef.current = value
    if (reduced || duration <= 0 || from === value) {
      setShown(value)
      return
    }
    const controls = animate(from, value, {
      duration,
      ease: [0.22, 1, 0.36, 1],
      onUpdate: (latest) => setShown(latest),
    })
    return () => controls.stop()
  }, [value, duration, reduced])

  const formatted = formatNumber(reduced ? value : shown, decimals, separator, grouping)

  return (
    <span className={cn('inline-block tabular-nums', className)} {...props}>
      {prefix}
      {formatted}
      {suffix}
    </span>
  )
}

export default AnimatedCounter
