import { mount } from '@vue/test-utils'
import { describe, expect, it } from 'vitest'

import type { UsageDay } from '@/api/types'
import UsageChart from '@/components/UsageChart.vue'
import { i18n } from '@/i18n'
import { niceStep, usageChart, type ChartSize } from '@/lib/usage'

const SIZE: ChartSize = { width: 316, height: 140, top: 20, bottom: 20, left: 36, gap: 4 }

function days(requests: number[], start = '2026-10-01'): UsageDay[] {
  const first = new Date(`${start}T00:00:00Z`)
  return requests.map((count, i) => ({
    day: new Date(first.getTime() + i * 86_400_000).toISOString().slice(0, 10),
    requests: count,
    throttled: count > 1000 ? count - 1000 : 0,
  }))
}

describe('niceStep', () => {
  it('rounds up to 1, 2, 2.5 or 5 times a power of ten, never a fraction', () => {
    expect([0, 0.3, 1, 3, 4, 7, 12, 30, 240, 1100].map(niceStep)).toEqual([1, 1, 1, 5, 5, 10, 20, 50, 250, 2000])
  })
})

describe('usageChart', () => {
  it('scales the axis to the data, not the quota, and leaves out a quota far above it', () => {
    const chart = usageChart(days([0, 1, 5]), 1000, SIZE)
    // max(5 × 1.25, 10) = 10; a step of 2.5 rounds up to the whole 5.
    expect(chart.top).toBe(10)
    expect(chart.ticks.map((t) => t.value)).toEqual([0, 5, 10])
    expect(chart.quotaY).toBeNull()
    expect(chart.plot).toEqual({ x: 36, y: 20, width: 280, height: 100 })
    // Five requests fill half the plot instead of half a pixel.
    expect(chart.bars[2]!.height).toBe(50)
    expect(chart).toMatchObject({ total: 6, peak: 5, peakDay: '2026-10-03' })
  })

  it('draws the quota line when the quota falls on the axis, with round ticks', () => {
    const chart = usageChart(days([0, 250, 500, 1000]), 1000, SIZE)
    // max(1000 × 1.25, 10) = 1250; a step of 312.5 rounds up to 500, so the top is 1500.
    expect(chart.top).toBe(1500)
    expect(chart.ticks.map((t) => t.value)).toEqual([0, 500, 1000, 1500])
    expect(chart.ticks.map((t) => Math.round(t.y * 100) / 100)).toEqual([120, 86.67, 53.33, 20])
    expect(chart.quotaY).toBeCloseTo(53.33, 2)
    expect(chart.bars.map((b) => b.requests)).toEqual([0, 250, 500, 1000])
    // Four bars and three 4px gaps fill the 280px plot exactly.
    expect(chart.bars.map((b) => b.width)).toEqual([67, 67, 67, 67])
    expect(chart.bars.map((b) => b.x)).toEqual([36, 107, 178, 249])
    expect(chart.bars[0]!.path).toBe('')
    expect(chart.bars[3]!.path).toMatch(/^M249,120V/)
  })

  it('counts the refused requests, and keeps a quiet day at zero and a tiny one visible', () => {
    expect(usageChart(days([100, 1250]), 1000, SIZE).throttled).toBe(250)
    const chart = usageChart(days([0, 1, 1000]), 100_000, SIZE)
    expect(chart.bars[0]!.height).toBe(0)
    expect(chart.bars[1]!.height).toBe(1)
  })
})

describe('UsageChart', () => {
  it('shows a bar and a table row for every day, the quota line and an accessible summary', () => {
    i18n.global.locale.value = 'en'
    const data = days(Array.from({ length: 30 }, (_, i) => i * 10))
    const wrapper = mount(UsageChart, { props: { days: data, quota: 1000 }, global: { plugins: [i18n] } })
    expect(wrapper.findAll('[data-testid="usage-bar"]')).toHaveLength(30)
    const rows = wrapper.findAll('[data-testid="usage-row"]')
    expect(rows).toHaveLength(30)
    // The table lists the newest day first, written out.
    expect(rows[0]!.text()).toContain('30 October 2026')
    expect(rows[0]!.text()).toContain('290')
    const svg = wrapper.find('[data-testid="usage-chart"]')
    expect(svg.attributes('role')).toBe('img')
    expect(svg.attributes('aria-label')).toContain('from 1 October 2026 to today')
    expect(svg.attributes('aria-label')).toContain('The busiest day was 30 October 2026, with 290.')
    // The busiest day is 290, so the axis tops out at 400 and the quota is said in words.
    expect(wrapper.find('.quota').exists()).toBe(false)
    expect(wrapper.find('[data-testid="quota-above"]').text()).toBe('Quota 1,000 a day, well above this')
    expect(wrapper.find('details summary').text()).toBe('Show as a table')
  })

  it('offers no table before the first request', () => {
    i18n.global.locale.value = 'en'
    const wrapper = mount(UsageChart, { props: { days: days([0, 0, 0]), quota: 1000 }, global: { plugins: [i18n] } })
    expect(wrapper.find('[data-testid="usage-none"]').text()).toContain('No requests yet')
    expect(wrapper.find('details').exists()).toBe(false)
  })

  it('writes the numbers the Dutch way in Dutch', () => {
    i18n.global.locale.value = 'nl'
    const wrapper = mount(UsageChart, { props: { days: days([1500]), quota: 1000 }, global: { plugins: [i18n] } })
    // 1,500 requests put the axis at 2,000, so the quota is a line on it, labelled.
    expect(wrapper.find('.quota').exists()).toBe(true)
    expect(wrapper.find('.quota-label').text()).toBe('Limiet 1.000')
    expect(wrapper.find('[data-testid="quota-above"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="usage-row"]').text()).toContain('1.500')
    i18n.global.locale.value = 'en'
  })
})
