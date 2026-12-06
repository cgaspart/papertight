// Segmented pill navigation bar with shared-layout active indicator.
import { motion, useReducedMotion } from 'motion/react'
import { useId, useState, type ComponentProps, type ReactNode } from 'react'
import { Link } from 'react-router'

import { cn } from '@/lib/utils'

const SIZE_CLASSES = {
  xs: 'gap-1 px-2.5 py-1.5 text-[11px] leading-4 [&_svg]:size-3',
  sm: 'gap-1.5 px-3.5 py-2 text-xs leading-4 [&_svg]:size-3.5',
  md: 'gap-2 px-4 py-2 text-sm leading-5 [&_svg]:size-4',
  lg: 'gap-2 px-5 py-2.5 text-base leading-6 [&_svg]:size-4',
  tab: 'w-full flex-col justify-center gap-0.5 px-1.5 pt-2 pb-1.5 text-[11px] leading-4 [&_svg]:size-[21px]',
} as const

export type GooeyNavSize = keyof typeof SIZE_CLASSES

type NavItem = {
  label: string
  href?: string
  icon?: ReactNode
}

export type GooeyNavItem = string | NavItem

export type GooeyNavProps = Omit<ComponentProps<'nav'>, 'onChange'> & {
  items: GooeyNavItem[]
  value?: number
  defaultValue?: number
  onChange?: (index: number) => void
  size?: GooeyNavSize
  activeColor?: string
  activeLabelColor?: string
}

function normalize(item: GooeyNavItem): NavItem {
  return typeof item === 'string' ? { label: item } : item
}

export function GooeyNav({
  items,
  value,
  defaultValue = 0,
  onChange,
  size = 'md',
  activeColor = '#dcf26c',
  activeLabelColor = '#1e293b',
  className,
  ...props
}: GooeyNavProps) {
  const layoutId = useId()
  const reduced = useReducedMotion() ?? false
  const [inner, setInner] = useState(defaultValue)
  const active = value !== undefined ? value : inner
  const isTab = size === 'tab'

  const select = (index: number) => {
    if (value === undefined) setInner(index)
    onChange?.(index)
  }

  return (
    <nav
      data-slot="gooey-nav"
      className={cn(
        'inline-flex items-center gap-1 rounded-[22px] border border-edge bg-white/85 p-1 backdrop-blur-xl',
        isTab && 'flex w-full',
        className,
      )}
      {...props}
    >
      {items.map((raw, index) => {
        const item = normalize(raw)
        const isActive = index === active
        const itemClass = cn(
          'relative z-10 inline-flex cursor-pointer items-center justify-center rounded-[18px] font-medium transition-colors',
          SIZE_CLASSES[size],
          isTab && 'min-w-0 flex-1',
          !isActive && 'text-soft hover:text-ink',
        )
        const content = (
          <>
            {isActive && (
              <motion.span
                layoutId={layoutId}
                aria-hidden
                transition={reduced ? { duration: 0 } : { type: 'spring', bounce: 0.15, duration: 0.28 }}
                className="pointer-events-none absolute inset-0 -z-10 rounded-[18px] shadow-[inset_0_1px_0_rgb(255_255_255/0.65),0_2px_8px_-3px_rgb(15_23_42/0.18)]"
                style={{ backgroundColor: activeColor }}
              />
            )}
            {item.icon}
            <span className="truncate">{item.label}</span>
          </>
        )

        if (item.href) {
          return (
            <Link
              key={`${item.href}-${index}`}
              to={item.href}
              aria-current={isActive ? 'page' : undefined}
              onClick={() => select(index)}
              className={itemClass}
              style={isActive ? { color: activeLabelColor } : undefined}
            >
              {content}
            </Link>
          )
        }

        return (
          <button
            key={`${item.label}-${index}`}
            type="button"
            aria-pressed={isActive}
            onClick={() => select(index)}
            className={itemClass}
            style={isActive ? { color: activeLabelColor } : undefined}
          >
            {content}
          </button>
        )
      })}
    </nav>
  )
}

export default GooeyNav
