import { ArrowUpDown, Check, Copy, Search } from 'lucide-react'
import { useMemo, useState } from 'react'
import { dimensionStatusMeta, formatDateTime } from './status'
import { StatusBadge } from './shared'
import type { JsonValue } from './types'

type JsonRecord = Record<string, JsonValue>

const FIELD_LABELS: Record<string, string> = {
  // Fund holdings & lookthrough
  fund_code: '基金代码',
  fund_name: '基金名称',
  fund_type: '基金类型',
  asset_type: '资产类型',
  market: '市场',
  exchange: '交易所',
  holding_source: '持仓来源',
  is_fund_of_funds: '联接 / FOF',
  requested_top_n: '展开持仓数',
  analysis_as_of_date: '分析基准日',
  as_of_date: '基准日期',
  cutoff_at: '截止时点',
  disclosure_date: '披露日期',
  availability_at: '数据可用时间',
  parent_allocation_weight_pct: '母基金穿透仓位',
  holdings: '持仓明细',
  rank: '排名',
  source_rank: '原始排名',
  symbol: '证券代码',
  code: '代码',
  name: '名称',
  status: '状态',
  fund_weight_pct: '基金穿透权重',
  disclosed_weight_pct: '披露权重',
  weight_pct: '权重',
  weight: '权重',
  shares: '持股数',
  market_value: '持仓市值',
  // Equity basic & valuation
  price: '最新价',
  close: '收盘价',
  open: '开盘价',
  high: '最高价',
  low: '最低价',
  prev_close: '昨收价',
  change_pct: '涨跌幅',
  pct_chg: '涨跌幅',
  volume: '成交量',
  amount: '成交额',
  turnover_rate: '换手率',
  market_cap: '总市值',
  float_market_cap: '流通市值',
  total_shares: '总股本',
  pe_ttm: '市盈率 PE (TTM)',
  pe: '市盈率 PE',
  pb: '市净率 PB',
  pb_mrq: '市净率 PB',
  ps_ttm: '市销率 PS',
  roe: 'ROE',
  roe_ttm: 'ROE (TTM)',
  roa: 'ROA',
  dividend_yield: '股息率',
  dividend_yield_pct: '股息率',
  high_52w: '52 周最高',
  low_52w: '52 周最低',
  currency: '计价币种',
  industry: '所属行业',
  sector: '所属板块',
  trading_status: '交易状态',
  // Financials & tables
  period: '报告期',
  report_date: '报告期',
  report_type: '报告类型',
  revenue: '营业总收入',
  revenue_yi: '营业收入（亿）',
  net_income: '归母净利润',
  net_profit: '净利润',
  net_profit_yi: '净利润（亿）',
  gross_margin: '毛利率',
  gross_margin_pct: '毛利率',
  net_margin: '净利率',
  net_margin_pct: '净利率',
  yoy_pct: '同比增速',
  eps: '每股收益 EPS',
  bps: '每股净资产 BPS',
  ocf: '经营现金流',
  fcf: '自由现金流',
  debt_to_asset: '资产负债率',
  bars: '行情序列',
  ohlcv: 'K 线行情',
  reports: '财报列表',
  quarterly_summary: '季度财务摘要',
  shareholders: '主要股东',
  announcements: '公告列表',
  news: '新闻舆情',
  events: '事件列表',
  peers: '可比公司',
  date: '日期',
  trade_date: '交易日期',
  title: '标题',
  summary: '摘要',
  // Audit / Manifest / Validation
  returned_count: '返回条数',
  result_count: '结果数量',
  query_window: '查询窗口',
  required_sources: '必需来源',
  sources: '数据源列表',
  source: '数据源',
  provider: '数据源',
  grade: '证据等级',
  observed_at: '观测时间',
  published_at: '公开时间',
  passed: '校验通过',
  valid: '是否有效',
  eligible: '可用于评分',
  coverage_pct: '覆盖率',
  passed_checks: '通过项',
  total_checks: '总检查项',
  critical_count: '严重问题',
  warning_count: '告警数量',
  errors: '错误项',
  warnings: '告警项',
  issues: '问题明细',
  checks: '检查项',
  reason: '说明',
  message: '说明',
  severity: '严重程度',
  check: '检查规则',
  dimension: '维度',
  start: '开始日期',
  end: '结束日期',
}

