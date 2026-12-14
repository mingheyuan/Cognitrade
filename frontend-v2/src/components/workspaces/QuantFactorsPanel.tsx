import { useEffect, useMemo, useState } from 'react'
import { Copy, Download, Layers, Sparkles } from 'lucide-react'
import { toast } from 'sonner'
import { cognitradeApi } from '../../lib/api'
import type {
  HoldingItem,
  UziFactorCatalogItem,
  UziFactorsResponse,
  UziStockFactorRecord,
} from '../../types/quant'
import { RollingNumber } from '../motion/RollingNumber'
import { SegmentedTabs } from '../motion/SegmentedTabs'
import { SpotlightCard } from '../motion/SpotlightCard'
import { TactileButton } from '../motion/TactileButton'
import { CustomSelect } from '../ui/CustomSelect'

interface QuantFactorsPanelProps {
  uziFactors?: UziFactorsResponse
  factorCatalog?: UziFactorCatalogItem[]
  holdings: HoldingItem[]
  selectedCode: string
  onSelectCode?: (code: string) => void
  connectionMode: 'live' | 'snapshot'
}

type FactorViewMode = 'matrix' | 'stock' | 'catalog'
type FactorGroupFilter = 'all' | 'uzi_core' | 'uzi_dimension' | 'uzi_school'

const DEFAULT_CORE_CATALOG: UziFactorCatalogItem[] = [
  { key: 'uzi_overall_score', label: 'UZI 综合总评', group: 'uzi_core', group_label: 'UZI 核心与 51 评委共识', scale: '0-100', source: 'synthesis.overall_score' },
  { key: 'uzi_fundamental_score', label: '基本面综合分', group: 'uzi_core', group_label: 'UZI 核心与 51 评委共识', scale: '0-100', source: 'synthesis.fundamental_score' },
  { key: 'uzi_panel_consensus', label: '51 评委共识分', group: 'uzi_core', group_label: 'UZI 核心与 51 评委共识', scale: '0-100', source: 'synthesis.panel_consensus' },
  { key: 'uzi_panel_bullish_ratio', label: '评委看多占比', group: 'uzi_core', group_label: 'UZI 核心与 51 评委共识', scale: '0-100', source: 'panel.signal_distribution' },
  { key: 'uzi_panel_bearish_ratio', label: '评委看空占比', group: 'uzi_core', group_label: 'UZI 核心与 51 评委共识', scale: '0-100', source: 'panel.signal_distribution' },
  { key: 'uzi_panel_net_sentiment', label: '评委净多空情绪', group: 'uzi_core', group_label: 'UZI 核心与 51 评委共识', scale: '0-100', source: 'panel.signal_distribution' },
  { key: 'uzi_dim_1_financials', raw_key: '1_financials', label: '1·财务质量', group: 'uzi_dimension', group_label: 'UZI 22 维定量打分', scale: '0-100 (原始 0-10 × 10)', source: 'dimensions.dimensions.1_financials' },
  { key: 'uzi_dim_10_valuation', raw_key: '10_valuation', label: '10·估值分位', group: 'uzi_dimension', group_label: 'UZI 22 维定量打分', scale: '0-100 (原始 0-10 × 10)', source: 'dimensions.dimensions.10_valuation' },
  { key: 'uzi_dim_14_moat', raw_key: '14_moat', label: '14·护城河壁垒', group: 'uzi_dimension', group_label: 'UZI 22 维定量打分', scale: '0-100 (原始 0-10 × 10)', source: 'dimensions.dimensions.14_moat' },
  { key: 'uzi_school_A_value', school_id: 'A', label: '经典价值派共识', group: 'uzi_school', group_label: 'UZI 9 大投资流派共识', scale: '0-100', source: 'synthesis.school_scores.A' },
  { key: 'uzi_school_B_growth', school_id: 'B', label: '成长派共识', group: 'uzi_school', group_label: 'UZI 9 大投资流派共识', scale: '0-100', source: 'synthesis.school_scores.B' },
]

