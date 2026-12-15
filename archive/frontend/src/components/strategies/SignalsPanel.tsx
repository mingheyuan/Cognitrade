import { BarChart3, GitBranch, Link2, ListRestart, Pause, Play, RefreshCw, RotateCcw } from 'lucide-react'
import { useState } from 'react'
import type { CognitradeApiClient } from '../../api-client'
import type {
  DailyReportSet,
  ReportJob,
  StrategyRecord,
  StrategyWorkspaceContext,
  TradeSignal,
} from '../../strategy-contracts'
import { AppSelect } from '../AppSelect'
import { ReportEvidenceRepair } from '../ReportEvidenceRepair'
import { ReportJobProgressMeter } from '../StrategyBacktest'
import { backtestModeLabel as modeLabel } from '../strategy-backtest-utils'
import { ACTIVE_JOB_STATUSES, today } from './helpers'
import { EmptyPanel, Field, PanelTitle, SignalTable } from './shared'

export function SignalsPanel({
  client,
  detail,
  context,
  reportJobs,
  reportSets,
  signals,
  setSignals,
  reload,
  perform,
}: {
  client: CognitradeApiClient
  detail: StrategyRecord
  context: StrategyWorkspaceContext | null
  reportJobs: ReportJob[]
  reportSets: DailyReportSet[]
  signals: TradeSignal[]
  setSignals: (value: TradeSignal[]) => void
  reload: () => Promise<void>
  perform: (key: string, action: () => Promise<void>) => Promise<void>
}) {
  const [assignmentId, setAssignmentId] = useState(
    context?.assignmentId
      || detail.assignments?.find((row) => row.fund_code === context?.fundCode)?.id
      || detail.assignments?.[0]?.id
      || '',
  )
  const [reportSetId, setReportSetId] = useState(context?.reportSetId || reportSets[0]?.id || '')
  const [asOfDate, setAsOfDate] = useState(today())
  const [startDate, setStartDate] = useState(today(-30))
  const [endDate, setEndDate] = useState(today())
  const [estimate, setEstimate] = useState<Record<string, unknown> | null>(null)
  const assignment = detail.assignments?.find((row) => row.id === assignmentId)
  const matchingReportSets = reportSets.filter((row) => !assignment || row.fund_code === assignment.fund_code)
  const contextualReportSetId = matchingReportSets.some((row) => row.id === context?.reportSetId)
    ? context?.reportSetId || ''
    : ''
  const effectiveReportSetId = matchingReportSets.some((row) => row.id === reportSetId)
    ? reportSetId
    : contextualReportSetId || matchingReportSets[0]?.id || ''

  const preview = () => perform('preview', async () => {
    const result = await client.previewTradeSignal({
      assignment_id: assignmentId,
      report_set_id: effectiveReportSetId,
      ...(detail.has_draft ? { draft_strategy_id: detail.id } : {}),
    })
    const report = reportSets.find((row) => row.id === effectiveReportSetId)
    const normalize = (value: NonNullable<typeof result.fund_signal>, kind: TradeSignal['kind'], subjectCode: string, index: number): TradeSignal => ({
      id: `preview-${kind}-${subjectCode}-${index}`,
      assignment_id: result.assignment_id,
      strategy_version_id: result.strategy_version_id,
      source_report_set_id: result.report_set_id,
      kind,
      subject_code: subjectCode,
      as_of_date: report?.as_of_date || '',
      effective_from: report?.effective_date || '',
      state: value.state,
      score_lower_bound: value.score_lower_bound,
      score_upper_bound: value.score_upper_bound,
      coverage: value.coverage,
      confidence: value.confidence,
      reasons: value.reasons,
      execution_plan: value.execution_plan,
    })
    setSignals([
      ...(result.fund_signal ? [normalize(result.fund_signal, 'fund', assignment?.fund_code || '', 0)] : []),
      ...(result.stock_signals || []).map((row, index) => normalize(row, 'holding_stock', row.subject_code || `holding-${index + 1}`, index + 1)),
    ])
  })

  const runDay = () => perform('report-day', async () => {
    await client.createReportJob({
      assignment_id: assignmentId,
      as_of_date: asOfDate,
      ...(context?.fundBundleId ? { fund_bundle_id: context.fundBundleId } : {}),
    })
    await reload()
  })

  const estimateBackfill = () => perform('estimate', async () => {
    setEstimate(await client.estimateReportBackfill({ assignment_id: assignmentId, start_date: startDate, end_date: endDate }))
  })

  const runBackfill = () => perform('backfill', async () => {
    await client.createReportJob({ assignment_id: assignmentId, start_date: startDate, end_date: endDate }, true)
    await reload()
  })

  if (!detail.assignments?.length) {
    return <EmptyPanel icon={Link2} title="先创建基金绑定" text="真实信号预览必须使用 Assignment 和已经生成的当日日报，不能使用手工示例分数。" />
  }

  return (
    <div className="strategy-panel-stack">
      <section className="strategy-subpanel">
        <PanelTitle kicker="DAILY REPORT" title="日报生成、补跑与手动重试" description="一天一份 point-in-time 报告；失败节点可以重试，完整重跑必须二次确认。" />
        <div className="strategy-inline-form">
          <Field label="基金绑定">
            <AppSelect value={assignmentId} onChange={(event) => setAssignmentId(event.target.value)}>
              {detail.assignments.map((row) => <option key={row.id} value={row.id}>{row.fund_name || row.fund_code} · {modeLabel(row.mode)}</option>)}
            </AppSelect>
          </Field>
          <Field label="报告日期"><input type="date" value={asOfDate} onChange={(event) => setAsOfDate(event.target.value)} /></Field>
          <button className="primary-button" onClick={runDay} disabled={!assignmentId}><Play size={13} />生成当日报告</button>
        </div>
        <div className="strategy-inline-form">
          <Field label="补跑开始"><input type="date" value={startDate} onChange={(event) => setStartDate(event.target.value)} /></Field>
          <Field label="补跑结束"><input type="date" value={endDate} onChange={(event) => setEndDate(event.target.value)} /></Field>
          <button className="secondary-button" onClick={estimateBackfill}><BarChart3 size={13} />估算</button>
          <button className="secondary-button" onClick={runBackfill} disabled={!estimate}><ListRestart size={13} />确认补跑</button>
        </div>
        {estimate && <pre className="strategy-json-summary">{JSON.stringify(estimate, null, 2)}</pre>}
        <div className="strategy-record-list">
          {reportJobs.map((job) => (
            <article key={job.id}>
              <span className={`record-state is-${job.status}`}>{job.status}</span>
              <div>
                <strong>{String(job.request.start_date || job.request.as_of_date || '')} — {String(job.request.end_date || job.request.as_of_date || '')}</strong>
                <small>{job.id} · 尝试 {job.attempts?.length || 0} 次</small>
                <ReportJobProgressMeter job={job} />
                {job.error_summary && <p>{job.error_summary}</p>}
                {!ACTIVE_JOB_STATUSES.has(job.status) && <ReportEvidenceRepair client={client} jobId={job.id} onRevised={reload} />}
              </div>
              <div className="record-actions">
                {ACTIVE_JOB_STATUSES.has(job.status) && <button onClick={() => void perform(`pause-${job.id}`, async () => { await client.setReportJobPaused(job.id, true); await reload() })}><Pause size={12} />暂停</button>}
                {job.status === 'paused' && <button onClick={() => void perform(`resume-${job.id}`, async () => { await client.setReportJobPaused(job.id, false); await reload() })}><Play size={12} />恢复</button>}
                {['failed', 'completed_partial'].includes(job.status) && (
                  <>
                    <button onClick={() => void perform(`retry-${job.id}`, async () => { await client.retryReportJob(job.id, {}); await reload() })}><RefreshCw size={12} />原数据重试失败节点</button>
                    <button onClick={() => {
                      if (window.confirm('请先在数据中心补采并确认冻结。仅更新失败股票的输入，保留其余股票和基金持仓，生成新报告修订；不会自动补采。确认继续？')) {
                        void perform(`refresh-inputs-${job.id}`, async () => { await client.retryReportJob(job.id, { refresh_inputs: true, confirmed: true }); await reload() })
                      }
                    }}><ListRestart size={12} />使用已补采数据重试</button>
                  </>
                )}
                {!ACTIVE_JOB_STATUSES.has(job.status) && (
                  <button onClick={() => {
                    if (window.confirm('完整重跑会生成新 revision，确认继续？')) {
                      void perform(`rerun-${job.id}`, async () => { await client.retryReportJob(job.id, { full_rerun: true, confirmed: true }); await reload() })
                    }
                  }}><RotateCcw size={12} />完整重跑</button>
                )}
              </div>
            </article>
          ))}
          {!reportJobs.length && <p className="strategy-inline-empty">暂无日报任务。</p>}
        </div>
      </section>
      <section className="strategy-subpanel">
        <PanelTitle kicker="REAL REPORT PREVIEW" title="基于真实日报预演信号" description="报告、持仓、UZI Artifact 与可获得时间均来自已落库日报；V2 直接展示原生评级和作战计划，不生成基金复合信号。" />
        <div className="strategy-inline-form">
          <Field label="日报 revision">
            <AppSelect value={effectiveReportSetId} onChange={(event) => setReportSetId(event.target.value)}>
              <option value="">请选择真实日报</option>
              {matchingReportSets.map((row) => <option key={row.id} value={row.id}>{row.as_of_date} · r{row.revision} · coverage {(row.coverage * 100).toFixed(0)}%</option>)}
            </AppSelect>
          </Field>
          <button className="primary-button" disabled={!effectiveReportSetId} onClick={preview}><GitBranch size={13} />预演报告信号</button>
        </div>
        <SignalTable signals={signals.filter((row) => row.assignment_id === assignmentId && (!effectiveReportSetId || row.source_report_set_id === effectiveReportSetId))} />
      </section>
    </div>
  )
}
