import { useEffect, useMemo, useState } from 'react'
import { useQuery } from '@tanstack/react-query'
import {
  Activity,
  CheckCircle2,
  Edit3,
  FilePlus2,
  Loader2,
  Pause,
  Play,
  Plus,
  RefreshCw,
  Rocket,
  ShieldCheck,
  Sparkles,
  Trash2,
  Wrench,
  XCircle,
} from 'lucide-react'
import { toast } from 'sonner'
import { cognitradeApi } from '../../lib/api'
import { cn } from '../../lib/cn'
import type {
  BacktestMode,
  DailyReportSetRecord,
  HoldingItem,
  PaperStrategyBindingRecord,
  ReportJobRecord,
  StrategyAssignmentRecord,
  StrategyBacktestDetailRecord,
  StrategyBacktestRecord,
  StrategyRecord,
  StrategyVerificationRecord,
  TradeSignalRecord,
  UziFactorCatalogItem,
  UziFactorsResponse,
} from '../../types/quant'
import { BacktestDualChart } from '../charts/BacktestDualChart'
import { QuantFactorsPanel } from './QuantFactorsPanel'
import { StaggerGroup, StaggerItem } from '../motion/MotionPrimitives'
import { RollingNumber } from '../motion/RollingNumber'
import { SegmentedTabs } from '../motion/SegmentedTabs'
import { SpotlightCard } from '../motion/SpotlightCard'
import { TactileButton } from '../motion/TactileButton'
import { CustomSelect } from '../ui/CustomSelect'

interface AlphaStrategyLabProps {
  selectedCode: string
  holdings: HoldingItem[]
  onOpenDraft: (code: string) => void
  onOpenStudio: (strategyId: string | null) => void
  strategies: StrategyRecord[]
  backtests: StrategyBacktestRecord[]
  assignments: StrategyAssignmentRecord[]
  verifications: StrategyVerificationRecord[]
  dailyReportSets: DailyReportSetRecord[]
  reportJobs: ReportJobRecord[]
  paperBindings: PaperStrategyBindingRecord[]
  signals: TradeSignalRecord[]
  uziFactors?: UziFactorsResponse
  factorCatalog?: UziFactorCatalogItem[]
  connectionMode: 'live' | 'snapshot'
  onRefresh: () => void
  theme: 'dark' | 'light'
  reducedMotion: boolean
}

type AlphaSubTab = 'overview' | 'factors' | 'strategies' | 'reports' | 'governance'

const ALPHA_SUBTABS = [
  { value: 'overview' as const, label: '曲线与回测发起' },
  { value: 'factors' as const, label: '量化因子库' },
  { value: 'strategies' as const, label: '策略与基金指派' },
  { value: 'reports' as const, label: '日报编排与信号' },
  { value: 'governance' as const, label: '门禁核验与上线' },
]

const BACKTEST_MODES = [
  { value: 'holdings_portfolio', label: 'holdings_portfolio · 持仓穿透' },
  { value: 'single_stock', label: 'single_stock · 单股回测' },
  { value: 'fund_only', label: 'fund_only · 净值择时' },
]

function useTargetCode(mode: BacktestMode, initialFund: string) {
  const fund = useState(initialFund)
  const stock = useState('')
  return mode === 'single_stock' ? stock : fund
}

const BENCHMARK_LABELS: Record<string, string> = {
  initial_disclosed_weights_static: '初始持仓静态基准',
  hs300: '沪深300基准',
  fund_buy_and_hold: '基金买入持有',
  category_index: '同类指数基准',
}

const LIMITATION_LABELS: Record<string, string> = {
  daily_close_conditions_next_open_market_fill: '日收盘触发条件 · 次日开盘市价成交',
  no_intraday_path_simulation: '不含盘中路径模拟',
  next_open_market_assumes_report_ready_before_open_live_late_report_defers_to_next_open:
    '假设研报开盘前就绪，延迟研报顺延至次日开盘',
}

function fmtPct(val?: number | null): string {
  if (typeof val !== 'number' || Number.isNaN(val)) return '—'
  return `${val > 0 ? '+' : ''}${val.toFixed(2)}%`
}

function fmtCurrency(val?: number | null): string {
  if (typeof val !== 'number' || Number.isNaN(val)) return '—'
  return `¥${val.toLocaleString('zh-CN', { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`
}

function returnToneClass(val?: number | null): string {
  if (typeof val !== 'number' || Number.isNaN(val) || val === 0) return 'text-[var(--fg)]'
  return val > 0 ? 'text-[var(--success)]' : 'text-[var(--error)]'
}

function statusBadgeClass(status?: string): string {
  if (status === 'completed') {
    return 'border-[color-mix(in_srgb,var(--success)_30%,transparent)] bg-[color-mix(in_srgb,var(--success)_14%,transparent)] text-[var(--success)]'
  }
  if (status === 'running' || status === 'queued' || status === 'pending') {
    return 'border-[color-mix(in_srgb,var(--primary)_32%,transparent)] bg-[color-mix(in_srgb,var(--primary)_14%,transparent)] text-[var(--primary)]'
  }
  return 'border-[color-mix(in_srgb,var(--error)_30%,transparent)] bg-[color-mix(in_srgb,var(--error)_14%,transparent)] text-[var(--error)]'
}

