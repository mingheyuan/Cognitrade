import { useEffect, useRef, useState } from 'react'
import {
  AreaSeries,
  ColorType,
  CrosshairMode,
  LineSeries,
  LineStyle,
  createChart,
  type IChartApi,
  type ISeriesApi,
  type Time,
} from 'lightweight-charts'
import { NAV_TIMEFRAME_DATA } from '../../data/seedData'
import type { NavTimeframe } from '../../types/quant'

interface NavCompareChartProps {
  timeframe: NavTimeframe
  theme: 'dark' | 'light'
}

export function NavCompareChart({ timeframe, theme }: NavCompareChartProps) {
  const containerRef = useRef<HTMLDivElement>(null)
  const chartRef = useRef<IChartApi | null>(null)
  const portSeriesRef = useRef<ISeriesApi<'Area'> | null>(null)
  const benchSeriesRef = useRef<ISeriesApi<'Line'> | null>(null)
  const [hoverInfo, setHoverInfo] = useState<{
    time: string
    port: number
    bench: number
  } | null>(null)

  useEffect(() => {
    const el = containerRef.current
    if (!el) return

    const isDark = theme === 'dark'
    const textColor = isDark ? '#8b95a7' : '#526075'
    const gridColor = isDark ? 'rgba(255,255,255,0.06)' : 'rgba(15,23,42,0.06)'
    const primaryColor = isDark ? '#5e6ad2' : '#4f46e5'
    const benchColor = isDark ? '#64748b' : '#94a3b8'

    let chart: IChartApi | null = null
    try {
      chart = createChart(el, {
        width: el.clientWidth || 640,
        height: el.clientHeight || 256,
        layout: {
          background: { type: ColorType.Solid, color: 'transparent' },
          textColor,
          fontFamily: 'ui-monospace, SFMono-Regular, Menlo, monospace',
          fontSize: 12,
        },
        grid: {
          vertLines: { color: gridColor },
          horzLines: { color: gridColor },
        },
        crosshair: {
          mode: CrosshairMode.Normal,
        },
        rightPriceScale: {
          borderColor: gridColor,
        },
        timeScale: {
          borderColor: gridColor,
          fixLeftEdge: true,
          fixRightEdge: true,
        },
        handleScroll: false,
        handleScale: false,
      })

      const portSeries = chart.addSeries(AreaSeries, {
        lineColor: primaryColor,
        topColor: isDark ? 'rgba(94, 106, 210, 0.34)' : 'rgba(79, 70, 229, 0.24)',
        bottomColor: 'rgba(94, 106, 210, 0.0)',
        lineWidth: 2,
        priceFormat: { type: 'price', precision: 3, minMove: 0.001 },
      })

      const benchSeries = chart.addSeries(LineSeries, {
        color: benchColor,
        lineWidth: 2,
        lineStyle: LineStyle.Dashed,
        priceFormat: { type: 'price', precision: 3, minMove: 0.001 },
      })

      chartRef.current = chart
      portSeriesRef.current = portSeries
      benchSeriesRef.current = benchSeries

      chart.subscribeCrosshairMove((param) => {
        if (!param.time || !param.seriesData) {
          setHoverInfo(null)
          return
        }
        const pData = param.seriesData.get(portSeries) as { value?: number } | undefined
        const bData = param.seriesData.get(benchSeries) as { value?: number } | undefined
        if (typeof pData?.value === 'number' && typeof bData?.value === 'number') {
          setHoverInfo({
            time: String(param.time),
            port: pData.value,
            bench: bData.value,
          })
        } else {
          setHoverInfo(null)
        }
      })

      const ro = new ResizeObserver((entries) => {
        for (const entry of entries) {
          const { width, height } = entry.contentRect
          if (width > 10 && height > 10) {
            chart?.applyOptions({ width, height })
            chart?.timeScale().fitContent()
          }
        }
      })
      ro.observe(el)

      return () => {
        ro.disconnect()
        chart?.remove()
        chartRef.current = null
        portSeriesRef.current = null
        benchSeriesRef.current = null
      }
    } catch {
      return undefined
    }
  }, [theme])

  useEffect(() => {
    const portSeries = portSeriesRef.current
    const benchSeries = benchSeriesRef.current
    const chart = chartRef.current
    if (!portSeries || !benchSeries || !chart) return

    const dataset = NAV_TIMEFRAME_DATA[timeframe]
    portSeries.setData(
      dataset.times.map((t, i) => ({
        time: t as Time,
        value: dataset.portfolio[i],
      })),
    )
    benchSeries.setData(
      dataset.times.map((t, i) => ({
        time: t as Time,
        value: dataset.benchmark[i],
      })),
    )
    chart.timeScale().fitContent()
  }, [timeframe, theme])

  return (
    <div className="relative h-64 w-full">
      <div ref={containerRef} className="h-full w-full" />
      {hoverInfo && (
        <div className="pointer-events-none absolute top-2 left-2 z-10 rounded-lg border border-[var(--card-border)] bg-[var(--card)]/95 px-2.5 py-1.5 text-xs tabular-mono shadow-md backdrop-blur-sm">
          <span className="text-[var(--muted)]">{hoverInfo.time}</span>
          <span className="mx-1.5 text-[var(--fg)] font-semibold">组合 {hoverInfo.port.toFixed(3)}</span>
          <span className="text-[var(--muted)]">vs 基准 {hoverInfo.bench.toFixed(3)}</span>
        </div>
      )}
    </div>
  )
}
