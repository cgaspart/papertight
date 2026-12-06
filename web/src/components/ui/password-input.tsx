// Accessible password input with visibility toggle and optional strength indicator.
import { Eye, EyeOff } from 'lucide-react'
import { useState, type ComponentProps } from 'react'

import { cn } from '@/lib/utils'

export function passwordStrength(value: string): { score: 0 | 1 | 2 | 3 | 4 } {
  if (!value) return { score: 0 }
  let points = 0
  if (value.length >= 10) points += 1
  if (value.length >= 14) points += 1
  if (/[a-z]/.test(value) && /[A-Z]/.test(value)) points += 1
  if (/\d/.test(value) || /[^A-Za-z0-9]/.test(value)) points += 1
  return { score: Math.min(4, Math.max(1, points)) as 0 | 1 | 2 | 3 | 4 }
}

const METER_COLORS = ['', 'bg-red-500', 'bg-amber-500', 'bg-sky', 'bg-leaf'] as const

export type PasswordInputProps = Omit<
  ComponentProps<'input'>,
  'type' | 'value' | 'defaultValue' | 'onChange' | 'size'
> & {
  value?: string
  defaultValue?: string
  onChange?: (value: string) => void
  strength?: boolean
}

export function PasswordInput({
  value,
  defaultValue = '',
  onChange,
  strength = false,
  className,
  disabled,
  ...props
}: PasswordInputProps) {
  const [inner, setInner] = useState(defaultValue)
  const [visible, setVisible] = useState(false)
  const current = value !== undefined ? value : inner
  const { score } = passwordStrength(current)

  const handleChange = (next: string) => {
    if (value === undefined) setInner(next)
    onChange?.(next)
  }

  return (
    <div className={cn('grid w-full gap-1.5', className)}>
      <div className="relative flex items-center">
        <input
          {...props}
          type={visible ? 'text' : 'password'}
          value={current}
          disabled={disabled}
          onChange={(e) => handleChange(e.target.value)}
          className="field pr-11"
        />
        <button
          type="button"
          disabled={disabled}
          aria-label={visible ? 'Hide password' : 'Show password'}
          aria-pressed={visible}
          onClick={() => setVisible((prev) => !prev)}
          className="absolute right-1.5 grid size-8 cursor-pointer place-items-center rounded-lg text-soft transition-colors hover:bg-black/5 hover:text-ink disabled:cursor-not-allowed disabled:opacity-40"
        >
          {visible
            ? <EyeOff aria-hidden className="size-4" strokeWidth={1.9} />
            : <Eye aria-hidden className="size-4" strokeWidth={1.9} />}
        </button>
      </div>
      {strength && current.length > 0 && (
        <div className="grid grid-cols-4 gap-1 px-0.5" aria-hidden>
          {[1, 2, 3, 4].map((step) => (
            <span
              key={step}
              className={cn(
                'h-1 rounded-full transition-colors duration-200',
                step <= score ? METER_COLORS[score] : 'bg-ink/10',
              )}
            />
          ))}
        </div>
      )}
    </div>
  )
}

export default PasswordInput
