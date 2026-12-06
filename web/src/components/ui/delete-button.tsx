// Two-step confirmation delete button to prevent accidental single-tap deletion.
import { Trash2, X } from 'lucide-react'
import { useEffect, useRef, useState, type ComponentProps } from 'react'

import { useI18n } from '@/lib/i18n'
import { cn } from '@/lib/utils'

type Status = 'idle' | 'deleted' | 'kept'

export type DeleteButtonProps = Omit<ComponentProps<'div'>, 'children'> & {
  onConfirm?: () => void
  onCancel?: () => void
}

export function DeleteButton({ className, onConfirm, onCancel, ...props }: DeleteButtonProps) {
  const { t } = useI18n()
  const [open, setOpen] = useState(false)
  const [status, setStatus] = useState<Status>('idle')
  const triggerRef = useRef<HTMLButtonElement>(null)

  useEffect(() => {
    if (status === 'idle') return
    const timer = window.setTimeout(() => setStatus('idle'), status === 'deleted' ? 1400 : 600)
    return () => window.clearTimeout(timer)
  }, [status])

  const close = (notifyCancel: boolean) => {
    setOpen(false)
    if (notifyCancel) {
      setStatus('kept')
      onCancel?.()
    }
    window.requestAnimationFrame(() => triggerRef.current?.focus())
  }

  const confirm = () => {
    setOpen(false)
    setStatus('deleted')
    onConfirm?.()
  }

  return (
    <div
      data-slot="delete-button"
      onKeyDown={(e) => {
        if (open && e.key === 'Escape') {
          e.stopPropagation()
          close(true)
        }
      }}
      className={cn('inline-flex items-center gap-1.5', className)}
      {...props}
    >
      <span role="status" aria-live="polite" className="sr-only">
        {status === 'deleted' ? t.delete.deleted : status === 'kept' ? t.delete.kept : ''}
      </span>

      {open ? (
        <span className="inline-flex items-center gap-1 rounded-full border border-red-200 bg-white/90 p-1 shadow-[0_4px_14px_-6px_rgb(15_23_42/0.25)]">
          <button
            type="button"
            aria-label={t.delete.confirm}
            onClick={confirm}
            className="inline-flex min-h-9 cursor-pointer items-center rounded-full bg-red-600 px-3.5 text-xs font-semibold text-white transition-colors hover:bg-red-700 active:scale-[0.98]"
          >
            {t.delete.action}
          </button>
          <button
            type="button"
            aria-label={t.common.cancel}
            onClick={() => close(true)}
            className="grid size-9 cursor-pointer place-items-center rounded-full text-soft transition-colors hover:bg-black/5 hover:text-ink active:scale-[0.97]"
          >
            <X aria-hidden className="size-4" strokeWidth={2.2} />
          </button>
        </span>
      ) : (
        <button
          ref={triggerRef}
          type="button"
          aria-label={t.delete.action}
          onClick={() => setOpen(true)}
          className="grid size-10 cursor-pointer place-items-center rounded-full border border-edge bg-white/75 text-soft shadow-[inset_0_1px_0_white] transition-colors hover:border-red-200 hover:bg-red-50 hover:text-red-600 active:scale-[0.97]"
        >
          <Trash2 aria-hidden className="size-4" strokeWidth={1.9} />
        </button>
      )}
    </div>
  )
}

export default DeleteButton
