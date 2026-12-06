// Lightweight shared primitives re-exported by parts.tsx.
import { Coffee, FileSpreadsheet, FileText, Hourglass, Image as ImageIcon, PackageOpen, ScanText, Upload, Waypoints } from 'lucide-react'
import type { ReactNode } from 'react'

import FluidOrb from '@/components/ui/fluid-orb'
import type { Stage } from '@/lib/api'
import type { Copy } from '@/lib/copy-en'

export const iconFor = (name: string) =>
  /\.(csv|xlsx?)$/i.test(name) ? FileSpreadsheet : /\.(jpe?g|png|heic|webp)$/i.test(name) ? ImageIcon : FileText

// One icon per working stage; the finished ones keep their plain markup in parts.tsx.
export const STAGE_ICONS: Partial<Record<Stage, ReactNode>> = {
  unboxing: <PackageOpen className="size-4 text-sky" strokeWidth={1.8} />,
  warming: <Coffee className="size-4 text-wait" strokeWidth={1.8} />,
  in_line: <Hourglass className="size-4 text-soft" strokeWidth={1.8} />,
  deep_read: <ScanText className="size-4 text-sky" strokeWidth={1.8} />,
  connecting: <Waypoints className="size-4 text-leaf" strokeWidth={1.8} />,
}

export const working = (t: Copy) =>
  Object.fromEntries(Object.entries(STAGE_ICONS).map(([key, icon]) => [key, { label: t.stages[key as Stage].label, icon, active: true }]))

/** The aero bubble: the fluid orb, a gloss on its top half, and the upload arrow where it takes files. */
export function Bubble({ size, arrow = true }: { size: number; arrow?: boolean }) {
  return (
    <span className="relative grid place-items-center rounded-full">
      <FluidOrb size={size} color="#60a5fa" className="shadow-[0_22px_36px_-16px_rgb(96_165_250/0.85),inset_0_0_0_1px_rgb(255_255_255/0.6)]" />
      <span className="pointer-events-none absolute inset-[5%_15%_54%_15%] rounded-full bg-gradient-to-b from-white/75 to-white/0" />
      {arrow && <Upload className="pointer-events-none absolute text-white drop-shadow-[0_2px_6px_rgb(0_60_140/0.55)]" style={{ width: size / 4, height: size / 4 }} strokeWidth={2.2} />}
    </span>
  )
}

/** The folded p, the same file as the favicon. Decorative: the name beside it is the label. */
export function Logo({ className = 'size-7' }: { className?: string }) {
  return <img src="/favicon.svg" alt="" width={28} height={28} className={`shrink-0 ${className}`} />
}

export function Credit() {
  return null
}

export function LegalLinks(_props: { className?: string }) {
  return null
}

export function LegalConsent(_props: { className?: string }) {
  return null
}

export function Trust(_props: { className?: string }) {
  return null
}
