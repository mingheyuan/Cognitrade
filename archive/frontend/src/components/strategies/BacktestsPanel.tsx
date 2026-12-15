import { BarChart3, FlaskConical, LoaderCircle, Pause, Play, RefreshCw } from 'lucide-react'
import { useState } from 'react'
import type { CognitradeApiClient } from '../../api-client'
import type {
  BacktestMode,
  BacktestPreflight,
  ReportJob,
  StrategyBacktest,
  StrategyRecord,
  StrategyWorkspaceContext,
} from '../../strategy-contracts'
import { AppSelect } from '../AppSelect'
import { BackfillProgress, BacktestResultPanel } from '../StrategyBacktest'
import {
  backtestMetricSummary as metricSummary,
  backtestModeLabel as modeLabel,
  compactBacktestRuns,
} from '../strategy-backtest-utils'
import {
  ACTIVE_JOB_STATUSES,
  BACKFILL_PENDING_STATUSES,
  type BacktestBenchmarkChoice,
  type BacktestReportPolicy,
  DEFAULT_BACKTEST_HISTORY_LIMIT,
  errorMessage,
  formatPercent,
  isNativeStrategyVersion,
  today,
} from './helpers'
import { EmptyPanel, Field, NumberField, PanelTitle } from './shared'

type BacktestsPanelProps = {
  client: CognitradeApiClient
  detail: StrategyRecord
  context: StrategyWorkspaceContext | null
  reportJobs: ReportJob[]
  backtests: StrategyBacktest[]
  busy: string
  reload: () => Promise<void>
  perform: (key: string, action: () => Promise<void>) => Promise<void>
}

