// Charts and headline tiles rendered inside chat answers from server-run SQL (classeur/charts.py).
// Pure SVG + Tailwind, responsive via react-use-measure, accessible with <figure>, role="img",
// keyboard-focusable points/bars, and a collapsible plain data table.
import { useState } from 'react'
import useMeasure from 'react-use-measure'

import type { ChartUnit, ChatChart as ChatChartData } from '@/lib/api'
import { useI18n } from '@/lib/i18n'
import type { Lang } from '@/lib/lang'
import { cn } from '@/lib/utils'
import { LOCALE, money, monthName, spaced } from '@/lib/words'

const CHART_HEIGHT = 220
const PAD_TOP = 16
const PAD_RIGHT = 14
const PAD_BOTTOM = 32
const MONTH_RE = /^\d{4}-(0[1-9]|1[0-2])$/

type MarkerShape = 'circle' | 'square' | 'diamond' | 'triangle' | 'ring' | 'plus'

type SeriesStyle = {
  fill: string
  barStroke: string
  stroke: string
  dash?: string
  marker: MarkerShape
}

// App tokens (--color-sky, --color-lime, --color-leaf, --color-ink) plus teal and amber.
// Chosen for distinct luminance in greyscale as well as dash/marker shapes for lines.
const PALETTE: SeriesStyle[] = [
  { fill: 'var(--color-sky)', barStroke: '#3b82f6', stroke: 'var(--color-sky)', marker: 'circle' },
  { fill: 'var(--color-lime)', barStroke: '#7da11a', stroke: '#658a0f', dash: '6 3', marker: 'square' },
  { fill: 'var(--color-leaf)', barStroke: 'var(--color-leaf)', stroke: 'var(--color-leaf)', dash: '2 2', marker: 'diamond' },
  { fill: '#0d9488', barStroke: '#0f766e', stroke: '#0d9488', dash: '8 3 2 3', marker: 'triangle' },
  { fill: '#d97706', barStroke: '#b45309', stroke: '#d97706', dash: '4 2', marker: 'ring' },
  { fill: 'var(--color-ink)', barStroke: 'var(--color-ink)', stroke: 'var(--color-ink)', dash: '10 3', marker: 'plus' },
]

function styleFor(index: number): SeriesStyle {
  return PALETTE[index % PALETTE.length]
}

function cleanFloat(n: number): number {
  const fixed = Number(n.toPrecision(12))
  return Object.is(fixed, -0) ? 0 : fixed
}

/** Computes 4 to 5 "nice" round gridline ticks that always include 0. */
function niceScale(minVal: number, maxVal: number, unit: ChartUnit): { min: number; max: number; ticks: number[] } {
  const lo = Math.min(0, minVal)
  const hi = Math.max(0, maxVal)
  if (lo === 0 && hi === 0) {
    return unit === 'percent'
      ? { min: 0, max: 1, ticks: [0, 0.25, 0.5, 0.75, 1] }
      : { min: 0, max: 4, ticks: [0, 1, 2, 3, 4] }
  }

  const span = hi - lo
  const steps = [1, 2, 2.5, 5, 10]

  for (const target of [4, 3, 2]) {
    const rough = span / target
    const mag = 10 ** Math.floor(Math.log10(rough))
    const norm = rough / mag
    let step = (steps.find((s) => norm <= s) ?? 10) * mag
    if (unit === 'count') step = Math.max(1, Math.ceil(step))

    const niceMin = cleanFloat(Math.floor(lo / step) * step)
    const niceMax = cleanFloat(Math.ceil(hi / step) * step)
    const count = Math.round((niceMax - niceMin) / step)
    if (count <= 5) {
      const ticks: number[] = []
      for (let i = 0; i <= count; i++) {
        ticks.push(cleanFloat(niceMin + i * step))
      }
      return { min: niceMin, max: niceMax, ticks }
    }
  }

  const step = cleanFloat(span / 4)
  const ticks = [0, 1, 2, 3, 4].map((i) => cleanFloat(lo + i * step))
  if (!ticks.includes(0)) ticks.push(0)
  ticks.sort((a, b) => a - b)
  return { min: ticks[0], max: ticks[ticks.length - 1], ticks }
}

function formatValue(...args: Parameters<typeof rawValue>): string {
  return spaced(rawValue(...args))
}

