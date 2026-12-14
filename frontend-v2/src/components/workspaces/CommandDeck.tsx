import { useState } from 'react'
import {
  Activity,
  ArrowDown,
  ArrowUp,
  ArrowUpDown,
  FilePlus2,
  Microscope,
  Plus,
  RefreshCw,
  ShieldCheck,
} from 'lucide-react'
import { toast } from 'sonner'
import { NAV_TIMEFRAME_DATA } from '../../data/seedData'
import type { HoldingItem, NavTimeframe, RunRecord, WorkspaceId } from '../../types/quant'
import { NavCompareChart } from '../charts/NavCompareChart'
import { FlowConnector, StaggerGroup, StaggerItem } from '../motion/MotionPrimitives'
import { RollingNumber } from '../motion/RollingNumber'
import { SegmentedTabs } from '../motion/SegmentedTabs'
import { SpotlightCard } from '../motion/SpotlightCard'
import { TactileButton, type ButtonMorphState } from '../motion/TactileButton'

interface CommandDeckProps {
  holdings: HoldingItem[]
  selectedCode: string
  onSelectCode: (code: string) => void
  onOpenDraft: (code: string) => void
  onOpenNewTask: () => void
  onOpenInspector: () => void
  onSwitchWorkspace: (ws: WorkspaceId) => void
  onRefreshPulse: () => Promise<void> | void
  equity: number
  cash: number
  theme: 'dark' | 'light'
  latestRun?: RunRecord
  connectionMode: 'live' | 'snapshot'
}

const TIMEFRAME_OPTIONS = [
  { value: '1M' as const, label: '1M' },
  { value: '3M' as const, label: '3M' },
  { value: '6M' as const, label: '6M' },
  { value: 'YTD' as const, label: 'YTD' },
]

type HoldingSortKey = 'weight' | 'price' | 'uziScore'