function buildSnapshotFallbackStocks(holdings: HoldingItem[]): UziStockFactorRecord[] {
  return holdings.slice(0, 10).map((h) => {
    const base = Number(h.uziScore.toFixed(1))
    const bull = h.panelVote[0]
    const neutral = h.panelVote[1]
    const bear = h.panelVote[2]
    const total = Math.max(1, bull + neutral + bear)
    return {
      symbol: h.code,
      name: h.name,
      weight_pct: Number(h.weight.toFixed(2)),
      verdict_label: h.signalTag,
      report_allowed: h.criticalCount === 0,
      quality_status: h.auditLevel === 'ok' ? 'available' : 'degraded',
      factor_values: {
        uzi_overall_score: base,
        uzi_fundamental_score: Math.min(98, Number((base + 6.5).toFixed(1))),
        uzi_panel_consensus: Math.max(15, Number((base - 5.2).toFixed(1))),
        uzi_panel_bullish_ratio: Number(((bull / total) * 100).toFixed(1)),
        uzi_panel_bearish_ratio: Number(((bear / total) * 100).toFixed(1)),
        uzi_panel_net_sentiment: Number((50 + ((bull - bear) / total) * 50).toFixed(1)),
      },
      dimensions: [],
      panel_summary: {
        consensus: Math.max(15, Number((base - 5.2).toFixed(1))),
        consensus_valid: true,
        bullish: bull,
        neutral,
        bearish: bear,
        skip: 0,
        active: total,
        total,
      },
      schools: [],
    }
  })
}

function scoreToneClass(val: number | null | undefined, inverse = false): string {
  if (val === null || val === undefined || Number.isNaN(val)) {
    return 'text-[var(--muted)] bg-[color-mix(in_srgb,var(--fg)_4%,transparent)]'
  }
  const effective = inverse ? 100 - val : val
  if (effective >= 70) {
    return 'text-[var(--success)] bg-[color-mix(in_srgb,var(--success)_14%,transparent)] font-semibold'
  }
  if (effective >= 50) {
    return 'text-[var(--fg)] bg-[color-mix(in_srgb,var(--primary)_10%,transparent)]'
  }
  return 'text-[var(--warning)] bg-[color-mix(in_srgb,var(--warning)_13%,transparent)]'
}