const VALUE_LABELS: Record<string, string> = {
  otc_fund: '场外基金',
  exchange_fund: '场内 ETF',
  stock: '股票',
  index: '指数',
  target_etf_lookthrough: 'ETF 穿透',
  direct_disclosure: '直接披露',
  fund_disclosure: '基金季报披露',
  available: '可用',
  verified_empty: '经验证为空',
  data_gap: '数据缺口',
  conflict: '待解决冲突',
  revoked: '已撤销',
  partial: '部分可用',
  degraded: '降级',
  normal: '正常交易',
  passed: '通过',
  failed: '未通过',
  success: '成功',
  ok: '正常',
  warning: '告警',
  critical: '严重',
  error: '错误',
}

const IDENTITY_KEYS = new Set([
  'fund_code', 'fund_name', 'fund_type', 'asset_type', 'market',
  'symbol', 'code', 'name', 'industry', 'sector', 'currency',
])

const KPI_CANDIDATE_KEYS = [
  'parent_allocation_weight_pct',
  'requested_top_n',
  'disclosure_date',
  'analysis_as_of_date',
  'price',
  'close',
  'change_pct',
  'market_cap',
  'pe_ttm',
  'pe',
  'pb_mrq',
  'pb',
  'roe_ttm',
  'roe',
  'dividend_yield_pct',
  'dividend_yield',
  'revenue',
  'net_income',
  'net_profit',
  'coverage_pct',
  'returned_count',
  'result_count',
]

function isRecord(value: unknown): value is JsonRecord {
  return Boolean(value) && typeof value === 'object' && !Array.isArray(value)
}

function isObjectArray(value: JsonValue): value is JsonRecord[] {
  return Array.isArray(value) && value.length > 0 && value.every((item) => isRecord(item))
}

function isIsoDateTime(value: string): boolean {
  return /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}/.test(value)
}

function fieldLabel(key: string): string {
  const normalized = key.trim()
  if (FIELD_LABELS[normalized]) return FIELD_LABELS[normalized]
  const lower = normalized.toLowerCase()
  if (FIELD_LABELS[lower]) return FIELD_LABELS[lower]
  return normalized.replace(/_/g, ' ')
}

function isPercentKey(key: string): boolean {
  const lower = key.toLowerCase()
  return (
    lower.endsWith('_pct')
    || lower.endsWith('_rate')
    || lower.endsWith('_yield')
    || lower.endsWith('_margin')
    || lower.includes('weight')
  )
}

function isLargeAmountKey(key: string): boolean {
  const lower = key.toLowerCase()
  return (
    lower.includes('market_cap')
    || lower.includes('revenue')
    || lower.includes('net_income')
    || lower.includes('net_profit')
    || lower.includes('amount')
    || lower.includes('market_value')
    || lower.includes('ocf')
    || lower.includes('fcf')
    || lower === 'volume'
    || lower === 'total_shares'
    || lower === 'shares'
  )
}

