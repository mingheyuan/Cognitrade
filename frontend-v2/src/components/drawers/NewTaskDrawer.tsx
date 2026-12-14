import { useEffect, useState } from 'react'
import { AnimatePresence, motion } from 'motion/react'
import { Database, FileText, Plus, Search, Sparkles, X } from 'lucide-react'
import { toast } from 'sonner'
import { cognitradeApi } from '../../lib/api'
import type { ChatThreadRecord, RunRecord, SecuritySearchResult } from '../../types/quant'
import { SegmentedTabs } from '../motion/SegmentedTabs'
import { TactileButton, type ButtonMorphState } from '../motion/TactileButton'
import { CustomSelect } from '../ui/CustomSelect'

export type NewTaskTab = 'run' | 'pit' | 'holding'

interface NewTaskDrawerProps {
  open: boolean
  initialTab?: NewTaskTab
  runs: RunRecord[]
  chatThreads: ChatThreadRecord[]
  connectionMode: 'live' | 'snapshot'
  onClose: () => void
  onRunCreated: (runId: string) => void
  onJobCreated: () => void
  onBatchCreated: () => void
}

const TAB_OPTIONS = [
  { value: 'run' as const, label: 'AI 投研 / 对话' },
  { value: 'pit' as const, label: 'PIT 数据采集' },
  { value: 'holding' as const, label: '基金持仓研报' },
]

const PROFILE_OPTIONS = [
  { value: 'fast', label: 'Fast · 快速概览', badge: '~1m' },
  { value: 'medium', label: 'Medium · 标准全维', badge: '~4m' },
  { value: 'deep', label: 'Deep · 深度圆桌', badge: '~8m' },
]

const PRESET_QUERIES = [
  { label: '易方达蓝筹 005827', text: '分析基金 005827 易方达蓝筹精选的前十大持仓组合，给出买点区间与风险提示' },
  { label: '贵州茅台 600519', text: '深度分析 600519.SH 贵州茅台 UZI 22+6+12 维度与当前估值安全边际' },
  { label: '招商半导体 020464', text: '使用冻结数据分析 招商中证半导体产业ETF发起式联接A (020464) 的核心重仓股' },
]

