import { type Dispatch, type SetStateAction, useEffect } from 'react'
import { CognitradeApiError } from '../../api-client'
import type {
  StrategyDocument,
  StrategyRecord,
  StrategyWorkspaceContext,
} from '../../strategy-contracts'
import { isReportConditionsDocument } from '../../strategy-contracts'

export const LEGACY_POLICY_KEY = 'cognitrade.report-signal-policy.v1'
export const UNSAVED_FORM_KEY = 'cognitrade.strategy-draft.v1'

export type StrategyTab = 'rules' | 'signals' | 'versions' | 'assignments' | 'backtests' | 'governance'
export type StrategyFilter = 'all' | 'template' | 'draft' | 'published' | 'archived'
export type BacktestReportPolicy = 'existing_only' | 'require_complete'
export type BacktestBenchmarkChoice = 'default' | 'hs300' | 'none'

export const DEFAULT_BACKTEST_HISTORY_LIMIT = 3
export const ACTIVE_JOB_STATUSES = new Set(['queued', 'running'])
export const BACKFILL_PENDING_STATUSES = new Set(['queued', 'running', 'paused'])

export function useActiveRecordPolling<T extends { id: string; status: string }>(
  records: T[],
  setRecords: Dispatch<SetStateAction<T[]>>,
  loadRecord: (id: string) => Promise<T>,
  reloadDetail: () => Promise<void>,
): void {
  const activeIds = records
    .filter((record) => ACTIVE_JOB_STATUSES.has(record.status))
    .map((record) => record.id)
    .sort()
    .join(',')

  useEffect(() => {
    if (!activeIds) return undefined
    const ids = activeIds.split(',')
    let polling = false
    let disposed = false

    const poll = async () => {
      if (polling || disposed) return
      polling = true
      try {
        const refreshed = await Promise.all(ids.map(loadRecord))
        if (disposed) return
        const refreshedById = new Map(refreshed.map((record) => [record.id, record]))
        setRecords((current) => current.map((record) => refreshedById.get(record.id) || record))
        if (refreshed.some((record) => !ACTIVE_JOB_STATUSES.has(record.status))) {
          await reloadDetail()
        }
      } catch {
        // Keep the last persisted state during transient transport errors.
      } finally {
        polling = false
      }
    }

    const timer = window.setInterval(() => { void poll() }, 2000)
    return () => {
      disposed = true
      window.clearInterval(timer)
    }
  }, [activeIds, loadRecord, reloadDetail, setRecords])
}

type CachedStrategyDraft = {
  strategy_id?: string
  server_revision?: number
  unsaved_form?: { name: string; document: StrategyDocument }
}

export function readUnsavedForm(strategyId: string, revision: number): CachedStrategyDraft['unsaved_form'] | null {
  try {
    const cached = JSON.parse(localStorage.getItem(UNSAVED_FORM_KEY) || '{}') as CachedStrategyDraft
    return cached.strategy_id === strategyId && cached.server_revision === revision && cached.unsaved_form
      ? cached.unsaved_form
      : null
  } catch {
    return null
  }
}

export function readWorkspaceContext(): StrategyWorkspaceContext {
  const query = new URLSearchParams(window.location.search)
  const tabValue = query.get('tab') || ''
  const modeValue = query.get('mode') || ''
  const validTabs: StrategyTab[] = ['rules', 'signals', 'versions', 'assignments', 'backtests', 'governance']
  return {
    strategyId: query.get('strategy_id') || undefined,
    tab: validTabs.includes(tabValue as StrategyTab) ? tabValue as StrategyTab : undefined,
    fundCode: query.get('fund_code') || '',
    fundName: query.get('fund_name') || undefined,
    sourceRunId: query.get('source_run_id') || undefined,
    sourceArtifactId: query.get('source_artifact_id') || undefined,
    fundBundleId: query.get('fund_bundle_id') || undefined,
    reportSetId: query.get('report_set_id') || undefined,
    strategyVersionId: query.get('strategy_version_id') || undefined,
    assignmentId: query.get('assignment_id') || undefined,
    mode: modeValue === 'fund_only' || modeValue === 'holdings_portfolio' ? modeValue : undefined,
    holdingSymbol: query.get('holding_symbol') || undefined,
  }
}