function formatNumericValue(key: string, num: number): { display: string; title?: string } {
  if (!Number.isFinite(num)) return { display: '—' }
  const lower = key.toLowerCase()
  if (lower.endsWith('_yi')) {
    return { display: `${num.toLocaleString('zh-CN', { maximumFractionDigits: 2 })} 亿`, title: `原始值：${num}` }
  }
  if (isPercentKey(key)) {
    const formatted = `${num.toLocaleString('zh-CN', { minimumFractionDigits: 2, maximumFractionDigits: 2 })}%`
    const raw = `${num}%`
    return { display: formatted, title: raw !== formatted ? `原始值：${raw}` : undefined }
  }
  if (isLargeAmountKey(key) && Math.abs(num) >= 1e4) {
    const abs = Math.abs(num)
    if (abs >= 1e12) return { display: `${(num / 1e12).toFixed(2)} 万亿`, title: `原始值：${num.toLocaleString('zh-CN')}` }
    if (abs >= 1e8) return { display: `${(num / 1e8).toFixed(2)} 亿`, title: `原始值：${num.toLocaleString('zh-CN')}` }
    if (abs >= 1e4) return { display: `${(num / 1e4).toFixed(2)} 万`, title: `原始值：${num.toLocaleString('zh-CN')}` }
  }
  if (lower === 'requested_top_n') {
    return { display: `${num} 只` }
  }
  if (['pe_ttm', 'pe', 'pb', 'pb_mrq', 'ps_ttm'].includes(lower)) {
    return { display: `${num.toFixed(2)}x`, title: `原始值：${num}` }
  }
  if (Number.isInteger(num)) {
    return { display: num.toLocaleString('zh-CN') }
  }
  const formatted = num.toLocaleString('zh-CN', { maximumFractionDigits: 4 })
  return { display: formatted, title: String(num) !== formatted ? `原始值：${num}` : undefined }
}

function renderFormattedScalar(key: string, value: JsonValue) {
  if (value == null || value === '') return <span className="mdc-val-muted">—</span>
  if (typeof value === 'boolean') {
    return <StatusBadge label={value ? '是' : '否'} tone={value ? 'good' : 'muted'} />
  }
  if (typeof value === 'number') {
    const { display, title } = formatNumericValue(key, value)
    return <span className="mdc-val-num" title={title}>{display}</span>
  }
  if (typeof value === 'string') {
    if (isIsoDateTime(value)) {
      return <span className="mdc-val-num" title={value}>{formatDateTime(value)}</span>
    }
    const lower = value.toLowerCase()
    if (key.toLowerCase() === 'status') {
      const meta = dimensionStatusMeta(lower)
      return <StatusBadge label={meta.label} tone={meta.tone} />
    }
    if (key.toLowerCase() === 'grade' && ['a', 'b', 'c'].includes(lower)) {
      return <StatusBadge label={`${value.toUpperCase()} 级`} tone={lower === 'a' ? 'good' : lower === 'b' ? 'info' : 'warning'} />
    }
    if (VALUE_LABELS[lower]) {
      return <span title={value}>{VALUE_LABELS[lower]}</span>
    }
    return <span title={value.length > 36 ? value : undefined}>{value}</span>
  }
  if (Array.isArray(value)) {
    if (!value.length) return <span className="mdc-val-muted">空列表 (0)</span>
    if (value.every((item) => typeof item !== 'object' || item == null)) {
      return (
        <span className="mdc-chip-list">
          {value.slice(0, 8).map((item, idx) => (
            <span className="mdc-mini-chip" key={`${String(item)}-${idx}`}>{String(item)}</span>
          ))}
          {value.length > 8 ? <span className="mdc-mini-chip">+{value.length - 8}</span> : null}
        </span>
      )
    }
    return <span className="mdc-val-muted">{value.length} 项记录</span>
  }
  return <span className="mdc-val-muted">{Object.keys(value).length} 个字段</span>
}

function SmartKeyValueGrid({ record, compact = false }: { record: JsonRecord; compact?: boolean }) {
  const entries = Object.entries(record)
  if (!entries.length) return <span className="mdc-json-empty">无结构化字段</span>
  return (
    <div className={`mdc-kv-grid ${compact ? 'is-compact' : ''}`}>
      {entries.map(([key, value]) => {
        const label = fieldLabel(key)
        const showRawKey = label !== key
        return (
          <div className="mdc-kv-cell" key={key}>
            <span className="mdc-kv-label">
              <span>{label}</span>
              {showRawKey ? <code className="mdc-kv-raw-key">{key}</code> : null}
            </span>
            <div className="mdc-kv-val">{renderFormattedScalar(key, value)}</div>
          </div>
        )
      })}
    </div>
  )
}

