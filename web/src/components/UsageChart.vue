<script setup lang="ts">
// UsageChart: a key's requests per UTC day as bars in chart-bar on an axis scaled to the
// data (round ticks, hairlines in --line), a dashed ink line at the daily quota when it
// falls on that axis (otherwise a line of text says the quota is well above), a
// control-border baseline labelled with the first day and "Today", and the same figures
// as a table one click away. Drawn with SVG attributes and classes only (no
// inline style, as the CSP requires), and redrawn at the width it gets, so 30 bars and
// their labels fit a phone.
import { computed, onBeforeUnmount, onMounted, ref, useTemplateRef } from 'vue'
import { useI18n } from 'vue-i18n'

import type { UsageDay } from '@/api/types'
import type { Locale } from '@/i18n'
import { formatDay, formatNumber, utcToday } from '@/lib/format'
import { DEFAULT_SIZE, usageChart } from '@/lib/usage'

const props = defineProps<{ days: UsageDay[]; quota: number }>()
const { t, locale } = useI18n()
const lang = computed(() => locale.value as Locale)
const n = (value: number) => formatNumber(value, lang.value)

const width = ref(DEFAULT_SIZE.width)
const frame = useTemplateRef<HTMLElement>('frame')
let observer: ResizeObserver | null = null

onMounted(() => {
  if (!frame.value || typeof ResizeObserver === 'undefined') return
  observer = new ResizeObserver(([entry]) => {
    if (entry && entry.contentRect.width > 0) width.value = Math.round(entry.contentRect.width)
  })
  observer.observe(frame.value)
})
onBeforeUnmount(() => observer?.disconnect())

const narrow = computed(() => width.value < 480)
const size = computed(() => ({
  ...DEFAULT_SIZE,
  width: width.value,
  height: narrow.value ? 180 : DEFAULT_SIZE.height,
  left: narrow.value ? 36 : DEFAULT_SIZE.left,
  gap: narrow.value ? 3 : 4,
}))
const chart = computed(() => usageChart(props.days, props.quota, size.value))
const today = utcToday()
const todayCount = computed(() => props.days.find((d) => d.day === today)?.requests ?? 0)
const first = computed(() => props.days[0]?.day ?? today)

const label = computed(() =>
  t('usage.chartLabel', {
    first: formatDay(first.value, lang.value),
    peakDay: chart.value.peakDay ? formatDay(chart.value.peakDay, lang.value) : '–',
    peak: n(chart.value.peak),
    today: n(todayCount.value),
    quota: n(props.quota),
  }),
)
const newestFirst = computed(() => [...props.days].reverse())
const dayName = (day: string) => (day === today ? t('usage.today') : formatDay(day, lang.value))
</script>

<template>
  <div class="usage">
    <div ref="frame" class="usage__frame">
      <svg
        class="usage__chart"
        role="img"
        :aria-label="label"
        :viewBox="`0 0 ${size.width} ${size.height}`"
        :width="size.width"
        :height="size.height"
        data-testid="usage-chart"
      >
        <g aria-hidden="true">
          <g v-for="tick in chart.ticks" :key="tick.value">
            <line v-if="tick.value > 0" class="grid" :x1="chart.plot.x" :x2="size.width" :y1="tick.y" :y2="tick.y" />
            <text class="axis" :x="chart.plot.x - 8" :y="tick.y + 4" text-anchor="end">{{ n(tick.value) }}</text>
          </g>
          <path v-for="bar in chart.bars" :key="bar.day" class="bar" :d="bar.path" data-testid="usage-bar">
            <title>{{ dayName(bar.day) }}: {{ n(bar.requests) }}</title>
          </path>
          <line class="baseline" :x1="chart.plot.x" :x2="size.width" :y1="chart.baseY + 0.5" :y2="chart.baseY + 0.5" />
          <template v-if="chart.quotaY !== null">
            <line class="quota" :x1="chart.plot.x" :x2="size.width" :y1="chart.quotaY" :y2="chart.quotaY" />
            <text class="quota-label" :x="size.width" :y="chart.quotaY - 6" text-anchor="end">
              {{ t('usage.quotaLine', { quota: n(quota) }) }}
            </text>
          </template>
          <text class="axis" :x="chart.plot.x" :y="size.height - 6" text-anchor="start">{{ formatDay(first, lang, true) }}</text>
          <text class="axis" :x="size.width" :y="size.height - 6" text-anchor="end">{{ t('usage.today') }}</text>
        </g>
      </svg>
    </div>

    <p v-if="chart.quotaY === null" class="type-caption usage__quota" data-testid="quota-above">
      {{ t('usage.quotaAbove', { quota: n(quota) }) }}
    </p>

    <p v-if="chart.total === 0" class="secondary" data-testid="usage-none">{{ t('usage.none') }}</p>

    <details v-else class="usage__details">
      <summary>{{ t('usage.tableToggle') }}</summary>
      <table class="usage__table">
        <caption class="visually-hidden">{{ t('usage.tableCaption') }}</caption>
        <thead>
          <tr>
            <th scope="col">{{ t('usage.day') }}</th>
            <th scope="col" class="num">{{ t('usage.requests') }}</th>
            <th scope="col" class="num">{{ t('usage.refused') }}</th>
          </tr>
        </thead>
        <tbody>
          <tr v-for="day in newestFirst" :key="day.day" data-testid="usage-row">
            <th scope="row">{{ formatDay(day.day, lang) }}</th>
            <td class="num">{{ n(day.requests) }}</td>
            <td class="num">{{ n(day.throttled) }}</td>
          </tr>
        </tbody>
      </table>
    </details>
  </div>
</template>

<style scoped>
.usage {
  display: flex;
  flex-direction: column;
  gap: var(--space-4);
}

.usage__frame {
  width: 100%;
  min-width: 0;
}

.usage__chart {
  display: block;
  width: 100%;
  height: auto;
  overflow: visible;
}

.bar {
  fill: var(--chart-bar);
}

.grid {
  stroke: var(--line);
  stroke-width: 1;
}

.baseline {
  stroke: var(--control-border);
  stroke-width: 1;
}

.quota {
  stroke: var(--ink);
  stroke-width: 2;
  stroke-dasharray: 6 4;
}

.axis,
.quota-label {
  fill: var(--ink-secondary);
  font-family: var(--font-sans);
  font-size: 13px;
}

.quota-label {
  fill: var(--ink);
  font-weight: 600;
}

.usage__quota {
  margin-top: calc(-1 * var(--space-2));
  color: var(--ink);
  font-weight: 600;
}

.usage__details summary {
  display: flex;
  align-items: center;
  min-height: 44px;
  color: var(--link);
  text-decoration: underline;
  text-underline-offset: 0.18em;
  cursor: pointer;
}

.usage__table {
  width: 100%;
  border-collapse: collapse;
  margin-top: var(--space-2);
  font-variant-numeric: tabular-nums;
}

.usage__table th,
.usage__table td {
  text-align: left;
  padding: var(--space-2) var(--space-3) var(--space-2) 0;
  border-bottom: 1px solid var(--line);
}

.usage__table th[scope='row'] {
  font-weight: 400;
}

.usage__table .num {
  text-align: right;
  padding-right: 0;
  padding-left: var(--space-3);
}
</style>
