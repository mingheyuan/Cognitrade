import {
  Archive,
  BadgeCheck,
  Check,
  ChevronRight,
  CircleAlert,
  Copy,
  FileDiff,
  FilePlus2,
  FlaskConical,
  GitBranch,
  History,
  Import,
  Link2,
  LoaderCircle,
  LockKeyhole,
  RefreshCw,
  RotateCcw,
  Save,
  ShieldCheck,
  SlidersHorizontal,
  Trash2,
  type LucideIcon,
} from 'lucide-react'
import { motion } from 'motion/react'
import { useCallback, useEffect, useMemo, useState } from 'react'
import { CognitradeApiClient, CognitradeApiError } from '../api-client'
import { useCognitrade } from '../CognitradeContext'
import type {
  DailyReportSet,
  PaperStrategyBinding,
  ReportJob,
  StrategyBacktest,
  StrategyDocument,
  StrategyEvent,
  StrategyRecord,
  StrategyVerification,
  StrategyWorkspaceContext,
  TradeSignal,
} from '../strategy-contracts'
import { isReportConditionsDocument } from '../strategy-contracts'
import { SPRING_SMOOTH } from './motion/motion-config'
import { BacktestsPanel } from './strategies/BacktestsPanel'
import { GovernancePanel } from './strategies/GovernancePanel'
import {
  errorMessage,
  filterLabel,
  governanceLabel,
  LEGACY_POLICY_KEY,
  lifecycleLabel,
  readUnsavedForm,
  readWorkspaceContext,
  type StrategyFilter,
  type StrategyTab,
  UNSAVED_FORM_KEY,
  useActiveRecordPolling,
  validateDocument,
} from './strategies/helpers'
import { RulesEditor } from './strategies/RulesEditor'
import { PublishReview } from './strategies/shared'
import { SignalsPanel } from './strategies/SignalsPanel'
import { AssignmentsPanel, VersionsPanel } from './strategies/VersionsAssignmentsPanels'

const tabs: Array<{ id: StrategyTab; label: string; icon: LucideIcon }> = [
  { id: 'rules', label: '规则编辑', icon: SlidersHorizontal },
  { id: 'signals', label: '信号预览', icon: GitBranch },
  { id: 'versions', label: '版本历史', icon: History },
  { id: 'assignments', label: '基金绑定', icon: Link2 },
  { id: 'backtests', label: '基金回测', icon: FlaskConical },
  { id: 'governance', label: '方法论治理', icon: ShieldCheck },
]

