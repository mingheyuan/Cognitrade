import { useEffect, useRef } from 'react'
import * as echarts from 'echarts'
import type { PaperEquityCurvePoint } from '../../types/quant'

interface PaperEquityChartProps {
  points: PaperEquityCurvePoint[]
  theme: 'dark' | 'light'
  reducedMotion: boolean
}

export function PaperEquityChart({ points, theme, reducedMotion }: PaperEquityChartProps) {
  const containerRef = useRef<HTMLDivElement>(null)
  const chartRef = useRef<echarts.ECharts | null>(null)

  useEffect(() => {
    const el = containerRef.current
    if (!el) return
    try {
      const instance = echarts.init(el, undefined, {
        renderer: 'svg',
        width: el.clientWidth || 640,
        height: el.clientHeight || 220,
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
    if (!chart || points.length === 0) return

    const isDark = theme === 'dark'
    const textColor = isDark ? '#8b95a7' : '#526075'
    const fgColor = isDark ? '#eef1f7' : '#0f172a'
    const splitLineColor = isDark ? 'rgba(255,255,255,0.06)' : 'rgba(15,23,42,0.07)'
    const lineColor = isDark ? '#34d399' : '#059669'

    chart.setOption({
      animation: !reducedMotion,
      animationDuration: 320,
      tooltip: {
        trigger: 'axis',
        backgroundColor: isDark ? '#11151d' : '#ffffff',
        borderColor: isDark ? 'rgba(255,255,255,0.12)' : 'rgba(15,23,42,0.12)',
        textStyle: { color: fgColor, fontSize: 12 },
      },
      grid: { left: 68, right: 20, top: 18, bottom: 26 },
      xAxis: {
        type: 'category',
        data: points.map((p) => p.as_of.slice(5, 19).replace('T', ' ')),
        axisLabel: { color: textColor, fontSize: 11 },
        axisLine: { lineStyle: { color: splitLineColor } },
      },
      yAxis: {
        type: 'value',
        scale: true,
        axisLabel: {
          color: textColor,
          fontSize: 11,
          formatter: (v: number) => `¥${Math.round(v).toLocaleString()}`,
        },
        splitLine: { lineStyle: { color: splitLineColor } },
      },
      series: [
        {
          name: '账户总权益',
          type: 'line',
          smooth: true,
          showSymbol: points.length <= 12,
          data: points.map((p) => Number(p.equity.toFixed(2))),
          lineStyle: { color: lineColor, width: 2.2 },
          itemStyle: { color: lineColor },
          areaStyle: {
            color: new echarts.graphic.LinearGradient(0, 0, 0, 1, [
              { offset: 0, color: isDark ? 'rgba(52,211,153,0.22)' : 'rgba(5,150,105,0.18)' },
              { offset: 1, color: 'rgba(5,150,105,0.0)' },
            ]),
          },
        },
      ],
    })
  }, [points, theme, reducedMotion])

  if (points.length === 0) {
    return (
      <div className="flex h-[180px] items-center justify-center rounded-xl border border-dashed border-[var(--border)] text-xs text-[var(--muted)]">
        暂无实时权益快照记录，点击「刷新实时行情」或下单成交后将自动采集权益曲线点位。
      </div>
    )
  }

  return <div ref={containerRef} className="h-[210px] w-full" />
}
