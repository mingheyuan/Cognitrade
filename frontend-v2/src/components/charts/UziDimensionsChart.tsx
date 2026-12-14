import { useEffect, useMemo, useRef, useState } from 'react'
import * as echarts from 'echarts'
import { motion } from 'motion/react'
import { computeDimScores } from '../../data/seedData'
import { cn } from '../../lib/cn'
import type { HoldingItem } from '../../types/quant'
import { SegmentedTabs } from '../motion/SegmentedTabs'

interface UziDimensionsChartProps {
  holding: HoldingItem
  theme: 'dark' | 'light'
  reducedMotion: boolean
}

type DimFilter = 'all' | 'strong' | 'weak'

const FILTER_OPTIONS = [
  { value: 'all' as const, label: '全部 22 维' },
  { value: 'strong' as const, label: '优势项 ≥80' },
  { value: 'weak' as const, label: '短板 & Gap' },
]

const PILLAR_DEFS = [
  { id: 'growth', title: '成长与盈利质量', slice: [0, 6] as const },
  { id: 'chain', title: '产业链与订单景气', slice: [6, 11] as const },
  { id: 'momentum', title: '估值与量价动量', slice: [11, 17] as const },
  { id: 'capital', title: '资金筹码与风控', slice: [17, 22] as const },
]