function SmartArrayTable({ title, fieldKey, rows }: { title: string; fieldKey: string; rows: JsonRecord[] }) {
  const [query, setQuery] = useState('')
  const [sortCol, setSortCol] = useState<string>('')
  const [sortDir, setSortDir] = useState<'asc' | 'desc'>('desc')

  const allKeys = useMemo(() => {
    const keys: string[] = []
    for (const row of rows) {
      for (const key of Object.keys(row)) {
        if (!keys.includes(key)) keys.push(key)
      }
    }
    return keys
  }, [rows])

  const hasStockComposite = allKeys.includes('name') && (allKeys.includes('symbol') || allKeys.includes('code'))
  const hideSourceRank = allKeys.includes('rank') && allKeys.includes('source_rank')
    && rows.every((row) => row.rank === row.source_rank)

  const columns = useMemo(() => {
    const skip = new Set<string>()
    if (hasStockComposite) {
      skip.add('symbol')
      skip.add('code')
      skip.add('exchange')
      if (allKeys.includes('asset_type') && rows.every((row) => row.asset_type === 'stock')) {
        skip.add('asset_type')
      }
      if (allKeys.includes('market') && rows.every((row) => row.market === rows[0]?.market)) {
        skip.add('market')
      }
    }
    if (hideSourceRank) skip.add('source_rank')
    return allKeys.filter((key) => !skip.has(key))
  }, [allKeys, hasStockComposite, hideSourceRank, rows])

  const weightBarColumn = useMemo(
    () => columns.find((col) => ['fund_weight_pct', 'weight_pct', 'weight'].includes(col.toLowerCase())) || '',
    [columns],
  )

  const maxWeight = useMemo(() => {
    if (!weightBarColumn) return 0
    return rows.reduce((max, row) => {
      const value = Number(row[weightBarColumn])
      return Number.isFinite(value) && value > max ? value : max
    }, 0)
  }, [rows, weightBarColumn])

  const filteredRows = useMemo(() => {
    const q = query.trim().toLowerCase()
    const base = !q
      ? rows
      : rows.filter((row) => Object.values(row).some((val) => String(val ?? '').toLowerCase().includes(q)))
    if (!sortCol) return base
    return [...base].sort((a, b) => {
      const left = a[sortCol]
      const right = b[sortCol]
      if (typeof left === 'number' && typeof right === 'number') {
        return sortDir === 'asc' ? left - right : right - left
      }
      const cmp = String(left ?? '').localeCompare(String(right ?? ''), 'zh-CN')
      return sortDir === 'asc' ? cmp : -cmp
    })
  }, [query, rows, sortCol, sortDir])

  const weightSum = useMemo(() => {
    if (!weightBarColumn) return null
    const values = filteredRows.map((row) => Number(row[weightBarColumn])).filter((val) => Number.isFinite(val))
    if (!values.length) return null
    return values.reduce((sum, val) => sum + val, 0)
  }, [filteredRows, weightBarColumn])

  const toggleSort = (col: string) => {
    if (sortCol === col) {
      setSortDir((current) => (current === 'asc' ? 'desc' : 'asc'))
    } else {
      setSortCol(col)
      setSortDir(typeof rows[0]?.[col] === 'number' ? 'desc' : 'asc')
    }
  }

  return (
    <div className="mdc-structured-block">
      <div className="mdc-structured-head">
        <h4>
          <span>{title}</span>
          <span className="mdc-count-pill">{rows.length} 条</span>
          {title !== fieldKey ? <code className="mdc-kv-raw-key">{fieldKey}</code> : null}
        </h4>
        {rows.length >= 4 ? (
          <label className="mdc-table-filter">
            <Search size={13} aria-hidden="true" />
            <input
              type="search"
              value={query}
              onChange={(event) => setQuery(event.target.value)}
              placeholder="筛选代码、名称或字段…"
              aria-label={`筛选${title}`}
            />
          </label>
        ) : null}
      </div>

      <div className="mdc-data-table-wrap">
        <table className="mdc-data-table">
          <thead>
            <tr>
              {columns.map((col) => {
                const isNumeric = rows.some((row) => typeof row[col] === 'number') && col !== 'rank'
                const headerText = hasStockComposite && col === 'name' ? '标的' : fieldLabel(col)
                return (
                  <th key={col} className={isNumeric ? 'is-num' : undefined}>
                    <button type="button" className="mdc-sort-btn" onClick={() => toggleSort(col)}>
                      <span>{headerText}</span>
                      <ArrowUpDown size={11} aria-hidden="true" />
                    </button>
                  </th>
                )
              })}
            </tr>
          </thead>
          <tbody>
            {filteredRows.map((row, rowIndex) => (
              <tr key={String(row.symbol || row.code || row.id || row.period || row.date || rowIndex)}>
                {columns.map((col) => {
                  const val = row[col]
                  const isNumeric = typeof val === 'number' && col !== 'rank'

                  if (col === 'rank' && typeof val === 'number') {
                    return (
                      <td key={col}>
                        <span className={`mdc-rank-num ${val <= 3 ? 'is-top' : ''}`}>{val}</span>
                      </td>
                    )
                  }

                  if (hasStockComposite && col === 'name') {
                    const sym = String(row.symbol || row.code || '')
                    const ex = row.exchange ? String(row.exchange) : ''
                    return (
                      <td key={col}>
                        <div className="mdc-stock-cell">
                          <strong>{String(val || '—')}</strong>
                          {sym ? <code>{sym}</code> : null}
                          {ex ? <span className="mdc-ex-tag">{ex}</span> : null}
                        </div>
                      </td>
                    )
                  }

                  if (col === weightBarColumn && typeof val === 'number' && maxWeight > 0) {
                    const widthPct = Math.max(6, Math.min(100, (val / maxWeight) * 100))
                    const { display, title: rawTitle } = formatNumericValue(col, val)
                    return (
                      <td key={col} className="is-num" title={rawTitle}>
                        <div className="mdc-weight-cell">
                          <strong>{display}</strong>
                          <span className="mdc-weight-bar"><i style={{ width: `${widthPct.toFixed(1)}%` }} /></span>
                        </div>
                      </td>
                    )
                  }

                  return (
                    <td key={col} className={isNumeric ? 'is-num' : undefined}>
                      {renderFormattedScalar(col, val)}
                    </td>
                  )
                })}
              </tr>
            ))}
          </tbody>
        </table>
        <div className="mdc-data-table-footer">
          <span>显示 {filteredRows.length} / {rows.length} 条{weightBarColumn ? ' · 悬停数值查看原始精度' : ''}</span>
          {weightSum != null ? (
            <span>合计{fieldLabel(weightBarColumn)}：<strong>{weightSum.toFixed(2)}%</strong></span>
          ) : null}
        </div>
      </div>
    </div>
  )
}