function rawValue(
  value: number | null,
  unit: ChartUnit,
  currency: string | null,
  lang: Lang,
  compact = false,
): string {
  if (value == null) return '-'
  const locale = LOCALE[lang]
  if (unit === 'money') {
    if (!compact) return money(value, currency, lang)
    if (currency) {
      try {
        return new Intl.NumberFormat(locale, {
          style: 'currency',
          currency,
          notation: Math.abs(value) >= 1000 ? 'compact' : 'standard',
          maximumFractionDigits: Math.abs(value) >= 1000 ? 1 : 0,
        }).format(value)
      } catch {
        // Unknown ISO code: fall through to numeric compact format.
      }
    }
    const num = new Intl.NumberFormat(locale, {
      notation: Math.abs(value) >= 1000 ? 'compact' : 'standard',
      maximumFractionDigits: 1,
    }).format(value)
    return currency ? `${num} ${currency}` : num
  }
  if (unit === 'percent') {
    return new Intl.NumberFormat(locale, {
      style: 'percent',
      maximumFractionDigits: compact ? 0 : 1,
    }).format(value)
  }
  if (unit === 'count') {
    return new Intl.NumberFormat(locale, {
      notation: compact && Math.abs(value) >= 10_000 ? 'compact' : 'standard',
      maximumFractionDigits: compact && Math.abs(value) >= 10_000 ? 1 : 0,
    }).format(value)
  }
  return new Intl.NumberFormat(locale, {
    notation: compact && Math.abs(value) >= 10_000 ? 'compact' : 'standard',
    maximumFractionDigits: compact ? 1 : 2,
  }).format(value)
}

function formatAxisLabel(raw: string, lang: Lang, index: number, multiYear: boolean, maxChars: number): string {
  if (MONTH_RE.test(raw)) {
    const short = monthName(raw, lang, 'short')
    return multiYear && (index === 0 || raw.endsWith('-01')) ? `${short} ${raw.slice(2, 4)}` : short
  }
  return raw.length > maxChars ? `${raw.slice(0, Math.max(3, maxChars - 1))}…` : raw
}

function formatFullLabel(raw: string, lang: Lang): string {
  return MONTH_RE.test(raw) ? monthName(raw, lang, 'long') : raw
}

function LineMarker({ shape, cx, cy, color, active }: {
  shape: MarkerShape
  cx: number
  cy: number
  color: string
  active: boolean
}) {
  const r = active ? 5 : 3.5
  if (shape === 'square') {
    return <rect x={cx - r} y={cy - r} width={r * 2} height={r * 2} rx={1} fill={color} stroke="white" strokeWidth={1.2} />
  }
  if (shape === 'diamond') {
    const d = r + 0.8
    return <polygon points={`${cx},${cy - d} ${cx + d},${cy} ${cx},${cy + d} ${cx - d},${cy}`} fill={color} stroke="white" strokeWidth={1.2} />
  }
  if (shape === 'triangle') {
    const h = r + 1
    return <polygon points={`${cx},${cy - h} ${cx + h},${cy + h * 0.75} ${cx - h},${cy + h * 0.75}`} fill={color} stroke="white" strokeWidth={1.2} />
  }
  if (shape === 'ring') {
    return <circle cx={cx} cy={cy} r={r} fill="white" stroke={color} strokeWidth={2} />
  }
  if (shape === 'plus') {
    const s = r + 0.5
    return (
      <g stroke={color} strokeWidth={2} strokeLinecap="round">
        <line x1={cx - s} y1={cy} x2={cx + s} y2={cy} />
        <line x1={cx} y1={cy - s} x2={cx} y2={cy + s} />
      </g>
    )
  }
  return <circle cx={cx} cy={cy} r={r} fill={color} stroke="white" strokeWidth={1.2} />
}

function Legend({ names, kind }: { names: string[]; kind: 'bar' | 'line' }) {
  return (
    <ul className="mt-2 flex flex-wrap gap-x-4 gap-y-1 text-xs text-soft">
      {names.map((name, i) => {
        const s = styleFor(i)
        return (
          <li key={name} className="inline-flex items-center gap-1.5">
            {kind === 'bar' ? (
              <span
                aria-hidden
                className="inline-block size-2.5 rounded-[3px] border"
                style={{ backgroundColor: s.fill, borderColor: s.barStroke }}
              />
            ) : (
              <svg aria-hidden width={16} height={10} viewBox="0 0 16 10" className="shrink-0">
                <line
                  x1={1} y1={5} x2={15} y2={5}
                  stroke={s.stroke}
                  strokeWidth={2}
                  strokeDasharray={s.dash}
                  strokeLinecap="round"
                />
                <circle cx={8} cy={5} r={2.3} fill={s.stroke} />
              </svg>
            )}
            <span className="max-w-[14rem] truncate text-ink">{name}</span>
          </li>
        )
      })}
    </ul>
  )
}

