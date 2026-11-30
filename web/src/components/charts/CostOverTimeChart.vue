<script setup lang="ts">
/* Cost over time, stacked by model.
 *
 * `echarts/core` with explicit chart and component registration, canvas
 * renderer. The monolithic `import * as echarts` pulls every chart type the
 * library has -- roughly a megabyte for one stacked bar. */
import { BarChart } from 'echarts/charts'
import { GridComponent, LegendComponent, TooltipComponent } from 'echarts/components'
import { use } from 'echarts/core'
import { CanvasRenderer } from 'echarts/renderers'
import { computed } from 'vue'
import VChart from 'vue-echarts'

import { useChartPalette } from '@/components/charts/palette'
import type { CostSeries } from '@/lib/costSeries'
import { formatUsd, formatUsdCompact, formatDay, micros, usdNumber } from '@/lib/format'
import { fillFor, resolveToken, shortModel } from '@/lib/series'

use([BarChart, GridComponent, TooltipComponent, LegendComponent, CanvasRenderer])

const props = defineProps<{ series: CostSeries }>()

// ECharts renders to canvas, where `var(--x)` never resolves; `useChartPalette`
// reads tokens out of the computed style and re-reads on both an explicit
// theme toggle and an OS-level scheme flip while on 'system'.
const { palette, fontFamily } = useChartPalette()

const option = computed(() => {
  const { days, models, byModel } = props.series
  const colours = Object.fromEntries(models.map((model) => [model, resolveToken(fillFor(model))]))

  return {
    animationDuration: 260,
    grid: { top: 28, right: 12, bottom: 28, left: 62 },
    legend: {
      top: 0,
      left: 0,
      icon: 'roundRect',
      itemWidth: 9,
      itemHeight: 9,
      itemGap: 14,
      textStyle: { color: palette.value.muted, fontSize: 12, fontFamily },
      data: models.map(shortModel),
    },
    tooltip: {
      trigger: 'axis',
      // Not 'shadow': that paints a grey band over the whole category slot,
      // which reads as a disabled overlay rather than a hover. The bars
      // themselves carry the highlight, via `emphasis.focus` below.
      axisPointer: { type: 'none' },
      backgroundColor: palette.value.surface,
      borderColor: palette.value.line,
      borderWidth: 1,
      padding: [8, 10],
      textStyle: { color: palette.value.ink, fontSize: 12, fontFamily },
      formatter: (params: Array<{ name: string; seriesName: string; value: number }>) => {
        const head = `<div style="color:${palette.value.muted};margin-bottom:4px">${formatDay(
          params[0]?.name ?? '',
        )}</div>`
        let sum = 0
        const lines = params
          .filter((entry) => entry.value > 0)
          .map((entry) => {
            sum += entry.value
            // No estimated marker inside the chart: the panel subtitle already
            // says every figure here is estimated, and a '~' in front of a
            // dollar amount reads as a minus sign at this size.
            return `<div style="display:flex;gap:12px;justify-content:space-between"><span>${
              entry.seriesName
            }</span><b style="font-variant-numeric:tabular-nums">${formatUsd(
              micros(entry.value * 1_000_000),
            )}</b></div>`
          })
          .join('')
        const total = `<div style="border-top:1px solid ${
          palette.value.line
        };margin-top:6px;padding-top:5px;display:flex;gap:12px;justify-content:space-between"><span>Total</span><b style="font-variant-numeric:tabular-nums">${formatUsd(
          micros(sum * 1_000_000),
        )}</b></div>`
        return head + lines + total
      },
    },
    xAxis: {
      type: 'category',
      data: days,
      axisLine: { lineStyle: { color: palette.value.line } },
      axisTick: { show: false },
      axisLabel: {
        color: palette.value.muted,
        fontSize: 11,
        fontFamily,
        formatter: (value: string) => formatDay(value),
        hideOverlap: true,
      },
    },
    yAxis: {
      type: 'value',
      splitLine: { lineStyle: { color: palette.value.line, type: 'solid' } },
      axisLabel: {
        color: palette.value.muted,
        fontSize: 11,
        fontFamily,
        formatter: (value: number) => formatUsdCompact(micros(value * 1_000_000)),
      },
    },
    series: models.map((model) => ({
      name: shortModel(model),
      type: 'bar',
      stack: 'cost',
      // `usdNumber` is the only sanctioned micros -> float conversion, and it
      // lives in lib/format so a raw division never reaches a chart.
      data: (byModel[model] ?? []).map(usdNumber),
      itemStyle: { color: colours[model] },
      barMaxWidth: 26,
      // Hover marks the column and changes nothing else.
      //
      // Every focus mode was wrong here: 'series' lit one model across every
      // day, 'self' dimmed the rest of the very stack the tooltip describes,
      // and both read as the chart greying itself out. The colour must also be
      // restated -- ECharts derives an emphasis fill from the base otherwise,
      // and on this palette it derives one that renders invisible, so the bars
      // disappeared under the cursor.
      emphasis: {
        focus: 'none',
        itemStyle: {
          color: colours[model],
          borderColor: palette.value.ink,
          borderWidth: 1,
        },
      },
    })),
  }
})
</script>

<template>
  <VChart class="chart" :option="option" autoresize />
</template>

<style scoped>
/* Not a Tailwind height utility. vue-echarts ships an unlayered
 * `.echarts { height: 100% }`, and unlayered CSS beats anything in
 * `@layer utilities` -- so `h-[280px]` loses and ECharts initialises into a
 * zero-height box. A scoped rule is unlayered too, and wins on specificity. */
.chart {
  width: 100%;
  height: 280px;
}
</style>
