// Live progress indicator for document reading and chat tool execution.
import { CheckCircle2, CircleAlert, Loader2, PenLine, Search, Sparkles } from 'lucide-react'
import { useEffect, useState, type ComponentProps, type ReactNode } from 'react'

import { useI18n } from '@/lib/i18n'
import { cn } from '@/lib/utils'

export type AiStatusState = 'thinking' | 'researching' | 'analyzing' | 'writing' | 'done' | 'error'

export type AiStatusStateConfig = {
  label?: string | ((elapsed: string | undefined) => string)
  icon?: ReactNode
  active?: boolean
}

export type AiStatusIconProps = {
  state: AiStatusState | (string & {})
}

export type AiStatusProps = Omit<ComponentProps<'div'>, 'children'> & {
  state?: AiStatusState | (string & {})
  states?: Record<string, AiStatusStateConfig>
  label?: string
  icon?: ReactNode
  detail?: string
  timer?: boolean
  elapsed?: number
  shimmer?: boolean
}

function formatElapsed(seconds: number): string {
  const whole = Math.max(0, Math.floor(seconds))
  if (whole < 60) return `${whole}s`
  const mins = Math.floor(whole / 60)
  const rem = whole % 60
  return `${mins}m ${rem}s`
}

export function AiStatusIcon({ state }: AiStatusIconProps) {
  switch (state) {
    case 'done':
      return <CheckCircle2 aria-hidden className="size-4 text-leaf" strokeWidth={2.2} />
    case 'error':
      return <CircleAlert aria-hidden className="size-4 text-red-600" strokeWidth={2.2} />
    case 'researching':
      return <Search aria-hidden className="size-4 motion-safe:animate-pulse text-sky" strokeWidth={2} />
    case 'writing':
      return <PenLine aria-hidden className="size-4 motion-safe:animate-pulse text-sky" strokeWidth={2} />
    case 'analyzing':
      return <Sparkles aria-hidden className="size-4 motion-safe:animate-pulse text-sky" strokeWidth={2} />
    default:
      return <Loader2 aria-hidden className="size-4 motion-safe:animate-spin text-sky" strokeWidth={2.2} />
  }
}

export function AiStatus({
  state = 'thinking',
  states,
  label,
  icon,
  detail,
  timer = true,
  elapsed,
  shimmer,
  className,
  ...props
}: AiStatusProps) {
  const { t } = useI18n()
  const [delta, setDelta] = useState(0)
  const [baseElapsed, setBaseElapsed] = useState(elapsed)
  if (elapsed !== baseElapsed) {
    setBaseElapsed(elapsed)
    setDelta(0)
  }

  const defaults: Record<AiStatusState, AiStatusStateConfig> = {
    thinking: { label: t.ai.thinking, active: true },
    researching: { label: t.ai.researching, active: true },
    analyzing: { label: t.ai.analyzing, active: true },
    writing: { label: t.ai.writing, active: true },
    done: { label: (s) => (s ? t.ai.worked(s) : t.ai.done), active: false },
    error: { label: (s) => (s ? t.ai.failedAfter(s) : t.ai.failed), active: false },
  }

  const base = state in defaults ? defaults[state as AiStatusState] : undefined
  const config: AiStatusStateConfig = { ...base, ...states?.[state] }
  const isActive = config.active ?? (state !== 'done' && state !== 'error')

  useEffect(() => {
    if (!timer || !isActive) return
    const id = window.setInterval(() => setDelta((prev) => prev + 1), 1000)
    return () => window.clearInterval(id)
  }, [timer, isActive])

  const ticks = (elapsed ?? 0) + delta

  const elapsedStr = timer && ticks > 0 ? formatElapsed(ticks) : undefined
  const resolvedLabel = label ?? (typeof config.label === 'function' ? config.label(elapsedStr) : config.label) ?? state
  const showShimmer = shimmer ?? isActive

  return (
    <div
      data-slot="ai-status"
      role="status"
      aria-live="polite"
      className={cn('inline-flex h-8 w-fit max-w-full items-center gap-2 text-sm text-ink', className)}
      {...props}
    >
      <span data-slot="ai-status-icon" className="relative flex size-5 shrink-0 items-center justify-center">
        {icon ?? config.icon ?? <AiStatusIcon state={state} />}
      </span>
      <span
        data-slot="ai-status-label"
        className={cn('truncate font-medium', showShimmer && 'motion-safe:animate-pulse')}
      >
        {resolvedLabel}
      </span>
      {detail && (
        <span data-slot="ai-status-detail" className="min-w-0 truncate text-soft">
          {detail}
        </span>
      )}
      {timer && isActive && elapsedStr && (
        <span data-slot="ai-status-timer" aria-hidden className="shrink-0 font-medium tabular-nums text-soft/80">
          {elapsedStr}
        </span>
      )}
    </div>
  )
}

export default AiStatus
