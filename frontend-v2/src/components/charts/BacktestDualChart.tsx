import { useEffect, useRef } from 'react'
import * as echarts from 'echarts'
import { BarChart3, Loader2 } from 'lucide-react'
import type { StrategyBacktestEquityPoint, StrategyBacktestTrade } from '../../types/quant'

interface BacktestDualChartProps {
  equityCurve: StrategyBacktestEquityPoint[]
  trades?: StrategyBacktestTrade[]
  initialCash?: number
  loading?: boolean
  emptyMessage?: string
  theme: 'dark' | 'light'
  reducedMotion: boolean
}

export function BacktestDualChart({
  equityCurve,
  trades = [],
  initialCash,
  loading = false,
  emptyMessage = '暂无回测净值数据，请从下方历史回测记录中选择一条，或发起新的回测任务',
  theme,
  reducedMotion,
}: BacktestDualChartProps) {
  const containerRef = useRef<HTMLDivElement>(null)
  const chartRef = useRef<echarts.ECharts | null>(null)

  const hasPoints = equityCurve.length > 0

  useEffect(() => {
    const el = containerRef.current
    if (!el || !hasPoints) return
    try {
      const instance = echarts.init(el, undefined, {
        renderer: 'svg',
        width: el.clientWidth || 640,
        height: el.clientHeight || 360,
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
  }, [hasPoints])

  useEffect(() => {
    const chart = chartRef.current
    if (!chart || !hasPoints) return

    const baseCash =
      typeof initialCash === 'number' && initialCash > 0
        ? initialCash
        : equityCurve[0].equity > 0
          ? equityCurve[0].equity
          : 1_000_000

    const dates = equityCurve.map((p) => p.date)
    const navs = equityCurve.map((p) => Number((p.equity / baseCash).toFixed(6)))

    let peak = equityCurve[0].equity > 0 ? equityCurve[0].equity : baseCash
    const drawdowns = equityCurve.map((p) => {
      peak = Math.max(peak, p.equity)
      return peak > 0 ? Number((((p.equity - peak) / peak) * 100).toFixed(4)) : 0
    })

    const minNav = Math.min(...navs)
    const maxNav = Math.max(...navs)
    const navSpan = maxNav - minNav
    const navDecimals = navSpan < 0.02 ? 4 : navSpan < 0.1 ? 3 : 2
    const navPad = navSpan < 0.0005 ? 0.005 : navSpan * 0.18
    const yNavMin = Number((minNav - navPad).toFixed(navDecimals + 1))
    const yNavMax = Number((maxNav + navPad).toFixed(navDecimals + 1))

    const minDd = Math.min(0, ...drawdowns)
    const absDd = Math.abs(minDd)
    const ddDecimals = absDd < 2 ? 2 : 1
    const yDdMin =
      absDd < 0.0001
        ? -1
        : absDd < 2
          ? -Math.max(0.2, Math.ceil(absDd * 1.3 * 10) / 10)
          : -Math.ceil(absDd * 1.25)

    // Group trades by execution date for markers & tooltip
    const tradesByDate = new Map<string, StrategyBacktestTrade[]>()
    for (const t of trades) {
      if (!t.date) continue
      const list = tradesByDate.get(t.date) || []
      list.push(t)
      tradesByDate.set(t.date, list)
    }

    const isDark = theme === 'dark'
    const textColor = isDark ? '#8b95a7' : '#526075'
    const fgColor = isDark ? '#eef1f7' : '#0f172a'
    const splitLineColor = isDark ? 'rgba(255,255,255,0.06)' : 'rgba(15,23,42,0.07)'
    const chart2 = isDark ? '#22d3ee' : '#0891b2'
    const successColor = isDark ? '#34d399' : '#059669'
    const errorColor = isDark ? '#f43f5e' : '#e11d48'

    const markPoints: Array<Record<string, unknown>> = []
    equityCurve.forEach((pt, idx) => {
      const dayTrades = tradesByDate.get(pt.date)
      if (!dayTrades || dayTrades.length === 0) return
      const hasBuy = dayTrades.some((t) => t.side.toLowerCase() === 'buy')
      const hasSell = dayTrades.some((t) => t.side.toLowerCase() === 'sell')
      const label = hasBuy && hasSell ? '调' : hasBuy ? '买' : '卖'
      markPoints.push({
        coord: [idx, navs[idx]],
        value: label,
        symbol: 'pin',
        symbolSize: 26,
        itemStyle: {
          color: hasBuy && !hasSell ? successColor : errorColor,
        },
        label: {
          color: '#ffffff',
          fontSize: 10,
          fontWeight: 600,
        },
      })
    })

    chart.setOption(
      {
        animation: !reducedMotion,
        animationDuration: 380,
        animationEasing: 'cubicOut',
        tooltip: {
          trigger: 'axis',
          axisPointer: { type: 'cross' },
          backgroundColor: isDark ? '#11151d' : '#ffffff',
          borderColor: isDark ? 'rgba(255,255,255,0.12)' : 'rgba(15,23,42,0.12)',
          textStyle: { color: fgColor, fontSize: 12 },
          formatter: (params: unknown) => {
            const rows = Array.isArray(params) ? params : [params]
            const first = rows[0] as { dataIndex?: number; axisValue?: string } | undefined
            const idx = typeof first?.dataIndex === 'number' ? first.dataIndex : 0
            const pt = equityCurve[idx]
            if (!pt) return ''
            const nav = navs[idx]
            const dd = drawdowns[idx]
            const posPct = pt.equity > 0 ? (pt.market_value / pt.equity) * 100 : 0
            const dayTrades = tradesByDate.get(pt.date) || []
            const tradeHtml =
              dayTrades.length > 0
                ? `<div style="margin-top:6px;padding-top:4px;border-top:1px solid ${splitLineColor}">${dayTrades
                    .map((t) => {
                      const isBuy = t.side.toLowerCase() === 'buy'
                      return `<div style="color:${isBuy ? successColor : errorColor}">${isBuy ? '▲ 买入' : '▼ 卖出'} ${t.symbol} · ${t.quantity}股 @ ¥${t.price.toFixed(2)}</div>`
                    })
                    .join('')}</div>`
                : ''
            return `<div style="font-family:ui-monospace,SFMono-Regular,Menlo,monospace;line-height:1.65;min-width:190px">
              <div style="font-weight:700;margin-bottom:2px">${pt.date}</div>
              <div>累计净值: <strong>${nav.toFixed(4)}</strong></div>
              <div>总权益: <strong>¥${pt.equity.toLocaleString('zh-CN', { minimumFractionDigits: 2, maximumFractionDigits: 2 })}</strong></div>
              <div>持仓市值: ¥${pt.market_value.toLocaleString('zh-CN', { minimumFractionDigits: 2, maximumFractionDigits: 2 })} (${posPct.toFixed(1)}%)</div>
              <div>可用现金: ¥${pt.cash.toLocaleString('zh-CN', { minimumFractionDigits: 2, maximumFractionDigits: 2 })}</div>
              <div>水下回撤: <strong style="color:${dd < 0 ? errorColor : textColor}">${dd.toFixed(2)}%</strong></div>
              ${tradeHtml}
            </div>`
          },
        },
        axisPointer: { link: [{ xAxisIndex: 'all' }] },
        grid: [
          { left: 66, right: 24, top: 24, height: 182 },
          { left: 66, right: 24, top: 234, height: 82 },
        ],
        xAxis: [
          {
            type: 'category',
            gridIndex: 0,
            boundaryGap: false,
            data: dates,
            axisTick: { show: false },
            axisLabel: { show: false },
            axisLine: { lineStyle: { color: splitLineColor } },
          },
          {
            type: 'category',
            gridIndex: 1,
            boundaryGap: false,
            data: dates,
            axisTick: { show: false },
            axisLabel: {
              color: textColor,
              fontSize: 11,
              margin: 12,
              hideOverlap: true,
              formatter: (v: string) => (v.length >= 10 ? v.slice(5) : v),
            },
            axisLine: { lineStyle: { color: splitLineColor } },
          },
        ],
        yAxis: [
          {
            type: 'value',
            gridIndex: 0,
            min: yNavMin,
            max: yNavMax,
            splitNumber: 4,
            axisLabel: {
              color: textColor,
              fontSize: 11,
              margin: 10,
              formatter: (v: number) => v.toFixed(navDecimals),
            },
            splitLine: { lineStyle: { color: splitLineColor } },
          },
          {
            type: 'value',
            gridIndex: 1,
            max: 0,
            min: yDdMin,
            splitNumber: 2,
            axisLabel: {
              color: textColor,
              fontSize: 11,
              margin: 10,
              formatter: (v: number) => `${v.toFixed(ddDecimals)}%`,
            },
            splitLine: { lineStyle: { color: splitLineColor } },
          },
        ],
        series: [
          {
            name: '累计净值',
            type: 'line',
            xAxisIndex: 0,
            yAxisIndex: 0,
            smooth: false,
            showSymbol: dates.length <= 25,
            symbolSize: 5,
            lineStyle: { width: 2.2, color: chart2 },
            itemStyle: { color: chart2 },
            areaStyle: {
              color: new echarts.graphic.LinearGradient(0, 0, 0, 1, [
                { offset: 0, color: isDark ? 'rgba(34,211,238,0.24)' : 'rgba(8,145,178,0.18)' },
                { offset: 1, color: 'rgba(34,211,238,0)' },
              ]),
            },
            markLine: {
              silent: true,
              symbol: 'none',
              lineStyle: { type: 'dashed', color: splitLineColor, width: 1 },
              label: { show: false },
              data: [{ yAxis: 1 }],
            },
            markPoint: markPoints.length > 0 ? { data: markPoints } : undefined,
            data: navs,
          },
          {
            name: '水下回撤',
            type: 'line',
            xAxisIndex: 1,
            yAxisIndex: 1,
            smooth: false,
            showSymbol: false,
            lineStyle: { width: 1.6, color: errorColor },
            areaStyle: { color: isDark ? 'rgba(244,63,94,0.26)' : 'rgba(225,29,72,0.18)' },
            data: drawdowns,
          },
        ],
      },
      true,
    )
  }, [equityCurve, trades, initialCash, hasPoints, theme, reducedMotion])

  if (loading && !hasPoints) {
    return (
      <div className="flex h-[360px] w-full flex-col items-center justify-center gap-2 rounded-xl border border-[var(--border)] bg-[color-mix(in_srgb,var(--fg)_2%,transparent)] text-xs text-[var(--muted)]">
        <Loader2 className="h-5 w-5 animate-spin text-[var(--primary)]" />
        <span>正在加载回测净值与回撤序列...</span>
      </div>
    )
  }

  if (!hasPoints) {
    return (
      <div className="flex h-[320px] w-full flex-col items-center justify-center gap-2 rounded-xl border border-dashed border-[var(--border)] bg-[color-mix(in_srgb,var(--fg)_1.5%,transparent)] px-6 text-center text-xs text-[var(--muted)]">
        <BarChart3 className="h-6 w-6 opacity-50" />
        <div className="max-w-md leading-relaxed">{emptyMessage}</div>
      </div>
    )
  }

  return <div ref={containerRef} className="h-[360px] w-full" />
}