export function validateDocument(document: StrategyDocument, name: string): string {
  if (!name.trim()) return '策略名称不能为空。'
  if (isReportConditionsDocument(document)) {
    if (document.report_inputs.enabled_backtest_modes.join(',') !== 'holdings_portfolio') return '原生报告条件回放仅支持持仓组合。'
    if (document.report_signal.model !== 'report_conditions_v1') return 'V2 必须使用原生报告条件合同。'
    if (!(document.execution.max_single_stock_pct > 0 && document.execution.max_single_stock_pct <= 100)) return '单票仓位上限必须在 0–100% 之间。'
    return ''
  }
  if (!hasUnitWeight(document.fund_composite)) return '复合模型三组权重之和必须等于 100%。'
  for (const [group, weights] of Object.entries(document.factor_weights)) {
    if (!hasUnitWeight(weights)) return `${group} 因子权重之和必须等于 100%。`
  }
  if (document.signal_thresholds.watch >= document.signal_thresholds.buy) return '观察阈值必须低于买入阈值。'
  if (document.quality_gates.minimum_coverage >= document.quality_gates.normal_coverage) return '最低 coverage 必须低于正常 coverage。'
  if (document.execution.fast_period >= document.execution.slow_period) return '快均线周期必须小于慢均线周期。'

  const otc = document.asset_execution.otc_fund
  const maxPosition = Number(otc.max_position_pct ?? 100)
  const entryTranche = Number(otc.entry_tranche_pct ?? 100)
  const maxTranches = Number(otc.max_entry_tranches ?? 1)
  const minimumInterval = Number(otc.minimum_entry_interval_days ?? 0)
  if (maxPosition <= 0 || maxPosition > 100) return '基金最大仓位必须在 0–100% 之间。'
  if (entryTranche <= 0 || entryTranche > 100) return '单次建仓比例必须在 0–100% 之间。'
  if (!Number.isInteger(maxTranches) || maxTranches < 1) return '最大建仓次数必须是正整数。'
  if (!Number.isInteger(minimumInterval) || minimumInterval < 0) return '建仓间隔估值日必须是非负整数。'
  return ''
}

export function isNativeStrategyVersion(detail: StrategyRecord, versionId?: string): boolean {
  const version = detail.versions?.find((row) => row.id === versionId) || detail.latest_version
  if (version?.schema_version) return version.schema_version === '2'
  if (version?.document) return isReportConditionsDocument(version.document)
  return isReportConditionsDocument(detail.draft?.document)
}

function hasUnitWeight(weights: Record<string, number>): boolean {
  return !(Math.abs(Object.values(weights).reduce((sum, value) => sum + value, 0) - 1) > 0.0001)
}

const FILTER_LABELS: Record<StrategyFilter, string> = {
  all: '全部',
  template: '模板',
  draft: '草稿',
  published: '已发布',
  archived: '已归档',
}

const LIFECYCLE_LABELS: Record<string, string> = {
  draft: '草稿',
  published: '已发布',
  archived: '已归档',
}

const GOVERNANCE_LABELS: Record<string, string> = {
  published: 'Published',
  verified: 'Verified',
  promoted: 'Promoted',
}

const FACTOR_LABELS: Record<string, string> = {
  year_1_return: '近一年收益',
  since_inception_annualized: '成立以来年化',
  benchmark_excess_year_1: '近一年超额',
  max_drawdown: '最大回撤',
  volatility: '波动率',
  fee: '费率',
  return_consistency: '收益一致性',
  uzi_overall_score: 'UZI 总评分',
  count_coverage: '数量覆盖',
  weight_coverage: '权重覆盖',
  disclosure_freshness: '披露新鲜度',
  concentration_risk: '集中风险',
  lookthrough_completeness: '穿透完整度',
  unsupported_weight: '不支持权重',
}

const EVENT_LABELS: Record<string, string> = {
  created: '创建策略',
  draft_saved: '保存草稿',
  published: '发布版本',
  assignment_created: '创建绑定',
  assignment_updated: '更新绑定',
  verification_created: '创建验证',
  verified: '人工确认 Verified',
  promoted: '晋级 Promoted',
  archived: '归档策略',
  restored: '恢复策略',
}

export function filterLabel(value: StrategyFilter): string {
  return FILTER_LABELS[value]
}

export function lifecycleLabel(value: string): string {
  return LIFECYCLE_LABELS[value] || value
}

export function governanceLabel(value: string): string {
  return GOVERNANCE_LABELS[value] || value
}

export function factorLabel(value: string): string {
  return FACTOR_LABELS[value] || value
}

export function eventLabel(value: string): string {
  return EVENT_LABELS[value] || value
}

export function formatDate(value: string): string {
  const parsed = new Date(value)
  return Number.isNaN(parsed.valueOf()) ? value : parsed.toLocaleString('zh-CN', { hour12: false })
}

export function formatPercent(value: unknown): string {
  const number = Number(value)
  return Number.isFinite(number) ? `${(number * 100).toFixed(1)}%` : '—'
}

export function formatScore(value: unknown): string {
  const number = Number(value)
  return Number.isFinite(number) ? number.toFixed(1) : '—'
}

export function today(offsetDays = 0): string {
  const value = new Date()
  value.setDate(value.getDate() + offsetDays)
  return value.toISOString().slice(0, 10)
}

export function errorMessage(value: unknown): string {
  if (value instanceof CognitradeApiError) {
    return `${value.message}${value.requestId ? `（request ${value.requestId}）` : ''}`
  }
  return value instanceof Error ? value.message : String(value || '未知错误')
}
