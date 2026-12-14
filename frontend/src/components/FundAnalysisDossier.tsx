import {
  AlertCircle,
  CheckCircle2,
  Database,
  Scale,
  ShieldCheck,
} from 'lucide-react'
import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import {
  CognitradeApiClient,
  type FundHoldingReportBatch,
  type HoldingReportProfile,
  type RunReportExport,
} from '../api-client'
import { BusinessDataView } from '../artifacts/BusinessDataView'
import { dataGapLabel } from '../artifacts/labels'
import type {
  DailyReportSet,
  StrategyAssignment,
  StrategyRecord,
  StrategyWorkspaceContext,
  TradeSignal,
} from '../strategy-contracts'
import { asOptionalNumber, asRecord } from '../utils/value'
import { FundCandidateDossier } from './funds/FundCandidateDossier'
import {
  artifactContent,
  holdingMutationKey,
  holdingProgressFromSteps,
  type HoldingRunProgress,
  numberText,
  percent,
  qualityLabel,
  records,
  type RecordValue,
  reportErrorMessage,
  saveReportExport,
} from './funds/helpers'

type FundAnalysisDossierProps = {
  artifacts: Array<Record<string, unknown>>
  sourceRunId: string
  client: CognitradeApiClient
  onOpenRun: (runId: string) => void
  onOpenStrategy: (context: StrategyWorkspaceContext) => void
}

