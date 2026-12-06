// Luminous sky orb rendered with layered CSS radial gradients and subtle motion.
import type { ComponentProps } from 'react'

import { cn } from '@/lib/utils'

export type FluidOrbProps = ComponentProps<'div'> & {
  size?: number
  color?: string
}

export default function FluidOrb({ size = 120, color = '#60a5fa', className, style, ...props }: FluidOrbProps) {
  return (
    <div
      data-slot="fluid-orb"
      aria-hidden
      className={cn('relative overflow-hidden rounded-full select-none', className)}
      style={{
        width: size,
        height: size,
        background: `radial-gradient(circle at 32% 28%, #ffffff 0%, #dbeafe 24%, ${color} 68%, #2563eb 100%)`,
        ...style,
      }}
      {...props}
    >
      <span
        className="pointer-events-none absolute -inset-[18%] rounded-full opacity-75 blur-md motion-safe:animate-[spin_14s_linear_infinite]"
        style={{
          background: `conic-gradient(from 40deg, transparent 0deg, rgba(255,255,255,0.65) 90deg, transparent 180deg, rgba(37,99,235,0.4) 270deg, transparent 360deg)`,
        }}
      />
      <span
        className="pointer-events-none absolute inset-[8%] rounded-full"
        style={{
          background: 'radial-gradient(circle at 30% 24%, rgba(255,255,255,0.85) 0%, rgba(255,255,255,0.18) 38%, transparent 65%)',
        }}
      />
      <span
        className="pointer-events-none absolute inset-0 rounded-full"
        style={{
          boxShadow: 'inset 0 -8px 18px rgba(30, 64, 175, 0.35), inset 0 2px 6px rgba(255, 255, 255, 0.75)',
        }}
      />
    </div>
  )
}