export function StructuredPayloadView({
  payload,
  empty = '无结构化数据',
}: {
  payload?: JsonValue | Record<string, JsonValue>
  empty?: string
}) {
  const [viewMode, setViewMode] = useState<'visual' | 'raw'>('visual')
  const [copied, setCopied] = useState(false)

  const hasData = payload != null && (!isRecord(payload) || Object.keys(payload).length > 0) && (!Array.isArray(payload) || payload.length > 0)

  const summaryStats = useMemo(() => {
    if (!hasData) return '空数据'
    if (Array.isArray(payload)) return `${payload.length} 条记录`
    if (isRecord(payload)) {
      const scalarCount = Object.values(payload).filter((val) => !Array.isArray(val) && !isRecord(val)).length
      const arrayTotal = Object.values(payload).reduce<number>((sum, val) => sum + (Array.isArray(val) ? val.length : 0), 0)
      if (arrayTotal > 0) return `${scalarCount} 个字段 · ${arrayTotal} 条明细`
      return `${Object.keys(payload).length} 个字段`
    }
    return '标量值'
  }, [hasData, payload])

  const handleCopy = () => {
    if (!hasData) return
    const text = JSON.stringify(payload, null, 2)
    if (navigator.clipboard?.writeText) {
      void navigator.clipboard.writeText(text).catch(() => undefined)
    }
    setCopied(true)
    window.setTimeout(() => setCopied(false), 1400)
  }

  const parsedRecord = useMemo(() => {
    if (!isRecord(payload)) return null

    const entityName = String(payload.fund_name || payload.name || '')
    const entityCode = String(payload.fund_code || payload.symbol || payload.code || '')
    const entityTags: Array<{ label: string; tone?: 'good' | 'info' | 'warning' | 'muted' }> = []
    if (payload.fund_type) entityTags.push({ label: String(payload.fund_type), tone: 'good' })
    if (payload.asset_type) entityTags.push({ label: VALUE_LABELS[String(payload.asset_type).toLowerCase()] || String(payload.asset_type), tone: 'info' })
    if (payload.holding_source) entityTags.push({ label: VALUE_LABELS[String(payload.holding_source).toLowerCase()] || String(payload.holding_source), tone: 'warning' })
    if (payload.is_fund_of_funds === true) entityTags.push({ label: '联接 / FOF', tone: 'muted' })
    if (payload.industry) entityTags.push({ label: String(payload.industry), tone: 'good' })
    if (payload.market) entityTags.push({ label: String(payload.market), tone: 'muted' })
    if (payload.currency) entityTags.push({ label: String(payload.currency), tone: 'muted' })

    const hasEntityHeader = Boolean(entityName || entityCode)

    const usedInHeader = new Set<string>()
    if (hasEntityHeader) {
      for (const k of IDENTITY_KEYS) {
        if (k in payload) usedInHeader.add(k)
      }
      if ('is_fund_of_funds' in payload && payload.is_fund_of_funds === true) {
        // Keep is_fund_of_funds visible in metadata too if desired, or only in header if enough other fields exist
      }
    }

    const kpis: Array<{ key: string; label: string; value: JsonValue }> = []
    const usedInKpi = new Set<string>()
    for (const candidate of KPI_CANDIDATE_KEYS) {
      if (kpis.length >= 4) break
      const val = payload[candidate]
      if (val != null && val !== '' && typeof val !== 'object' && !usedInHeader.has(candidate)) {
        kpis.push({ key: candidate, label: fieldLabel(candidate), value: val })
        usedInKpi.add(candidate)
      }
    }

    const objectArrays: Array<{ key: string; rows: JsonRecord[] }> = []
    const nestedObjects: Array<{ key: string; value: JsonRecord }> = []
    const remainingScalars: JsonRecord = {}

    for (const [key, val] of Object.entries(payload)) {
      if (usedInHeader.has(key) || usedInKpi.has(key)) continue
      if (isObjectArray(val)) {
        objectArrays.push({ key, rows: val })
      } else if (isRecord(val)) {
        nestedObjects.push({ key, value: val })
      } else {
        remainingScalars[key] = val
      }
    }

    return {
      hasEntityHeader,
      entityName,
      entityCode,
      entityTags,
      kpis,
      objectArrays,
      nestedObjects,
      remainingScalars,
    }
  }, [payload])

  return (
    <section className="mdc-payload-card" aria-label="规范化数据内容">
      <header className="mdc-payload-toolbar">
        <div className="mdc-payload-toolbar-left">
          <h3>数据内容</h3>
          <span className="mdc-count-pill">{summaryStats}</span>
        </div>
        <div className="mdc-payload-toolbar-right">
          <div className="mdc-mode-switch" role="group" aria-label="数据展示模式">
            <button
              type="button"
              className={viewMode === 'visual' ? 'is-active' : undefined}
              onClick={() => setViewMode('visual')}
            >
              结构化视图
            </button>
            <button
              type="button"
              className={viewMode === 'raw' ? 'is-active' : undefined}
              onClick={() => setViewMode('raw')}
            >
              原始 JSON
            </button>
          </div>
          {hasData ? (
            <button type="button" className="secondary-button mdc-copy-btn" onClick={handleCopy}>
              {copied ? <Check size={13} /> : <Copy size={13} />}
              {copied ? '已复制' : '复制 JSON'}
            </button>
          ) : null}
        </div>
      </header>

      {!hasData ? (
        <div className="mdc-payload-empty">{empty}</div>
      ) : viewMode === 'raw' ? (
        <div className="mdc-payload-body">
          <pre className="mdc-raw-json">{JSON.stringify(payload, null, 2)}</pre>
        </div>
      ) : (
        <div className="mdc-payload-body">
          {Array.isArray(payload) ? (
            isObjectArray(payload) ? (
              <SmartArrayTable title="记录明细" fieldKey="items" rows={payload} />
            ) : (
              <div className="mdc-chip-list">
                {payload.map((item, idx) => (
                  <span className="mdc-mini-chip" key={idx}>{String(item)}</span>
                ))}
              </div>
            )
          ) : parsedRecord ? (
            <>
              {parsedRecord.hasEntityHeader ? (
                <div className="mdc-entity-summary">
                  <div className="mdc-entity-title-row">
                    {parsedRecord.entityCode ? <span className="mdc-entity-code">{parsedRecord.entityCode}</span> : null}
                    {parsedRecord.entityName ? <h4>{parsedRecord.entityName}</h4> : null}
                  </div>
                  {parsedRecord.entityTags.length ? (
                    <div className="mdc-entity-tags">
                      {parsedRecord.entityTags.map((tag, idx) => (
                        <StatusBadge key={`${tag.label}-${idx}`} label={tag.label} tone={tag.tone || 'muted'} />
                      ))}
                    </div>
                  ) : null}
                </div>
              ) : null}

              {parsedRecord.kpis.length ? (
                <div className="mdc-kpi-grid">
                  {parsedRecord.kpis.map((kpi, idx) => (
                    <article className="mdc-kpi-card" key={kpi.key}>
                      <small>{kpi.label}</small>
                      <strong className={idx === 0 ? 'is-accent' : undefined}>
                        {renderFormattedScalar(kpi.key, kpi.value)}
                      </strong>
                      <code>{kpi.key}</code>
                    </article>
                  ))}
                </div>
              ) : null}

              {parsedRecord.objectArrays.map((arr) => (
                <SmartArrayTable
                  key={arr.key}
                  title={fieldLabel(arr.key)}
                  fieldKey={arr.key}
                  rows={arr.rows}
                />
              ))}

              {Object.keys(parsedRecord.remainingScalars).length ? (
                <div className="mdc-structured-block">
                  <div className="mdc-structured-head">
                    <h4>{parsedRecord.hasEntityHeader || parsedRecord.kpis.length ? '附加字段' : '结构化字段'}</h4>
                  </div>
                  <SmartKeyValueGrid record={parsedRecord.remainingScalars} />
                </div>
              ) : null}

              {parsedRecord.nestedObjects.map((nested) => (
                <div className="mdc-structured-block" key={nested.key}>
                  <div className="mdc-structured-head">
                    <h4>
                      <span>{fieldLabel(nested.key)}</span>
                      {fieldLabel(nested.key) !== nested.key ? <code className="mdc-kv-raw-key">{nested.key}</code> : null}
                    </h4>
                  </div>
                  <SmartKeyValueGrid record={nested.value} compact />
                </div>
              ))}
            </>
          ) : (
            <div className="mdc-val-num">{String(payload)}</div>
          )}
        </div>
      )}
    </section>
  )
}