export function NewTaskDrawer({
  open,
  initialTab = 'run',
  runs,
  chatThreads,
  connectionMode,
  onClose,
  onRunCreated,
  onJobCreated,
  onBatchCreated,
}: NewTaskDrawerProps) {
  const [tab, setTab] = useState<NewTaskTab>(initialTab)
  const [submitState, setSubmitState] = useState<ButtonMorphState>('idle')

  // Tab 1: AI Run / Chat
  const [searchTerm, setSearchTerm] = useState('')
  const [searchResults, setSearchResults] = useState<SecuritySearchResult[]>([])
  const [threadId, setThreadId] = useState('__new_run__')
  const [userQuery, setUserQuery] = useState(PRESET_QUERIES[0].text)
  const [profile, setProfile] = useState('medium')

  // Tab 2: PIT Collection Job
  const [pitSymbols, setPitSymbols] = useState('600519.SH, 000858.SZ, 300750.SZ')
  const [assetFamily, setAssetFamily] = useState<'auto' | 'equity' | 'fund'>('auto')
  const [startDate, setStartDate] = useState('2026-11-01')
  const [endDate, setEndDate] = useState('2026-11-29')
  const [pitMode, setPitMode] = useState<'missing_or_stale' | 'force_all'>('missing_or_stale')

  // Tab 3: Holding Reports Batch
  const [sourceRunId, setSourceRunId] = useState(() => runs[0]?.run_id || '01M9J1FHYWTPMNZD9C9JNCBZGZ')
  const [fundCode, setFundCode] = useState('005827')
  const [holdingProfile, setHoldingProfile] = useState<'fast' | 'medium' | 'deep'>('medium')
  const [confirmStale, setConfirmStale] = useState(false)

  useEffect(() => {
    if (open) {
      setTab(initialTab)
      setSubmitState('idle')
      if (runs[0]?.run_id) setSourceRunId(runs[0].run_id)
    }
  }, [open, initialTab, runs])

  useEffect(() => {
    if (!open || connectionMode !== 'live') return
    const q = searchTerm.trim()
    if (!q) {
      setSearchResults([])
      return
    }
    const timer = window.setTimeout(async () => {
      try {
        const res = await cognitradeApi.searchSecurities(q, 6)
        setSearchResults(res.results || [])
      } catch {
        setSearchResults([])
      }
    }, 260)
    return () => window.clearTimeout(timer)
  }, [searchTerm, open, connectionMode])

  const appendSymbol = (sym: string) => {
    if (tab === 'pit') {
      const existing = pitSymbols
        .split(/[\s,，]+/)
        .map((s) => s.trim())
        .filter(Boolean)
      if (!existing.includes(sym)) {
        setPitSymbols([...existing, sym].join(', '))
      }
    } else if (tab === 'holding' && /^\d{6}/.test(sym)) {
      setFundCode(sym.slice(0, 6))
    } else {
      setUserQuery((prev) => `${prev.trim()} ${sym}`.trim())
    }
  }

  const handleSubmit = async () => {
    if (submitState !== 'idle') return
    if (connectionMode !== 'live') {
      toast.warning('当前处于只读快照模式', {
        description: '请先点击顶部栏「快照模式 · 鉴权」输入 COGNITRADE_API_TOKEN 启用真实任务下发',
      })
      return
    }

    setSubmitState('loading')
    try {
      if (tab === 'run') {
        if (!userQuery.trim()) throw new Error('请输入投研指令或标的描述')
        let createdRunId = ''
        if (threadId === '__new_run__') {
          const res = await cognitradeApi.createRun({
            user_query: userQuery.trim(),
            constraints: { research_profile: profile },
          })
          createdRunId = String(res.run_id || '')
        } else {
          const res = await cognitradeApi.submitChatResearch(threadId, {
            user_query: userQuery.trim(),
            constraints: { research_profile: profile },
          })
          createdRunId = String((res as { run_id?: string }).run_id || '')
        }
        setSubmitState('success')
        toast.success('AI 投研任务已提交', {
          description: createdRunId ? `Run ${createdRunId} 已进入执行流` : '已提交至 Agent OS',
        })
        if (createdRunId) onRunCreated(createdRunId)
        window.setTimeout(() => {
          onClose()
          setSubmitState('idle')
        }, 420)
        return
      }

      if (tab === 'pit') {
        const symbols = pitSymbols
          .split(/[\s,，]+/)
          .map((s) => s.trim().toUpperCase())
          .filter(Boolean)
        if (symbols.length === 0) throw new Error('请至少输入一个证券或基金代码')
        const job = await cognitradeApi.createCollectionJob({
          symbols,
          start_date: startDate,
          end_date: endDate,
          dimensions: 'all',
          mode: pitMode,
          max_concurrency: 5,
          publish_when_complete: false,
          asset_family: assetFamily,
        })
        setSubmitState('success')
        if (Array.isArray(job.created_jobs) || Array.isArray(job.reused_jobs)) {
          const createdCount = job.created_jobs?.length ?? 0
          const reusedCount = job.reused_jobs?.length ?? 0
          const skippedCount = job.skipped_non_trading_days?.length ?? 0
          toast.success('基金多日采集任务已排队', {
            description: `已按交易日拆分：新建 ${createdCount} 个单日基金任务${
              reusedCount > 0 ? `，复用 ${reusedCount} 个进行中任务` : ''
            }${skippedCount > 0 ? `（跳过 ${skippedCount} 个非交易日）` : ''}`,
          })
        } else {
          toast.success('PIT 数据采集任务已排队', {
            description: `Job ${job.job_id || job.id || ''} · ${symbols.join(', ')}`,
          })
        }
        onJobCreated()
        window.setTimeout(() => {
          onClose()
          setSubmitState('idle')
        }, 420)
        return
      }

      if (!/^\d{6}$/.test(fundCode.trim())) {
        throw new Error('基金代码须为 6 位数字（如 005827 或 020464）')
      }
      const batch = await cognitradeApi.createHoldingReports(sourceRunId, {
        fund_code: fundCode.trim(),
        profile: holdingProfile,
        top_n: 10,
        confirm_stale: confirmStale,
      })
      setSubmitState('success')
      toast.success('基金十大持仓报告批次已创建', {
        description: `Batch ${batch.batch_id} · 基金 ${fundCode.trim()}`,
      })
      onBatchCreated()
      window.setTimeout(() => {
        onClose()
        setSubmitState('idle')
      }, 420)
    } catch (err) {
      setSubmitState('idle')
      toast.error('创建任务失败', {
        description: err instanceof Error ? err.message : '请检查参数或后端服务状态',
      })
    }
  }

  return (
    <AnimatePresence>
      {open && (
        <motion.div
          initial={{ opacity: 0 }}
          animate={{ opacity: 1 }}
          exit={{ opacity: 0 }}
          transition={{ duration: 0.2 }}
          onClick={onClose}
          className="fixed inset-0 z-50 flex justify-end bg-black/55 backdrop-blur-sm"
        >
          <motion.aside
            role="dialog"
            aria-modal="true"
            aria-label="新建量化任务"
            initial={{ x: '100%' }}
            animate={{ x: 0 }}
            exit={{ x: '100%' }}
            transition={{ type: 'spring', stiffness: 360, damping: 36 }}
            onClick={(e) => e.stopPropagation()}
            className="flex h-full w-full max-w-lg flex-col justify-between overflow-y-auto border-l border-[var(--card-border)] bg-[var(--card)] p-5 shadow-2xl"
          >
            <div className="space-y-4">
              <div className="flex items-start justify-between gap-3 border-b border-[var(--border)] pb-3">
                <div>
                  <div className="flex items-center gap-2">
                    <span className="rounded bg-[color-mix(in_srgb,var(--primary)_14%,transparent)] px-2 py-0.5 text-xs text-[var(--primary)] tabular-mono">
                      Task Launcher
                    </span>
                    <span
                      className={`rounded px-2 py-0.5 text-xs ${
                        connectionMode === 'live'
                          ? 'bg-[color-mix(in_srgb,var(--success)_14%,transparent)] text-[var(--success)]'
                          : 'bg-[color-mix(in_srgb,var(--warning)_14%,transparent)] text-[var(--warning)]'
                      }`}
                    >
                      {connectionMode === 'live' ? 'Live 实盘模式' : '快照只读模式'}
                    </span>
                  </div>
                  <h2 className="mt-1.5 text-base font-bold text-[var(--fg)]">新建量化研究 / 数据任务</h2>
                  <p className="mt-0.5 text-xs text-[var(--muted)]">
                    支持全市场任意 A 股、任意权益基金与自定义投研需求，不再局限于 020464
                  </p>
                </div>

                <TactileButton size="sm" variant="secondary" onClick={onClose}>
                  <X className="h-3.5 w-3.5" />
                  <span>Esc</span>
                </TactileButton>
              </div>

              <SegmentedTabs
                id="new-task-tabs"
                options={TAB_OPTIONS}
                value={tab}
                onChange={setTab}
                ariaLabel="选择新建任务类型"
                className="w-full justify-between"
              />

              {/* Universal Market Symbol Search Helper */}
              <div className="linear-surface space-y-2 rounded-xl p-3 text-xs">
                <div className="flex items-center gap-2">
                  <Search className="h-3.5 w-3.5 text-[var(--muted)]" />
                  <input
                    type="text"
                    value={searchTerm}
                    onChange={(e) => setSearchTerm(e.target.value)}
                    placeholder="检索全市场代码或名称插入 (如 600519 / 005827 / 宁德时代)..."
                    className="w-full bg-transparent text-xs text-[var(--fg)] outline-none placeholder:text-[var(--placeholder)]"
                  />
                </div>
                {searchResults.length > 0 && (
                  <div className="flex flex-wrap gap-1.5 border-t border-[var(--border)] pt-2">
                    {searchResults.map((item) => (
                      <button
                        key={item.symbol}
                        type="button"
                        onClick={() => appendSymbol(item.symbol)}
                        className="inline-flex cursor-pointer items-center gap-1 rounded-lg border border-[var(--border)] bg-[var(--surface)] px-2 py-1 text-xs text-[var(--fg)] hover:border-[var(--primary)]"
                      >
                        <Plus className="h-3 w-3 text-[var(--primary)]" />
                        <span className="tabular-mono">{item.symbol}</span>
                        <span className="text-[var(--muted)]">{item.name}</span>
                      </button>
                    ))}
                  </div>
                )}
              </div>

              {/* TAB 1: AI RUN / CHAT */}
              {tab === 'run' && (
                <div className="space-y-3 text-xs">
                  <div className="flex items-end gap-2">
                    <div className="flex-1">
                      <label className="mb-1 block text-[var(--muted)]">对话线程上下文 (可选多轮追问)</label>
                      <CustomSelect
                        id="new-task-thread"
                        ariaLabel="对话线程"
                        value={threadId}
                        onChange={setThreadId}
                        className="w-full"
                        options={[
                          { value: '__new_run__', label: '新建独立投研 Run', badge: 'POST /runs' },
                          ...chatThreads.map((t) => ({
                            value: t.thread_id,
                            label: t.thread_label || t.topic_title || t.thread_id.slice(0, 14),
                            sublabel: `${t.turn_count ?? 0}轮`,
                          })),
                        ]}
                      />
                    </div>
                    {connectionMode === 'live' && (
                      <TactileButton
                        size="sm"
                        variant="secondary"
                        onClick={async () => {
                          try {
                            const created = await cognitradeApi.createChatThread()
                            setThreadId(created.thread_id)
                            toast.success('已创建新对话线程', { description: created.thread_id })
                          } catch (err) {
                            toast.error('创建线程失败', {
                              description: err instanceof Error ? err.message : '',
                            })
                          }
                        }}
                      >
                        + 新线程
                      </TactileButton>
                    )}
                  </div>

                  <div>
                    <div className="mb-1 flex items-center justify-between">
                      <label htmlFor="new-run-query" className="text-[var(--muted)]">
                        自然语言投研指令
                      </label>
                      <div className="flex gap-1">
                        {PRESET_QUERIES.map((p) => (
                          <button
                            key={p.label}
                            type="button"
                            onClick={() => setUserQuery(p.text)}
                            className="cursor-pointer rounded border border-[var(--border)] px-1.5 py-0.5 text-xs text-[var(--muted)] hover:border-[var(--primary)] hover:text-[var(--fg)]"
                          >
                            {p.label}
                          </button>
                        ))}
                      </div>
                    </div>
                    <textarea
                      id="new-run-query"
                      rows={4}
                      value={userQuery}
                      onChange={(e) => setUserQuery(e.target.value)}
                      className="w-full rounded-xl border border-[var(--border)] bg-[var(--surface)] p-3 text-xs leading-relaxed text-[var(--fg)] outline-none focus:border-[var(--primary)]"
                    />
                  </div>

                  <div>
                    <label className="mb-1 block text-[var(--muted)]">UZI 研究深度 (research_profile)</label>
                    <CustomSelect
                      id="new-run-profile"
                      ariaLabel="研究深度"
                      value={profile}
                      onChange={setProfile}
                      className="w-full"
                      options={PROFILE_OPTIONS}
                    />
                  </div>
                </div>
              )}

              {/* TAB 2: PIT COLLECTION JOB */}
              {tab === 'pit' && (
                <div className="space-y-3 text-xs">
                  <div>
                    <label htmlFor="pit-symbols-input" className="mb-1 block text-[var(--muted)]">
                      采集标的列表 (逗号或空格分隔)
                    </label>
                    <input
                      id="pit-symbols-input"
                      type="text"
                      value={pitSymbols}
                      onChange={(e) => setPitSymbols(e.target.value)}
                      className="w-full rounded-xl border border-[var(--border)] bg-[var(--surface)] px-3 py-2 text-xs text-[var(--fg)] tabular-mono outline-none focus:border-[var(--primary)]"
                    />
                  </div>

                  <div className="grid grid-cols-2 gap-3">
                    <div>
                      <label htmlFor="pit-start-date" className="mb-1 block text-[var(--muted)]">
                        起始日期
                      </label>
                      <input
                        id="pit-start-date"
                        type="date"
                        value={startDate}
                        onChange={(e) => setStartDate(e.target.value)}
                        className="w-full rounded-xl border border-[var(--border)] bg-[var(--surface)] px-3 py-2 text-xs text-[var(--fg)] tabular-mono outline-none"
                      />
                    </div>
                    <div>
                      <label htmlFor="pit-end-date" className="mb-1 block text-[var(--muted)]">
                        截止日期 (PIT Cutoff)
                      </label>
                      <input
                        id="pit-end-date"
                        type="date"
                        value={endDate}
                        onChange={(e) => setEndDate(e.target.value)}
                        className="w-full rounded-xl border border-[var(--border)] bg-[var(--surface)] px-3 py-2 text-xs text-[var(--fg)] tabular-mono outline-none"
                      />
                    </div>
                  </div>

                  <div className="grid grid-cols-2 gap-3">
                    <div>
                      <label className="mb-1 block text-[var(--muted)]">资产族 (asset_family)</label>
                      <CustomSelect
                        id="pit-asset-family"
                        ariaLabel="资产族"
                        value={assetFamily}
                        onChange={(v) => setAssetFamily(v as 'auto' | 'equity' | 'fund')}
                        className="w-full"
                        options={[
                          { value: 'auto', label: 'auto · 自动识别' },
                          { value: 'equity', label: 'equity · A股个股' },
                          { value: 'fund', label: 'fund · 公募基金' },
                        ]}
                      />
                    </div>
                    <div>
                      <label className="mb-1 block text-[var(--muted)]">采集模式</label>
                      <CustomSelect
                        id="pit-mode"
                        ariaLabel="采集模式"
                        value={pitMode}
                        onChange={(v) => setPitMode(v as 'missing_or_stale' | 'force_all')}
                        className="w-full"
                        options={[
                          { value: 'missing_or_stale', label: '仅补缺失/过期' },
                          { value: 'force_all', label: '全量强制重采' },
                        ]}
                      />
                    </div>
                  </div>

                  <div className="flex items-start gap-2 rounded-xl border border-[var(--border)] bg-[color-mix(in_srgb,var(--fg)_2%,transparent)] p-2.5 text-[var(--muted)]">
                    <Database className="mt-0.5 h-4 w-4 shrink-0 text-[var(--primary)]" />
                    <div className="space-y-1">
                      <div>默认保存为采集草稿：采集完成后需在 PIT 数据基建页面核对并显式确认冻结。</div>
                      {(assetFamily === 'fund' ||
                        (assetFamily === 'auto' && /^\d{6}$/.test(pitSymbols.trim()))) &&
                        startDate < endDate && (
                          <div className="text-[var(--primary)]">
                            基金多日区间将按 A 股交易日自动拆分为单日任务串行排队（missing_or_stale 最多 20 个交易日 / force_all 最多 5 个交易日）。
                          </div>
                        )}
                    </div>
                  </div>
                </div>
              )}

              {/* TAB 3: HOLDING REPORTS BATCH */}
              {tab === 'holding' && (
                <div className="space-y-3 text-xs">
                  <div>
                    <label className="mb-1 block text-[var(--muted)]">来源 Run (包含 fund_snapshot)</label>
                    <CustomSelect
                      id="holding-source-run"
                      ariaLabel="来源运行记录"
                      value={sourceRunId}
                      onChange={setSourceRunId}
                      className="w-full"
                      options={
                        runs.length > 0
                          ? runs.map((r) => ({
                              value: r.run_id,
                              label: r.run_id.slice(0, 12),
                              sublabel: r.intent || 'run',
                              badge: r.status,
                            }))
                          : [{ value: '01M9J1FHYWTPMNZD9C9JNCBZGZ', label: '01M9J1FHYWTP', sublabel: 'uzi_portfolio_batch' }]
                      }
                    />
                  </div>

                  <div className="grid grid-cols-2 gap-3">
                    <div>
                      <label htmlFor="holding-fund-code" className="mb-1 block text-[var(--muted)]">
                        6 位基金代码
                      </label>
                      <input
                        id="holding-fund-code"
                        type="text"
                        maxLength={6}
                        value={fundCode}
                        onChange={(e) => setFundCode(e.target.value)}
                        className="w-full rounded-xl border border-[var(--border)] bg-[var(--surface)] px-3 py-2 text-xs text-[var(--fg)] tabular-mono outline-none"
                      />
                    </div>
                    <div>
                      <label className="mb-1 block text-[var(--muted)]">报告深度</label>
                      <CustomSelect
                        id="holding-profile"
                        ariaLabel="报告深度"
                        value={holdingProfile}
                        onChange={(v) => setHoldingProfile(v as 'fast' | 'medium' | 'deep')}
                        className="w-full"
                        options={PROFILE_OPTIONS}
                      />
                    </div>
                  </div>

                  <label className="flex cursor-pointer items-center gap-2 rounded-xl border border-[var(--border)] p-2.5">
                    <input
                      type="checkbox"
                      checked={confirmStale}
                      onChange={(e) => setConfirmStale(e.target.checked)}
                      className="h-4 w-4 accent-[var(--warning)]"
                    />
                    <span>若基金季报披露超过 180 天仍强制确认继续 (confirm_stale)</span>
                  </label>
                </div>
              )}
            </div>

            <div className="mt-4 space-y-2 border-t border-[var(--border)] pt-4">
              <TactileButton
                variant="primary"
                className="w-full py-2.5 font-semibold"
                morphState={submitState}
                loadingLabel="正在提交任务..."
                successLabel="任务已创建"
                onClick={handleSubmit}
              >
                {tab === 'run' ? (
                  <Sparkles className="h-4 w-4" />
                ) : tab === 'pit' ? (
                  <Database className="h-4 w-4" />
                ) : (
                  <FileText className="h-4 w-4" />
                )}
                <span>
                  {tab === 'run'
                    ? '发起 AI 投研分析 Run'
                    : tab === 'pit'
                      ? '创建 PIT 数据采集任务'
                      : '生成基金十大持仓报告批次'}
                </span>
              </TactileButton>
            </div>
          </motion.aside>
        </motion.div>
      )}
    </AnimatePresence>
  )
}