export function BacktestsPanel({ client, detail, context, reportJobs, backtests, busy, reload, perform }: BacktestsPanelProps) {
  const preferredAssignment = detail.assignments?.find((row) => row.mode === 'fund_only') || detail.assignments?.[0]
  const [versionId, setVersionId] = useState(context?.strategyVersionId || detail.latest_version?.id || '')
  const nativeMode = isNativeStrategyVersion(detail, versionId)
  const [fundCode, setFundCode] = useState(context?.fundCode || preferredAssignment?.fund_code || '')
  const [selectedMode, setMode] = useState<BacktestMode>(context?.mode || preferredAssignment?.mode || 'holdings_portfolio')
  const mode = nativeMode ? 'holdings_portfolio' : selectedMode
  const [startDate, setStartDate] = useState(today(-30))
  const [endDate, setEndDate] = useState(today())
  const [initialCash, setInitialCash] = useState(1_000_000)
  const [reportPolicy, setReportPolicy] = useState<BacktestReportPolicy>('existing_only')
  const [benchmarkChoice, setBenchmarkChoice] = useState<BacktestBenchmarkChoice>('default')
  const [preflight, setPreflight] = useState<BacktestPreflight | null>(null)
  const [estimate, setEstimate] = useState<Record<string, unknown> | null>(null)
  const [submittedBackfill, setSubmittedBackfill] = useState<ReportJob | null>(null)
  const [selectedBacktest, setSelectedBacktest] = useState<StrategyBacktest | null>(null)
  const [resultLoadingId, setResultLoadingId] = useState('')
  const [resultError, setResultError] = useState('')
  const [showAllRuns, setShowAllRuns] = useState(false)

  const request = {
    strategy_version_id: versionId,
    fund_code: fundCode,
    mode,
    start_date: startDate,
    end_date: endDate,
  }
  const assignmentOptions = detail.assignments?.filter((row) => row.mode === mode) || []
  const selectedVersion = detail.versions?.find((row) => row.id === versionId) || null
  const latestVersion = detail.latest_version || detail.versions?.[0] || null
  const assignment = detail.assignments?.find((row) => row.fund_code === fundCode && row.mode === mode)
  const persistedBackfill = reportJobs.find((job) => (
    job.job_type === 'historical_backfill'
    && String(job.request.assignment_id || '') === String(assignment?.id || '')
    && String(job.request.strategy_version_id || '') === versionId
    && String(job.request.start_date || '') === startDate
    && String(job.request.end_date || '') === endDate
  )) || null
  const backfillJob = persistedBackfill || submittedBackfill
  const backfillPending = Boolean(backfillJob && BACKFILL_PENDING_STATUSES.has(backfillJob.status))
  const scopedBacktests = backtests
    .filter((run) => (!fundCode || run.fund_code === fundCode) && run.mode === mode)
    .sort((left, right) => right.created_at.localeCompare(left.created_at))
  const compactedBacktests = compactBacktestRuns(scopedBacktests)
  const compactVisibleBacktests = compactedBacktests.slice(0, DEFAULT_BACKTEST_HISTORY_LIMIT).map((group) => group.run)
  const visibleBacktests = showAllRuns ? scopedBacktests : compactVisibleBacktests
  const duplicateCountById = new Map(compactedBacktests.map((group) => [group.run.id, group.count]))
  const hiddenRunCount = Math.max(0, scopedBacktests.length - compactVisibleBacktests.length)
  const versionSignalsMissing = Boolean(
    preflight
    && preflight.available_report_count > 0
    && preflight.missing_report_dates.length === 0
    && preflight.signal_count === 0,
  )

  const resetPreflight = () => {
    setPreflight(null)
    setEstimate(null)
    setSubmittedBackfill(null)
  }
  const selectVersion = (nextVersionId: string) => {
    setVersionId(nextVersionId)
    resetPreflight()
  }
  const selectFund = (nextFundCode: string) => {
    setFundCode(nextFundCode)
    resetPreflight()
    setShowAllRuns(false)
  }
  const selectMode = (nextMode: BacktestMode) => {
    const assignments = detail.assignments || []
    const matching = assignments.find((row) => row.mode === nextMode && row.fund_code === fundCode)
      || assignments.find((row) => row.mode === nextMode)
    setMode(nextMode)
    setFundCode(matching?.fund_code || '')
    resetPreflight()
    setShowAllRuns(false)
  }
  const selectDate = (kind: 'start' | 'end', value: string) => {
    if (kind === 'start') setStartDate(value)
    else setEndDate(value)
    resetPreflight()
  }
  const runPreflight = () => perform('preflight', async () => {
    setPreflight(await client.preflightStrategyBacktest(request))
    setEstimate(null)
  })
  const estimateMissing = () => perform('estimate-missing', async () => {
    if (!assignment) throw new Error('没有匹配的基金绑定。')
    setEstimate(await client.estimateReportBackfill({
      assignment_id: assignment.id,
      strategy_version_id: versionId,
      start_date: startDate,
      end_date: endDate,
    }))
  })
  const backfillMissing = () => perform('backfill-missing', async () => {
    if (!assignment) throw new Error('没有匹配的基金绑定。')
    const job = await client.createReportJob({
      assignment_id: assignment.id,
      strategy_version_id: versionId,
      start_date: startDate,
      end_date: endDate,
    }, true)
    setSubmittedBackfill(job)
    setEstimate(null)
    await reload()
  })
  const launchBacktest = () => perform('backtest', async () => {
    const checked = await client.preflightStrategyBacktest(request)
    setPreflight(checked)
    setEstimate(null)
    const reportsRequiredButMissing = reportPolicy === 'require_complete' && checked.missing_report_dates.length > 0
    if (checked.can_run === false || !checked.signal_count || reportsRequiredButMissing) return
    await client.createStrategyBacktest({
      ...request,
      initial_cash: initialCash,
      benchmark: {
        fund_buy_and_hold: mode === 'fund_only',
        initial_disclosed_weights_static: mode === 'holdings_portfolio',
        hs300: benchmarkChoice === 'hs300' || (benchmarkChoice === 'default' && mode === 'holdings_portfolio'),
        category_index: benchmarkChoice === 'default' && mode === 'fund_only',
      },
      report_policy: reportPolicy,
    })
    setPreflight(null)
    await reload()
  })
  const openResult = async (run: StrategyBacktest) => {
    if (selectedBacktest?.id === run.id) {
      setSelectedBacktest(null)
      return
    }
    setResultLoadingId(run.id)
    setResultError('')
    try {
      setSelectedBacktest(run.result ? run : await client.getStrategyBacktest(run.id))
    } catch (value) {
      setResultError(errorMessage(value))
    } finally {
      setResultLoadingId('')
    }
  }

  if (!detail.versions?.length) {
    return <EmptyPanel icon={FlaskConical} title="没有可回测的发布版本" text="回测只接受不可变 strategy_version_id，不提供临时权重、阈值、MA 或费率参数。" />
  }

  return (
    <div className="strategy-panel-stack">
      <section className="strategy-subpanel">
        <PanelTitle
          kicker="STRICT BACKTEST CONTRACT"
          title="基金回测预检"
          description={nativeMode ? '检查冻结报告计划与行情；建仓许可按三个交易日生效，持仓退出保护不因缺少新日报而失效。' : '默认回测基金本体净值；披露持仓组合仅作为高级研究模拟。先检查日报与信号覆盖。'}
        />
        <div className="strategy-form-grid is-four">
          <Field label="策略版本">
            <AppSelect value={versionId} onChange={(event) => selectVersion(event.target.value)}>
              {detail.versions.map((row) => <option key={row.id} value={row.id}>v{row.version_number}{row.id === latestVersion?.id ? ' · 最新' : ''} · {row.content_hash.slice(0, 8)}</option>)}
            </AppSelect>
          </Field>
          <Field label="目标基金">
            <AppSelect value={fundCode} onChange={(event) => selectFund(event.target.value)}>
              <option value="">请选择绑定基金</option>
              {assignmentOptions.map((row) => <option key={row.id} value={row.fund_code}>{row.fund_name || row.fund_code}</option>)}
            </AppSelect>
          </Field>
          <NumberField label="初始资金" value={initialCash} min={10000} max={1_000_000_000} onChange={setInitialCash} />
          <Field label="开始日期"><input type="date" value={startDate} onChange={(event) => selectDate('start', event.target.value)} /></Field>
          <Field label="结束日期"><input type="date" value={endDate} onChange={(event) => selectDate('end', event.target.value)} /></Field>
        </div>
        <details className="backtest-advanced-config">
          <summary>高级配置 · {modeLabel(mode)} / 日报完整性 / 比较基准</summary>
          <div className="strategy-form-grid">
            <Field label="回测模式">
              <AppSelect value={mode} onChange={(event) => selectMode(event.target.value as BacktestMode)}>
                {!nativeMode && <option value="fund_only">基金本体（旧策略）</option>}
                <option value="holdings_portfolio">披露持仓组合（高级）</option>
              </AppSelect>
            </Field>
            <Field label="报告获取策略">
              <AppSelect value={reportPolicy} onChange={(event) => setReportPolicy(event.target.value as BacktestReportPolicy)}>
                <option value="existing_only">{nativeMode ? '执行现有报告计划（无需每日新报告）' : '使用现有日报（允许 BLOCKED/沿用）'}</option>
                <option value="require_complete">要求日报完整</option>
              </AppSelect>
            </Field>
            <Field label="附加基准">
              <AppSelect value={benchmarkChoice} onChange={(event) => setBenchmarkChoice(event.target.value as BacktestBenchmarkChoice)}>
                <option value="default">模式默认（类别指数 / 沪深300）</option>
                <option value="hs300">沪深300</option>
                <option value="none">仅基金/期初持仓基准</option>
              </AppSelect>
            </Field>
          </div>
        </details>
        <div className={`backtest-version-selection ${selectedVersion?.id === latestVersion?.id ? 'is-current' : 'is-stale'}`}>
          <div><strong>本次回测固定使用 {selectedVersion ? `v${selectedVersion.version_number}` : '未选择版本'}</strong><small>{selectedVersion?.id || '请选择一个不可变版本'}{selectedVersion ? ` · ${selectedVersion.content_hash.slice(0, 12)}` : ''}</small></div>
          {latestVersion && selectedVersion?.id !== latestVersion.id && <button className="secondary-button" onClick={() => selectVersion(latestVersion.id)}><RefreshCw size={13} />切换到最新版 v{latestVersion.version_number}</button>}
        </div>
        <div className="strategy-action-row">
          <button className="secondary-button" onClick={runPreflight} disabled={Boolean(busy) || !versionId || !fundCode}>{nativeMode ? '检查报告条件' : '检查报告完整度'}</button>
          <button className="primary-button" onClick={launchBacktest} disabled={Boolean(busy) || !versionId || !fundCode}><Play size={13} />检查并启动回测</button>
        </div>
        {preflight && (
          <BacktestPreflightCard
            preflight={preflight}
            selectedVersion={selectedVersion}
            reportPolicy={reportPolicy}
            signalsMissing={versionSignalsMissing}
            backfillPending={backfillPending || Boolean(busy)}
            backfillJob={backfillJob}
            estimate={estimate}
            onEstimate={estimateMissing}
            onBackfill={backfillMissing}
          />
        )}
        {backfillJob && <BackfillProgress job={backfillJob} onPreflight={runPreflight} />}
      </section>

      <section className="strategy-subpanel">
        <PanelTitle
          kicker="TRACEABLE RESULTS"
          title="基金回测记录"
          description={`基于策略最近 200 次原始运行，仅显示当前基金与模式；默认合并相同输入并保留最近 ${DEFAULT_BACKTEST_HISTORY_LIMIT} 组。当前筛选命中 ${scopedBacktests.length} 次。`}
        />
        {hiddenRunCount > 0 && (
          <div className="strategy-action-row">
            <button className="secondary-button" onClick={() => setShowAllRuns((value) => !value)}>
              {showAllRuns ? '收起原始运行' : `展开已加载的原始运行（另 ${hiddenRunCount} 次）`}
            </button>
          </div>
        )}
        <div className="strategy-record-list">
          {visibleBacktests.map((run) => (
            <article key={run.id} className={selectedBacktest?.id === run.id ? 'is-selected' : ''}>
              <span className={`record-state is-${run.status}`}>{run.status}</span>
              <div>
                <strong>{run.fund_name || run.fund_code} · {modeLabel(run.mode)}</strong>
                <small>{run.start_date} — {run.end_date} · {run.strategy_content_hash.slice(0, 12)}{Number(duplicateCountById.get(run.id) || 1) > 1 ? ` · ${duplicateCountById.get(run.id)} 次相同输入` : ''}</small>
                <p>{metricSummary(run.metrics)}{run.error_summary ? ` · ${run.error_summary}` : ''}</p>
              </div>
              <div className="record-actions">
                {run.status === 'completed' && (
                  <button aria-expanded={selectedBacktest?.id === run.id} aria-controls="backtest-result-panel" disabled={Boolean(busy) || resultLoadingId === run.id} onClick={() => void openResult(run)}>
                    {resultLoadingId === run.id ? <LoaderCircle className="is-spinning" size={12} /> : <BarChart3 size={12} />}
                    {selectedBacktest?.id === run.id ? '收起图表' : '查看图表'}
                  </button>
                )}
                {['failed', 'cancelled'].includes(run.status) && <button disabled={Boolean(busy)} onClick={() => void perform(`retry-bt-${run.id}`, async () => { await client.retryStrategyBacktest(run.id); await reload() })}><RefreshCw size={12} />重试</button>}
                {ACTIVE_JOB_STATUSES.has(run.status) && <button disabled={Boolean(busy)} onClick={() => void perform(`cancel-bt-${run.id}`, async () => { await client.cancelStrategyBacktest(run.id); await reload() })}><Pause size={12} />取消</button>}
              </div>
            </article>
          ))}
          {!visibleBacktests.length && <p className="strategy-inline-empty">当前基金与模式暂无回测。</p>}
        </div>
        {resultError && <p className="strategy-inline-error">{resultError}</p>}
        {selectedBacktest?.result && <BacktestResultPanel run={selectedBacktest} onClose={() => setSelectedBacktest(null)} />}
      </section>
    </div>
  )
}

