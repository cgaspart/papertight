// Layered SVG folder illustration for document category tiles.
import type { ComponentProps } from 'react'

import { cn } from '@/lib/utils'

const SIZES = {
  xs: { width: 68, height: 52 },
  sm: { width: 96, height: 74 },
  md: { width: 132, height: 100 },
  lg: { width: 172, height: 130 },
} as const

type Palette = { back: string; frontStart: string; frontEnd: string; stroke: string }

const PALETTES: Record<'blue' | 'slate' | 'green', Palette> = {
  blue: { back: '#3b82f6', frontStart: '#93c5fd', frontEnd: '#60a5fa', stroke: '#2563eb' },
  slate: { back: '#475569', frontStart: '#cbd5e1', frontEnd: '#94a3b8', stroke: '#334155' },
  green: { back: '#16a34a', frontStart: '#86efac', frontEnd: '#4ade80', stroke: '#15803d' },
}

export type FolderComponentProps = Omit<ComponentProps<'div'>, 'color'> & {
  size?: keyof typeof SIZES
  color?: keyof typeof PALETTES | (string & {})
}

function FolderComponent({ size = 'md', color = 'blue', className, ...props }: FolderComponentProps) {
  const { width, height } = SIZES[size] ?? SIZES.md
  const palette: Palette = (PALETTES as Record<string, Palette>)[color] ?? PALETTES.blue

  return (
    <div
      data-slot="folder"
      className={cn('group relative inline-flex items-center justify-center', className)}
      style={{ width, height }}
      {...props}
    >
      <svg
        viewBox="0 0 120 92"
        width={width}
        height={height}
        fill="none"
        aria-hidden
        className="overflow-visible drop-shadow-[0_10px_16px_rgb(37_99_235/0.22)] transition-transform duration-200 group-hover:-translate-y-0.5"
      >
        <defs>
          <linearGradient id={`pt-folder-front-${color}`} x1="60" y1="24" x2="60" y2="88" gradientUnits="userSpaceOnUse">
            <stop offset="0%" stopColor={palette.frontStart} />
            <stop offset="100%" stopColor={palette.frontEnd} />
          </linearGradient>
        </defs>
        {/* Folder back plate with tab */}
        <path
          d="M10 18C10 12.5 14.5 8 20 8H45C49 8 52.5 10.2 54.5 13.6L57 18H100C105.5 18 110 22.5 110 28V76C110 81.5 105.5 86 100 86H20C14.5 86 10 81.5 10 76V18Z"
          fill={palette.back}
        />
        {/* Peeking paper sheets */}
        <rect
          x="22"
          y="19"
          width="76"
          height="46"
          rx="5"
          fill="#ffffff"
          fillOpacity="0.92"
          stroke="#dbeafe"
          strokeWidth="1"
          className="transition-transform duration-200 group-hover:-translate-y-1.5"
        />
        <rect x="30" y="27" width="38" height="3.5" rx="1.75" fill="#cbd5e1" />
        <rect x="30" y="34" width="54" height="3" rx="1.5" fill="#e2e8f0" />
        {/* Folder front flap */}
        <path
          d="M8 34C8 29.6 11.6 26 16 26H104C108.4 26 112 29.6 112 34L109 78C108.6 82.6 104.8 86 100.2 86H19.8C15.2 86 11.4 82.6 11 78L8 34Z"
          fill={`url(#pt-folder-front-${color})`}
          stroke={palette.stroke}
          strokeOpacity="0.28"
          strokeWidth="1.2"
        />
        <path
          d="M16 27.5H104"
          stroke="#ffffff"
          strokeOpacity="0.65"
          strokeWidth="1.5"
          strokeLinecap="round"
        />
      </svg>
    </div>
  )
}

export default FolderComponent
export { FolderComponent as Folder }
