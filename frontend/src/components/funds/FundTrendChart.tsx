import { LineChart as LineChartIcon } from 'lucide-react'
import { useMemo, useState } from 'react'
import {
  CartesianGrid,
  Legend,
  Line,
  LineChart,
  ResponsiveContainer,
  Tooltip,
  XAxis,
  YAxis,
} from 'recharts'
import { type RecordValue, type TrendRange, trendRows } from './helpers'

export function FundTrendChart({
  rows,
  dateKey,
  series,
  title,
  pointLabel,
}: {
  rows: RecordValue[]
  dateKey: string
  series: Array<{ key: string; label: string; color: string }>
  title: string
  pointLabel: string
}) {
  const [range, setRange] = useState<TrendRange>('all')
  const visible = useMemo(() => trendRows(rows, dateKey, range), [dateKey, range, rows])

  if (rows.length < 2) {
    return <div className="fund-trend-empty"><LineChartIcon size={18} /><span>暂无足够历史点绘制{title}</span></div>
  }

  return (
    <section className="fund-trend-panel">
      <header>
        <div><LineChartIcon size={15} /><strong>{title}</strong><span>{rows.length} 个{pointLabel}</span></div>
        <div className="fund-trend-ranges" role="group" aria-label={`${title}区间`}>
          {([['1y', '近 1 年'], ['3y', '近 3 年'], ['all', '全部']] as const).map(([id, label]) => (
            <button key={id} type="button" className={range === id ? 'is-active' : ''} onClick={() => setRange(id)}>{label}</button>
          ))}
        </div>
      </header>
      <div className="fund-trend-chart" role="img" aria-label={`${title}，当前展示 ${visible.length} 个点，共 ${rows.length} 个点`}>
        <ResponsiveContainer width="100%" height="100%">
          <LineChart data={visible} margin={{ top: 10, right: 18, bottom: 0, left: 0 }}>
            <CartesianGrid stroke="var(--border)" vertical={false} />
            <XAxis dataKey={dateKey} minTickGap={44} tick={{ fill: 'var(--muted)', fontSize: 10 }} axisLine={false} tickLine={false} />
            <YAxis domain={['auto', 'auto']} width={56} tick={{ fill: 'var(--muted)', fontSize: 10 }} axisLine={false} tickLine={false} />
            <Tooltip contentStyle={{ background: 'var(--surface-solid)', border: '1px solid var(--border-strong)', borderRadius: 10, color: 'var(--text)', fontSize: 11, boxShadow: 'var(--shadow-sm)' }} />
            <Legend wrapperStyle={{ fontSize: 10 }} />
            {series.map((item) => <Line key={item.key} dataKey={item.key} name={item.label} stroke={item.color} strokeWidth={1.8} dot={false} connectNulls />)}
          </LineChart>
        </ResponsiveContainer>
      </div>
      <footer><span>覆盖 {String(visible[0]?.[dateKey] || '—')} 至 {String(visible.at(-1)?.[dateKey] || '—')}</span><span>显示 {visible.length} / {rows.length} 点</span></footer>
    </section>
  )
}
