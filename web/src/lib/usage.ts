// Usage data to chart geometry (UsageChart): one bar per day, a y-axis scaled to the
// data with round ticks, and the quota as a line when it falls inside that axis. Pure,
// so the chart and its table are tested without a browser.
import type { UsageDay } from '@/api/types'

export interface ChartSize {
  width: number
  height: number
  /** Space above the plot (for the quota label), below it (day labels), left (ticks). */
  top: number
  bottom: number
  left: number
  /** The gap between bars: 4px, 3px on a phone. */
  gap: number
}

export const DEFAULT_SIZE: ChartSize = { width: 720, height: 220, top: 24, bottom: 28, left: 44, gap: 4 }

/** The axis never goes below this, so a quiet key's few requests are not drawn huge. */
export const MIN_TOP = 10
/** Headroom above the busiest day. */
export const HEADROOM = 1.25

export interface Bar {
  day: string
  requests: number
  throttled: number
  x: number
  y: number
  width: number
  height: number
  /** The bar as an SVG path with rounded top corners (radius-sm). */
  path: string
}

export interface Tick {
  value: number
  y: number
}

export interface UsageChart {
  bars: Bar[]
  ticks: Tick[]
  /** The y of the quota line, or null when the quota is above the axis. */
  quotaY: number | null
  baseY: number
  /** The value at the top of the axis. */
  top: number
  total: number
  peak: number
  peakDay: string | null
  throttled: number
  plot: { x: number; y: number; width: number; height: number }
}

const RADIUS = 4

/** A round step of at least `raw`: 1, 2, 2.5 or 5 times a power of ten, and a whole
 *  number, since requests are (so 2.5 is used from 25 up). */
export function niceStep(raw: number): number {
  if (raw <= 1) return 1
  const power = 10 ** Math.floor(Math.log10(raw))
  const factors = power >= 10 ? [1, 2, 2.5, 5, 10] : [1, 2, 5, 10]
  return factors.find((n) => n * power >= raw)! * power
}

function barPath(x: number, y: number, width: number, height: number): string {
  if (height <= 0) return ''
  const r = Math.min(RADIUS, width / 2, height)
  const bottom = y + height
  return (
    `M${x},${bottom}V${y + r}Q${x},${y} ${x + r},${y}` +
    `H${x + width - r}Q${x + width},${y} ${x + width},${y + r}V${bottom}Z`
  )
}

export function usageChart(days: UsageDay[], quota: number, size: ChartSize = DEFAULT_SIZE): UsageChart {
  const total = days.reduce((sum, d) => sum + d.requests, 0)
  const throttled = days.reduce((sum, d) => sum + d.throttled, 0)
  let peak = 0
  let peakDay: string | null = null
  for (const d of days) {
    if (d.requests > peak) {
      peak = d.requests
      peakDay = d.day
    }
  }
  // The axis fits the data, about four round ticks, never below MIN_TOP.
  const target = Math.max(peak * HEADROOM, MIN_TOP)
  const step = niceStep(target / 4)
  const top = Math.ceil(target / step) * step

  const plot = {
    x: size.left,
    y: size.top,
    width: size.width - size.left,
    height: size.height - size.top - size.bottom,
  }
  const baseY = plot.y + plot.height
  const yOf = (value: number) => baseY - (value / top) * plot.height

  const ticks: Tick[] = []
  for (let value = 0; value <= top; value += step) ticks.push({ value, y: yOf(value) })

  const slot = days.length ? (plot.width + size.gap) / days.length : plot.width
  const width = Math.max(slot - size.gap, 1)
  const bars = days.map((d, i) => {
    const raw = (d.requests / top) * plot.height
    // A day with requests is never drawn thinner than one pixel.
    const height = d.requests > 0 ? Math.max(raw, 1) : 0
    const x = plot.x + i * slot
    const y = baseY - height
    return { day: d.day, requests: d.requests, throttled: d.throttled, x, y, width, height, path: barPath(x, y, width, height) }
  })
  const quotaY = quota <= top ? yOf(quota) : null
  return { bars, ticks, quotaY, baseY, top, total, peak, peakDay, throttled, plot }
}