export function ProvenanceTable({ provenance }: { provenance?: Record<string, JsonValue> }) {
  const entries = provenance ? Object.entries(provenance) : []
  if (!entries.length) return <span className="mdc-json-empty">暂无字段级来源记录</span>

  return (
    <div className="mdc-data-table-wrap">
      <table className="mdc-data-table">
        <thead>
          <tr>
            <th>字段路径</th>
            <th>数据来源</th>
            <th>补充信息</th>
          </tr>
        </thead>
        <tbody>
          {entries.map(([field, meta]) => {
            if (isRecord(meta)) {
              const source = String(meta.provider || meta.source || meta.adapter || '—')
              const grade = meta.grade ? String(meta.grade) : ''
              const observed = meta.observed_at ? formatDateTime(String(meta.observed_at)) : ''
              const rest = Object.entries(meta)
                .filter(([k]) => !['provider', 'source', 'adapter', 'grade', 'observed_at'].includes(k))
                .map(([k, v]) => `${fieldLabel(k)}: ${String(v ?? '—')}`)
                .join(' · ')
              return (
                <tr key={field}>
                  <td><code>{field}</code></td>
                  <td>
                    <span className="mdc-inline-meta">
                      <strong>{source}</strong>
                      {grade ? <StatusBadge label={`${grade.toUpperCase()} 级`} tone={grade.toUpperCase() === 'A' ? 'good' : 'info'} /> : null}
                    </span>
                  </td>
                  <td>{[observed, rest].filter(Boolean).join(' · ') || '—'}</td>
                </tr>
              )
            }
            return (
              <tr key={field}>
                <td><code>{field}</code></td>
                <td><strong>{String(meta ?? '—')}</strong></td>
                <td>—</td>
              </tr>
            )
          })}
        </tbody>
      </table>
    </div>
  )
}

