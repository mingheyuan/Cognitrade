import {
  CognitradeApiError,
  type FundHoldingReportBatch,
  type HoldingReportProfile,
  type RunReportExport,
} from '../../api-client'
import type { RunStepsPayload } from '../../research-contracts'
import { errorMessageWithRequestId, localizeErrorMessage } from '../../utils/error-message'
import { asOptionalNumber, asRecord } from '../../utils/value'

export type RecordValue = Record<string, unknown>
export type TrendRange = '1y' | '3y' | 'all'
export type HoldingRunProgress = {
  currentNodeId: string
  currentObjective: string
  percent: number | null
  settledNodes: number
  totalNodes: number
}

export const RETURN_FIELDS = [
  ['daily', '当日'],
  ['week_1', '近 1 周'],
  ['month_1', '近 1 月'],
  ['month_3', '近 3 月'],
  ['month_6', '近 6 月'],
  ['year_1', '近 1 年'],
  ['year_2', '近 2 年'],
  ['year_3', '近 3 年'],
  ['year_to_date', '今年以来'],
  ['since_inception', '成立以来'],
] as const

export const SCORE_LABELS: Record<string, string> = {
  return_1y: '近一年收益',
  return_3y_annualized: '长期年化收益',
  benchmark_excess_1y: '近一年超额收益',
  max_drawdown: '最大回撤',
  volatility: '年化波动',
  fee: '费率',
  return_consistency: '收益一致性',
}

export const REPORT_PROFILES: Array<{ value: HoldingReportProfile; label: string; detail: string }> = [
  { value: 'lite', label: '速判', detail: '1–2 分钟 · 10 位评委' },
  { value: 'medium', label: '标准', detail: '5–8 分钟 · 51 位评委' },
  { value: 'deep', label: '深度', detail: '15–20 分钟 · 66 位 Agent 角色评审与多空辩论' },
]

export function records(value: unknown): RecordValue[] {
  return Array.isArray(value) ? value.map(asRecord).filter((row) => Object.keys(row).length > 0) : []
}

export function artifactContent(artifacts: Array<Record<string, unknown>>, type: string): RecordValue {
  const artifact = [...artifacts].reverse().find((row) => String(row.artifact_type || '') === type)
  return asRecord(artifact?.content)
}

export function percent(value: unknown, signed = true): string {
  const number = asOptionalNumber(value)
  return number == null ? '—' : `${signed && number > 0 ? '+' : ''}${number.toFixed(2)}%`
}

export function disclosureStatus(value: unknown): string {
  return ({
    available: '已取得',
    unavailable: '未取得',
    not_applicable: '不适用',
  } as Record<string, string>)[String(value || '')] || '状态未知'
}

export function numberText(value: unknown, digits = 2): string {
  const number = asOptionalNumber(value)
  return number == null ? '—' : number.toLocaleString('zh-CN', { maximumFractionDigits: digits })
}

export function qualityLabel(value: unknown): string {
  return ({
    available: '证据完整',
    degraded: '部分证据可用',
    data_gap: '证据不足',
  } as Record<string, string>)[String(value || '')] || '等待证据'
}

export function dateMillis(value: unknown): number {
  const parsed = Date.parse(String(value || ''))
  return Number.isFinite(parsed) ? parsed : 0
}

export function trendRows(rows: RecordValue[], dateKey: string, range: TrendRange): RecordValue[] {
  const sorted = [...rows].sort((left, right) => dateMillis(left[dateKey]) - dateMillis(right[dateKey]))
  if (range === 'all' || !sorted.length) return sorted
  const end = dateMillis(sorted.at(-1)?.[dateKey])
  const days = range === '1y' ? 366 : 1096
  return sorted.filter((row) => dateMillis(row[dateKey]) >= end - days * 86_400_000)
}

export function holdingMutationKey(action: 'cancel' | 'retry' | 'continue' | 'regenerate', batchId: string, symbols: string[] = []): string {
  return `${action}:${batchId}${symbols.length ? `:${symbols.join(',')}` : ''}`
}

export function holdingReportEligibility(candidate: RecordValue, reportHoldings: RecordValue[]): { eligible: boolean; reason: string } {
  const identity = `${String(candidate.fund_name || '')} ${String(candidate.fund_type || '')}`.toLocaleLowerCase('zh-CN')
  if (['债券', '货币', '商品', '黄金'].some((token) => identity.includes(token))) {
    return { eligible: false, reason: '该基金不是股票权益类基金，本功能不会把非股票资产误送入个股研究。' }
  }
  const equityFocused = identity.includes('股票') || identity.includes('equity') || identity.includes('etf') || identity.includes('指数')
  if (!equityFocused) {
    return { eligible: false, reason: '当前基金类型未明确为股票、权益、指数或 ETF，暂不生成持仓股票报告。' }
  }
  if (!reportHoldings.length) {
    return { eligible: false, reason: '本次冻结的基金快照没有可审计的股票持仓；系统不会推断或模拟持仓。' }
  }
  return { eligible: true, reason: '' }
}

