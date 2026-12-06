// Toast notifications built directly on sonner (MIT) and lucide-react (ISC).
import { CheckCircle2, CircleAlert, Info, Loader2, TriangleAlert, X } from 'lucide-react'
import type { ComponentProps, ReactNode } from 'react'
import { Toaster as SonnerToaster, toast as sonner, type ExternalToast } from 'sonner'

import { useI18n } from '@/lib/i18n'
import { cn } from '@/lib/utils'

export type ToastType = 'default' | 'success' | 'error' | 'warning' | 'info' | 'loading'

export type ToastAction = {
  label: string
  onClick: () => void
}

export type ToastOptions = Omit<
  ExternalToast,
  'action' | 'cancel' | 'icon' | 'description' | 'className' | 'style' | 'classNames'
> & {
  description?: ReactNode
  action?: ToastAction
}

export type ToastPromiseMessages<T> = {
  loading: ReactNode
  success: ReactNode | ((value: T) => ReactNode)
  error: ReactNode | ((err: unknown) => ReactNode)
}

export type ToasterProps = ComponentProps<typeof SonnerToaster>

function StatusGlyph({ type }: { type: ToastType }) {
  switch (type) {
    case 'success':
      return <CheckCircle2 aria-hidden className="size-4 shrink-0 text-leaf" strokeWidth={2.2} />
    case 'error':
      return <CircleAlert aria-hidden className="size-4 shrink-0 text-red-600" strokeWidth={2.2} />
    case 'warning':
      return <TriangleAlert aria-hidden className="size-4 shrink-0 text-amber-600" strokeWidth={2.2} />
    case 'info':
      return <Info aria-hidden className="size-4 shrink-0 text-sky" strokeWidth={2.2} />
    case 'loading':
      return <Loader2 aria-hidden className="size-4 shrink-0 animate-spin text-soft" strokeWidth={2.2} />
    default:
      return null
  }
}

function ToastCard({
  id,
  type,
  title,
  description,
  action,
}: {
  id: string | number
  type: ToastType
  title: ReactNode
  description?: ReactNode
  action?: ToastAction
}) {
  const { t } = useI18n()
  return (
    <div
      data-slot="toast"
      data-type={type}
      className={cn(
        'flex w-[min(22rem,calc(100vw-2rem))] items-start gap-2.5 rounded-2xl border border-edge bg-white/95 px-3.5 py-3 text-sm text-ink shadow-[0_14px_34px_-16px_rgb(15_23_42/0.35),inset_0_1px_0_white] backdrop-blur-md',
      )}
    >
      {type !== 'default' && (
        <span data-slot="toast-icon" className="mt-0.5 flex shrink-0 items-center justify-center">
          <StatusGlyph type={type} />
        </span>
      )}
      <div className="min-w-0 flex-1">
        <p data-slot="toast-title" className="font-medium leading-snug text-ink">
          {title}
        </p>
        {description && (
          <p data-slot="toast-description" className="mt-0.5 text-[13px] leading-snug text-soft">
            {description}
          </p>
        )}
        {action && (
          <button
            type="button"
            data-slot="toast-action"
            onClick={() => {
              action.onClick()
              sonner.dismiss(id)
            }}
            className="mt-2 inline-flex cursor-pointer items-center rounded-full border border-edge bg-white px-3 py-1 text-xs font-semibold text-ink transition-colors hover:bg-sky/15"
          >
            {action.label}
          </button>
        )}
      </div>
      <button
        type="button"
        aria-label={t.toast.dismiss}
        data-slot="toast-close"
        onClick={() => sonner.dismiss(id)}
        className="-mr-1 -mt-0.5 grid size-6 shrink-0 cursor-pointer place-items-center rounded-full text-soft transition-colors hover:bg-black/5 hover:text-ink"
      >
        <X aria-hidden className="size-3.5" strokeWidth={2.2} />
      </button>
    </div>
  )
}

function show(type: ToastType, title: ReactNode, options?: ToastOptions) {
  const { description, action, ...rest } = options ?? {}
  return sonner.custom(
    (id) => <ToastCard id={id} type={type} title={title} description={description} action={action} />,
    rest,
  )
}

export const toast = Object.assign(
  (title: ReactNode, options?: ToastOptions) => show('default', title, options),
  {
    success: (title: ReactNode, options?: ToastOptions) => show('success', title, options),
    error: (title: ReactNode, options?: ToastOptions) => show('error', title, options),
    warning: (title: ReactNode, options?: ToastOptions) => show('warning', title, options),
    info: (title: ReactNode, options?: ToastOptions) => show('info', title, options),
    loading: (title: ReactNode, options?: ToastOptions) => show('loading', title, { duration: Infinity, ...options }),
    dismiss: (id?: string | number) => sonner.dismiss(id),
    promise: <T,>(promise: Promise<T> | (() => Promise<T>), messages: ToastPromiseMessages<T>, options?: ToastOptions) => {
      const id = show('loading', messages.loading, { duration: Infinity, ...options })
      const run = typeof promise === 'function' ? promise() : promise
      run.then(
        (value) => {
          const text = typeof messages.success === 'function' ? messages.success(value) : messages.success
          show('success', text, { ...options, id })
        },
        (err) => {
          const text = typeof messages.error === 'function' ? messages.error(err) : messages.error
          show('error', text, { ...options, id })
        },
      )
      return id
    },
  },
)

export function Toaster({ position = 'bottom-right', gap = 10, ...props }: ToasterProps) {
  return (
    <SonnerToaster
      position={position}
      gap={gap}
      toastOptions={{ unstyled: true }}
      {...props}
    />
  )
}