export function FundAnalysisDossier({ artifacts, sourceRunId, client, onOpenRun, onOpenStrategy }: FundAnalysisDossierProps) {
  const analysis = artifactContent(artifacts, 'fund_analysis')
  const snapshot = artifactContent(artifacts, 'fund_snapshot')
  const sourceArtifact = [...artifacts].reverse().find((row) => ['fund_analysis', 'fund_snapshot'].includes(String(row.artifact_type || '')))
  const sourceArtifactId = String(sourceArtifact?.artifact_id || '')
  const analysisMode = String(analysis.analysis_mode || snapshot.analysis_mode || 'comparison')
  const isSingleFund = analysisMode === 'single_fund'
  const snapshotFunds = new Map(records(snapshot.funds).map((row) => [String(row.fund_code || ''), row]))
  const candidates: RecordValue[] = records(analysis.candidates).map((row): RecordValue => ({
    ...snapshotFunds.get(String(row.fund_code || '')),
    ...row,
    analysis_mode: analysisMode,
  }))
  const recommendations = records(analysis.recommendations)
  const policy = asRecord(analysis.selection_policy)
  const errors = [...records(snapshot.provider_errors), ...records(analysis.provider_errors)]
  const gaps = Array.from(new Set([
    ...(Array.isArray(snapshot.data_gap) ? snapshot.data_gap.map(String) : []),
    ...(Array.isArray(analysis.data_gap) ? analysis.data_gap.map(String) : []),
  ]))

  const [holdingBatchSnapshot, setHoldingBatchSnapshot] = useState<{
    sourceRunId: string
    rows: FundHoldingReportBatch[]
  }>({ sourceRunId: '', rows: [] })
  const [holdingBatchesLoading, setHoldingBatchesLoading] = useState(Boolean(sourceRunId))
  const [holdingAction, setHoldingAction] = useState('')
  const [holdingError, setHoldingError] = useState('')
  const [holdingRunProgress, setHoldingRunProgress] = useState<Record<string, HoldingRunProgress>>({})
  const [strategyBridge, setStrategyBridge] = useState<{
    strategies: StrategyRecord[]
    assignments: StrategyAssignment[]
    reportSets: DailyReportSet[]
    signals: TradeSignal[]
  }>({ strategies: [], assignments: [], reportSets: [], signals: [] })
  const [strategyBridgeError, setStrategyBridgeError] = useState('')
  const holdingBatchLoadSequence = useRef(0)
  const sourceRunIdRef = useRef(sourceRunId)
  const holdingBatches = useMemo(
    () => holdingBatchSnapshot.sourceRunId === sourceRunId ? holdingBatchSnapshot.rows : [],
    [holdingBatchSnapshot, sourceRunId],
  )
  const holdingBatchesRestoring = holdingBatchesLoading
    || Boolean(sourceRunId && holdingBatchSnapshot.sourceRunId !== sourceRunId)

  useEffect(() => {
    sourceRunIdRef.current = sourceRunId
  }, [sourceRunId])

  const refreshHoldingBatches = useCallback(async (quiet = false) => {
    const requestSequence = ++holdingBatchLoadSequence.current
    if (!sourceRunId) {
      setHoldingBatchSnapshot({ sourceRunId: '', rows: [] })
      setHoldingBatchesLoading(false)
      return
    }
    if (!quiet) setHoldingBatchesLoading(true)
    try {
      const rows = await client.listFundHoldingReportBatches(sourceRunId)
      if (sourceRunIdRef.current !== sourceRunId || holdingBatchLoadSequence.current !== requestSequence) return
      setHoldingBatchSnapshot({ sourceRunId, rows })
      if (!quiet) setHoldingError('')
    } catch (error) {
      if (sourceRunIdRef.current !== sourceRunId || holdingBatchLoadSequence.current !== requestSequence) return
      setHoldingBatchSnapshot({ sourceRunId, rows: [] })
      if (!quiet) setHoldingError(reportErrorMessage(error))
    } finally {
      if (!quiet && holdingBatchLoadSequence.current === requestSequence) {
        setHoldingBatchesLoading(false)
      }
    }
  }, [client, sourceRunId])

  useEffect(() => {
    queueMicrotask(() => void refreshHoldingBatches())
  }, [refreshHoldingBatches])

  const refreshStrategyBridge = useCallback(async () => {
    try {
      const [strategyRows, assignmentRows, reportRows, signalRows] = await Promise.all([
        client.listStrategies(false),
        client.listStrategyAssignments(),
        client.listDailyReportSets(),
        client.listTradeSignals(),
      ])
      setStrategyBridge({
        strategies: Array.isArray(strategyRows?.strategies) ? strategyRows.strategies : [],
        assignments: Array.isArray(assignmentRows?.assignments) ? assignmentRows.assignments : [],
        reportSets: Array.isArray(reportRows?.report_sets) ? reportRows.report_sets : [],
        signals: Array.isArray(signalRows?.signals) ? signalRows.signals : [],
      })
      setStrategyBridgeError('')
    } catch (bridgeError) {
      setStrategyBridgeError(reportErrorMessage(bridgeError))
    }
  }, [client])

  useEffect(() => {
    queueMicrotask(() => void refreshStrategyBridge())
  }, [refreshStrategyBridge])

  const hasRunningBatch = holdingBatches.some((row) => row.status === 'running')
  useEffect(() => {
    if (!hasRunningBatch) return
    const timer = window.setInterval(() => void refreshHoldingBatches(true), 2000)
    return () => window.clearInterval(timer)
  }, [hasRunningBatch, refreshHoldingBatches])

  const activeHoldingRunIdsKey = useMemo(() => Array.from(new Set(
    holdingBatches.flatMap((batch) => batch.holdings
      .filter((item) => item.status === 'running' && item.child_run_id)
      .map((item) => item.child_run_id || '')),
  )).filter(Boolean).sort().join(','), [holdingBatches])

  useEffect(() => {
    const runIds = activeHoldingRunIdsKey.split(',').filter(Boolean)
    if (!runIds.length) return
    let cancelled = false
    let refreshing = false
    const refresh = async () => {
      if (refreshing) return
      refreshing = true
      try {
        const results = await Promise.allSettled(runIds.map(async (runId) => ({
          progress: holdingProgressFromSteps(await client.getSteps(runId)),
          runId,
        })))
        if (cancelled) return
        const next: Record<string, HoldingRunProgress> = {}
        results.forEach((result) => {
          if (result.status === 'fulfilled') next[result.value.runId] = result.value.progress
        })
        setHoldingRunProgress(next)
      } finally {
        refreshing = false
      }
    }
    void refresh()
    const timer = window.setInterval(() => void refresh(), 3000)
    return () => {
      cancelled = true
      window.clearInterval(timer)
    }
  }, [activeHoldingRunIdsKey, client])

  const runHoldingAction = useCallback(async (
    key: string,
    action: () => Promise<FundHoldingReportBatch>,
  ) => {
    setHoldingAction(key)
    setHoldingError('')
    try {
      const batch = await action()
      if (sourceRunIdRef.current !== sourceRunId) return
      setHoldingBatchSnapshot((current) => ({
        sourceRunId,
        rows: [
          batch,
          ...(current.sourceRunId === sourceRunId ? current.rows : [])
            .filter((row) => row.batch_id !== batch.batch_id),
        ],
      }))
    } catch (error) {
      setHoldingError(reportErrorMessage(error))
    } finally {
      setHoldingAction('')
    }
  }, [sourceRunId])

  const createHoldingBatch = useCallback((
    fundCode: string,
    profile: HoldingReportProfile,
    confirmStale: boolean,
    force: boolean,
  ) => runHoldingAction(
    `create:${fundCode}`,
    () => client.createFundHoldingReports(sourceRunId, {
      fund_code: fundCode,
      profile,
      confirm_stale: confirmStale,
      force,
    }),
  ), [client, runHoldingAction, sourceRunId])

  const mutateHoldingBatch = useCallback((
    batchId: string,
    action: 'cancel' | 'retry' | 'continue' | 'regenerate',
    symbols: string[] = [],
  ) => runHoldingAction(holdingMutationKey(action, batchId, symbols), () => {
    if (action === 'cancel') return client.cancelFundHoldingReportBatch(batchId)
    if (action === 'continue') return client.continueFundHoldingReportBatch(batchId, symbols)
    if (action === 'regenerate') return client.retryFundHoldingReportBatch(batchId, symbols, true)
    return client.retryFundHoldingReportBatch(batchId, symbols)
  }), [client, runHoldingAction])

  const downloadHoldingExport = useCallback(async (
    key: string,
    load: () => Promise<RunReportExport>,
  ) => {
    setHoldingAction(key)
    setHoldingError('')
    try {
      saveReportExport(await load())
    } catch (error) {
      setHoldingError(reportErrorMessage(error))
    } finally {
      setHoldingAction('')
    }
  }, [])

  if (!Object.keys(analysis).length && !Object.keys(snapshot).length) return null

  return (
    <section className="fund-dossier" aria-label="基金完整分析">
      <header className="fund-dossier-header">
        <div><span className="section-kicker">COMPLETE FUND DOSSIER</span><h2>基金完整分析</h2><p>将采集快照与选择方法合并展示；历史序列仅绘制真实观测，不补值。</p></div>
        <div className="fund-dossier-meta">
          <span className={`quality-pill quality-pill--${String(analysis.quality_status || snapshot.quality_status || 'data_gap')}`}>{qualityLabel(analysis.quality_status || snapshot.quality_status)}</span>
          <small>{String(analysis.methodology_version || '方法论版本未返回')}</small>
        </div>
      </header>

      <div className="fund-dossier-summary">
        <article><Database size={16} /><span>采集候选</span><strong>{numberText(snapshot.candidate_pool_size ?? candidates.length, 0)}</strong><small>{String(snapshot.fund_category || analysis.fund_category || '未分类')}</small></article>
        <article><ShieldCheck size={16} /><span>{isSingleFund ? '分析完成' : '证据达标'}</span><strong>{isSingleFund ? candidates.filter((row) => row.quality_status !== 'data_gap').length : candidates.filter((row) => row.selection_eligible === true).length}</strong><small>按真实字段覆盖计算</small></article>
        <article><CheckCircle2 size={16} /><span>{isSingleFund ? '分析对象' : '优先候选'}</span><strong>{isSingleFund ? candidates.length : recommendations.length}</strong><small>{isSingleFund ? '不执行横向排名' : '只来自可比样本'}</small></article>
        <article><AlertCircle size={16} /><span>运行级缺口</span><strong>{gaps.length}</strong><small>{errors.length} 个数据源异常</small></article>
      </div>

      <section className="fund-recommendation-board">
        <header><div><CheckCircle2 size={16} /><h3>{isSingleFund ? '分析口径' : '选择结论'}</h3></div><span>{isSingleFund ? '独立评估' : `${recommendations.length} 项`}</span></header>
        {isSingleFund ? (
          <div className="fund-dossier-empty"><ShieldCheck size={18} />本次为单只基金独立分析，数据完整度与风险收益结论不依赖同类对照组，也不生成横向名次。</div>
        ) : recommendations.length ? (
          <div>
            {recommendations.map((row) => (
              <article key={String(row.fund_code)}>
                <span>#{String(row.rank || '—')}</span>
                <div><strong>{String(row.fund_name || row.fund_code)}</strong><small>{String(row.fund_code)} · {String(row.comparison_group || row.fund_type || '未分组')}</small></div>
                <div><strong>{numberText(row.score, 1)}</strong><small>覆盖 {percent((asOptionalNumber(row.score_coverage) || 0) * 100, false)}</small></div>
                <p>{String(row.reason || '未返回推荐理由')}</p>
                <p className="is-risk">{String(row.risk || '未返回风险摘要')}</p>
              </article>
            ))}
          </div>
        ) : <div className="fund-dossier-empty"><AlertCircle size={18} />当前没有候选通过方法论的证据门槛。</div>}
      </section>

      {holdingError && <div className="fund-holding-report-error" role="alert"><AlertCircle size={15} />{holdingError}</div>}
      {strategyBridgeError && <div className="fund-holding-report-error" role="alert"><AlertCircle size={15} />策略链路：{strategyBridgeError}</div>}

      <div className="fund-candidate-dossiers">
        {candidates.map((candidate, index) => (
          <FundCandidateDossier
            key={String(candidate.fund_code || index)}
            candidate={candidate}
            defaultOpen={index === 0}
            holdingBatches={holdingBatches.filter((row) => row.fund_code === String(candidate.fund_code || ''))}
            holdingBatchesLoading={holdingBatchesRestoring}
            holdingAction={holdingAction}
            holdingRunProgress={holdingRunProgress}
            onCreateHoldingBatch={createHoldingBatch}
            onMutateHoldingBatch={mutateHoldingBatch}
            onDownloadZip={(batchId) => downloadHoldingExport(`zip:${batchId}`, () => client.getFundHoldingReportZip(batchId))}
            onDownloadReport={(runId, format) => downloadHoldingExport(`${format}:${runId}`, () => client.getRunReport(runId, format))}
            onOpenRun={onOpenRun}
            sourceRunId={sourceRunId}
            sourceArtifactId={sourceArtifactId}
            strategies={strategyBridge.strategies}
            strategyAssignments={strategyBridge.assignments.filter((row) => row.fund_code === String(candidate.fund_code || ''))}
            strategyReportSets={strategyBridge.reportSets.filter((row) => row.fund_code === String(candidate.fund_code || ''))}
            strategySignals={strategyBridge.signals}
            onOpenStrategy={onOpenStrategy}
            onGenerateSignals={(assignmentId, reportSetId) => client.recomputeTradeSignals({ assignment_id: assignmentId, report_set_id: reportSetId }).then(() => refreshStrategyBridge())}
          />
        ))}
      </div>

      <div className="fund-audit-grid">
        <section>
          <header><Scale size={15} /><h3>选择规则</h3></header>
          <p>{String(policy.description || '后端未返回选择规则说明')}</p>
          <div className="fund-policy-metrics">
            <span>最低证据覆盖<strong>{percent((asOptionalNumber(policy.minimum_score_coverage) || 0) * 100, false)}</strong></span>
            <span>{isSingleFund ? '横向比较' : '最小可比样本'}<strong>{isSingleFund ? '不要求' : numberText(policy.minimum_comparable_sample, 0)}</strong></span>
          </div>
          <BusinessDataView value={policy.components || []} fieldKey="components" path="fund_analysis.selection_policy.components" compact />
          <small>{String(policy.non_imputation_rule || '缺失数据不补值。')}</small>
        </section>
        <section>
          <header><AlertCircle size={15} /><h3>数据缺口与源状态</h3></header>
          {gaps.length ? <ul>{gaps.map((gap) => <li key={gap}>{dataGapLabel(gap)}</li>)}</ul> : <p>运行级未报告数据缺口。</p>}
          {errors.length ? <BusinessDataView value={errors} fieldKey="provider_errors" path="fund.provider_errors" compact /> : <small>未报告数据源异常。</small>}
        </section>
      </div>
    </section>
  )
}