export function ValidationChecklist({ validation }: { validation?: Record<string, JsonValue> }) {
  const entries = validation ? Object.entries(validation) : []
  if (!entries.length) return <span className="mdc-json-empty">暂无扩展校验记录</span>

  const booleans = entries.filter(([, value]) => typeof value === 'boolean')
  const arrays = entries.filter(([, value]) => isObjectArray(value))
  const others: JsonRecord = {}
  for (const [key, value] of entries) {
    if (typeof value !== 'boolean' && !isObjectArray(value)) {
      others[key] = value
    }
  }

  return (
    <div className="mdc-audit-stack">
      {booleans.length ? (
        <div className="mdc-check-list">
          {booleans.map(([key, value]) => (
            <div className="mdc-check-item" key={key}>
              <div>
                <strong>{fieldLabel(key)}</strong>
                {fieldLabel(key) !== key ? <code className="mdc-kv-raw-key">{key}</code> : null}
              </div>
              <StatusBadge label={value ? '通过' : '未通过'} tone={value ? 'good' : 'danger'} />
            </div>
          ))}
        </div>
      ) : null}

      {Object.keys(others).length ? <SmartKeyValueGrid record={others} compact /> : null}

      {arrays.map(([key, value]) => (
        <SmartArrayTable key={key} title={fieldLabel(key)} fieldKey={key} rows={value as JsonRecord[]} />
      ))}
    </div>
  )
}