export function QuantFactorsPanel({
  uziFactors,
  factorCatalog,
  holdings,
  selectedCode,
  onSelectCode,
  connectionMode,
}: QuantFactorsPanelProps) {
  const [viewMode, setViewMode] = useState<FactorViewMode>('matrix')
  const [groupFilter, setGroupFilter] = useState<FactorGroupFilter>('all')
  const [sortKey, setSortKey] = useState<string>('uzi_overall_score')
  const [selectedRunId, setSelectedRunId] = useState<string>(uziFactors?.source?.run_id || '')
  const [customRunData, setCustomRunData] = useState<UziFactorsResponse | null>(null)
  const [loadingRun, setLoadingRun] = useState(false)
  const [focusedSymbol, setFocusedSymbol] = useState<string>(selectedCode)

  useEffect(() => {
    setFocusedSymbol(selectedCode)
  }, [selectedCode])

  useEffect(() => {
    if (!selectedRunId && uziFactors?.source?.run_id) {
      setSelectedRunId(uziFactors.source.run_id)
    }
  }, [selectedRunId, uziFactors?.source?.run_id])

  const activeData = customRunData ?? uziFactors
  const isLiveExtracted = Boolean(activeData?.stocks && activeData.stocks.length > 0)

  const stocks: UziStockFactorRecord[] = useMemo(() => {
    if (activeData?.stocks && activeData.stocks.length > 0) {
      return activeData.stocks
    }
    return buildSnapshotFallbackStocks(holdings)
  }, [activeData?.stocks, holdings])

  const fullCatalog: UziFactorCatalogItem[] = useMemo(() => {
    if (factorCatalog && factorCatalog.length > 0) return factorCatalog
    if (activeData?.catalog && activeData.catalog.length > 0) return activeData.catalog
    return DEFAULT_CORE_CATALOG
  }, [factorCatalog, activeData?.catalog])

  const uziColumns: UziFactorCatalogItem[] = useMemo(() => {
    const uziOnly = fullCatalog.filter((c) => c.group.startsWith('uzi_'))
    if (groupFilter === 'all') {
      const priority = [
        'uzi_overall_score',
        'uzi_fundamental_score',
        'uzi_panel_consensus',
        'uzi_panel_bullish_ratio',
        'uzi_panel_net_sentiment',
        'uzi_dim_1_financials',
        'uzi_dim_6_research',
        'uzi_dim_10_valuation',
        'uzi_dim_12_capital_flow',
        'uzi_dim_14_moat',
        'uzi_school_A_value',
        'uzi_school_B_growth',
        'uzi_school_H_tech_leader',
      ]
      const byKey = new Map(uziOnly.map((item) => [item.key, item]))
      const picked = priority.map((k) => byKey.get(k)).filter(Boolean) as UziFactorCatalogItem[]
      return picked.length > 0 ? picked : uziOnly.slice(0, 12)
    }
    return uziOnly.filter((c) => c.group === groupFilter)
  }, [fullCatalog, groupFilter])

  const sortedStocks = useMemo(() => {
    return [...stocks].sort((a, b) => {
      const av = a.factor_values?.[sortKey]
      const bv = b.factor_values?.[sortKey]
      const an = typeof av === 'number' ? av : -999
      const bn = typeof bv === 'number' ? bv : -999
      return bn - an
    })
  }, [stocks, sortKey])

  const focusedStock = useMemo(() => {
    return (
      sortedStocks.find((s) => s.symbol === focusedSymbol || s.symbol.startsWith(`${focusedSymbol.split('.')[0]}.`)) ||
      sortedStocks[0]
    )
  }, [sortedStocks, focusedSymbol])

  const handleSwitchRun = async (nextRunId: string) => {
    setSelectedRunId(nextRunId)
    if (connectionMode !== 'live' || !nextRunId) return
    setLoadingRun(true)
    try {
      const res = await cognitradeApi.getUziFactors(nextRunId)
      setCustomRunData(res)
      toast.success(`已加载 Run ${nextRunId.slice(0, 10)} 的正式因子矩阵`)
    } catch (err) {
      toast.error('加载运行因子失败', { description: err instanceof Error ? err.message : '' })
    } finally {
      setLoadingRun(false)
    }
  }

  const handleExportJson = () => {
    const payload = {
      source: activeData?.source || { kind: 'snapshot_preview' },
      portfolio_factors: activeData?.portfolio_factors || {},
      stocks: sortedStocks,
    }
    const blob = new Blob([JSON.stringify(payload, null, 2)], { type: 'application/json' })
    const url = URL.createObjectURL(blob)
    const a = document.createElement('a')
    a.href = url
    a.download = `uzi-factors-${selectedRunId || 'preview'}.json`
    a.click()
    URL.revokeObjectURL(url)
    toast.success('已导出 UZI 正式因子 JSON')
  }

  const portfolioOverall = activeData?.portfolio_factors?.uzi_overall_score ?? sortedStocks[0]?.factor_values?.uzi_overall_score ?? 0
  const portfolioFund = activeData?.portfolio_factors?.uzi_fundamental_score ?? 0
  const portfolioPanel = activeData?.portfolio_factors?.uzi_panel_consensus ?? 0
  const portfolioNet = activeData?.portfolio_factors?.uzi_panel_net_sentiment ?? 50

  return (
    <div className="space-y-4">
      {/* Header & Controls */}
      <div className="flex flex-col justify-between gap-3 rounded-xl border border-[var(--border)] bg-[color-mix(in_srgb,var(--fg)_2%,transparent)] p-3.5 lg:flex-row lg:items-center">
        <div className="space-y-1">
          <div className="flex flex-wrap items-center gap-2">
            <Layers className="h-4 w-4 text-[var(--primary)]" />
            <span className="text-sm font-semibold text-[var(--fg)]">
              UZI 正式量化因子库（22 维定量打分 + 51 评委共识 + 9 大流派）
            </span>
            <span className="rounded bg-[color-mix(in_srgb,var(--success)_14%,transparent)] px-2 py-0.5 text-xs text-[var(--success)] tabular-mono">
              {fullCatalog.length} 个正式注册因子
            </span>
            {!isLiveExtracted && (
              <span className="rounded bg-[color-mix(in_srgb,var(--warning)_14%,transparent)] px-2 py-0.5 text-xs text-[var(--warning)]">
                预览口径（连接后端后实时提取全量 Run 产物）
              </span>
            )}
          </div>
          <p className="text-xs text-[var(--muted)]">
            统一标准化至 <span className="text-[var(--fg)] tabular-mono">0–100</span> 量纲，已注册至 V1 策略 <span className="text-[var(--fg)] tabular-mono">FactorWeights</span>，可用于横截面对比与多因子打分策略
          </p>
        </div>

        <div className="flex flex-wrap items-center gap-2">
          {(activeData?.available_runs?.length || 0) > 0 && (
            <CustomSelect
              id="factor-run-select"
              ariaLabel="选择研究 Run 提取因子"
              value={selectedRunId}
              onChange={handleSwitchRun}
              className="min-w-[205px]"
              options={activeData!.available_runs.map((r, idx) => ({
                value: r.run_id,
                label: r.run_id.slice(0, 14),
                sublabel: idx === 0 ? '最新' : r.updated_at.slice(0, 10),
                badge: idx === 0 ? 'Latest' : undefined,
              }))}
            />
          )}

          <CustomSelect
            id="factor-sort-select"
            ariaLabel="按因子排序"
            value={sortKey}
            onChange={setSortKey}
            className="min-w-[180px]"
            options={fullCatalog
              .filter((c) => c.group.startsWith('uzi_'))
              .map((c) => ({
                value: c.key,
                label: c.label,
                badge: c.group === 'uzi_core' ? '核心' : c.group === 'uzi_dimension' ? '维度' : '流派',
              }))}
          />

          <TactileButton size="sm" variant="secondary" onClick={handleExportJson}>
            <Download className="h-3.5 w-3.5" />
            <span>{loadingRun ? '加载中...' : '导出 JSON'}</span>
          </TactileButton>
        </div>
      </div>

      {/* Portfolio Weighted Factor KPI Strip */}
      <div className="grid grid-cols-2 gap-3 lg:grid-cols-4">
        <SpotlightCard className="p-3.5">
          <div className="text-xs text-[var(--muted)]">组合加权 UZI 总评</div>
          <div className="mt-1 text-xl font-bold text-[var(--fg)]">
            <RollingNumber value={Number(portfolioOverall) || 0} decimals={1} />
          </div>
          <div className="mt-0.5 text-xs text-[var(--muted)] tabular-mono">uzi_overall_score</div>
        </SpotlightCard>
        <SpotlightCard className="p-3.5">
          <div className="text-xs text-[var(--muted)]">组合加权基本面分</div>
          <div className="mt-1 text-xl font-bold text-[var(--primary)]">
            <RollingNumber value={Number(portfolioFund) || 0} decimals={1} />
          </div>
          <div className="mt-0.5 text-xs text-[var(--muted)] tabular-mono">uzi_fundamental_score</div>
        </SpotlightCard>
        <SpotlightCard className="p-3.5">
          <div className="text-xs text-[var(--muted)]">51 评委加权共识</div>
          <div className="mt-1 text-xl font-bold text-[var(--fg)]">
            <RollingNumber value={Number(portfolioPanel) || 0} decimals={1} />
          </div>
          <div className="mt-0.5 text-xs text-[var(--muted)] tabular-mono">uzi_panel_consensus</div>
        </SpotlightCard>
        <SpotlightCard className="p-3.5">
          <div className="text-xs text-[var(--muted)]">评委净多空情绪</div>
          <div className="mt-1 text-xl font-bold text-[var(--success)]">
            <RollingNumber value={Number(portfolioNet) || 0} decimals={1} />
          </div>
          <div className="mt-0.5 text-xs text-[var(--muted)] tabular-mono">uzi_panel_net_sentiment</div>
        </SpotlightCard>
      </div>

      {/* Subview + Filter Tabs */}
      <div className="flex flex-wrap items-center justify-between gap-2">
        <SegmentedTabs
          id="factor-view-tabs"
          ariaLabel="因子视图切换"
          value={viewMode}
          onChange={setViewMode}
          options={[
            { value: 'matrix', label: '多股横向矩阵' },
            { value: 'stock', label: '单股 22维 + 51评委拆解' },
            { value: 'catalog', label: `正式因子字典 (${fullCatalog.length})` },
          ]}
        />

        {viewMode === 'matrix' && (
          <SegmentedTabs
            id="factor-group-tabs"
            ariaLabel="因子分类筛选"
            value={groupFilter}
            onChange={setGroupFilter}
            options={[
              { value: 'all', label: '精选综合' },
              { value: 'uzi_core', label: '核心与评委' },
              { value: 'uzi_dimension', label: '19维量化' },
              { value: 'uzi_school', label: '9大流派' },
            ]}
          />
        )}
      </div>

      {/* VIEW 1: Cross-Section Factor Heatmap Matrix */}
      {viewMode === 'matrix' && (
        <div className="overflow-x-auto rounded-xl border border-[var(--border)]">
          <table className="w-full min-w-[760px] border-collapse text-left text-xs">
            <thead>
              <tr className="border-b border-[var(--border)] bg-[color-mix(in_srgb,var(--fg)_3%,transparent)] text-[var(--muted)]">
                <th className="sticky left-0 z-10 bg-[var(--card)] px-3 py-2.5 font-medium">标的 / 权重</th>
                {uziColumns.map((col) => (
                  <th key={col.key} className="px-2.5 py-2.5 text-center font-medium whitespace-nowrap">
                    <div>{col.label}</div>
                    <div className="text-[11px] font-normal opacity-70 tabular-mono">{col.key.replace('uzi_', '')}</div>
                  </th>
                ))}
              </tr>
            </thead>
            <tbody className="divide-y divide-[var(--border)]">
              {activeData?.portfolio_factors && Object.keys(activeData.portfolio_factors).length > 0 && (
                <tr className="bg-[color-mix(in_srgb,var(--primary)_6%,transparent)] font-semibold">
                  <td className="sticky left-0 z-10 bg-[var(--card)] px-3 py-2 text-[var(--primary)]">
                    <Sparkles className="mr-1 inline h-3 w-3" />
                    组合加权均值
                  </td>
                  {uziColumns.map((col) => {
                    const v = activeData.portfolio_factors[col.key]
                    return (
                      <td key={col.key} className="px-2 py-2 text-center tabular-mono text-[var(--fg)]">
                        {typeof v === 'number' ? v.toFixed(1) : '—'}
                      </td>
                    )
                  })}
                </tr>
              )}
              {sortedStocks.map((st) => (
                <tr
                  key={st.symbol}
                  onClick={() => {
                    setFocusedSymbol(st.symbol)
                    onSelectCode?.(st.symbol)
                    setViewMode('stock')
                  }}
                  className="cursor-pointer hover:bg-[color-mix(in_srgb,var(--primary)_5%,transparent)]"
                >
                  <td className="sticky left-0 z-10 bg-[var(--card)] px-3 py-2">
                    <div className="flex items-center justify-between gap-2">
                      <div>
                        <span className="font-semibold text-[var(--fg)] tabular-mono">{st.symbol}</span>
                        <span className="ml-1.5 text-[var(--muted)]">{st.name}</span>
                      </div>
                      {typeof st.weight_pct === 'number' && (
                        <span className="text-[var(--muted)] tabular-mono">{st.weight_pct.toFixed(1)}%</span>
                      )}
                    </div>
                  </td>
                  {uziColumns.map((col) => {
                    const val = st.factor_values?.[col.key]
                    const inverse = col.key === 'uzi_panel_bearish_ratio'
                    return (
                      <td key={col.key} className="px-1.5 py-1.5 text-center">
                        <span className={`inline-block min-w-[44px] rounded px-1.5 py-0.5 tabular-mono ${scoreToneClass(val, inverse)}`}>
                          {typeof val === 'number' ? val.toFixed(1) : '—'}
                        </span>
                      </td>
                    )
                  })}
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}

      {/* VIEW 2: Single-Stock 22-Dim + 51-Panelist Breakdown */}
      {viewMode === 'stock' && focusedStock && (
        <div className="space-y-4">
          <div className="flex flex-wrap items-center justify-between gap-2 rounded-xl border border-[var(--border)] p-3">
            <div className="flex flex-wrap items-center gap-2">
              <CustomSelect
                id="factor-stock-select"
                ariaLabel="选择因子拆解标的"
                value={focusedStock.symbol}
                onChange={(sym) => {
                  setFocusedSymbol(sym)
                  onSelectCode?.(sym)
                }}
                className="min-w-[210px]"
                options={sortedStocks.map((st) => ({
                  value: st.symbol,
                  label: st.symbol,
                  sublabel: st.name,
                  badge: `综合 ${(st.factor_values?.uzi_overall_score ?? 0).toFixed(1)}`,
                }))}
              />
              <span className="text-xs text-[var(--muted)]">{focusedStock.verdict_label}</span>
            </div>

            <div className="flex flex-wrap items-center gap-2 text-xs">
              <span className="rounded bg-[color-mix(in_srgb,var(--success)_14%,transparent)] px-2 py-1 text-[var(--success)] tabular-mono">
                看多 {focusedStock.panel_summary.bullish}
              </span>
              <span className="rounded bg-[color-mix(in_srgb,var(--fg)_6%,transparent)] px-2 py-1 text-[var(--muted)] tabular-mono">
                中性 {focusedStock.panel_summary.neutral}
              </span>
              <span className="rounded bg-[color-mix(in_srgb,var(--warning)_14%,transparent)] px-2 py-1 text-[var(--warning)] tabular-mono">
                看空 {focusedStock.panel_summary.bearish}
              </span>
              <span className="rounded border border-[var(--border)] px-2 py-1 text-[var(--muted)] tabular-mono">
                弃权 {focusedStock.panel_summary.skip}
              </span>
            </div>
          </div>

          <div className="grid grid-cols-1 gap-4 xl:grid-cols-2">
            {/* 19-Dim Breakdown */}
            <div className="space-y-2.5 rounded-xl border border-[var(--border)] p-3.5">
              <div className="flex items-center justify-between text-xs">
                <span className="font-semibold text-[var(--fg)]">UZI 22 维定量因子打分明细</span>
                <span className="text-[var(--muted)] tabular-mono">原始 0–10 · 标准化 0–100</span>
              </div>
              {focusedStock.dimensions.length > 0 ? (
                <div className="grid grid-cols-1 gap-2 sm:grid-cols-2">
                  {focusedStock.dimensions.map((d) => (
                    <div key={d.factor_key} className="rounded-lg border border-[var(--border)] p-2 text-xs">
                      <div className="flex items-center justify-between gap-2">
                        <span className="font-medium text-[var(--fg)]">{d.label}</span>
                        <span className={`rounded px-1.5 py-0.5 tabular-mono ${scoreToneClass(d.score)}`}>
                          {typeof d.score === 'number' ? `${d.score.toFixed(0)}分 (${d.raw_score}/10)` : '—'}
                        </span>
                      </div>
                      <div className="mt-1.5 h-1.5 w-full overflow-hidden rounded-full bg-[color-mix(in_srgb,var(--fg)_8%,transparent)]">
                        <div
                          className="h-full rounded-full bg-[var(--primary)]"
                          style={{ width: `${Math.min(100, Math.max(0, d.score ?? 0))}%` }}
                        />
                      </div>
                      {d.summary && (
                        <div className="mt-1 truncate text-[11px] text-[var(--muted)]" title={d.summary}>
                          {d.summary}
                        </div>
                      )}
                    </div>
                  ))}
                </div>
              ) : (
                <div className="rounded-lg border border-dashed border-[var(--border)] p-4 text-xs text-[var(--muted)]">
                  当前为本地快照模式或尚无完整 22 维明细，连接实盘后端并选择最新 Run 后可显示全部 19 个底层维度得分与证据摘要。
                </div>
              )}
            </div>

            {/* 9-School Consensus Breakdown */}
            <div className="space-y-2.5 rounded-xl border border-[var(--border)] p-3.5">
              <div className="flex items-center justify-between text-xs">
                <span className="font-semibold text-[var(--fg)]">51 评委 · 9 大投资流派共识因子</span>
                <span className="text-[var(--muted)] tabular-mono">A–I Consensus (0–100)</span>
              </div>
              {focusedStock.schools.length > 0 ? (
                <div className="space-y-2">
                  {focusedStock.schools.map((sc) => (
                    <div key={sc.factor_key} className="rounded-lg border border-[var(--border)] p-2.5 text-xs">
                      <div className="flex flex-wrap items-center justify-between gap-2">
                        <div>
                          <span className="font-mono font-semibold text-[var(--primary)]">{sc.school_id}</span>
                          <span className="ml-1.5 font-medium text-[var(--fg)]">{sc.label}</span>
                          <span className="ml-2 text-[var(--muted)]">
                            ({sc.active}/{sc.members} 有效 · 看多 {sc.bullish} / 中性 {sc.neutral} / 看空 {sc.bearish})
                          </span>
                        </div>
                        <span className={`rounded px-2 py-0.5 tabular-mono ${scoreToneClass(sc.active > 0 ? sc.consensus : null)}`}>
                          {sc.active > 0 && typeof sc.consensus === 'number'
                            ? `${sc.consensus.toFixed(1)} · ${sc.verdict}`
                            : '跳过不适用'}
                        </span>
                      </div>
                      <div className="mt-1.5 h-1.5 w-full overflow-hidden rounded-full bg-[color-mix(in_srgb,var(--fg)_8%,transparent)]">
                        <div
                          className="h-full rounded-full bg-[var(--success)]"
                          style={{ width: `${sc.active > 0 ? Math.min(100, Math.max(0, sc.consensus ?? 0)) : 0}%` }}
                        />
                      </div>
                    </div>
                  ))}
                </div>
              ) : (
                <div className="rounded-lg border border-dashed border-[var(--border)] p-4 text-xs text-[var(--muted)]">
                  连接实盘后端后展示 A–I 9 大流派（经典价值、成长、宏观、技术、中式价投、游资、量化、科技领袖、AI 瓶颈猎手）各自共识得分与多空票数。
                </div>
              )}
            </div>
          </div>
        </div>
      )}

      {/* VIEW 3: Registered Factor Catalog */}
      {viewMode === 'catalog' && (
        <div className="overflow-x-auto rounded-xl border border-[var(--border)]">
          <table className="w-full min-w-[680px] border-collapse text-left text-xs">
            <thead>
              <tr className="border-b border-[var(--border)] bg-[color-mix(in_srgb,var(--fg)_3%,transparent)] text-[var(--muted)]">
                <th className="px-3 py-2.5 font-medium">因子 Key（可用于策略配置）</th>
                <th className="px-3 py-2.5 font-medium">中文名称</th>
                <th className="px-3 py-2.5 font-medium">所属分组</th>
                <th className="px-3 py-2.5 font-medium">量纲</th>
                <th className="px-3 py-2.5 font-medium">数据来源路径</th>
                <th className="px-3 py-2.5 text-right font-medium">复制</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-[var(--border)]">
              {fullCatalog.map((item) => (
                <tr key={item.key} className="hover:bg-[color-mix(in_srgb,var(--primary)_5%,transparent)]">
                  <td className="px-3 py-2 font-mono font-semibold text-[var(--primary)]">{item.key}</td>
                  <td className="px-3 py-2 text-[var(--fg)]">{item.label}</td>
                  <td className="px-3 py-2 text-[var(--muted)]">{item.group_label}</td>
                  <td className="px-3 py-2 text-[var(--muted)] tabular-mono">{item.scale}</td>
                  <td className="px-3 py-2 font-mono text-[var(--muted)]">{item.source}</td>
                  <td className="px-3 py-2 text-right">
                    <button
                      type="button"
                      onClick={() => {
                        navigator.clipboard?.writeText(item.key)
                        toast.success(`已复制因子键 ${item.key}`)
                      }}
                      className="inline-flex cursor-pointer items-center gap-1 rounded border border-[var(--border)] px-2 py-0.5 text-[var(--fg)] hover:bg-[color-mix(in_srgb,var(--fg)_6%,transparent)]"
                    >
                      <Copy className="h-3 w-3" />
                      <span>复制</span>
                    </button>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </div>
  )
}