export function dateAgeDays(value: string): number | null {
  const timestamp = Date.parse(value)
  if (!Number.isFinite(timestamp)) return null
  return Math.max(0, Math.floor((Date.now() - timestamp) / 86_400_000))
}

function extractDisclosureDate(value: string): string {
  const match = value.match(/(?<!\d)(\d{4})[-/.年](\d{1,2})[-/.月](\d{1,2})(?:日)?(?!\d)/)
  if (match) {
    return `${match[1]}-${String(Number(match[2])).padStart(2, '0')}-${String(Number(match[3])).padStart(2, '0')}`
  }
  const quarter = value.match(/(?<!\d)(\d{4})\s*年?\s*(?:第\s*)?([1-4一二三四])\s*(?:季度|季)/i)
    || value.match(/(?<!\d)(\d{4})\s*年?\s*[Qq]([1-4])(?!\d)/)
  if (!quarter) return ''
  const quarterNumber = ({ 一: 1, 二: 2, 三: 3, 四: 4 } as Record<string, number>)[quarter[2]] || Number(quarter[2])
  const month = quarterNumber * 3
  const lastDay = new Date(Date.UTC(Number(quarter[1]), month, 0)).getUTCDate()
  return `${quarter[1]}-${String(month).padStart(2, '0')}-${String(lastDay).padStart(2, '0')}`
}

export function firstDisclosureDate(...values: unknown[]): string {
  for (const value of values) {
    const parsed = extractDisclosureDate(String(value || ''))
    if (parsed) return parsed
  }
  return ''
}

export function holdingProgressFromSteps(payload: RunStepsPayload): HoldingRunProgress {
  const steps = Array.isArray(payload.steps) ? payload.steps : []
  const terminalStatuses = new Set(['completed', 'failed', 'skipped', 'cancelled'])
  const settledNodes = steps.filter((step) => terminalStatuses.has(String(step.status || ''))).length
  const activeSteps = steps.filter((step) => step.status === 'running')
  const currentStep = activeSteps[0] || steps.find((step) => ['pending', 'waiting'].includes(String(step.status || '')))
  const totalNodes = steps.length
  const nodeProgress = Math.max(0, Math.min(100, Number(currentStep?.progress_percent) || 0))
  const effectiveCompleted = settledNodes + (currentStep?.status === 'running' ? nodeProgress / 100 : 0)
  return {
    currentNodeId: String(currentStep?.node_id || ''),
    currentObjective: String(currentStep?.current_action || currentStep?.objective || '正在推进当前执行节点'),
    percent: totalNodes > 0 ? Math.min(96, Math.round((effectiveCompleted / totalNodes) * 100)) : null,
    settledNodes,
    totalNodes,
  }
}

export function holdingBatchProgress(
  batch: FundHoldingReportBatch,
  progressByRun: Record<string, HoldingRunProgress>,
): number {
  const supported = batch.holdings.filter((item) => item.supported)
  if (!supported.length) return 100
  const terminalStatuses = new Set(['completed', 'completed_partial', 'failed', 'cancelled'])
  const total = supported.reduce((sum, item) => {
    if (terminalStatuses.has(item.status)) return sum + 100
    if (item.status !== 'running' || !item.child_run_id) return sum
    return sum + (progressByRun[item.child_run_id]?.percent || 0)
  }, 0)
  return Math.min(100, Math.round(total / supported.length))
}

export function elapsedText(startedAt: string | null, now: number): string {
  const started = Date.parse(String(startedAt || ''))
  if (!Number.isFinite(started)) return '不到 1 分钟'
  const seconds = Math.max(0, Math.floor((now - started) / 1000))
  if (seconds < 60) return `${seconds} 秒`
  const minutes = Math.floor(seconds / 60)
  if (minutes < 60) return `${minutes} 分钟`
  const hours = Math.floor(minutes / 60)
  return `${hours} 小时 ${minutes % 60} 分钟`
}

export function holdingBatchStatusLabel(value: FundHoldingReportBatch['status']): string {
  return ({
    running: '执行中',
    completed: '全部完成',
    completed_partial: '部分完成',
    failed: '执行失败',
    cancelled: '已取消',
  } as const)[value]
}

export function holdingItemStatusLabel(value: FundHoldingReportBatch['holdings'][number]['status']): string {
  return ({
    queued: '排队中',
    running: '研究中',
    completed: '已完成',
    completed_partial: '部分完成',
    failed: '失败',
    cancelled: '已取消',
    unsupported: '市场不支持',
  } as const)[value]
}

export function reportErrorMessage(error: unknown): string {
  if (error instanceof CognitradeApiError) {
    if (error.code === 'stale_holdings_confirmation_required') return '持仓披露超过 180 天，请确认历史披露风险后再生成。'
    return errorMessageWithRequestId(error.message, error.requestId)
  }
  return localizeErrorMessage(error, '持仓股票报告请求失败，请稍后重试。')
}

export function saveReportExport(exported: RunReportExport): void {
  const url = URL.createObjectURL(exported.blob)
  const anchor = document.createElement('a')
  anchor.href = url
  anchor.download = exported.filename
  anchor.click()
  window.setTimeout(() => URL.revokeObjectURL(url), 1000)
}