export function UziDimensionsChart({ holding, theme, reducedMotion }: UziDimensionsChartProps) {
  const radarRef = useRef<HTMLDivElement>(null)
  const chartRef = useRef<echarts.ECharts | null>(null)
  const [filter, setFilter] = useState<DimFilter>('all')
  const [hoveredKey, setHoveredKey] = useState<string | null>(null)

  const dims = useMemo(() => computeDimScores(holding), [holding])

  const pillars = useMemo(
    () =>
      PILLAR_DEFS.map((p) => {
        const items = dims.slice(p.slice[0], p.slice[1])
        const avg = items.length
          ? Math.round(items.reduce((acc, d) => acc + d.score, 0) / items.length)
          : 0
        const gapCount = items.filter((d) => d.isGap).length
        return { ...p, items, avg, gapCount }
      }),
    [dims],
  )

  useEffect(() => {
    const el = radarRef.current
    if (!el) return
    try {
      const instance = echarts.init(el, undefined, {
        renderer: 'svg',
        width: el.clientWidth || 260,
        height: el.clientHeight || 240,
      })
      chartRef.current = instance
      const ro = new ResizeObserver(() => {
        if (el.clientWidth > 0 && el.clientHeight > 0) {
          instance.resize()
        }
      })
      ro.observe(el)
      return () => {
        ro.disconnect()
        instance.dispose()
        chartRef.current = null
      }
    } catch {
      return undefined
    }
  }, [])

  useEffect(() => {
    const chart = chartRef.current
    if (!chart) return

    const isDark = theme === 'dark'
    const textColor = isDark ? '#8b95a7' : '#526075'
    const fgColor = isDark ? '#eef1f7' : '#0f172a'
    const webLine = isDark ? 'rgba(255,255,255,0.08)' : 'rgba(15,23,42,0.09)'
    const primary = isDark ? '#7c86e8' : '#4f46e5'

    chart.setOption({
      animation: !reducedMotion,
      animationDuration: 380,
      tooltip: {
        trigger: 'item',
        backgroundColor: isDark ? '#11151d' : '#ffffff',
        borderColor: isDark ? 'rgba(255,255,255,0.12)' : 'rgba(15,23,42,0.12)',
        textStyle: { color: fgColor, fontSize: 12 },
      },
      radar: {
        radius: '64%',
        splitNumber: 4,
        indicator: pillars.map((p) => ({
          name: p.title.replace('与', '\n与'),
          max: 100,
        })),
        axisName: {
          color: textColor,
          fontSize: 12,
        },
        splitLine: { lineStyle: { color: webLine } },
        splitArea: { show: false },
        axisLine: { lineStyle: { color: webLine } },
      },
      series: [
        {
          type: 'radar',
          symbol: 'circle',
          symbolSize: 5,
          data: [
            {
              value: pillars.map((p) => p.avg),
              name: `${holding.code} 支柱均分`,
              lineStyle: { color: primary, width: 1.8 },
              itemStyle: { color: primary },
              areaStyle: {
                color: isDark ? 'rgba(124, 134, 232, 0.16)' : 'rgba(79, 70, 229, 0.12)',
              },
            },
          ],
        },
      ],
    })
  }, [holding.code, pillars, theme, reducedMotion])

  const filterItem = (score: number, isGap: boolean) => {
    if (filter === 'strong') return !isGap && score >= 80
    if (filter === 'weak') return isGap || score < 70
    return true
  }

  return (
    <div className="space-y-4">
      {/* Calm Filter & Legend Bar */}
      <div className="flex flex-wrap items-center justify-between gap-3">
        <SegmentedTabs
          id="dim22-filter"
          options={FILTER_OPTIONS}
          value={filter}
          onChange={setFilter}
          ariaLabel="22维量化因子筛选"
        />
        <div className="flex flex-wrap items-center gap-4 text-xs text-[var(--muted)]">
          <span className="inline-flex items-center gap-1.5">
            <span className="h-2 w-3 rounded-sm bg-[color-mix(in_srgb,var(--primary)_62%,var(--fg)_10%)]" />
            <span>常规因子</span>
          </span>
          <span className="inline-flex items-center gap-1.5">
            <span className="h-2 w-2 rounded-full bg-[var(--success)]" />
            <span>优势项 (≥80)</span>
          </span>
          <span className="inline-flex items-center gap-1.5">
            <span className="h-2 w-2 rounded-full bg-[var(--warning)]" />
            <span>source_gap 缺口</span>
          </span>
        </div>
      </div>

      <div className="grid grid-cols-1 gap-4 xl:grid-cols-12">
        {/* Left: Calm 4-Pillar Radar + Summary */}
        <div className="flex flex-col justify-between rounded-xl border border-[var(--border)] bg-[color-mix(in_srgb,var(--fg)_2%,transparent)] p-3.5 xl:col-span-4">
          <div>
            <div className="flex items-center justify-between text-xs">
              <span className="font-semibold text-[var(--fg)]">四大支柱因子轮廓</span>
              <span className="text-[var(--muted)] tabular-mono">均分概览</span>
            </div>
            <div ref={radarRef} className="mt-2 h-60 w-full" />
          </div>

          <div className="grid grid-cols-2 gap-2 pt-2">
            {pillars.map((p) => (
              <div
                key={p.id}
                className="rounded-lg border border-[var(--border)] bg-[var(--surface)] px-2.5 py-2 text-xs"
              >
                <div className="truncate text-[var(--muted)]">{p.title}</div>
                <div className="mt-0.5 flex items-baseline justify-between">
                  <span className="font-semibold text-[var(--fg)] tabular-mono">{p.avg}</span>
                  {p.gapCount > 0 ? (
                    <span className="text-[var(--warning)] tabular-mono">{p.gapCount} gap</span>
                  ) : (
                    <span className="text-[var(--muted)] tabular-mono">{p.items.length}维</span>
                  )}
                </div>
              </div>
            ))}
          </div>
        </div>

        {/* Right: 2x2 Calm Grouped Matrix */}
        <div className="grid grid-cols-1 gap-3 md:grid-cols-2 xl:col-span-8">
          {pillars.map((pillar) => {
            const visibleItems = pillar.items.filter((d) => filterItem(d.score, d.isGap))
            return (
              <div
                key={pillar.id}
                className="space-y-2.5 rounded-xl border border-[var(--border)] bg-[color-mix(in_srgb,var(--fg)_2%,transparent)] p-3.5"
              >
                <div className="flex items-center justify-between border-b border-[var(--border)] pb-2 text-xs">
                  <span className="font-semibold text-[var(--fg)]">{pillar.title}</span>
                  <span className="text-[var(--muted)] tabular-mono">均分 {pillar.avg}</span>
                </div>

                {visibleItems.length > 0 ? (
                  <div className="space-y-2">
                    {visibleItems.map((d, idx) => {
                      const isStrong = !d.isGap && d.score >= 80
                      const isHovered = hoveredKey === d.key
                      return (
                        <div
                          key={d.key}
                          onMouseEnter={() => setHoveredKey(d.key)}
                          onMouseLeave={() => setHoveredKey(null)}
                          className={cn(
                            'rounded-lg px-2 py-1 transition-colors',
                            isHovered && 'bg-[color-mix(in_srgb,var(--primary)_7%,transparent)]',
                          )}
                        >
                          <div className="mb-1 flex items-center justify-between text-xs">
                            <span
                              className={cn(
                                'truncate',
                                d.isGap
                                  ? 'font-medium text-[var(--warning)]'
                                  : isHovered
                                    ? 'font-medium text-[var(--fg)]'
                                    : 'text-[var(--muted)]',
                              )}
                            >
                              {d.label}
                            </span>

                            {d.isGap ? (
                              <span className="rounded bg-[color-mix(in_srgb,var(--warning)_16%,transparent)] px-1.5 py-0.2 text-xs font-medium text-[var(--warning)] tabular-mono">
                                GAP
                              </span>
                            ) : (
                              <span
                                className={cn(
                                  'inline-flex items-center gap-1 tabular-mono',
                                  isStrong ? 'font-semibold text-[var(--success)]' : 'text-[var(--fg)]',
                                )}
                              >
                                {isStrong && <span className="h-1.5 w-1.5 rounded-full bg-[var(--success)]" />}
                                {d.score}
                              </span>
                            )}
                          </div>

                          <div
                            className={cn(
                              'h-1 w-full overflow-hidden rounded-full',
                              d.isGap
                                ? 'border border-dashed border-[color-mix(in_srgb,var(--warning)_45%,transparent)] bg-[color-mix(in_srgb,var(--warning)_10%,transparent)]'
                                : 'bg-[color-mix(in_srgb,var(--fg)_8%,transparent)]',
                            )}
                          >
                            <motion.div
                              initial={reducedMotion ? false : { width: 0 }}
                              animate={{ width: `${d.score}%` }}
                              transition={{
                                duration: reducedMotion ? 0.01 : 0.36,
                                delay: reducedMotion ? 0 : idx * 0.025,
                                ease: [0.22, 1, 0.36, 1],
                              }}
                              className={cn(
                                'h-full rounded-full',
                                d.isGap
                                  ? 'bg-[var(--warning)]/65'
                                  : isStrong
                                    ? 'bg-[color-mix(in_srgb,var(--success)_65%,var(--primary)_35%)]'
                                    : 'bg-[color-mix(in_srgb,var(--primary)_62%,var(--fg)_10%)]',
                              )}
                            />
                          </div>
                        </div>
                      )
                    })}
                  </div>
                ) : (
                  <div className="py-4 text-center text-xs text-[var(--muted)]">当前筛选条件下无匹配维度</div>
                )}
              </div>
            )
          })}
        </div>
      </div>
    </div>
  )
}