export function AlphaStrategyLab({
  selectedCode,
  holdings,
  onOpenDraft,
  onOpenStudio,
  strategies,
  backtests,
  assignments,
  verifications,
  dailyReportSets,
  reportJobs,
  paperBindings,
  signals,
  uziFactors,
  factorCatalog,
  connectionMode,
  onRefresh,
  theme,
  reducedMotion,
}: AlphaStrategyLabProps) {
  const [subTab, setSubTab] = useState<AlphaSubTab>('overview')
  const [selectedBacktestId, setSelectedBacktestId] = useState<string>(() => backtests[0]?.id || '')

  useEffect(() => {
    if (backtests.length === 0) {
      if (selectedBacktestId) setSelectedBacktestId('')
      return
    }
    if (!selectedBacktestId || !backtests.some((b) => b.id === selectedBacktestId)) {
      setSelectedBacktestId(backtests[0].id)
    }
  }, [backtests, selectedBacktestId])

  const backtestDetailQuery = useQuery<StrategyBacktestDetailRecord>({
    queryKey: ['strategy-backtest-detail', selectedBacktestId],
    queryFn: () => cognitradeApi.getBacktest(selectedBacktestId),
    enabled: connectionMode === 'live' && Boolean(selectedBacktestId),
    retry: false,
    staleTime: 60_000,
  })

  const strategyNameMap = useMemo(() => {
    const map = new Map<string, string>()
    for (const s of strategies) {
      map.set(s.id, s.name)
    }
    return map
  }, [strategies])

  // Backtest Form state
  const publishedStrategies = strategies.filter((s) => s.latest_version?.id)
  const defaultVerId = publishedStrategies[0]?.latest_version?.id || '01M3W404J33V3SPFJX1GGNTCG3'
  const [btVersionId, setBtVersionId] = useState(defaultVerId)
  const [btMode, setBtMode] = useState<BacktestMode>('holdings_portfolio')
  const [btCode, setBtCode] = useTargetCode(btMode, '020464')
  const [btStart, setBtStart] = useState('2026-09-28')
  const [btEnd, setBtEnd] = useState('2026-11-29')
  const [preflightInfo, setPreflightInfo] = useState<string>('')

  useEffect(() => {
    if (
      publishedStrategies.length > 0 &&
      !publishedStrategies.some((s) => s.latest_version?.id === btVersionId)
    ) {
      setBtVersionId(publishedStrategies[0].latest_version!.id)
    }
  }, [publishedStrategies, btVersionId])

  // Assignment Form state
  const [assignStrategyId, setAssignStrategyId] = useState(strategies[0]?.id || '01M3RSV7WWBKPA9PH4RDSE69NB')
  const [assignMode, setAssignMode] = useState<BacktestMode>('holdings_portfolio')
  const [assignCode, setAssignCode] = useTargetCode(assignMode, '005827')

  // Report & Signal state
  const [repAssignId, setRepAssignId] = useState(assignments[0]?.id || '01M3W3SB45VDEZ66PDNR3X3PJF')
  const [repSetId, setRepSetId] = useState(dailyReportSets[0]?.id || '01M3Y7CA5DNACQ4PVRMJF5HFPT')
  const [repStart, setRepStart] = useState('2026-11-25')
  const [repEnd, setRepEnd] = useState('2026-11-29')
  const [signalPreviewText, setSignalPreviewText] = useState('')

  // Verification / Promote state
  const [verBacktestId, setVerBacktestId] = useState(backtests[0]?.id || '01M3WVX8EQPRTR1XD0Y2T3B33D')
  const [promoteStrategyId, setPromoteStrategyId] = useState(strategies[0]?.id || '01M3RSV7WWBKPA9PH4RDSE69NB')
  const [promoteFund, setPromoteFund] = useTargetCode(btMode, '020464')

  const requireLive = () => {
    if (connectionMode !== 'live') {
      toast.warning('当前为只读快照模式', { description: '请先在顶部栏「治理」输入 Token 连接实盘后端' })
      return false
    }
    return true
  }

  const selectedSummaryBt = backtests.find((b) => b.id === selectedBacktestId) || backtests[0]
  const activeBtDetail = backtestDetailQuery.data?.id === selectedSummaryBt?.id ? backtestDetailQuery.data : undefined
  const activeBt = activeBtDetail || selectedSummaryBt
  const activeMetrics = activeBtDetail?.result?.metrics || activeBt?.metrics
  const activeEquityCurve = activeBtDetail?.result?.equity_curve || []
  const activeTrades = activeBtDetail?.result?.trades || []
  const activeEndingPositions = activeBtDetail?.result?.ending_positions || {}
  const activeBenchmarks = activeBtDetail?.result?.benchmarks || {}
  const activeLimitations = activeBtDetail?.result?.execution_limitations || []
  const activeStrategyName = activeBt
    ? strategyNameMap.get(activeBt.strategy_id) || `策略 ${activeBt.strategy_id.slice(0, 8)}`
    : ''

  const primaryBenchmark = Object.entries(activeBenchmarks).find(([, v]) => v?.status === 'available')

  const backtestSelectOptions = useMemo(
    () =>
      backtests.map((bt) => {
        const sName = strategyNameMap.get(bt.strategy_id) || bt.fund_code
        const ret = bt.metrics?.total_return_pct
        const badgeTone: 'success' | 'warning' | 'neutral' =
          typeof ret === 'number' && ret > 0
            ? 'success'
            : typeof ret === 'number' && ret < 0
              ? 'warning'
              : 'neutral'
        return {
          value: bt.id,
          label: `${sName} · ${bt.fund_code}`,
          sublabel: `${bt.start_date.slice(5)}~${bt.end_date.slice(5)}`,
          badge: fmtPct(ret),
          badgeTone,
        }
      }),
    [backtests, strategyNameMap],
  )

  return (
    <StaggerGroup className="space-y-5">
      <StaggerItem className="flex flex-col justify-between gap-3 sm:flex-row sm:items-center">
        <div>
          <h1 className="text-lg font-bold tracking-tight text-[var(--fg)] sm:text-xl">
            04 · Alpha 策略版本化与回测验证
          </h1>
          <p className="mt-0.5 text-xs text-[var(--muted)]">
            策略草稿与版本 Diff · 基金与股票指派 · 真实回测预检/运行 · 日报编排与信号重算 · 门禁上线绑定
          </p>
        </div>

        <div className="flex flex-wrap items-center gap-2">
          {backtests.length > 0 ? (
            <CustomSelect
              id="alpha-bt-select"
              ariaLabel="选择展示的回测结果"
              value={selectedSummaryBt?.id || ''}
              onChange={setSelectedBacktestId}
              className="min-w-[260px]"
              options={backtestSelectOptions}
            />
          ) : (
            <span className="rounded-xl border border-[var(--border)] bg-[color-mix(in_srgb,var(--fg)_4%,transparent)] px-3 py-1.5 text-xs text-[var(--muted)]">
              {connectionMode === 'live' ? '暂无回测记录' : '快照模式 · 连接后查看实盘回测'}
            </span>
          )}
          <TactileButton size="sm" variant="secondary" onClick={() => onOpenStudio(null)}>
            <Plus className="h-3.5 w-3.5" />
            <span>新建 / 编辑策略</span>
          </TactileButton>
        </div>
      </StaggerItem>

      <StaggerItem className="grid grid-cols-1 gap-4 sm:grid-cols-2 xl:grid-cols-4">
        <SpotlightCard className="p-4">
          <div className="text-xs text-[var(--muted)]">累计收益率 (Total Return)</div>
          <div className={cn('mt-1 text-2xl font-bold tabular-mono', returnToneClass(activeMetrics?.total_return_pct))}>
            {fmtPct(activeMetrics?.total_return_pct)}
          </div>
          <div className="mt-1 text-xs text-[var(--muted)] tabular-mono">
            {activeMetrics
              ? `年化 CAGR ${fmtPct(activeMetrics.annualized_return_pct)} · 期末 ${fmtCurrency(activeMetrics.final_equity)}`
              : '选择或发起回测后显示'}
          </div>
        </SpotlightCard>

        <SpotlightCard className="p-4">
          <div className="text-xs text-[var(--muted)]">夏普比率 (Sharpe)</div>
          <div className="mt-1 text-2xl font-bold text-[var(--fg)] tabular-mono">
            {typeof activeMetrics?.sharpe === 'number' ? (
              <RollingNumber value={activeMetrics.sharpe} decimals={2} />
            ) : (
              '—'
            )}
          </div>
          <div className="mt-1 text-xs text-[var(--muted)] tabular-mono">
            换手率 {typeof activeMetrics?.turnover_pct === 'number' ? `${activeMetrics.turnover_pct.toFixed(2)}%` : '—'} · 成交{' '}
            {activeMetrics?.trade_count ?? 0} 笔
          </div>
        </SpotlightCard>

        <SpotlightCard className="p-4">
          <div className="text-xs text-[var(--muted)]">最大回撤 (MaxDD)</div>
          <div
            className={cn(
              'mt-1 text-2xl font-bold tabular-mono',
              typeof activeMetrics?.max_drawdown_pct === 'number' && activeMetrics.max_drawdown_pct < 0
                ? 'text-[var(--error)]'
                : 'text-[var(--fg)]',
            )}
          >
            {fmtPct(activeMetrics?.max_drawdown_pct)}
          </div>
          <div className="mt-1 text-xs text-[var(--muted)] tabular-mono">
            手续费 {fmtCurrency(activeMetrics?.total_fees ?? 0)} · 初始 ¥
            {((activeMetrics?.initial_cash ?? activeBt?.initial_cash ?? 1_000_000) / 10000).toFixed(0)}万
          </div>
        </SpotlightCard>

        <SpotlightCard className="p-4">
          <div className="text-xs text-[var(--muted)]">基准对比 & 策略门禁</div>
          <div className="mt-1.5 text-xl font-bold text-[var(--fg)] tabular-mono">
            {primaryBenchmark ? (
              <span className={returnToneClass(primaryBenchmark[1].return_pct)}>
                基准 {fmtPct(primaryBenchmark[1].return_pct)}
              </span>
            ) : paperBindings.length > 0 ? (
              <span className="text-[var(--success)]">{paperBindings.length} 个已上线</span>
            ) : (
              <span className="text-[var(--muted)]">{activeBt?.status || '待回测'}</span>
            )}
          </div>
          <div className="mt-1 text-xs text-[var(--muted)] tabular-mono">
            策略 {strategies.length} 个 · 指派 {assignments.length} · 信号 {signals.length}
          </div>
        </SpotlightCard>
      </StaggerItem>

      <StaggerItem className="linear-surface space-y-4 rounded-2xl p-4">
        <SegmentedTabs
          id="alpha-subtabs"
          options={ALPHA_SUBTABS}
          value={subTab}
          onChange={setSubTab}
          ariaLabel="Alpha 策略实验室子视图"
        />

        {/* SUBTAB 1: BACKTEST CURVE & LAUNCHER */}
        {subTab === 'overview' && (
          <div className="space-y-4">
            <div className="flex flex-wrap items-start justify-between gap-2">
              <div className="min-w-0">
                <div className="flex flex-wrap items-center gap-2">
                  <h2 className="text-sm font-semibold text-[var(--fg)]">
                    {activeBt
                      ? `${activeStrategyName} · ${activeBt.fund_code}${activeBt.fund_name ? ` (${activeBt.fund_name})` : ''}`
                      : '真实回测净值与水下回撤双轨曲线'}
                  </h2>
                  {activeBt && (
                    <>
                      <span className="rounded-md border border-[var(--border)] bg-[color-mix(in_srgb,var(--fg)_4%,transparent)] px-2 py-0.5 text-[11px] text-[var(--muted)] tabular-mono">
                        {activeBt.start_date} ~ {activeBt.end_date}
                      </span>
                      <span className="rounded-md border border-[var(--border)] bg-[color-mix(in_srgb,var(--fg)_4%,transparent)] px-2 py-0.5 text-[11px] text-[var(--muted)] tabular-mono">
                        {activeBt.mode}
                      </span>
                      <span
                        className={cn(
                          'rounded-md border px-2 py-0.5 text-[11px] font-medium tabular-mono',
                          statusBadgeClass(activeBt.status),
                        )}
                      >
                        {activeBt.status}
                      </span>
                    </>
                  )}
                  {backtestDetailQuery.isFetching && (
                    <span className="inline-flex items-center gap-1 text-xs text-[var(--muted)]">
                      <Loader2 className="h-3 w-3 animate-spin" />
                      <span>同步中</span>
                    </span>
                  )}
                </div>
                <p className="mt-0.5 text-xs text-[var(--muted)]">
                  {activeBt
                    ? `ID ${activeBt.id.slice(0, 12)} · 引擎 ${activeBt.engine_version || 'strategy-backtest'} · 上半区累计净值与买卖点 / 下半区真实回撤`
                    : '选择历史回测记录或启动新回测后，此处展示真实逐日净值曲线与水下回撤（无静态模拟曲线）'}
                </p>
              </div>
              <TactileButton size="sm" variant="secondary" onClick={() => onOpenDraft(selectedCode)}>
                <FilePlus2 className="h-3.5 w-3.5" />
                <span>生成草稿单</span>
              </TactileButton>
            </div>

            {activeBt?.error_summary && (
              <div className="rounded-xl border border-[color-mix(in_srgb,var(--error)_35%,transparent)] bg-[color-mix(in_srgb,var(--error)_10%,transparent)] px-3 py-2 text-xs text-[var(--error)]">
                回测异常：{activeBt.error_summary}
              </div>
            )}

            <BacktestDualChart
              equityCurve={activeEquityCurve}
              trades={activeTrades}
              initialCash={activeMetrics?.initial_cash ?? activeBt?.initial_cash}
              loading={backtestDetailQuery.isFetching && activeEquityCurve.length === 0}
              emptyMessage={
                connectionMode !== 'live'
                  ? '当前为离线快照模式，请先在右上角鉴权连接 Live API 以加载真实历史回测曲线'
                  : backtests.length === 0
                    ? '尚无历史回测记录，请在下方选择策略版本并点击「启动正式回测」'
                    : activeBt?.status && activeBt.status !== 'completed'
                      ? `当前回测状态为 ${activeBt.status}，完成后将自动渲染真实净值曲线`
                      : '该回测记录未包含逐日净值序列'
              }
              theme={theme}
              reducedMotion={reducedMotion}
            />

            {/* Selected Backtest Details: Trades + Positions & Benchmarks */}
            {activeBtDetail && (
              <div className="grid grid-cols-1 gap-4 lg:grid-cols-3 text-xs">
                <div className="space-y-2.5 rounded-xl border border-[var(--border)] bg-[color-mix(in_srgb,var(--fg)_2%,transparent)] p-3.5 lg:col-span-2">
                  <div className="flex items-center justify-between">
                    <span className="font-semibold text-[var(--fg)]">回测成交明细 ({activeTrades.length})</span>
                    <span className="text-[var(--muted)] tabular-mono">
                      共 {activeEquityCurve.length} 个交易日
                    </span>
                  </div>
                  {activeTrades.length > 0 ? (
                    <div className="overflow-x-auto rounded-lg border border-[var(--border)]">
                      <table className="w-full min-w-[540px] border-collapse text-left">
                        <thead>
                          <tr className="border-b border-[var(--border)] bg-[color-mix(in_srgb,var(--fg)_3%,transparent)] text-[11px] text-[var(--muted)]">
                            <th className="py-2 pl-3 pr-2 font-medium">成交日</th>
                            <th className="px-2 py-2 font-medium">标的</th>
                            <th className="px-2 py-2 font-medium">方向</th>
                            <th className="px-2 py-2 text-right font-medium">数量</th>
                            <th className="px-2 py-2 text-right font-medium">成交价</th>
                            <th className="px-2 py-2 text-right font-medium">手续费</th>
                            <th className="py-2 pl-2 pr-3 font-medium">触发条件</th>
                          </tr>
                        </thead>
                        <tbody className="divide-y divide-[var(--border)] tabular-mono">
                          {activeTrades.map((t, idx) => {
                            const isBuy = t.side.toLowerCase() === 'buy'
                            return (
                              <tr key={`${t.date}-${t.symbol}-${idx}`} className="hover:bg-[color-mix(in_srgb,var(--fg)_2.5%,transparent)]">
                                <td className="py-2 pl-3 pr-2 text-[var(--fg)]">{t.date}</td>
                                <td className="px-2 py-2 font-semibold text-[var(--fg)]">{t.symbol}</td>
                                <td className="px-2 py-2">
                                  <span
                                    className={cn(
                                      'rounded px-1.5 py-0.5 text-[11px] font-medium',
                                      isBuy
                                        ? 'bg-[color-mix(in_srgb,var(--success)_14%,transparent)] text-[var(--success)]'
                                        : 'bg-[color-mix(in_srgb,var(--error)_14%,transparent)] text-[var(--error)]',
                                    )}
                                  >
                                    {isBuy ? '买入' : '卖出'}
                                  </span>
                                </td>
                                <td className="px-2 py-2 text-right text-[var(--fg)]">{t.quantity}</td>
                                <td className="px-2 py-2 text-right text-[var(--fg)]">¥{t.price.toFixed(2)}</td>
                                <td className="px-2 py-2 text-right text-[var(--muted)]">
                                  ¥{(t.fees?.total ?? 0).toFixed(2)}
                                </td>
                                <td className="py-2 pl-2 pr-3 font-sans text-[var(--muted)]">
                                  {t.technical_reason || t.condition || '—'}
                                </td>
                              </tr>
                            )
                          })}
                        </tbody>
                      </table>
                    </div>
                  ) : (
                    <div className="rounded-lg border border-dashed border-[var(--border)] py-5 text-center text-[var(--muted)]">
                      本次回测区间内未触发任何买入/卖出信号（0 笔成交，资金全程空仓）
                    </div>
                  )}
                </div>

                <div className="space-y-3 rounded-xl border border-[var(--border)] bg-[color-mix(in_srgb,var(--fg)_2%,transparent)] p-3.5">
                  <div className="space-y-1.5">
                    <div className="font-semibold text-[var(--fg)]">期末持仓</div>
                    {Object.keys(activeEndingPositions).length > 0 ? (
                      <div className="flex flex-wrap gap-1.5">
                        {Object.entries(activeEndingPositions).map(([sym, qty]) => (
                          <span
                            key={sym}
                            className="inline-flex items-center gap-1.5 rounded-lg border border-[var(--border)] bg-[var(--surface)] px-2.5 py-1 text-xs tabular-mono"
                          >
                            <span className="font-semibold text-[var(--fg)]">{sym}</span>
                            <span className="text-[var(--primary)]">{qty} 股</span>
                          </span>
                        ))}
                      </div>
                    ) : (
                      <div className="text-[var(--muted)]">空仓（0 持仓）</div>
                    )}
                  </div>

                  {Object.keys(activeBenchmarks).length > 0 && (
                    <div className="space-y-1.5 border-t border-[var(--border)] pt-2.5">
                      <div className="font-semibold text-[var(--fg)]">基准收益对照</div>
                      <div className="space-y-1">
                        {Object.entries(activeBenchmarks).map(([key, bm]) => (
                          <div key={key} className="flex items-center justify-between gap-2">
                            <span className="text-[var(--muted)]">{BENCHMARK_LABELS[key] || key}</span>
                            {bm.status === 'available' ? (
                              <span className={cn('font-semibold tabular-mono', returnToneClass(bm.return_pct))}>
                                {fmtPct(bm.return_pct)}
                              </span>
                            ) : (
                              <span className="text-[11px] text-[var(--muted)]" title={bm.reason || '不可用'}>
                                不可用
                              </span>
                            )}
                          </div>
                        ))}
                      </div>
                    </div>
                  )}

                  {activeLimitations.length > 0 && (
                    <div className="space-y-1 border-t border-[var(--border)] pt-2.5">
                      <div className="font-semibold text-[var(--fg)]">撮合口径说明</div>
                      <ul className="space-y-1 text-[11px] text-[var(--muted)]">
                        {activeLimitations.map((item) => (
                          <li key={item}>· {LIMITATION_LABELS[item] || item}</li>
                        ))}
                      </ul>
                    </div>
                  )}
                </div>
              </div>
            )}

            {/* Selectable Historical Backtest Results */}
            <div className="space-y-2.5 rounded-xl border border-[var(--border)] bg-[color-mix(in_srgb,var(--fg)_2%,transparent)] p-3.5 text-xs">
              <div className="flex flex-wrap items-center justify-between gap-2">
                <div className="flex items-center gap-2">
                  <Activity className="h-3.5 w-3.5 text-[var(--primary)]" />
                  <span className="font-semibold text-[var(--fg)]">历史回测结果 ({backtests.length})</span>
                  <span className="text-[var(--muted)]">点击任意一条回测记录立即切换上方曲线与明细</span>
                </div>
                <TactileButton size="sm" variant="ghost" onClick={onRefresh}>
                  <RefreshCw className="h-3 w-3" />
                  <span>刷新列表</span>
                </TactileButton>
              </div>

              {backtests.length > 0 ? (
                <div className="space-y-2">
                  {backtests.map((bt) => {
                    const isSelected = bt.id === selectedSummaryBt?.id
                    const sName = strategyNameMap.get(bt.strategy_id) || `策略 ${bt.strategy_id.slice(0, 8)}`
                    const totalRet = bt.metrics?.total_return_pct
                    const maxDd = bt.metrics?.max_drawdown_pct
                    const sharpe = bt.metrics?.sharpe
                    const tradesCount = bt.metrics?.trade_count ?? 0

                    return (
                      <div
                        key={bt.id}
                        role="button"
                        tabIndex={0}
                        onClick={() => setSelectedBacktestId(bt.id)}
                        onKeyDown={(e) => {
                          if (e.key === 'Enter' || e.key === ' ') {
                            e.preventDefault()
                            setSelectedBacktestId(bt.id)
                          }
                        }}
                        className={cn(
                          'flex cursor-pointer flex-wrap items-center justify-between gap-3 rounded-xl border px-3.5 py-2.5 transition-colors',
                          isSelected
                            ? 'border-[var(--primary)] bg-[color-mix(in_srgb,var(--primary)_9%,var(--surface))] shadow-sm'
                            : 'border-[var(--border)] bg-[var(--surface)] hover:border-[color-mix(in_srgb,var(--primary)_40%,var(--border))]',
                        )}
                      >
                        <div className="min-w-0 space-y-1">
                          <div className="flex flex-wrap items-center gap-2">
                            <span className="font-semibold text-[var(--fg)]">{sName}</span>
                            <span className="rounded bg-[color-mix(in_srgb,var(--fg)_6%,transparent)] px-1.5 py-0.5 text-[11px] text-[var(--fg)] tabular-mono">
                              {bt.fund_code}
                            </span>
                            <span className="text-[var(--muted)] tabular-mono">
                              {bt.start_date} ~ {bt.end_date}
                            </span>
                            <span className="text-[11px] text-[var(--muted)] tabular-mono">({bt.mode})</span>
                            <span
                              className={cn(
                                'rounded border px-1.5 py-0.5 text-[10px] font-medium tabular-mono',
                                statusBadgeClass(bt.status),
                              )}
                            >
                              {bt.status}
                            </span>
                            {isSelected && (
                              <span className="rounded bg-[var(--primary)] px-1.5 py-0.5 text-[10px] font-medium text-[var(--primary-fg)]">
                                当前展示
                              </span>
                            )}
                          </div>
                          <div className="flex flex-wrap items-center gap-3 text-[var(--muted)] tabular-mono">
                            <span>
                              累计收益{' '}
                              <strong className={returnToneClass(totalRet)}>{fmtPct(totalRet)}</strong>
                            </span>
                            <span>
                              年化{' '}
                              <strong className={returnToneClass(bt.metrics?.annualized_return_pct)}>
                                {fmtPct(bt.metrics?.annualized_return_pct)}
                              </strong>
                            </span>
                            <span>
                              最大回撤{' '}
                              <strong className={typeof maxDd === 'number' && maxDd < 0 ? 'text-[var(--error)]' : 'text-[var(--fg)]'}>
                                {fmtPct(maxDd)}
                              </strong>
                            </span>
                            <span>
                              Sharpe <strong className="text-[var(--fg)]">{typeof sharpe === 'number' ? sharpe.toFixed(2) : '—'}</strong>
                            </span>
                            <span>
                              成交 <strong className="text-[var(--fg)]">{tradesCount}</strong> 笔
                            </span>
                          </div>
                        </div>

                        <div className="flex shrink-0 items-center gap-1.5">
                          <TactileButton
                            size="sm"
                            variant={isSelected ? 'primary' : 'secondary'}
                            onClick={(e) => {
                              e.stopPropagation()
                              setSelectedBacktestId(bt.id)
                            }}
                          >
                            <span>{isSelected ? '已展示' : '查看曲线'}</span>
                          </TactileButton>
                          <TactileButton
                            size="sm"
                            variant="secondary"
                            onClick={async (e) => {
                              e.stopPropagation()
                              if (!requireLive()) return
                              try {
                                const retried = await cognitradeApi.retryBacktest(bt.id)
                                if (retried?.id) setSelectedBacktestId(retried.id)
                                onRefresh()
                                toast.success('已触发回测重试')
                              } catch (err) {
                                toast.error('重试失败', { description: err instanceof Error ? err.message : '' })
                              }
                            }}
                          >
                            <RefreshCw className="h-3 w-3" />
                            <span>重试</span>
                          </TactileButton>
                          <TactileButton
                            size="sm"
                            variant="ghost"
                            aria-label="取消回测"
                            onClick={async (e) => {
                              e.stopPropagation()
                              if (!requireLive()) return
                              try {
                                await cognitradeApi.cancelBacktest(bt.id)
                                onRefresh()
                                toast.info('已取消回测')
                              } catch (err) {
                                toast.error('取消失败', { description: err instanceof Error ? err.message : '' })
                              }
                            }}
                          >
                            <XCircle className="h-3.5 w-3.5 text-[var(--error)]" />
                          </TactileButton>
                        </div>
                      </div>
                    )
                  })}
                </div>
              ) : (
                <div className="rounded-xl border border-dashed border-[var(--border)] py-5 text-center text-[var(--muted)]">
                  暂无历史回测记录，请在下方配置参数并发起一次正式回测
                </div>
              )}
            </div>

            {/* Launch Real Backtest Form */}
            <div className="space-y-3 rounded-xl border border-[var(--border)] bg-[color-mix(in_srgb,var(--fg)_2%,transparent)] p-3.5 text-xs">
              <div className="font-semibold text-[var(--fg)]">发起真实回测 & 预检 (/strategy-backtests)</div>
              <div className="grid grid-cols-1 gap-2.5 sm:grid-cols-2 lg:grid-cols-5">
                <div>
                  <label className="mb-1 block text-[var(--muted)]">策略版本</label>
                  <CustomSelect
                    id="bt-ver-select"
                    ariaLabel="回测策略版本"
                    value={btVersionId}
                    onChange={setBtVersionId}
                    className="w-full"
                    options={
                      publishedStrategies.length > 0
                        ? publishedStrategies.map((s) => ({
                            value: s.latest_version!.id,
                            label: s.name,
                            badge: `v${s.latest_version!.version_number}`,
                          }))
                        : [{ value: defaultVerId, label: 'UZI 复合策略 V1', badge: 'v1' }]
                    }
                  />
                </div>
                <div>
                  <label htmlFor="bt-code" className="mb-1 block text-[var(--muted)]">
                    {btMode === 'single_stock' ? '股票代码' : '基金代码'}
                  </label>
                  <input
                    id="bt-code"
                    type="text"
                    value={btCode}
                    placeholder={btMode === 'single_stock' ? '688256.SH' : '020464'}
                    onChange={(e) => setBtCode(e.target.value)}
                    className="w-full rounded-xl border border-[var(--card-border)] bg-[var(--surface)] px-3 py-2 text-xs text-[var(--fg)] tabular-mono outline-none"
                  />
                </div>
                <div>
                  <label className="mb-1 block text-[var(--muted)]">回测模式</label>
                  <CustomSelect
                    id="bt-mode-select"
                    ariaLabel="回测模式"
                    value={btMode}
                    onChange={(v) => {
                      setBtMode(v as BacktestMode)
                      setPreflightInfo('')
                    }}
                    className="w-full"
                    options={BACKTEST_MODES}
                  />
                </div>
                <div>
                  <label className="mb-1 block text-[var(--muted)]">开始日期</label>
                  <input
                    type="date"
                    value={btStart}
                    onChange={(e) => setBtStart(e.target.value)}
                    className="w-full rounded-xl border border-[var(--card-border)] bg-[var(--surface)] px-3 py-2 text-xs text-[var(--fg)] tabular-mono outline-none"
                  />
                </div>
                <div>
                  <label className="mb-1 block text-[var(--muted)]">结束日期</label>
                  <input
                    type="date"
                    value={btEnd}
                    onChange={(e) => setBtEnd(e.target.value)}
                    className="w-full rounded-xl border border-[var(--card-border)] bg-[var(--surface)] px-3 py-2 text-xs text-[var(--fg)] tabular-mono outline-none"
                  />
                </div>
              </div>

              <div className="flex flex-wrap items-center gap-2">
                <TactileButton
                  size="sm"
                  variant="secondary"
                  onClick={async () => {
                    if (!requireLive()) return
                    try {
                      const res = await cognitradeApi.preflightBacktest({
                        strategy_version_id: btVersionId,
                        fund_code: btCode.trim(),
                        mode: btMode,
                        start_date: btStart,
                        end_date: btEnd,
                      })
                      setPreflightInfo(JSON.stringify(res, null, 2))
                      toast.success('回测预检完成')
                    } catch (err) {
                      toast.error('回测预检失败', { description: err instanceof Error ? err.message : '' })
                    }
                  }}
                >
                  <ShieldCheck className="h-3.5 w-3.5" />
                  <span>回测预检 Preflight</span>
                </TactileButton>

                <TactileButton
                  size="sm"
                  variant="primary"
                  onClick={async () => {
                    if (!requireLive()) return
                    try {
                      const bt = await cognitradeApi.createBacktest({
                        strategy_version_id: btVersionId,
                        fund_code: btCode.trim(),
                        mode: btMode,
                        start_date: btStart,
                        end_date: btEnd,
                      })
                      if (bt?.id) setSelectedBacktestId(bt.id)
                      onRefresh()
                      toast.success(`回测任务 ${bt.id?.slice(0, 10) || ''} 已创建`)
                    } catch (err) {
                      toast.error('发起回测失败', { description: err instanceof Error ? err.message : '' })
                    }
                  }}
                >
                  <Play className="h-3.5 w-3.5" />
                  <span>启动正式回测</span>
                </TactileButton>
              </div>

              {preflightInfo && (
                <pre className="max-h-36 overflow-auto rounded-lg border border-[var(--border)] bg-[var(--surface)] p-2.5 text-xs text-[var(--fg)] tabular-mono">
                  {preflightInfo}
                </pre>
              )}
            </div>
          </div>
        )}

        {/* SUBTAB 2: FORMAL QUANT FACTORS */}
        {subTab === 'factors' && (
          <QuantFactorsPanel
            uziFactors={uziFactors}
            factorCatalog={factorCatalog}
            holdings={holdings}
            selectedCode={selectedCode}
            connectionMode={connectionMode}
          />
        )}

        {/* SUBTAB 2: STRATEGIES & ASSIGNMENTS */}
        {subTab === 'strategies' && (
          <div className="grid grid-cols-1 gap-4 lg:grid-cols-2 text-xs">
            <div className="space-y-2.5 rounded-xl border border-[var(--border)] p-3.5">
              <div className="flex items-center justify-between">
                <span className="font-semibold text-[var(--fg)]">策略目录与版本 ({strategies.length})</span>
                <TactileButton size="sm" variant="primary" onClick={() => onOpenStudio(null)}>
                  <Plus className="h-3 w-3" />
                  <span>新建 / 克隆</span>
                </TactileButton>
              </div>
              <div className="space-y-2">
                {strategies.map((s) => (
                  <div
                    key={s.id}
                    className="flex flex-wrap items-center justify-between gap-2 rounded-xl border border-[var(--border)] bg-[var(--surface)] px-3 py-2"
                  >
                    <div>
                      <div className="font-semibold text-[var(--fg)]">{s.name}</div>
                      <div className="text-[var(--muted)] tabular-mono">
                        {s.kind} · v{s.latest_version?.version_number ?? s.version_count} · {s.lifecycle}
                      </div>
                    </div>
                    <TactileButton size="sm" variant="secondary" onClick={() => onOpenStudio(s.id)}>
                      <Edit3 className="h-3 w-3" />
                      <span>编辑 / Diff</span>
                    </TactileButton>
                  </div>
                ))}
              </div>
            </div>

            <div className="space-y-3 rounded-xl border border-[var(--border)] p-3.5">
              <div className="font-semibold text-[var(--fg)]">策略指派至任意基金或股票 (/strategy-assignments)</div>
              <div className="grid grid-cols-1 items-end gap-2 sm:grid-cols-3">
                <CustomSelect
                  id="assign-strategy-select"
                  ariaLabel="指派策略"
                  value={assignStrategyId}
                  onChange={setAssignStrategyId}
                  options={
                    strategies.length > 0
                      ? strategies.map((s) => ({ value: s.id, label: s.name }))
                      : [{ value: assignStrategyId, label: '原生 UZI 策略 V2' }]
                  }
                />
                <label className="text-[var(--muted)]">
                  {assignMode === 'single_stock' ? '股票代码' : '基金代码'}
                  <input
                    type="text"
                    value={assignCode}
                    onChange={(e) => setAssignCode(e.target.value)}
                    placeholder={assignMode === 'single_stock' ? '688256.SH' : '005827'}
                    className="mt-1 w-full rounded-xl border border-[var(--card-border)] bg-[var(--surface)] px-3 py-2 text-xs text-[var(--fg)] tabular-mono outline-none"
                  />
                </label>
                <CustomSelect
                  id="assign-mode-select"
                  ariaLabel="指派模式"
                  value={assignMode}
                  onChange={(v) => setAssignMode(v as BacktestMode)}
                  options={BACKTEST_MODES}
                />
              </div>
              <TactileButton
                size="sm"
                variant="primary"
                onClick={async () => {
                  if (!requireLive()) return
                  try {
                    const assignment = await cognitradeApi.createAssignment({
                      strategy_id: assignStrategyId,
                      fund_code: assignCode.trim(),
                      mode: assignMode,
                    })
                    onRefresh()
                    setRepAssignId(assignment.id)
                    toast.success(`已指派${assignMode === 'single_stock' ? '股票' : '基金'} ${assignment.fund_code}`)
                  } catch (err) {
                    toast.error('创建指派失败', { description: err instanceof Error ? err.message : '' })
                  }
                }}
              >
                + 添加策略指派
              </TactileButton>

              <div className="space-y-2 pt-1">
                {assignments.map((a) => (
                  <div
                    key={a.id}
                    className="flex flex-wrap items-center justify-between gap-2 rounded-xl border border-[var(--border)] bg-[var(--surface)] px-3 py-2"
                  >
                    <div>
                      <div className="font-semibold text-[var(--fg)] tabular-mono">
                        {a.mode === 'single_stock' ? '股票' : '基金'} {a.fund_code} · {a.mode}
                      </div>
                      <div className="text-[var(--muted)] tabular-mono">
                        {a.paused ? '已暂停' : a.enabled ? '运行中' : '已停用'} · {a.id.slice(0, 10)}
                      </div>
                    </div>
                    <div className="flex gap-1.5">
                      <TactileButton
                        size="sm"
                        variant="secondary"
                        onClick={async () => {
                          if (!requireLive()) return
                          try {
                            if (a.paused) await cognitradeApi.resumeAssignment(a.id)
                            else await cognitradeApi.pauseAssignment(a.id)
                            onRefresh()
                            toast.success(a.paused ? '已恢复指派' : '已暂停指派')
                          } catch (err) {
                            toast.error('操作失败', { description: err instanceof Error ? err.message : '' })
                          }
                        }}
                      >
                        {a.paused ? <Play className="h-3 w-3" /> : <Pause className="h-3 w-3" />}
                        <span>{a.paused ? '恢复' : '暂停'}</span>
                      </TactileButton>
                      <TactileButton
                        size="sm"
                        variant="ghost"
                        onClick={async () => {
                          if (!requireLive()) return
                          try {
                            await cognitradeApi.deleteAssignment(a.id)
                            onRefresh()
                            toast.info('已移除指派')
                          } catch (err) {
                            toast.error('移除失败', { description: err instanceof Error ? err.message : '' })
                          }
                        }}
                      >
                        <Trash2 className="h-3.5 w-3.5 text-[var(--error)]" />
                      </TactileButton>
                    </div>
                  </div>
                ))}
              </div>
            </div>
          </div>
        )}

        {/* SUBTAB 3: REPORTS & SIGNALS */}
        {subTab === 'reports' && (
          <div className="grid grid-cols-1 gap-4 lg:grid-cols-2 text-xs">
            <div className="space-y-3 rounded-xl border border-[var(--border)] p-3.5">
              <div className="font-semibold text-[var(--fg)]">日报任务与历史回补 (/report-jobs & backfills)</div>
              <div className="grid grid-cols-1 gap-2 sm:grid-cols-3">
                <CustomSelect
                  id="rep-assign-select"
                  ariaLabel="日报指派"
                  value={repAssignId}
                  onChange={setRepAssignId}
                  options={
                    assignments.length > 0
                      ? assignments.map((a) => ({ value: a.id, label: `${a.mode === 'single_stock' ? '股票' : '基金'} ${a.fund_code}`, sublabel: a.id.slice(0, 8) }))
                      : [{ value: repAssignId, label: '020464 指派' }]
                  }
                />
                <input
                  type="date"
                  value={repStart}
                  onChange={(e) => setRepStart(e.target.value)}
                  className="rounded-xl border border-[var(--card-border)] bg-[var(--surface)] px-2.5 py-2 text-xs text-[var(--fg)] tabular-mono outline-none"
                />
                <input
                  type="date"
                  value={repEnd}
                  onChange={(e) => setRepEnd(e.target.value)}
                  className="rounded-xl border border-[var(--card-border)] bg-[var(--surface)] px-2.5 py-2 text-xs text-[var(--fg)] tabular-mono outline-none"
                />
              </div>
              <div className="flex flex-wrap gap-2">
                <TactileButton
                  size="sm"
                  variant="secondary"
                  onClick={async () => {
                    if (!requireLive()) return
                    try {
                      const est = await cognitradeApi.estimateReportBackfill({
                        assignment_id: repAssignId,
                        start_date: repStart,
                        end_date: repEnd,
                      })
                      toast.info('回补预估结果', { description: JSON.stringify(est).slice(0, 120) })
                    } catch (err) {
                      toast.error('预估失败', { description: err instanceof Error ? err.message : '' })
                    }
                  }}
                >
                  预估区间工作量
                </TactileButton>
                <TactileButton
                  size="sm"
                  variant="primary"
                  onClick={async () => {
                    if (!requireLive()) return
                    try {
                      await cognitradeApi.createReportBackfill({
                        assignment_id: repAssignId,
                        start_date: repStart,
                        end_date: repEnd,
                      })
                      onRefresh()
                      toast.success('已创建日报回补任务')
                    } catch (err) {
                      toast.error('创建失败', { description: err instanceof Error ? err.message : '' })
                    }
                  }}
                >
                  发起日报 / 回补任务
                </TactileButton>
              </div>

              <div className="space-y-2">
                {reportJobs.slice(0, 5).map((j) => (
                  <div key={j.id} className="flex flex-wrap items-center justify-between gap-2 rounded-lg border border-[var(--border)] bg-[var(--surface)] px-3 py-2">
                    <div>
                      <span className="font-semibold text-[var(--fg)] tabular-mono">{j.job_type}</span>
                      <span className="ml-2 text-[var(--muted)]">{j.status}</span>
                    </div>
                    <div className="flex gap-1">
                      <TactileButton
                        size="sm"
                        variant="secondary"
                        onClick={async () => {
                          if (!requireLive()) return
                          try {
                            await cognitradeApi.retryReportJob(j.id)
                            onRefresh()
                            toast.success('已重试日报任务')
                          } catch (err) {
                            toast.error('重试失败', { description: err instanceof Error ? err.message : '' })
                          }
                        }}
                      >
                        重试
                      </TactileButton>
                      <TactileButton
                        size="sm"
                        variant="ghost"
                        onClick={async () => {
                          if (!requireLive()) return
                          try {
                            const plan = await cognitradeApi.getReportRepairPlan(j.id)
                            toast.info('Repair Plan', { description: JSON.stringify(plan).slice(0, 120) })
                          } catch (err) {
                            toast.error('获取失败', { description: err instanceof Error ? err.message : '' })
                          }
                        }}
                      >
                        <Wrench className="h-3.5 w-3.5" />
                      </TactileButton>
                    </div>
                  </div>
                ))}
              </div>
            </div>

            <div className="space-y-3 rounded-xl border border-[var(--border)] p-3.5">
              <div className="font-semibold text-[var(--fg)]">信号预览与重算 (/signal-previews & recompute)</div>
              <div>
                <label className="mb-1 block text-[var(--muted)]">目标日报集 (Daily Report Set)</label>
                <CustomSelect
                  id="rep-set-select"
                  ariaLabel="目标日报集"
                  value={repSetId}
                  onChange={setRepSetId}
                  className="w-full"
                  options={
                    dailyReportSets.length > 0
                      ? dailyReportSets.map((rs) => ({
                          value: rs.id,
                          label: `${rs.fund_code} (${rs.as_of_date})`,
                          badge: `r${rs.revision}`,
                        }))
                      : [{ value: repSetId, label: '020464 (2026-09-30)', badge: 'r2' }]
                  }
                />
              </div>
              <div className="flex flex-wrap gap-2">
                <TactileButton
                  size="sm"
                  variant="secondary"
                  onClick={async () => {
                    if (!requireLive()) return
                    try {
                      const prev = await cognitradeApi.previewSignal({
                        assignment_id: repAssignId,
                        report_set_id: repSetId,
                      })
                      setSignalPreviewText(JSON.stringify(prev, null, 2))
                      toast.success('信号预览已生成')
                    } catch (err) {
                      toast.error('预览失败', { description: err instanceof Error ? err.message : '' })
                    }
                  }}
                >
                  <Sparkles className="h-3.5 w-3.5" />
                  <span>信号预览 Preview</span>
                </TactileButton>
                <TactileButton
                  size="sm"
                  variant="primary"
                  onClick={async () => {
                    if (!requireLive()) return
                    try {
                      await cognitradeApi.recomputeTradeSignals({
                        assignment_id: repAssignId,
                        report_set_id: repSetId,
                      })
                      onRefresh()
                      toast.success('已重算交易信号并入库')
                    } catch (err) {
                      toast.error('重算失败', { description: err instanceof Error ? err.message : '' })
                    }
                  }}
                >
                  <RefreshCw className="h-3.5 w-3.5" />
                  <span>重算并更新信号</span>
                </TactileButton>
              </div>
              {signalPreviewText && (
                <pre className="max-h-48 overflow-auto rounded-lg border border-[var(--border)] bg-[var(--surface)] p-2.5 text-xs text-[var(--fg)] tabular-mono">
                  {signalPreviewText}
                </pre>
              )}
            </div>
          </div>
        )}

        {/* SUBTAB 4: VERIFICATIONS & PROMOTE */}
        {subTab === 'governance' && (
          <div className="grid grid-cols-1 gap-4 lg:grid-cols-2 text-xs">
            <div className="space-y-3 rounded-xl border border-[var(--border)] p-3.5">
              <div className="font-semibold text-[var(--fg)]">门禁核验记录 (/strategy-verifications)</div>
              <div className="grid grid-cols-1 gap-2 sm:grid-cols-2">
                <CustomSelect
                  id="ver-bt-select"
                  ariaLabel="核验回测记录"
                  value={verBacktestId}
                  onChange={setVerBacktestId}
                  options={
                    backtests.length > 0
                      ? backtests.map((b) => ({
                          value: b.id,
                          label: `${b.fund_code} ${b.start_date}`,
                          badge: b.status,
                        }))
                      : [{ value: verBacktestId, label: '020464 回测样本', badge: 'completed' }]
                  }
                />
                <TactileButton
                  size="sm"
                  variant="primary"
                  onClick={async () => {
                    if (!requireLive()) return
                    try {
                      await cognitradeApi.createVerification({
                        strategy_version_id: btVersionId,
                        backtest_run_id: verBacktestId,
                      })
                      onRefresh()
                      toast.success('门禁核验记录已生成')
                    } catch (err) {
                      toast.error('生成核验失败', { description: err instanceof Error ? err.message : '' })
                    }
                  }}
                >
                  + 创建门禁核验
                </TactileButton>
              </div>

              <div className="space-y-2">
                {verifications.length > 0 ? (
                  verifications.map((v) => (
                    <div
                      key={v.id}
                      className="flex items-center justify-between gap-2 rounded-lg border border-[var(--border)] bg-[var(--surface)] px-3 py-2"
                    >
                      <div>
                        <div className="font-semibold text-[var(--fg)] tabular-mono">Ver {v.id.slice(0, 10)}</div>
                        <div className="text-[var(--muted)]">{v.status}</div>
                      </div>
                      <TactileButton
                        size="sm"
                        variant="primary"
                        onClick={async () => {
                          if (!requireLive()) return
                          try {
                            await cognitradeApi.confirmVerification(v.id)
                            onRefresh()
                            toast.success('已人工确认通过上线门禁')
                          } catch (err) {
                            toast.error('确认失败', { description: err instanceof Error ? err.message : '' })
                          }
                        }}
                      >
                        <CheckCircle2 className="h-3.5 w-3.5" />
                        <span>人工确认门禁</span>
                      </TactileButton>
                    </div>
                  ))
                ) : (
                  <div className="rounded-lg border border-dashed border-[var(--border)] p-4 text-center text-[var(--muted)]">
                    暂无门禁核验记录，选中已完成的回测后点击「+ 创建门禁核验」。
                  </div>
                )}
              </div>
            </div>

            <div className="space-y-3 rounded-xl border border-[var(--border)] p-3.5">
              <div className="font-semibold text-[var(--fg)]">上线绑定至 Paper 账户 (/promote & bindings)</div>
              <div className="grid grid-cols-1 gap-2 sm:grid-cols-2">
                <CustomSelect
                  id="promote-strategy-select"
                  ariaLabel="晋升策略"
                  value={promoteStrategyId}
                  onChange={setPromoteStrategyId}
                  options={
                    publishedStrategies.length > 0
                      ? publishedStrategies.map((s) => ({ value: s.id, label: s.name }))
                      : [{ value: promoteStrategyId, label: 'UZI 复合策略' }]
                  }
                />
                <input
                  type="text"
                  value={promoteFund}
                  onChange={(e) => setPromoteFund(e.target.value)}
                  placeholder={btMode === 'single_stock' ? '688256.SH' : '绑定基金代码'}
                  className="rounded-xl border border-[var(--card-border)] bg-[var(--surface)] px-3 py-2 text-xs text-[var(--fg)] tabular-mono outline-none"
                />
              </div>
              <TactileButton
                size="sm"
                variant="primary"
                onClick={async () => {
                  if (!requireLive()) return
                  const st = strategies.find((s) => s.id === promoteStrategyId)
                  const verId = st?.latest_version?.id || btVersionId
                  try {
                    await cognitradeApi.promoteStrategyVersion(promoteStrategyId, verId, {
                      fund_code: promoteFund.trim(),
                      mode: btMode,
                    })
                    onRefresh()
                    toast.success(`策略版本已上线绑定至 Paper 账户 (${promoteFund.trim()})`)
                  } catch (err) {
                    toast.error('上线绑定失败', { description: err instanceof Error ? err.message : '' })
                  }
                }}
              >
                <Rocket className="h-3.5 w-3.5" />
                <span>上线绑定 Paper 账户</span>
              </TactileButton>

              <div className="space-y-1.5 pt-1">
                {paperBindings.length > 0 ? (
                  paperBindings.map((b) => (
                    <div key={b.id} className="flex items-center justify-between rounded-lg border border-[var(--border)] bg-[var(--surface)] px-3 py-2">
                      <span className="font-semibold text-[var(--fg)] tabular-mono">
                        {b.fund_code} · {b.account_id}
                      </span>
                      <span className="text-[var(--success)]">{b.status}</span>
                    </div>
                  ))
                ) : (
                  <div className="text-[var(--muted)]">暂无生效的 Paper 策略绑定，通过门禁确认后可在此一键绑定。</div>
                )}
              </div>
            </div>
          </div>
        )}
      </StaggerItem>
    </StaggerGroup>
  )
}