function TilesChart({ chart }: { chart: Extract<ChatChartData, { kind: 'tiles' }> }) {
  const { lang, t } = useI18n()
  const count = chart.tiles.length
  const gridCols =
    count === 1 ? 'grid-cols-1'
      : count === 2 ? 'grid-cols-1 sm:grid-cols-2'
        : count === 3 ? 'grid-cols-1 sm:grid-cols-3'
          : 'grid-cols-2 sm:grid-cols-4'
  const hasNote = chart.tiles.some((tile) => tile.note)

  return (
    <figure className="glass max-w-[38rem] p-4 motion-safe:animate-[show_220ms_ease-out]">
      <figcaption className="text-sm font-semibold text-ink">{chart.title}</figcaption>
      <div className={cn('mt-3 grid gap-2.5', gridCols)}>
        {chart.tiles.map((tile, i) => {
          const formatted = formatValue(tile.value, chart.unit, tile.currency, lang, false)
          return (
            <div
              key={`${tile.label}-${i}`}
              className="min-w-0 rounded-2xl border border-ink/8 bg-white/75 px-3.5 py-3 shadow-[inset_0_1px_0_white]"
            >
              <p className="truncate text-xs font-medium text-soft" title={tile.label}>{tile.label}</p>
              <p
                className={cn(
                  'mt-1 font-semibold leading-tight tracking-tight text-ink tabular-nums',
                  formatted.length > 11 ? 'text-[15px]' : formatted.length > 8 ? 'text-lg' : 'text-xl',
                )}
              >
                {formatted}
              </p>
              {tile.note && <p className="mt-1 text-xs leading-snug text-soft">{tile.note}</p>}
            </div>
          )
        })}
      </div>
      <details className="mt-3 text-xs text-soft">
        <summary className="inline-flex cursor-pointer select-none items-center gap-1 font-medium hover:text-ink">
          {t.chat.chart.showNumbers}
        </summary>
        <div className="mt-2 overflow-x-auto">
          <table className="w-full border-collapse text-left text-xs text-ink">
            <thead>
              <tr className="border-b border-ink/10 text-soft">
                <th scope="col" className="py-1.5 pr-3 font-medium">{t.chat.chart.category}</th>
                <th scope="col" className="py-1.5 pr-3 text-right font-medium">{t.chat.chart.value}</th>
                {hasNote && <th scope="col" className="py-1.5 font-medium">{t.chat.chart.note}</th>}
              </tr>
            </thead>
            <tbody>
              {chart.tiles.map((tile, i) => (
                <tr key={`${tile.label}-${i}`} className="border-b border-ink/5 last:border-b-0">
                  <td className="py-1.5 pr-3 font-medium">{tile.label}</td>
                  <td className="py-1.5 pr-3 text-right tabular-nums">
                    {formatValue(tile.value, chart.unit, tile.currency, lang, false)}
                  </td>
                  {hasNote && <td className="py-1.5 text-soft">{tile.note ?? '-'}</td>}
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      </details>
    </figure>
  )
}

type ActiveTip = {
  seriesIndex: number
  pointIndex: number
  px: number
  py: number
}

function SeriesChart({ chart }: { chart: Extract<ChatChartData, { kind: 'bar' | 'line' }> }) {
  const { lang, t } = useI18n()
  const [ref, bounds] = useMeasure()
  const [active, setActive] = useState<ActiveTip | null>(null)

  const width = Math.max(240, Math.round(bounds.width || 540))
  const height = CHART_HEIGHT
  const n = chart.x.length
  const sCount = chart.series.length

  // Domain calculation (0 is always included by niceScale).
  let minVal = 0
  let maxVal = 0
  if (chart.kind === 'bar' && chart.stacked) {
    for (let i = 0; i < n; i++) {
      let pos = 0
      let neg = 0
      for (const s of chart.series) {
        const v = s.values[i]
        if (v == null) continue
        if (v >= 0) pos += v
        else neg += v
      }
      if (pos > maxVal) maxVal = pos
      if (neg < minVal) minVal = neg
    }
  } else {
    for (const s of chart.series) {
      for (const v of s.values) {
        if (v == null) continue
        if (v > maxVal) maxVal = v
        if (v < minVal) minVal = v
      }
    }
  }

  const scale = niceScale(minVal, maxVal, chart.unit)
  const tickLabels = scale.ticks.map((tick) => formatValue(tick, chart.unit, chart.currency, lang, true))
  const maxTickChars = Math.max(3, ...tickLabels.map((l) => l.length))
  const padLeft = Math.max(46, Math.min(86, Math.round(maxTickChars * 6.8 + 14)))
  const plotW = Math.max(80, width - padLeft - PAD_RIGHT)
  const plotH = height - PAD_TOP - PAD_BOTTOM
  const domainSpan = scale.max - scale.min || 1
  const yOf = (val: number) => PAD_TOP + ((scale.max - val) / domainSpan) * plotH
  const zeroY = yOf(0)

  const slotW = plotW / Math.max(1, n)
  const allMonths = n > 0 && chart.x.every((label) => MONTH_RE.test(label))
  const multiYear = allMonths && new Set(chart.x.map((label) => label.slice(0, 4))).size > 1
  const maxAxisChars = Math.max(6, Math.min(14, Math.floor((slotW * 1.4) / 6.2)))
  const axisLabels = chart.x.map((raw, i) => formatAxisLabel(raw, lang, i, multiYear, maxAxisChars))
  const maxLabelPx = Math.max(24, ...axisLabels.map((l) => l.length * 6.4)) + 10
  const labelStep = Math.max(1, Math.ceil(maxLabelPx / Math.max(1, slotW)))

  const summary = chart.kind === 'bar'
    ? t.chat.chart.summaryBar(chart.title, n, sCount)
    : t.chat.chart.summaryLine(chart.title, n, sCount)

  // Stacked geometry per category.
  const barGroupW = Math.min(slotW * 0.74, chart.stacked ? 44 : Math.max(44, sCount * 24))
  const barGap = !chart.stacked && sCount > 1 ? Math.min(3, barGroupW * 0.08) : 0
  const barW = chart.stacked
    ? Math.max(4, Math.min(slotW * 0.68, 44))
    : Math.max(3, (barGroupW - barGap * (sCount - 1)) / Math.max(1, sCount))

  const activeSeries = active ? chart.series[active.seriesIndex] : null
  const activeValue = activeSeries && active ? activeSeries.values[active.pointIndex] : null
  const activeLabel = active ? formatFullLabel(chart.x[active.pointIndex], lang) : ''
  const tipLeft = active ? Math.max(8, Math.min(width - 176, active.px - 84)) : 0
  const tipBelow = active ? active.py < 58 : false

  return (
    <figure className="glass max-w-[38rem] p-4 motion-safe:animate-[show_220ms_ease-out]">
      <figcaption className="text-sm font-semibold text-ink">{chart.title}</figcaption>
      {sCount > 1 && <Legend names={chart.series.map((s) => s.name)} kind={chart.kind} />}

      <div ref={ref} className="relative mt-3 w-full" onMouseLeave={() => setActive(null)}>
        <svg
          width="100%"
          height={height}
          viewBox={`0 0 ${width} ${height}`}
          role="img"
          aria-label={summary}
          className="block overflow-visible select-none"
        >
          {/* Horizontal gridlines and y-axis labels; 0 baseline is slightly stronger. */}
          {scale.ticks.map((tick, idx) => {
            const y = yOf(tick)
            const isZero = tick === 0
            return (
              <g key={tick}>
                <line
                  x1={padLeft}
                  y1={y}
                  x2={width - PAD_RIGHT}
                  y2={y}
                  stroke={isZero ? 'rgb(15 23 42 / 0.28)' : 'rgb(15 23 42 / 0.09)'}
                  strokeWidth={isZero ? 1.25 : 1}
                  strokeDasharray={isZero ? undefined : '3 3'}
                />
                <text
                  x={padLeft - 8}
                  y={y + 3.5}
                  textAnchor="end"
                  fontSize={11}
                  fill="var(--color-soft)"
                  style={{ fontVariantNumeric: 'tabular-nums' }}
                >
                  {tickLabels[idx]}
                </text>
              </g>
            )
          })}

          {/* Bar series (grouped or stacked). */}
          {chart.kind === 'bar' && chart.x.map((rawLabel, i) => {
            const centerX = padLeft + (i + 0.5) * slotW
            let posAcc = 0
            let negAcc = 0
            return (
              <g key={`${rawLabel}-${i}`}>
                {chart.series.map((s, sIdx) => {
                  const val = s.values[i]
                  if (val == null) return null
                  const style = styleFor(sIdx)
                  let yTop: number
                  let yBot: number
                  if (chart.stacked) {
                    if (val >= 0) {
                      const base = posAcc
                      posAcc += val
                      yTop = yOf(posAcc)
                      yBot = yOf(base)
                    } else {
                      const base = negAcc
                      negAcc += val
                      yTop = yOf(base)
                      yBot = yOf(negAcc)
                    }
                  } else {
                    yTop = val >= 0 ? yOf(val) : zeroY
                    yBot = val >= 0 ? zeroY : yOf(val)
                  }
                  const rawH = Math.abs(yBot - yTop)
                  const barH = val === 0 ? 1.5 : Math.max(1.5, rawH)
                  const rectY = val >= 0 ? yBot - barH : yTop
                  const rectX = chart.stacked
                    ? centerX - barW / 2
                    : centerX - barGroupW / 2 + sIdx * (barW + barGap)
                  const isActive = active?.seriesIndex === sIdx && active?.pointIndex === i
                  const dimmed = active !== null && !isActive
                  const full = formatFullLabel(rawLabel, lang)
                  const exact = formatValue(val, chart.unit, chart.currency, lang, false)
                  const tip = {
                    seriesIndex: sIdx,
                    pointIndex: i,
                    px: rectX + barW / 2,
                    py: val >= 0 ? rectY : rectY + barH,
                  }

                  return (
                    <rect
                      key={s.name}
                      x={rectX}
                      y={rectY}
                      width={barW}
                      height={barH}
                      rx={chart.stacked ? 1.5 : Math.min(4, barW / 2)}
                      fill={style.fill}
                      stroke={isActive ? 'var(--color-ink)' : style.barStroke}
                      strokeWidth={isActive ? 1.5 : 0.75}
                      opacity={dimmed ? 0.5 : 1}
                      tabIndex={0}
                      role="graphics-symbol"
                      aria-label={`${s.name}, ${full}: ${exact}`}
                      className="cursor-pointer outline-none transition-opacity duration-150"
                      onMouseEnter={() => setActive(tip)}
                      onFocus={() => setActive(tip)}
                      onBlur={() => setActive(null)}
                    />
                  )
                })}
              </g>
            )
          })}

          {/* Line series with vertical guide when active, plus focusable markers. */}
          {chart.kind === 'line' && (
            <g>
              {active && (
                <line
                  x1={padLeft + (active.pointIndex + 0.5) * slotW}
                  y1={PAD_TOP}
                  x2={padLeft + (active.pointIndex + 0.5) * slotW}
                  y2={height - PAD_BOTTOM}
                  stroke="rgb(15 23 42 / 0.16)"
                  strokeWidth={1}
                  strokeDasharray="3 3"
                />
              )}
              {chart.series.map((s, sIdx) => {
                const style = styleFor(sIdx)
                const segments: string[] = []
                let open = false
                for (let i = 0; i < n; i++) {
                  const v = s.values[i]
                  if (v == null) {
                    open = false
                    continue
                  }
                  const cx = padLeft + (i + 0.5) * slotW
                  const cy = yOf(v)
                  segments.push(`${open ? 'L' : 'M'}${cx.toFixed(1)},${cy.toFixed(1)}`)
                  open = true
                }
                const pathD = segments.join(' ')
                const dimmed = active !== null && active.seriesIndex !== sIdx
                return (
                  <g key={s.name} opacity={dimmed ? 0.45 : 1} className="transition-opacity duration-150">
                    {pathD && (
                      <path
                        d={pathD}
                        fill="none"
                        stroke={style.stroke}
                        strokeWidth={2.25}
                        strokeDasharray={style.dash}
                        strokeLinecap="round"
                        strokeLinejoin="round"
                      />
                    )}
                    {s.values.map((v, i) => {
                      if (v == null) return null
                      const cx = padLeft + (i + 0.5) * slotW
                      const cy = yOf(v)
                      const isActive = active?.seriesIndex === sIdx && active?.pointIndex === i
                      const full = formatFullLabel(chart.x[i], lang)
                      const exact = formatValue(v, chart.unit, chart.currency, lang, false)
                      const tip = { seriesIndex: sIdx, pointIndex: i, px: cx, py: cy }
                      return (
                        <g key={`${s.name}-${i}`}>
                          <LineMarker
                            shape={sCount > 1 ? style.marker : 'circle'}
                            cx={cx}
                            cy={cy}
                            color={style.stroke}
                            active={isActive}
                          />
                          <circle
                            cx={cx}
                            cy={cy}
                            r={11}
                            fill="transparent"
                            stroke={isActive ? 'var(--color-ink)' : 'none'}
                            strokeWidth={isActive ? 1.25 : 0}
                            strokeDasharray="2 2"
                            tabIndex={0}
                            role="graphics-symbol"
                            aria-label={`${s.name}, ${full}: ${exact}`}
                            className="cursor-pointer outline-none"
                            onMouseEnter={() => setActive(tip)}
                            onFocus={() => setActive(tip)}
                            onBlur={() => setActive(null)}
                          />
                        </g>
                      )
                    })}
                  </g>
                )
              })}
            </g>
          )}

          {/* X-axis labels, skipped automatically when crowded so they never overlap. */}
          {chart.x.map((raw, i) => {
            if (i % labelStep !== 0) return null
            const cx = padLeft + (i + 0.5) * slotW
            return (
              <text
                key={`${raw}-${i}`}
                x={cx}
                y={height - 10}
                textAnchor="middle"
                fontSize={11}
                fill="var(--color-soft)"
              >
                {axisLabels[i]}
              </text>
            )
          })}
        </svg>

        {/* Tooltip for hovered or keyboard-focused bar/point. */}
        {active && activeSeries && (
          <div
            role="tooltip"
            className="pointer-events-none absolute z-10 w-44 rounded-xl border border-edge bg-white/95 px-2.5 py-1.5 text-xs shadow-md backdrop-blur"
            style={{
              left: tipLeft,
              top: tipBelow ? Math.min(height - 54, active.py + 12) : Math.max(4, active.py - 56),
            }}
          >
            <div className="flex items-center gap-1.5 text-[11px] text-soft">
              <span
                aria-hidden
                className="inline-block size-2 shrink-0 rounded-full"
                style={{ backgroundColor: chart.kind === 'bar' ? styleFor(active.seriesIndex).fill : styleFor(active.seriesIndex).stroke }}
              />
              <span className="truncate">{activeSeries.name}</span>
            </div>
            <div className="truncate text-[11px] text-soft">{activeLabel}</div>
            <div className="mt-0.5 font-semibold text-ink tabular-nums">
              {formatValue(activeValue, chart.unit, chart.currency, lang, false)}
            </div>
          </div>
        )}
      </div>

      <details className="mt-3 text-xs text-soft">
        <summary className="inline-flex cursor-pointer select-none items-center gap-1 font-medium hover:text-ink">
          {t.chat.chart.showNumbers}
        </summary>
        <div className="mt-2 overflow-x-auto">
          <table className="w-full border-collapse text-left text-xs text-ink">
            <thead>
              <tr className="border-b border-ink/10 text-soft">
                <th scope="col" className="py-1.5 pr-3 font-medium">{t.chat.chart.category}</th>
                {chart.series.map((s) => (
                  <th key={s.name} scope="col" className="py-1.5 pl-3 text-right font-medium">{s.name}</th>
                ))}
              </tr>
            </thead>
            <tbody>
              {chart.x.map((raw, i) => (
                <tr key={`${raw}-${i}`} className="border-b border-ink/5 last:border-b-0">
                  <td className="py-1.5 pr-3 font-medium">{formatFullLabel(raw, lang)}</td>
                  {chart.series.map((s) => (
                    <td key={s.name} className="py-1.5 pl-3 text-right tabular-nums">
                      {formatValue(s.values[i], chart.unit, chart.currency, lang, false)}
                    </td>
                  ))}
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      </details>
    </figure>
  )
}

export function ChatChart({ chart }: { chart: ChatChartData }) {
  return chart.kind === 'tiles' ? <TilesChart chart={chart} /> : <SeriesChart chart={chart} />
}