export function Strategies({ initialContext = null }: { initialContext?: StrategyWorkspaceContext | null }) {
  const { settings, methodologyDashboard, error: globalError } = useCognitrade()
  const client = useMemo(
    () => new CognitradeApiClient({ baseUrl: settings.baseUrl, token: settings.token }),
    [settings.baseUrl, settings.token],
  )
  const queryContext = useMemo(() => readWorkspaceContext(), [])
  const context = useMemo(
    () => ({ ...queryContext, ...(initialContext || {}) }),
    [initialContext, queryContext],
  )
  const [strategies, setStrategies] = useState<StrategyRecord[]>([])
  const [detail, setDetail] = useState<StrategyRecord | null>(null)
  const [selectedId, setSelectedId] = useState(context.strategyId || '')
  const [filter, setFilter] = useState<StrategyFilter>('all')
  const [tab, setTab] = useState<StrategyTab>(context.tab || 'rules')
  const [document, setDocument] = useState<StrategyDocument | null>(null)
  const [name, setName] = useState('')
  const [dirty, setDirty] = useState(false)
  const [busy, setBusy] = useState('')
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState('')
  const [notice, setNotice] = useState('')
  const [publishOpen, setPublishOpen] = useState(false)
  const [conflict, setConflict] = useState(false)
  const [legacyAvailable, setLegacyAvailable] = useState(() => Boolean(localStorage.getItem(LEGACY_POLICY_KEY)))
  const [reportJobs, setReportJobs] = useState<ReportJob[]>([])
  const [reportSets, setReportSets] = useState<DailyReportSet[]>([])
  const [signals, setSignals] = useState<TradeSignal[]>([])
  const [backtests, setBacktests] = useState<StrategyBacktest[]>([])
  const [verifications, setVerifications] = useState<StrategyVerification[]>([])
  const [events, setEvents] = useState<StrategyEvent[]>([])
  const [bindings, setBindings] = useState<PaperStrategyBinding[]>([])
  const [conflictLatest, setConflictLatest] = useState<StrategyRecord | null>(null)
  const [compareConflict, setCompareConflict] = useState(false)

  const loadList = useCallback(async (preferredId?: string) => {
    const payload = await client.listStrategies(true)
    setStrategies(payload.strategies)
    setSelectedId((current) => preferredId || current || context.strategyId || payload.strategies.find((row) => !row.is_system_template)?.id || payload.strategies[0]?.id || '')
  }, [client, context.strategyId])

  const loadDetail = useCallback(async (strategyId: string) => {
    if (!strategyId) return
    setLoading(true)
    setError('')
    try {
      const row = await client.getStrategy(strategyId)
      let nextDocument = row.draft?.document || null
      if (!nextDocument && row.latest_version) {
        const version = await client.getStrategyVersion(row.id, row.latest_version.id)
        nextDocument = version.document as StrategyDocument
      }
      const cached = readUnsavedForm(strategyId, row.draft_revision)
      setDetail(row)
      setName(cached?.name || row.name)
      setDocument(cached?.document || nextDocument)
      setDirty(Boolean(cached))
      setConflict(false)
      const [jobs, reports, runs, verificationRows, eventRows, bindingRows, signalRows] = await Promise.all([
        client.listReportJobs(),
        client.listDailyReportSets(),
        client.listStrategyBacktests({ strategyId: row.id, limit: 200 }),
        row.latest_version ? client.listStrategyVerifications(row.latest_version.id) : Promise.resolve({ verifications: [] }),
        row.is_system_template ? Promise.resolve({ events: [] }) : client.listStrategyEvents(row.id),
        client.listPaperStrategyBindings(),
        Promise.all((row.assignments || []).map((assignment) => client.listTradeSignals({ assignmentId: assignment.id }))),
      ])
      const assignments = row.assignments || []
      const assignmentIds = new Set(assignments.map((assignment) => assignment.id))
      const fundCodes = new Set(assignments.map((assignment) => assignment.fund_code))
      const versionIds = new Set((row.versions || []).map((version) => version.id))
      setReportJobs(jobs.jobs.filter((job) => assignmentIds.has(String(job.request.assignment_id))))
      setReportSets(reports.report_sets.filter((report) => fundCodes.has(report.fund_code)))
      setSignals(signalRows.flatMap((payload) => payload.signals).filter((signal) => assignmentIds.has(signal.assignment_id)))
      setBacktests(runs.backtests)
      setVerifications(verificationRows.verifications)
      setEvents(eventRows.events)
      setBindings(bindingRows.bindings.filter((binding) => versionIds.has(binding.strategy_version_id)))
    } catch (loadError) {
      setError(errorMessage(loadError))
    } finally {
      setLoading(false)
    }
  }, [client])

  useEffect(() => {
    const timer = window.setTimeout(() => {
      void loadList().catch((loadError) => {
        setError(errorMessage(loadError))
        setLoading(false)
      })
    }, 0)
    return () => window.clearTimeout(timer)
  }, [loadList])

  useEffect(() => {
    if (!selectedId) return undefined
    const timer = window.setTimeout(() => void loadDetail(selectedId), 0)
    return () => window.clearTimeout(timer)
  }, [loadDetail, selectedId])

  useEffect(() => {
    if (!dirty || !detail || !document || detail.is_system_template) return
    localStorage.setItem(UNSAVED_FORM_KEY, JSON.stringify({
      strategy_id: detail.id,
      server_revision: detail.draft_revision,
      unsaved_form: { name, document },
    }))
  }, [detail, dirty, document, name])

  const detailId = detail?.id || ''
  const reloadDetail = useCallback(async () => {
    if (detailId) await loadDetail(detailId)
  }, [detailId, loadDetail])
  const loadReportJob = useCallback((id: string) => client.getReportJob(id), [client])
  const loadBacktest = useCallback((id: string) => client.getStrategyBacktest(id), [client])

  useActiveRecordPolling(reportJobs, setReportJobs, loadReportJob, reloadDetail)
  useActiveRecordPolling(backtests, setBacktests, loadBacktest, reloadDetail)

  const filteredStrategies = strategies.filter((row) => {
    if (filter === 'all') return true
    if (filter === 'template') return row.is_system_template
    if (filter === 'draft') return !row.is_system_template && row.has_draft
    return !row.is_system_template && row.lifecycle === filter
  })

  const perform = async (key: string, action: () => Promise<void>) => {
    setBusy(key)
    setError('')
    setNotice('')
    try {
      await action()
    } catch (actionError) {
      const isDraftConflict = actionError instanceof CognitradeApiError && actionError.code === 'draft_revision_conflict'
      if (isDraftConflict) setConflict(true)
      if (isDraftConflict && detail) {
        try {
          setConflictLatest(await client.getStrategy(detail.id))
        } catch {
          setConflictLatest(null)
        }
      }
      setError(errorMessage(actionError))
    } finally {
      setBusy('')
    }
  }

  const createBlank = () => perform('create', async () => {
    const created = await client.createStrategy({ name: `新策略 ${strategies.filter((row) => !row.is_system_template).length + 1}` })
    await loadList(created.id)
    setSelectedId(created.id)
    setNotice('已创建空白策略，可从零配置。')
  })

  const clone = (source = detail) => {
    if (!source) return
    void perform('clone', async () => {
      const created = await client.cloneStrategy(source.id)
      await loadList(created.id)
      setSelectedId(created.id)
      setNotice('已复制为个人草稿。')
    })
  }

  const save = async () => {
    if (!detail || !document || detail.is_system_template) return
    const validation = validateDocument(document, name)
    if (validation) {
      setError(validation)
      return
    }
    await perform('save', async () => {
      const saved = await client.updateStrategyDraft(detail.id, {
        expected_revision: detail.draft_revision,
        document,
        name,
      })
      localStorage.removeItem(UNSAVED_FORM_KEY)
      setDirty(false)
      setConflict(false)
      setConflictLatest(null)
      setCompareConflict(false)
      setDetail(saved)
      await loadList(saved.id)
      setNotice(`草稿已保存，服务端 revision ${saved.draft_revision}。`)
    })
  }

  const publish = () => {
    if (!detail || dirty || detail.is_system_template) return
    void perform('publish', async () => {
      await client.publishStrategy(detail.id)
      setPublishOpen(false)
      await loadList(detail.id)
      await loadDetail(detail.id)
      setNotice('策略版本已发布；已有绑定将在下一个交易日按新版本生效。')
    })
  }

  const removeOrArchive = () => {
    if (!detail || detail.is_system_template) return
    const isDraftOnly = detail.version_count === 0
    if (!window.confirm(isDraftOnly ? '确认永久删除这个未发布草稿？' : '确认归档策略并暂停全部基金绑定？')) return
    void perform('remove', async () => {
      if (isDraftOnly) await client.deleteStrategy(detail.id)
      else await client.archiveStrategy(detail.id)
      const nextId = strategies.find((row) => row.id !== detail.id)?.id || ''
      setSelectedId(nextId)
      await loadList(nextId)
      setNotice(isDraftOnly ? '草稿已删除。' : '策略已归档，绑定已暂停。')
    })
  }

  const restore = () => {
    if (!detail) return
    void perform('restore', async () => {
      await client.restoreStrategy(detail.id)
      await loadList(detail.id)
      await loadDetail(detail.id)
      setNotice('策略已恢复，原绑定已解除暂停。')
    })
  }

  const importLegacy = () => perform('legacy', async () => {
    const raw = localStorage.getItem(LEGACY_POLICY_KEY)
    const template = strategies.find((row) => row.system_key === 'equity_fund_report_v1')
    if (!raw || !template) throw new Error('没有可导入的旧草稿或系统模板。')
    const legacy = JSON.parse(raw) as Record<string, unknown>
    const created = await client.cloneStrategy(template.id, `${String(legacy.policyName || '旧规则')}（已导入）`)
    const base = created.draft?.document
    if (!base || isReportConditionsDocument(base)) throw new Error('旧草稿只能导入 V1 复合策略模板，不转换原生报告规则。')
    const imported = structuredClone(base)
    imported.signal_thresholds.buy = Number(legacy.buyThreshold ?? imported.signal_thresholds.buy)
    imported.signal_thresholds.watch = Number(legacy.watchThreshold ?? imported.signal_thresholds.watch)
    imported.signal_thresholds.minimum_confidence = Number(legacy.minimumConfidence ?? imported.signal_thresholds.minimum_confidence)
    imported.quality_gates.require_report_allowed = Boolean(legacy.requireReportAllowed ?? true)
    imported.quality_gates.require_no_critical = Boolean(legacy.requireNoCritical ?? true)
    imported.quality_gates.require_symbol_match = Boolean(legacy.requireSymbolMatch ?? true)
    imported.execution.max_single_stock_pct = Number(legacy.maxPositionPct ?? imported.execution.max_single_stock_pct)
    await client.updateStrategyDraft(created.id, {
      expected_revision: created.draft_revision,
      document: imported,
      name: created.name,
    })
    setLegacyAvailable(false)
    await loadList(created.id)
    setSelectedId(created.id)
    setNotice('旧本机草稿已显式导入为服务端策略；原 localStorage 记录未自动删除。')
  })

  const mutateDocument = (mutator: (next: StrategyDocument) => void) => {
    if (!document || detail?.is_system_template) return
    const next = structuredClone(document)
    mutator(next)
    setDocument(next)
    setDirty(true)
    setConflict(false)
  }

  return (
    <main className="page-content strategies-page" data-testid="strategies-page">
      <header className="page-heading strategies-heading">
        <div><span className="page-kicker">REPORT → SIGNAL → BACKTEST</span><h1>策略工作台</h1><p>管理策略版本、信号预演、历史回测与模拟盘晋级。</p></div>
        <div className="strategies-heading-actions">
          {legacyAvailable && <button className="secondary-button" onClick={() => void importLegacy()} disabled={Boolean(busy)}><Import size={14} />导入旧本机草稿</button>}
          <button className="secondary-button" onClick={() => void createBlank()} disabled={Boolean(busy)}><FilePlus2 size={14} />空白策略</button>
          <button className="primary-button" onClick={() => clone(strategies.find((row) => row.system_key === 'uzi_report_conditions_v2') || strategies.find((row) => row.is_system_template) || null)} disabled={Boolean(busy)}><Copy size={14} />复制系统模板</button>
        </div>
      </header>

      {((error && !(globalError && error.includes('Bearer') && globalError.includes('Bearer'))) || notice) && (
        <div className={`strategy-message ${error ? 'is-error' : 'is-notice'}`} role={error ? 'alert' : 'status'}>
          {error ? <CircleAlert size={15} /> : <Check size={15} />}
          <span>{error || notice}</span>
        </div>
      )}
      {conflict && (
        <div className="strategy-conflict">
          <strong>草稿发生并发冲突</strong>
          <p>本机未保存内容已保留。请选择加载服务端最新、比较差异，或另存为新策略。</p>
          <div className="strategy-conflict-actions">
            <button className="secondary-button" onClick={() => detail && void loadDetail(detail.id)}><RefreshCw size={13} />加载最新</button>
            <button className="secondary-button" onClick={() => setCompareConflict((value) => !value)} disabled={!conflictLatest}><FileDiff size={13} />比较</button>
            <button className="secondary-button" onClick={() => document && void perform('save-as', async () => { const created = await client.createStrategy({ name: `${name}（冲突副本）`, document }); localStorage.removeItem(UNSAVED_FORM_KEY); await loadList(created.id); setSelectedId(created.id) })}><Copy size={13} />另存为新策略</button>
          </div>
          {compareConflict && conflictLatest && document && (
            <div className="strategy-conflict-compare">
              <section><strong>本机未保存</strong><pre>{JSON.stringify(document, null, 2)}</pre></section>
              <section><strong>服务端 revision {conflictLatest.draft_revision}</strong><pre>{JSON.stringify(conflictLatest.draft?.document || conflictLatest.latest_version || {}, null, 2)}</pre></section>
            </div>
          )}
        </div>
      )}

      <div className="strategies-layout">
        <aside className="strategy-catalog" aria-label="策略列表">
          <div className="strategy-filter" role="group" aria-label="策略状态筛选">
            {(['all', 'template', 'draft', 'published', 'archived'] as StrategyFilter[]).map((value) => <button key={value} className={filter === value ? 'is-active' : ''} onClick={() => setFilter(value)}>{filterLabel(value)}</button>)}
          </div>
          <div className="strategy-list">
            {filteredStrategies.map((row) => (
              <button key={row.id} className={selectedId === row.id ? 'is-active' : ''} onClick={() => setSelectedId(row.id)}>
                <span className={`strategy-list-mark is-${row.is_system_template ? 'template' : row.lifecycle}`}>{row.is_system_template ? <LockKeyhole size={14} /> : <GitBranch size={14} />}</span>
                <span><strong>{row.name}</strong><small>{row.is_system_template ? '系统模板 · 只读' : `${lifecycleLabel(row.lifecycle)} · ${row.version_count} 个版本`}</small><em>{row.assignment_count} 个基金绑定</em></span>
                <ChevronRight size={14} />
              </button>
            ))}
            {!filteredStrategies.length && <div className="strategy-list-empty">当前筛选下没有策略。</div>}
          </div>
        </aside>

        <section className="strategy-detail-shell">
          {loading ? (
            <div className="strategy-loading"><LoaderCircle className="is-spinning" size={24} /><strong>正在加载策略合同</strong></div>
          ) : !detail || !document ? (
            <div className="strategy-loading">
              <CircleAlert size={24} />
              <strong>{error ? '未能载入策略合同' : '暂无可展示的策略'}</strong>
              <p>{error || '点击右上角“复制系统模板”或“空白策略”创建第一个策略版本。'}</p>
            </div>
          ) : (
            <>
              <header className="strategy-detail-header">
                <div>
                  <div className="strategy-detail-state">
                    <span className={`is-${detail.is_system_template ? 'template' : detail.lifecycle}`}>{detail.is_system_template ? '系统模板' : lifecycleLabel(detail.lifecycle)}</span>
                    {detail.latest_version && <span>v{detail.latest_version.version_number} · {governanceLabel(detail.latest_version.governance_state)}</span>}
                    {dirty && <span className="is-dirty">未保存</span>}
                  </div>
                  <h2>{detail.name}</h2>
                  <p>{document.metadata.description || '尚未填写策略说明。'}</p>
                </div>
                <div className="strategy-detail-actions">
                  {detail.is_system_template ? (
                    <button className="primary-button" onClick={() => clone()}><Copy size={14} />复制后编辑</button>
                  ) : detail.lifecycle === 'archived' ? (
                    <button className="primary-button" onClick={restore}><RotateCcw size={14} />恢复</button>
                  ) : (
                    <>
                      <button className="secondary-button" onClick={() => clone()}><Copy size={14} />复制</button>
                      <button className="secondary-button" onClick={removeOrArchive}>{detail.version_count ? <Archive size={14} /> : <Trash2 size={14} />}{detail.version_count ? '归档' : '删除草稿'}</button>
                      <button className="secondary-button" onClick={() => void save()} disabled={!dirty || Boolean(busy)}>{busy === 'save' ? <LoaderCircle className="is-spinning" size={14} /> : <Save size={14} />}保存草稿</button>
                      <button className="primary-button" onClick={() => setPublishOpen(true)} disabled={dirty || !detail.has_draft || Boolean(busy)}><BadgeCheck size={14} />发布版本</button>
                    </>
                  )}
                </div>
              </header>

              <nav className="strategy-tabs" aria-label="策略详情">
                {tabs.map(({ id, label, icon: Icon }) => {
                  const active = tab === id
                  return (
                    <button key={id} className={`ct-strategy-tab ${active ? 'is-active' : ''}`} onClick={() => setTab(id)}>
                      {active && (
                        <motion.span
                          layoutId="strategy-tab-pill"
                          className="ct-strategy-tab__pill"
                          transition={SPRING_SMOOTH}
                          aria-hidden="true"
                        />
                      )}
                      <Icon size={14} />
                      <span>{label}</span>
                    </button>
                  )
                })}
              </nav>

              <div className="strategy-tab-content">
                {tab === 'rules' && <RulesEditor detail={detail} name={name} document={document} setName={(value) => { setName(value); setDirty(true) }} mutate={mutateDocument} onReplace={(next) => { setDocument(next); setDirty(true) }} />}
                {tab === 'signals' && <SignalsPanel key={detail.id} client={client} detail={detail} context={context} reportJobs={reportJobs} reportSets={reportSets} signals={signals} setSignals={setSignals} reload={() => loadDetail(detail.id)} perform={perform} />}
                {tab === 'versions' && <VersionsPanel key={detail.id} client={client} detail={detail} />}
                {tab === 'assignments' && <AssignmentsPanel key={detail.id} client={client} detail={detail} context={context} reload={() => loadDetail(detail.id)} perform={perform} />}
                {tab === 'backtests' && <BacktestsPanel key={detail.id} client={client} detail={detail} context={context} reportJobs={reportJobs} backtests={backtests} busy={busy} reload={() => loadDetail(detail.id)} perform={perform} />}
                {tab === 'governance' && <GovernancePanel key={detail.id} client={client} detail={detail} backtests={backtests} verifications={verifications} events={events} bindings={bindings} methodologyDashboard={methodologyDashboard} reload={() => loadDetail(detail.id)} perform={perform} />}
              </div>
            </>
          )}
        </section>
      </div>

      {publishOpen && detail && document && <PublishReview detail={detail} document={document} busy={busy === 'publish'} onCancel={() => setPublishOpen(false)} onPublish={publish} />}
    </main>
  )
}