export function CommandDeck({
  holdings,
  selectedCode,
  onSelectCode,
  onOpenDraft,
  onOpenNewTask,
  onOpenInspector,
  onSwitchWorkspace,
  onRefreshPulse,
  equity,
  cash,
  theme,
  latestRun,
  connectionMode,
}: CommandDeckProps) {
  const [timeframe, setTimeframe] = useState<NavTimeframe>('1M')
  const [pulseState, setPulseState] = useState<ButtonMorphState>('idle')
  const [sortKey, setSortKey] = useState<HoldingSortKey | null>(null)
  const [sortDir, setSortDir] = useState<'desc' | 'asc'>('desc')

  const toggleSort = (key: HoldingSortKey) => {
    if (sortKey === key) {
      setSortDir((prev) => (prev === 'desc' ? 'asc' : 'desc'))
    } else {
      setSortKey(key)
      setSortDir('desc')
    }
  }

  const sortedHoldings = sortKey
    ? [...holdings].sort((a, b) => (sortDir === 'desc' ? b[sortKey] - a[sortKey] : a[sortKey] - b[sortKey]))
    : holdings

  const totalWeight = holdings.reduce((acc, h) => acc + h.weight, 0)
  const maxWeight = Math.max(1, ...holdings.map((h) => h.weight))
  const gapHoldingCount = holdings.filter((h) => h.auditLevel !== 'ok').length

  const avgUzi =
    holdings.reduce((acc, h) => acc + h.uziScore * h.weight, 0) /
    Math.max(1, totalWeight)

  const handlePulse = async () => {
    if (pulseState !== 'idle') return
    setPulseState('loading')
    try {
      await onRefreshPulse()
      setPulseState('success')
      toast.success(connectionMode === 'live' ? '实盘行情报价已同步' : '盘口行情已刷新', {
        description:
          connectionMode === 'live'
            ? '已请求 /api/v2/finance/quotes 更新标的报价'
            : '前五大映射标的最新报价与组合权益已同步更新',
      })
      window.setTimeout(() => setPulseState('idle'), 900)
    } catch {
      setPulseState('idle')
    }
  }

  return (
    <StaggerGroup className="space-y-5">
      {/* Header */}
      <StaggerItem className="flex flex-col justify-between gap-3 sm:flex-row sm:items-center">
        <div>
          <div className="flex flex-wrap items-center gap-2">
            <h1 className="text-lg font-bold tracking-tight text-[var(--fg)] sm:text-xl">
              01 · AI 闭环量化指挥舱
            </h1>
            <span className="rounded-full border border-[color-mix(in_srgb,var(--success)_30%,transparent)] bg-[color-mix(in_srgb,var(--success)_14%,transparent)] px-2.5 py-0.5 text-xs font-medium text-[var(--success)] tabular-mono">
              {connectionMode === 'live' ? 'Live Telemetry' : '五段式闭环就绪'}
            </span>
          </div>
          <p className="mt-0.5 text-xs text-[var(--muted)]">
            基金 020464 核心映射持仓 · PIT 2026-11-29 切片 · 「AI 信号 → 草稿委托 → 人工风控复核 → VeighNa 撮合」
          </p>
        </div>

        <div className="flex flex-wrap items-center gap-2">
          <TactileButton variant="secondary" onClick={onOpenNewTask}>
            <Plus className="h-3.5 w-3.5" />
            <span>新建任意标的/基金任务</span>
          </TactileButton>
          <TactileButton
            variant="secondary"
            morphState={pulseState}
            loadingLabel="拉取盘口..."
            successLabel="盘口已刷新"
            onClick={handlePulse}
          >
            <RefreshCw className="h-3.5 w-3.5" />
            <span>刷新盘口脉冲</span>
          </TactileButton>
          <TactileButton variant="primary" onClick={() => onOpenDraft(selectedCode)}>
            <FilePlus2 className="h-3.5 w-3.5" />
            <span>生成草稿单</span>
          </TactileButton>
        </div>
      </StaggerItem>

      {/* 5-Stage Pipeline Strip */}
      <StaggerItem>
        <SpotlightCard beam className="p-4">
          <div className="mb-3 flex flex-wrap items-center justify-between gap-2">
            <span className="text-xs font-semibold text-[var(--fg)]">
              闭环流水线状态 · Run {latestRun?.run_id ? latestRun.run_id.slice(0, 10) : '01M9J1FHYW'}
            </span>
            <div className="flex items-center gap-2">
              <span className="text-xs text-[var(--muted)] tabular-mono">
                {latestRun?.status ? `Status: ${latestRun.status}` : 'Gate: Ready for Human Review'}
              </span>
              <TactileButton size="sm" variant="secondary" onClick={onOpenInspector}>
                <Activity className="h-3.5 w-3.5 text-[var(--primary)]" />
                <span>实时流 & 报告</span>
              </TactileButton>
            </div>
          </div>

          <div className="flex flex-col items-stretch gap-2 md:flex-row md:items-center">
            <button
              type="button"
              onClick={() => onSwitchWorkspace('pit')}
              className="linear-surface flex-1 cursor-pointer rounded-xl p-2.5 text-left transition-colors hover:border-[color-mix(in_srgb,var(--primary)_40%,var(--card-border))]"
            >
              <div className="flex items-center justify-between text-xs">
                <span className="tabular-mono text-[var(--muted)]">S1</span>
                <span className="font-medium text-[var(--success)]">完成</span>
              </div>
              <div className="mt-1 text-xs font-semibold text-[var(--fg)]">PIT 快照</div>
              <div className="text-xs text-[var(--muted)] tabular-mono">2026-11-29</div>
            </button>

            <FlowConnector colorVar="var(--primary)" />

            <button
              type="button"
              onClick={() => onSwitchWorkspace('research')}
              className="linear-surface flex-1 cursor-pointer rounded-xl p-2.5 text-left transition-colors hover:border-[color-mix(in_srgb,var(--primary)_40%,var(--card-border))]"
            >
              <div className="flex items-center justify-between text-xs">
                <span className="tabular-mono text-[var(--muted)]">S2</span>
                <span className="font-medium text-[var(--success)]">{holdings.length} 标的</span>
              </div>
              <div className="mt-1 text-xs font-semibold text-[var(--fg)]">UZI 22+6+12</div>
              <div className="text-xs text-[var(--muted)] tabular-mono">371K~423K字</div>
            </button>

            <FlowConnector colorVar="var(--primary)" />

            <button
              type="button"
              onClick={() => onSwitchWorkspace('alpha')}
              className="linear-surface flex-1 cursor-pointer rounded-xl p-2.5 text-left transition-colors hover:border-[color-mix(in_srgb,var(--primary)_40%,var(--card-border))]"
            >
              <div className="flex items-center justify-between text-xs">
                <span className="tabular-mono text-[var(--muted)]">S3</span>
                <span className="font-medium text-[var(--primary)]">v2.4</span>
              </div>
              <div className="mt-1 text-xs font-semibold text-[var(--fg)]">Alpha 因子</div>
              <div className="text-xs text-[var(--muted)] tabular-mono">Sharpe 1.94</div>
            </button>

            <FlowConnector colorVar="var(--chart-2)" />

            <button
              type="button"
              onClick={() => onOpenDraft(selectedCode)}
              className="linear-surface relative flex-1 cursor-pointer overflow-hidden rounded-xl !border-[color-mix(in_srgb,var(--warning)_45%,var(--card-border))] p-2.5 text-left"
            >
              <div className="border-beam-ring" aria-hidden="true" />
              <div className="relative z-10">
                <div className="flex items-center justify-between text-xs">
                  <span className="tabular-mono text-[var(--primary)]">S4</span>
                  <span className="font-medium text-[var(--warning)]">待人工复核</span>
                </div>
                <div className="mt-1 text-xs font-semibold text-[var(--fg)]">草稿委托生成</div>
                <div className="text-xs text-[var(--muted)] tabular-mono">3 项风控门禁</div>
              </div>
            </button>

            <FlowConnector colorVar="var(--success)" />

            <button
              type="button"
              onClick={() => onSwitchWorkspace('paper')}
              className="linear-surface flex-1 cursor-pointer rounded-xl p-2.5 text-left transition-colors hover:border-[color-mix(in_srgb,var(--primary)_40%,var(--card-border))]"
            >
              <div className="flex items-center justify-between text-xs">
                <span className="tabular-mono text-[var(--muted)]">S5</span>
                <span className="font-medium text-[var(--muted)]">已就绪</span>
              </div>
              <div className="mt-1 text-xs font-semibold text-[var(--fg)]">VeighNa 撮合</div>
              <div className="text-xs text-[var(--muted)] tabular-mono">T+1 仿真</div>
            </button>
          </div>
        </SpotlightCard>
      </StaggerItem>

      {/* 4 KPI Rolling Cards */}
      <StaggerItem className="grid grid-cols-1 gap-4 sm:grid-cols-2 xl:grid-cols-4">
        <SpotlightCard className="p-4">
          <div className="flex items-center justify-between text-xs">
            <span className="text-[var(--muted)]">仿真账户总权益 (CNY)</span>
            <span className="rounded bg-[color-mix(in_srgb,var(--success)_14%,transparent)] px-2 py-0.5 font-medium text-[var(--success)] tabular-mono">
              +18.42%
            </span>
          </div>
          <div className="mt-2 text-2xl font-bold text-[var(--fg)]">
            <RollingNumber value={equity} prefix="¥" decimals={0} flashOnChange />
          </div>
          <div className="mt-1 text-xs text-[var(--muted)]">
            可用现金 <RollingNumber value={cash} prefix="¥" decimals={0} flashOnChange className="text-[var(--fg)]" />
          </div>
        </SpotlightCard>

        <SpotlightCard className="p-4">
          <div className="flex items-center justify-between text-xs">
            <span className="text-[var(--muted)]">组合 UZI 加权分</span>
            <span className="rounded bg-[color-mix(in_srgb,var(--primary)_14%,transparent)] px-2 py-0.5 font-medium text-[var(--primary)] tabular-mono">
              22维+12人
            </span>
          </div>
          <div className="mt-2 text-2xl font-bold text-[var(--fg)]">
            <RollingNumber value={avgUzi} decimals={1} />
          </div>
          <div className="mt-1 text-xs text-[var(--muted)]">
            1 项 <span className="text-[var(--warning)] font-medium">Critical</span> · 1 项{' '}
            <span className="text-[var(--warning)] font-medium">source_gap</span>
          </div>
        </SpotlightCard>

        <SpotlightCard className="p-4">
          <div className="flex items-center justify-between text-xs">
            <span className="text-[var(--muted)]">Alpha v2.4 验证夏普</span>
            <span className="rounded bg-[color-mix(in_srgb,var(--success)_14%,transparent)] px-2 py-0.5 font-medium text-[var(--success)]">
              通过门禁
            </span>
          </div>
          <div className="mt-2 text-2xl font-bold text-[var(--fg)]">
            <RollingNumber value={1.94} decimals={2} />
          </div>
          <div className="mt-1 text-xs text-[var(--muted)]">
            最大回撤 <span className="text-[var(--error)] tabular-mono">-7.85%</span> · IC 0.086
          </div>
        </SpotlightCard>

        <SpotlightCard className="p-4">
          <div className="flex items-center justify-between text-xs">
            <span className="text-[var(--muted)]">待人工确认信号</span>
            <span className="rounded bg-[color-mix(in_srgb,var(--warning)_14%,transparent)] px-2 py-0.5 font-medium text-[var(--warning)]">
              风控拦截保护
            </span>
          </div>
          <div className="mt-2 text-2xl font-bold text-[var(--fg)]">
            <RollingNumber value={3} suffix=" 笔" decimals={0} />
          </div>
          <div className="mt-1 text-xs text-[var(--muted)]">含 2 笔买入建议 · 1 笔减仓观察</div>
        </SpotlightCard>
      </StaggerItem>

      {/* Main Chart + ExecutionGraph DAG */}
      <StaggerItem className="grid grid-cols-1 gap-4 xl:grid-cols-3">
        <SpotlightCard className="xl:col-span-2" contentClassName="flex flex-col gap-3 p-4">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <div>
              <h2 className="text-sm font-semibold text-[var(--fg)]">组合净值 vs 中证全指半导体基准</h2>
              <p className="text-xs text-[var(--muted)]">TradingView Lightweight Charts · 十字准星悬停对比每日超额收益</p>
            </div>
            <SegmentedTabs
              id="nav-tf"
              options={TIMEFRAME_OPTIONS}
              value={timeframe}
              onChange={setTimeframe}
              ariaLabel="净值时间区间"
            />
          </div>

          <NavCompareChart timeframe={timeframe} theme={theme} />

          <div className="flex flex-wrap items-center justify-between gap-2 border-t border-[var(--border)] pt-2 text-xs text-[var(--muted)]">
            <div className="flex items-center gap-4">
              <span className="inline-flex items-center gap-1.5">
                <span className="h-2.5 w-2.5 rounded-sm bg-[var(--primary)]" />
                <span>Cognitrade 闭环组合</span>
              </span>
              <span className="inline-flex items-center gap-1.5">
                <span className="h-2.5 w-2.5 rounded-sm bg-[var(--muted)]" />
                <span>基准 (020464 跟踪指数)</span>
              </span>
            </div>
            <span className="font-medium text-[var(--success)] tabular-mono">
              {NAV_TIMEFRAME_DATA[timeframe].excessLabel}
            </span>
          </div>
        </SpotlightCard>

        <SpotlightCard contentClassName="flex flex-col justify-between gap-3 p-4">
          <div className="flex items-center justify-between">
            <div>
              <h2 className="text-sm font-semibold text-[var(--fg)]">ExecutionGraph 实时拓扑</h2>
              <p className="text-xs text-[var(--muted)]">点击节点直达工作台或打开风控复核抽屉</p>
            </div>
            <span className="rounded bg-[color-mix(in_srgb,var(--primary)_14%,transparent)] px-2 py-0.5 text-xs font-medium text-[var(--primary)] tabular-mono">
              DAG
            </span>
          </div>

          <svg viewBox="0 0 320 228" className="h-56 w-full">
            <path d="M 85 40 C 160 40, 160 72, 235 72" fill="none" stroke="var(--primary)" strokeWidth="2" className="flow-dash" />
            <path d="M 235 72 C 160 72, 160 142, 85 142" fill="none" stroke="var(--chart-2)" strokeWidth="2" className="flow-dash" />
            <path d="M 85 142 C 160 142, 160 190, 235 190" fill="none" stroke="var(--success)" strokeWidth="2" className="flow-dash" />

            <g className="cursor-pointer" onClick={() => onSwitchWorkspace('pit')}>
              <rect x="8" y="16" width="132" height="46" rx="10" fill="var(--surface)" stroke="var(--success)" strokeWidth="1.5" />
              <text x="18" y="35" fill="var(--fg)" fontSize="12" fontWeight="600">1. PIT Snapshot</text>
              <text x="18" y="52" fill="var(--muted)" fontSize="12">2026-11-29 EOD</text>
            </g>

            <g className="cursor-pointer" onClick={() => onSwitchWorkspace('research')}>
              <rect x="176" y="48" width="136" height="46" rx="10" fill="var(--surface)" stroke="var(--primary)" strokeWidth="1.5" />
              <text x="186" y="67" fill="var(--fg)" fontSize="12" fontWeight="600">2. UZI 22+6+12</text>
              <text x="186" y="84" fill="var(--muted)" fontSize="12">5 标的全量完成</text>
            </g>

            <g className="cursor-pointer" onClick={() => onSwitchWorkspace('alpha')}>
              <rect x="8" y="118" width="132" height="46" rx="10" fill="var(--surface)" stroke="var(--chart-2)" strokeWidth="1.5" />
              <text x="18" y="137" fill="var(--fg)" fontSize="12" fontWeight="600">3. Alpha v2.4</text>
              <text x="18" y="154" fill="var(--muted)" fontSize="12">Signal Gate Pass</text>
            </g>

            <g className="cursor-pointer" onClick={() => onOpenDraft(selectedCode)}>
              <rect x="166" y="166" width="146" height="48" rx="10" fill="var(--surface)" stroke="var(--warning)" strokeWidth="2" />
              <text x="176" y="185" fill="var(--fg)" fontSize="12" fontWeight="600">4. 草稿人工复核</text>
              <text x="176" y="202" fill="var(--warning)" fontSize="12">待确认 → VeighNa</text>
            </g>
          </svg>

          <div className="flex items-center justify-between rounded-xl border border-[var(--border)] bg-[color-mix(in_srgb,var(--fg)_4%,transparent)] px-3 py-2 text-xs">
            <span className="text-[var(--muted)]">严禁 AI 绕过人工直接撮合</span>
            <span className="font-medium text-[var(--primary)] tabular-mono">Human Gate</span>
          </div>
        </SpotlightCard>
      </StaggerItem>

      {/* Holdings Matrix + Signal Previews */}
      <StaggerItem className="grid grid-cols-1 gap-4 xl:grid-cols-3">
        <div className="linear-surface space-y-3 rounded-2xl p-4 xl:col-span-2">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <div>
              <div className="flex items-center gap-2">
                <h2 className="text-sm font-semibold text-[var(--fg)]">020464 核心映射持仓矩阵</h2>
                <span className="rounded-md bg-[color-mix(in_srgb,var(--fg)_6%,transparent)] px-1.5 py-0.5 text-[11px] text-[var(--muted)] tabular-mono">
                  {holdings.length} 只样本
                </span>
              </div>
              <p className="mt-0.5 text-xs text-[var(--muted)]">
                选中标的联动左侧聚焦卡与投研台；点击列头排序或一键进入草稿复核
              </p>
            </div>
            <div className="flex flex-wrap items-center gap-1.5">
              <span className="rounded-md border border-[var(--border)] bg-[color-mix(in_srgb,var(--fg)_4%,transparent)] px-2 py-0.5 text-xs text-[var(--muted)] tabular-mono">
                合计权重 {totalWeight.toFixed(2)}%
              </span>
              <span
                title={gapHoldingCount > 0 ? `样本中 ${gapHoldingCount} 只存在局部数据源缺口，提交委托前需人工确认` : '全部样本通过 PIT 验证'}
                className="inline-flex items-center gap-1 rounded-md border border-[var(--border)] bg-[color-mix(in_srgb,var(--fg)_5%,transparent)] px-2 py-0.5 text-xs text-[var(--muted)] tabular-mono"
              >
                <ShieldCheck className="h-3.5 w-3.5 text-[var(--success)]" />
                <span>Manifest Verified</span>
              </span>
            </div>
          </div>

          <div className="overflow-x-auto rounded-xl border border-[var(--border)] bg-[color-mix(in_srgb,var(--fg)_1.5%,transparent)]">
            <table className="w-full min-w-[760px] border-collapse text-left">
              <thead>
                <tr className="border-b border-[var(--border)] bg-[color-mix(in_srgb,var(--fg)_3.5%,transparent)] text-[11px] tracking-wide text-[var(--muted)]">
                  <th className="py-2.5 pl-4 pr-3 font-medium">证券代码 / 名称</th>
                  <th className="px-3 py-2.5 text-right font-medium">
                    <button
                      type="button"
                      onClick={() => toggleSort('weight')}
                      className="inline-flex cursor-pointer items-center justify-end gap-1 text-inherit transition-colors hover:text-[var(--fg)]"
                    >
                      <span>权重</span>
                      {sortKey === 'weight' ? (
                        sortDir === 'desc' ? <ArrowDown className="h-3 w-3 text-[var(--primary)]" /> : <ArrowUp className="h-3 w-3 text-[var(--primary)]" />
                      ) : (
                        <ArrowUpDown className="h-3 w-3 opacity-50" />
                      )}
                    </button>
                  </th>
                  <th className="px-3 py-2.5 text-right font-medium">
                    <button
                      type="button"
                      onClick={() => toggleSort('price')}
                      className="inline-flex cursor-pointer items-center justify-end gap-1 text-inherit transition-colors hover:text-[var(--fg)]"
                    >
                      <span>最新价 / 涨跌</span>
                      {sortKey === 'price' ? (
                        sortDir === 'desc' ? <ArrowDown className="h-3 w-3 text-[var(--primary)]" /> : <ArrowUp className="h-3 w-3 text-[var(--primary)]" />
                      ) : (
                        <ArrowUpDown className="h-3 w-3 opacity-50" />
                      )}
                    </button>
                  </th>
                  <th className="px-3 py-2.5 font-medium">
                    <button
                      type="button"
                      onClick={() => toggleSort('uziScore')}
                      className="inline-flex cursor-pointer items-center gap-1 text-inherit transition-colors hover:text-[var(--fg)]"
                    >
                      <span>UZI 评分</span>
                      {sortKey === 'uziScore' ? (
                        sortDir === 'desc' ? <ArrowDown className="h-3 w-3 text-[var(--primary)]" /> : <ArrowUp className="h-3 w-3 text-[var(--primary)]" />
                      ) : (
                        <ArrowUpDown className="h-3 w-3 opacity-50" />
                      )}
                    </button>
                  </th>
                  <th className="px-3 py-2.5 font-medium">买点区间</th>
                  <th className="px-3 py-2.5 font-medium">审计状态</th>
                  <th className="py-2.5 pl-3 pr-4 text-right font-medium">人工闭环操作</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-[var(--border)] text-sm">
                {sortedHoldings.map((h) => {
                  const isSel = h.code === selectedCode
                  const isOk = h.auditLevel === 'ok'
                  const up = h.changePct >= 0
                  const [low, , high, cap] = h.buyZone
                  const zoneState =
                    h.price < low
                      ? { label: '低吸区', ok: true }
                      : h.price <= high
                        ? { label: '买点区', ok: true }
                        : h.price <= cap
                          ? { label: '警戒区', ok: false }
                          : { label: '高于区间', ok: false }
                  const uziTextCls =
                    h.uziScore >= 60
                      ? 'text-[var(--success)]'
                      : h.uziScore >= 45
                        ? 'text-[var(--primary)]'
                        : 'text-[var(--warning)]'
                  const uziBarCls =
                    h.uziScore >= 60
                      ? 'bg-[var(--success)]'
                      : h.uziScore >= 45
                        ? 'bg-[var(--primary)]'
                        : 'bg-[var(--warning)]'
                  const auditTitle =
                    h.sourceGaps.length > 0 ? `缺口维度：${h.sourceGaps.join('、')}` : 'PIT 全维审计通过'

                  return (
                    <tr
                      key={h.code}
                      onClick={() => onSelectCode(h.code)}
                      className={`cursor-pointer transition-colors ${
                        isSel
                          ? 'bg-[color-mix(in_srgb,var(--primary)_11%,transparent)]'
                          : 'hover:bg-[color-mix(in_srgb,var(--fg)_3.5%,transparent)]'
                      }`}
                    >
                      <td className="relative py-3 pl-4 pr-3">
                        {isSel && (
                          <span
                            aria-hidden="true"
                            className="absolute inset-y-2 left-1 w-[3px] rounded-full bg-[var(--primary)]"
                          />
                        )}
                        <div className="font-semibold leading-snug text-[var(--fg)]">{h.name}</div>
                        <div className="mt-0.5 text-xs text-[var(--muted)] tabular-mono">{h.code}</div>
                      </td>
                      <td className="px-3 py-3 text-right">
                        <div className="font-medium text-[var(--fg)] tabular-mono">{h.weight.toFixed(2)}%</div>
                        <div className="mt-1.5 ml-auto h-1 w-14 overflow-hidden rounded-full bg-[color-mix(in_srgb,var(--fg)_10%,transparent)]">
                          <div
                            className="h-full rounded-full bg-[color-mix(in_srgb,var(--primary)_68%,transparent)]"
                            style={{ width: `${Math.min(100, (h.weight / maxWeight) * 100)}%` }}
                          />
                        </div>
                      </td>
                      <td className="px-3 py-3 text-right">
                        <div className="font-semibold text-[var(--fg)] tabular-mono">¥{h.price.toFixed(2)}</div>
                        <div
                          className={`mt-0.5 text-xs font-medium tabular-mono ${up ? 'text-[var(--success)]' : 'text-[var(--error)]'}`}
                        >
                          {up ? '+' : ''}
                          {h.changePct.toFixed(2)}%
                        </div>
                      </td>
                      <td className="px-3 py-3">
                        <div className="flex items-baseline gap-1 tabular-mono">
                          <span className={`font-semibold ${uziTextCls}`}>{h.uziScore.toFixed(1)}</span>
                          <span className="text-[11px] text-[var(--muted)]">/100</span>
                        </div>
                        <div className="mt-1.5 h-1.5 w-20 overflow-hidden rounded-full bg-[color-mix(in_srgb,var(--fg)_10%,transparent)]">
                          <div
                            className={`h-full rounded-full ${uziBarCls}`}
                            style={{ width: `${Math.max(4, Math.min(100, h.uziScore))}%` }}
                          />
                        </div>
                      </td>
                      <td className="px-3 py-3">
                        <div className="text-xs font-medium text-[var(--fg)] tabular-mono">
                          ¥{low}~¥{high}
                        </div>
                        <div
                          className={`mt-0.5 text-[11px] font-medium ${zoneState.ok ? 'text-[var(--success)]' : 'text-[var(--warning)]'}`}
                        >
                          {zoneState.label}
                        </div>
                      </td>
                      <td className="px-3 py-3">
                        <span
                          title={auditTitle}
                          className={`inline-flex items-center gap-1.5 whitespace-nowrap rounded-full px-2.5 py-0.5 text-xs tabular-mono ${
                            isOk
                              ? 'border border-[color-mix(in_srgb,var(--success)_28%,transparent)] bg-[color-mix(in_srgb,var(--success)_14%,transparent)] text-[var(--success)]'
                              : 'border border-[color-mix(in_srgb,var(--warning)_32%,transparent)] bg-[color-mix(in_srgb,var(--warning)_14%,transparent)] text-[var(--warning)]'
                          }`}
                        >
                          <span
                            className={`h-1.5 w-1.5 rounded-full ${isOk ? 'bg-[var(--success)]' : 'bg-[var(--warning)]'}`}
                          />
                          <span>{h.auditStatus}</span>
                        </span>
                      </td>
                      <td className="py-3 pl-3 pr-4 text-right">
                        <div className="inline-flex items-center justify-end gap-1.5">
                          <button
                            type="button"
                            aria-label={`查看 ${h.name} 投研详情`}
                            title="进入 03 UZI 投研台"
                            onClick={(e) => {
                              e.stopPropagation()
                              onSelectCode(h.code)
                              onSwitchWorkspace('research')
                            }}
                            className="inline-flex h-7 w-7 cursor-pointer items-center justify-center rounded-lg border border-[var(--border)] bg-[color-mix(in_srgb,var(--fg)_4%,transparent)] text-[var(--muted)] transition-colors hover:border-[color-mix(in_srgb,var(--primary)_40%,var(--border))] hover:text-[var(--primary)]"
                          >
                            <Microscope className="h-3.5 w-3.5" />
                          </button>
                          <TactileButton
                            size="sm"
                            variant={isSel ? 'primary' : 'secondary'}
                            onClick={(e) => {
                              e.stopPropagation()
                              onSelectCode(h.code)
                              onOpenDraft(h.code)
                            }}
                          >
                            生成草稿单
                          </TactileButton>
                        </div>
                      </td>
                    </tr>
                  )
                })}
              </tbody>
            </table>
          </div>
        </div>

        <div className="linear-surface space-y-3 rounded-2xl p-4">
          <div className="flex items-center justify-between">
            <div>
              <h2 className="text-sm font-semibold text-[var(--fg)]">AI Signal Previews</h2>
              <p className="text-xs text-[var(--muted)]">仅输出草稿单，等待风控复核</p>
            </div>
            <span className="rounded border border-[color-mix(in_srgb,var(--warning)_30%,transparent)] bg-[color-mix(in_srgb,var(--warning)_14%,transparent)] px-2 py-0.5 text-xs text-[var(--warning)]">
              Draft Only
            </span>
          </div>

          <div className="space-y-2.5">
            {[holdings[0], holdings[2], holdings[4]].filter(Boolean).map((h) => {
              const isWarn = h.auditLevel !== 'ok'
              return (
                <div
                  key={h.code}
                  className="space-y-2 rounded-xl border border-[var(--border)] bg-[color-mix(in_srgb,var(--fg)_3%,transparent)] p-3"
                >
                  <div className="flex items-center justify-between gap-2">
                    <div className="text-xs">
                      <span className="font-bold text-[var(--fg)] tabular-mono">{h.code}</span>
                      <span className="ml-1 font-semibold text-[var(--fg)]">{h.name}</span>
                    </div>
                    <span
                      className={`rounded px-2 py-0.5 text-xs tabular-mono ${
                        isWarn
                          ? 'bg-[color-mix(in_srgb,var(--warning)_16%,transparent)] text-[var(--warning)]'
                          : 'bg-[color-mix(in_srgb,var(--success)_16%,transparent)] text-[var(--success)]'
                      }`}
                    >
                      {h.side} · {h.suggestedQty}股
                    </span>
                  </div>
                  <div className="text-xs text-[var(--muted)]">{h.signalTag}</div>
                  <div className="flex items-center justify-between pt-1">
                    <span className="text-xs text-[var(--muted)] tabular-mono">
                      Buy Zone ¥{h.buyZone[0]}~¥{h.buyZone[2]}
                    </span>
                    <TactileButton
                      size="sm"
                      variant="primary"
                      onClick={() => {
                        onSelectCode(h.code)
                        onOpenDraft(h.code)
                      }}
                    >
                      复核草稿单
                    </TactileButton>
                  </div>
                </div>
              )
            })}
          </div>
        </div>
      </StaggerItem>
    </StaggerGroup>
  )
}
