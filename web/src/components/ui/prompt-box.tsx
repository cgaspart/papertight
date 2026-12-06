// Auto-growing chat prompt box with rotating placeholders, Enter-to-send, and max-length enforcement.
import { ArrowUp, Square } from 'lucide-react'
import { useEffect, useLayoutEffect, useRef, useState, type ComponentProps } from 'react'

import { useI18n } from '@/lib/i18n'
import { cn } from '@/lib/utils'

export type PromptEffort = {
  id: string
  label: string
  color?: string
}

export type PromptBoxStatus = 'idle' | 'streaming'

export type PromptBoxProps = Omit<ComponentProps<'div'>, 'onSubmit' | 'children' | 'defaultValue'> & {
  value?: string
  defaultValue?: string
  onValueChange?: (value: string) => void
  onSubmit?: (value: string, effort?: string) => void
  onStop?: () => void
  placeholder?: string | string[]
  efforts?: PromptEffort[]
  hint?: string
  status?: PromptBoxStatus
  maxLength?: number
  disabled?: boolean
}

export function PromptBox({
  value,
  defaultValue = '',
  onValueChange,
  onSubmit,
  onStop,
  placeholder = '',
  efforts,
  status = 'idle',
  maxLength,
  disabled = false,
  className,
  ...props
}: PromptBoxProps) {
  const { t } = useI18n()
  const [inner, setInner] = useState(defaultValue)
  const [phIndex, setPhIndex] = useState(0)
  const textareaRef = useRef<HTMLTextAreaElement>(null)

  const current = value !== undefined ? value : inner
  const trimmed = current.trim()
  const overLimit = maxLength !== undefined && trimmed.length > maxLength
  const isStreaming = status === 'streaming'
  const canSend = !disabled && !isStreaming && trimmed.length > 0 && !overLimit

  const placeholders = Array.isArray(placeholder) ? placeholder : [placeholder]
  const activePlaceholder = placeholders[phIndex % Math.max(1, placeholders.length)] ?? ''

  useEffect(() => {
    if (placeholders.length <= 1 || current.length > 0) return
    const id = window.setInterval(() => setPhIndex((i) => (i + 1) % placeholders.length), 4500)
    return () => window.clearInterval(id)
  }, [placeholders.length, current.length])

  useLayoutEffect(() => {
    const el = textareaRef.current
    if (!el) return
    el.style.height = 'auto'
    el.style.height = `${Math.min(el.scrollHeight, 180)}px`
  }, [current])

  const update = (next: string) => {
    if (value === undefined) setInner(next)
    onValueChange?.(next)
  }

  const submit = () => {
    if (!canSend) return
    onSubmit?.(trimmed, efforts?.[0]?.id)
    if (value === undefined) {
      setInner('')
      onValueChange?.('')
    }
  }

  return (
    <div
      data-slot="prompt-box"
      className={cn(
        'relative flex items-end gap-2 rounded-[26px] border border-edge bg-white/75 py-2 pr-2 pl-4 transition-shadow focus-within:ring-2 focus-within:ring-sky/50',
        className,
      )}
      {...props}
    >
      <textarea
        ref={textareaRef}
        rows={1}
        value={current}
        disabled={disabled}
        placeholder={activePlaceholder}
        aria-label={efforts?.[0]?.label ?? t.ask.label}
        onChange={(e) => update(e.target.value)}
        onKeyDown={(e) => {
          if (e.key === 'Enter' && !e.shiftKey && !e.nativeEvent.isComposing) {
            e.preventDefault()
            submit()
          }
        }}
        className="max-h-44 min-h-9 flex-1 resize-none bg-transparent py-1.5 text-[15.5px] leading-snug text-ink placeholder:text-soft/75 focus:outline-none"
      />
      {isStreaming ? (
        <button
          type="button"
          aria-label={t.ask.stop}
          onClick={() => onStop?.()}
          disabled={!onStop}
          className="grid size-10 shrink-0 cursor-pointer place-items-center rounded-full bg-ink text-white transition-transform hover:opacity-90 active:scale-95 disabled:cursor-default disabled:opacity-45"
        >
          <Square aria-hidden className="size-3.5 fill-current" />
        </button>
      ) : (
        <button
          type="button"
          aria-label={efforts?.[0]?.label ?? t.ask.label}
          disabled={!canSend}
          onClick={submit}
          className={cn(
            'grid size-10 shrink-0 place-items-center rounded-full transition-all',
            canSend
              ? 'cursor-pointer bg-lime text-ink shadow-[inset_0_1px_0_rgb(255_255_255/0.7),0_6px_14px_-6px_rgb(15_23_42/0.4)] hover:brightness-95 active:scale-95'
              : 'cursor-not-allowed bg-ink/10 text-soft/60',
          )}
        >
          <ArrowUp aria-hidden className="size-4" strokeWidth={2.4} />
        </button>
      )}
    </div>
  )
}

export default PromptBox