type StrategyVersionView = NonNullable<StrategyRecord['versions']>[number]

function BacktestPreflightCard({
  preflight,
  selectedVersion,
  reportPolicy,
  signalsMissing,
  backfillPending,
  backfillJob,
  estimate,
  onEstimate,
  onBackfill,
}: {
  preflight: BacktestPreflight
  selectedVersion: StrategyVersionView | null
  reportPolicy: BacktestReportPolicy
  signalsMissing: boolean
  backfillPending: boolean
  backfillJob: ReportJob | null
  estimate: Record<string, unknown> | null
  onEstimate: () => Promise<void>
  onBackfill: () => Promise<void>
}) {
  const missingDates = preflight.missing_report_dates
  const nativePlans = preflight.signal_model === 'report_conditions_v1'
  const requireDailyReports = !nativePlans || reportPolicy === 'require_complete'
  const ready = preflight.ready && (!requireDailyReports || missingDates.length === 0)
  return (
    <div className={`backtest-preflight ${ready ? 'is-ready' : 'is-warning'}`}>
      {nativePlans && <><strong>{preflight.can_run ? '报告条件可回放' : '报告条件暂不可回放'}</strong><p>无需每天生成新报告；入场许可有效三个交易日，已建仓止损与目标持续保护至平仓。{reportPolicy === 'require_complete' ? '当前另行启用了“要求日报完整”政策。' : ''}</p></>}
      {nativePlans && preflight.executable_plan_count != null && <p>可执行计划 {preflight.executable_plan_count} · 不可执行 {preflight.blocked_plan_count ?? 0} · 有效计划覆盖 {formatPercent(preflight.executable_plan_coverage ?? 0)}</p>}
      <strong>{preflight.signal_count} 个报告信号 · {preflight.available_report_count}/{preflight.trading_day_count} 个日报交易日</strong>
      {preflight.market_data_checked && <p>行情输入：{preflight.market_data_missing?.length ? '未完整' : '已验证'} · 信号覆盖 {formatPercent(preflight.signal_coverage ?? 0)}</p>}
      {Boolean(preflight.market_data_missing?.length) && <div className="strategy-inline-error">请先在数据中心补齐回测行情：{preflight.market_data_missing?.map((row) => <p key={`${row.symbol}-${row.code}`}>{row.symbol} · {row.message}</p>)}</div>}
      <p>当前预检版本：{selectedVersion ? `v${selectedVersion.version_number} · ` : ''}{preflight.strategy_content_hash}</p>
      {signalsMissing && (
        <>
          <p>日报已经齐备，但所选版本尚未生成信号；系统将复用现有日报，不会重新运行持仓 UZI 分析。</p>
          <div className="strategy-action-row">
            <button className="primary-button" disabled={backfillPending} onClick={onBackfill}>
              {backfillJob?.status === 'paused'
                ? '信号生成已暂停'
                : backfillPending
                  ? '新版本信号生成中'
                  : `生成 ${selectedVersion ? `v${selectedVersion.version_number}` : '新版本'} 信号`}
            </button>
          </div>
        </>
      )}
      {missingDates.length > 0 && requireDailyReports && (
        <>
          <p>缺失 {missingDates.length} 天：{missingDates.slice(0, 12).join('、')}{missingDates.length > 12 ? '…' : ''}</p>
          <div className="strategy-action-row">
            <button className="secondary-button" onClick={onEstimate} disabled={backfillPending}>估算补跑成本</button>
            <button className="secondary-button" disabled={!estimate || backfillPending} onClick={onBackfill}>
              {backfillJob?.status === 'paused' ? '补跑已暂停' : backfillPending ? '补跑进行中' : '确认补跑'}
            </button>
          </div>
          {estimate && <pre className="strategy-json-summary">{JSON.stringify(estimate, null, 2)}</pre>}
        </>
      )}
    </div>
  )
}