export function QueryManifestView({ manifest }: { manifest?: Record<string, JsonValue> }) {
  const entries = manifest ? Object.entries(manifest) : []
  if (!entries.length) return <span className="mdc-json-empty">暂无查询证明</span>

  const arrays = entries.filter(([, value]) => isObjectArray(value))
  const nestedObjects = entries.filter(([, value]) => isRecord(value))
  const scalars: JsonRecord = {}
  for (const [key, value] of entries) {
    if (!isObjectArray(value) && !isRecord(value)) {
      scalars[key] = value
    }
  }

  return (
    <div className="mdc-audit-stack">
      {Object.keys(scalars).length ? <SmartKeyValueGrid record={scalars} compact /> : null}
      {nestedObjects.map(([key, value]) => (
        <div className="mdc-structured-block" key={key}>
          <div className="mdc-structured-head">
            <h4>
              <span>{fieldLabel(key)}</span>
              {fieldLabel(key) !== key ? <code className="mdc-kv-raw-key">{key}</code> : null}
            </h4>
          </div>
          <SmartKeyValueGrid record={value as JsonRecord} compact />
        </div>
      ))}
      {arrays.map(([key, value]) => (
        <SmartArrayTable key={key} title={fieldLabel(key)} fieldKey={key} rows={value as JsonRecord[]} />
      ))}
    </div>
  )
}
