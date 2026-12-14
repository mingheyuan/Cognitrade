import { useEffect, useState } from 'react'
import { AnimatePresence, motion } from 'motion/react'
import {
  Activity,
  ArrowUpCircle,
  CheckCircle2,
  Clock,
  Database,
  KeyRound,
  ShieldCheck,
  Stethoscope,
  Trash2,
  X,
  XCircle,
} from 'lucide-react'
import { toast } from 'sonner'
import {
  cognitradeApi,
  getStoredApiBase,
  getStoredToken,
  setStoredApiBase,
  setStoredToken,
} from '../../lib/api'
import type {
  DomainPackRecord,
  MemoryRecord,
  RunApprovalRecord,
  RunRecord,
  SystemStatusResponse,
} from '../../types/quant'
import { SegmentedTabs } from '../motion/SegmentedTabs'
import { TactileButton, type ButtonMorphState } from '../motion/TactileButton'
import { CustomSelect } from '../ui/CustomSelect'

interface GovernanceDrawerProps {
  open: boolean
  connectionMode: 'live' | 'snapshot'
  systemStatus?: SystemStatusResponse
  runs?: RunRecord[]
  activeRunId?: string
  domainPacks?: DomainPackRecord[]
  memories?: MemoryRecord[]
  onClose: () => void
  onConnected: () => void
  onRefresh?: () => void
}

type GovTab = 'auth' | 'approvals' | 'memory' | 'ops'

const GOV_TABS = [
  { value: 'auth' as const, label: '鉴权与策略' },
  { value: 'approvals' as const, label: '运行审批流' },
  { value: 'memory' as const, label: '领域包与记忆' },
  { value: 'ops' as const, label: '诊断与运维' },
]

export function GovernanceDrawer({
  open,
  connectionMode,
  systemStatus,
  runs = [],
  activeRunId = '',
  domainPacks = [],
  memories = [],
  onClose,
  onConnected,
  onRefresh,
}: GovernanceDrawerProps) {
  const [tab, setTab] = useState<GovTab>('auth')
  const [token, setToken] = useState(() => getStoredToken())
  const [apiBase, setApiBase] = useState(() => getStoredApiBase())
  const [testState, setTestState] = useState<ButtonMorphState>('idle')

  // Approvals state
  const [approvalRunId, setApprovalRunId] = useState(
    () => activeRunId || runs[0]?.run_id || '01M9J1FHYWTPMNZD9C9JNCBZGZ',
  )
  const [approvals, setApprovals] = useState<RunApprovalRecord[]>([])
  const [nodeId, setNodeId] = useState('')
  const [capability, setCapability] = useState('finance.uzi.portfolio.report.compose')
  const [approvalId, setApprovalId] = useState('')
  const [approveReason, setApproveReason] = useState('人工复核通过，准予继续执行')

  // Diagnostics JSON preview
  const [diagOutput, setDiagOutput] = useState<string>('')

  useEffect(() => {
    if (activeRunId) setApprovalRunId(activeRunId)
  }, [activeRunId])

  useEffect(() => {
    if (!open || tab !== 'approvals' || connectionMode !== 'live' || !approvalRunId) return
    let cancelled = false
    ;(async () => {
      try {
        const list = await cognitradeApi.listRunApprovals(approvalRunId)
        if (!cancelled) setApprovals(list || [])
      } catch {
        if (!cancelled) setApprovals([])
      }
    })()
    return () => {
      cancelled = true
    }
  }, [open, tab, connectionMode, approvalRunId])

  const requireLive = () => {
    if (connectionMode !== 'live') {
      toast.warning('请先在「鉴权与策略」填入 Token 连接 Live API')
      return false
    }
    return true
  }

  const handleSaveAndTest = async () => {
    if (testState !== 'idle') return
    setTestState('loading')
    setStoredToken(token)
    setStoredApiBase(apiBase)
    try {
      const st = await cognitradeApi.getSystemStatus()
      setTestState('success')
      onConnected()
      toast.success('Cognitrade 后端连接成功', {
        description: `模型 ${st.default_model || 'DeepSeek'} · 累计运行 ${st.total_runs ?? 0} 次`,
      })
      window.setTimeout(() => setTestState('idle'), 900)
    } catch (err) {
      setTestState('idle')
      toast.error('后端鉴权测试未通过', {
        description: err instanceof Error ? err.message : '请核对 COGNITRADE_API_TOKEN 或代理状态',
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
            aria-label="系统治理与实盘连接配置"
            initial={{ x: '100%' }}
            animate={{ x: 0 }}
            exit={{ x: '100%' }}
            transition={{ type: 'spring', stiffness: 360, damping: 36 }}
            onClick={(e) => e.stopPropagation()}
            className="flex h-full w-full max-w-2xl flex-col justify-between overflow-y-auto border-l border-[var(--card-border)] bg-[var(--card)] p-5 shadow-2xl"
          >
            <div className="space-y-4">
              <div className="flex items-center justify-between border-b border-[var(--border)] pb-3">
                <div>
                  <h2 className="text-base font-bold text-[var(--fg)]">系统治理、审批与运维中心</h2>
                  <p className="text-xs text-[var(--muted)]">
                    Runtime Auth · Run Approvals · Domain Packs & Memory · Doctor Diagnostics
                  </p>
                </div>
                <TactileButton size="sm" variant="secondary" onClick={onClose}>
                  <X className="h-3.5 w-3.5" />
                </TactileButton>
              </div>

              <SegmentedTabs
                id="gov-tabs"
                options={GOV_TABS}
                value={tab}
                onChange={setTab}
                ariaLabel="系统治理分类"
                className="w-full justify-between"
              />

              {/* TAB 1: AUTH & POLICY */}
              {tab === 'auth' && (
                <div className="space-y-3 text-xs">
                  <div className="linear-surface space-y-3 rounded-2xl p-3.5">
                    <div className="flex items-center justify-between">
                      <span className="font-semibold text-[var(--fg)]">1. Cognitrade API 鉴权连接</span>
                      <span
                        className={`rounded px-2 py-0.5 tabular-mono ${
                          connectionMode === 'live'
                            ? 'bg-[color-mix(in_srgb,var(--success)_14%,transparent)] text-[var(--success)]'
                            : 'bg-[color-mix(in_srgb,var(--warning)_14%,transparent)] text-[var(--warning)]'
                        }`}
                      >
                        {connectionMode === 'live' ? 'Live Connected' : 'Snapshot Mode'}
                      </span>
                    </div>

                    <div>
                      <label htmlFor="api-token-input" className="mb-1 block text-[var(--muted)]">
                        API Bearer Token (仅保存在当前会话 sessionStorage)
                      </label>
                      <input
                        id="api-token-input"
                        type="password"
                        value={token}
                        onChange={(e) => setToken(e.target.value)}
                        placeholder="输入 COGNITRADE_API_TOKEN"
                        className="w-full rounded-xl border border-[var(--border)] bg-[var(--surface)] px-3 py-2 text-xs text-[var(--fg)] tabular-mono outline-none"
                      />
                    </div>

                    <div>
                      <label htmlFor="api-base-input" className="mb-1 block text-[var(--muted)]">
                        API Base URL (留空默认同源 Vite / Nginx 代理 → 8080)
                      </label>
                      <input
                        id="api-base-input"
                        type="text"
                        value={apiBase}
                        onChange={(e) => setApiBase(e.target.value)}
                        placeholder="默认同源 (/api/v1, /api/v2)"
                        className="w-full rounded-xl border border-[var(--border)] bg-[var(--surface)] px-3 py-2 text-xs text-[var(--fg)] tabular-mono outline-none"
                      />
                    </div>

                    <TactileButton
                      variant="primary"
                      className="w-full"
                      morphState={testState}
                      loadingLabel="测试连通性..."
                      successLabel="已同步实盘"
                      onClick={handleSaveAndTest}
                    >
                      <KeyRound className="h-3.5 w-3.5" />
                      <span>测试连接并同步实盘</span>
                    </TactileButton>
                  </div>

                  <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
                    <div className="linear-surface space-y-2 rounded-2xl p-3.5">
                      <div className="font-semibold text-[var(--fg)]">2. LLM Provider & Runtime</div>
                      <div className="flex justify-between text-[var(--muted)]">
                        <span>当前模型</span>
                        <span className="text-[var(--fg)] tabular-mono">{systemStatus?.default_model || 'DeepSeek-V4.1-Flash'}</span>
                      </div>
                      <div className="flex justify-between text-[var(--muted)]">
                        <span>Provider</span>
                        <span className="text-[var(--fg)] tabular-mono">{systemStatus?.provider_name || 'MetaSK / codex'}</span>
                      </div>
                      <div className="flex justify-between text-[var(--muted)]">
                        <span>历史运行数</span>
                        <span className="text-[var(--success)] tabular-mono">{systemStatus?.total_runs ?? 7} Runs</span>
                      </div>
                    </div>

                    <div className="linear-surface space-y-2 rounded-2xl p-3.5">
                      <div className="font-semibold text-[var(--fg)]">3. 人工确认与仓位硬上限</div>
                      <div className="flex justify-between text-[var(--muted)]">
                        <span>单票持仓上限</span>
                        <span className="text-[var(--fg)] tabular-mono">12.00%</span>
                      </div>
                      <div className="flex justify-between text-[var(--muted)]">
                        <span>盲目自动下单</span>
                        <span className="rounded bg-[color-mix(in_srgb,var(--error)_14%,transparent)] px-1.5 py-0.5 text-[var(--error)]">
                          已物理禁用
                        </span>
                      </div>
                      <div className="flex justify-between text-[var(--muted)]">
                        <span>缺口 / Critical 拦截</span>
                        <span className="rounded bg-[color-mix(in_srgb,var(--warning)_14%,transparent)] px-1.5 py-0.5 text-[var(--warning)]">
                          强制勾选覆盖
                        </span>
                      </div>
                    </div>
                  </div>
                </div>
              )}

              {/* TAB 2: RUN APPROVALS */}
              {tab === 'approvals' && (
                <div className="space-y-3 text-xs">
                  <div className="flex items-center justify-between gap-2">
                    <div className="flex-1">
                      <label className="mb-1 block text-[var(--muted)]">选择 Run 查看或审批挂起节点</label>
                      <CustomSelect
                        id="gov-approval-run"
                        ariaLabel="选择审批 Run"
                        value={approvalRunId}
                        onChange={setApprovalRunId}
                        className="w-full"
                        options={
                          runs.length > 0
                            ? runs.map((r) => ({
                                value: r.run_id,
                                label: r.run_id.slice(0, 12),
                                sublabel: r.intent || '',
                                badge: r.status,
                              }))
                            : [{ value: approvalRunId, label: approvalRunId.slice(0, 12), badge: 'Ready' }]
                        }
                      />
                    </div>
                  </div>

                  {approvals.length > 0 ? (
                    <div className="space-y-2">
                      {approvals.map((ap) => (
                        <div key={ap.approval_id} className="flex flex-wrap items-center justify-between gap-2 rounded-xl border border-[var(--border)] bg-[var(--surface)] p-3">
                          <div>
                            <div className="font-semibold text-[var(--fg)] tabular-mono">
                              Node {ap.node_id} · {ap.status}
                            </div>
                            <div className="text-[var(--muted)]">{ap.capability || ap.approval_id}</div>
                          </div>
                          <div className="flex gap-1.5">
                            <TactileButton
                              size="sm"
                              variant="primary"
                              onClick={async () => {
                                if (!requireLive()) return
                                try {
                                  await cognitradeApi.approveRunNode(approvalRunId, {
                                    node_id: ap.node_id,
                                    capability: ap.capability || capability,
                                    approval_id: ap.approval_id,
                                    reason: approveReason,
                                  })
                                  onRefresh?.()
                                  toast.success(`已放行节点 ${ap.node_id}`)
                                } catch (err) {
                                  toast.error('放行失败', { description: err instanceof Error ? err.message : '' })
                                }
                              }}
                            >
                              <CheckCircle2 className="h-3.5 w-3.5" />
                              <span>通过</span>
                            </TactileButton>
                            <TactileButton
                              size="sm"
                              variant="secondary"
                              onClick={async () => {
                                if (!requireLive()) return
                                try {
                                  await cognitradeApi.rejectRunApproval(approvalRunId, ap.approval_id, '人工驳回节点')
                                  onRefresh?.()
                                  toast.info(`已驳回节点 ${ap.node_id}`)
                                } catch (err) {
                                  toast.error('驳回失败', { description: err instanceof Error ? err.message : '' })
                                }
                              }}
                            >
                              <XCircle className="h-3.5 w-3.5 text-[var(--error)]" />
                              <span>驳回</span>
                            </TactileButton>
                          </div>
                        </div>
                      ))}
                    </div>
                  ) : (
                    <div className="rounded-xl border border-dashed border-[var(--border)] p-4 text-center text-[var(--muted)]">
                      该 Run 当前无待处理的挂起审批；如有 waiting_approval 节点，可在下方手动填入审批单放行：
                    </div>
                  )}

                  <div className="linear-surface space-y-2 rounded-xl p-3">
                    <div className="font-semibold text-[var(--fg)]">手动节点审批放行 (POST /admin/runs/{'{id}'}/approvals)</div>
                    <div className="grid grid-cols-1 gap-2 sm:grid-cols-3">
                      <input
                        type="text"
                        value={nodeId}
                        onChange={(e) => setNodeId(e.target.value)}
                        placeholder="node_id"
                        className="rounded-lg border border-[var(--border)] bg-[var(--surface)] px-2.5 py-1.5 text-xs text-[var(--fg)] tabular-mono outline-none"
                      />
                      <input
                        type="text"
                        value={approvalId}
                        onChange={(e) => setApprovalId(e.target.value)}
                        placeholder="approval_id"
                        className="rounded-lg border border-[var(--border)] bg-[var(--surface)] px-2.5 py-1.5 text-xs text-[var(--fg)] tabular-mono outline-none"
                      />
                      <input
                        type="text"
                        value={capability}
                        onChange={(e) => setCapability(e.target.value)}
                        placeholder="capability"
                        className="rounded-lg border border-[var(--border)] bg-[var(--surface)] px-2.5 py-1.5 text-xs text-[var(--fg)] tabular-mono outline-none"
                      />
                    </div>
                    <div className="flex gap-2">
                      <input
                        type="text"
                        value={approveReason}
                        onChange={(e) => setApproveReason(e.target.value)}
                        placeholder="审批备注 reason"
                        className="flex-1 rounded-lg border border-[var(--border)] bg-[var(--surface)] px-2.5 py-1.5 text-xs text-[var(--fg)] outline-none"
                      />
                      <TactileButton
                        size="sm"
                        variant="primary"
                        onClick={async () => {
                          if (!requireLive()) return
                          if (!nodeId.trim() || !approvalId.trim()) {
                            toast.error('请填写 node_id 与 approval_id')
                            return
                          }
                          try {
                            await cognitradeApi.approveRunNode(approvalRunId, {
                              node_id: nodeId.trim(),
                              capability: capability.trim(),
                              approval_id: approvalId.trim(),
                              reason: approveReason.trim() || '人工确认放行',
                            })
                            onRefresh?.()
                            toast.success('已提交节点放行')
                          } catch (err) {
                            toast.error('审批失败', { description: err instanceof Error ? err.message : '' })
                          }
                        }}
                      >
                        提交放行
                      </TactileButton>
                    </div>
                  </div>
                </div>
              )}

              {/* TAB 3: DOMAIN PACKS & MEMORY */}
              {tab === 'memory' && (
                <div className="space-y-3 text-xs">
                  <div className="linear-surface space-y-2 rounded-xl p-3">
                    <div className="font-semibold text-[var(--fg)]">已加载专业 DomainPacks ({domainPacks.length || 1})</div>
                    {(domainPacks.length > 0
                      ? domainPacks
                      : [
                          {
                            domain_id: 'finance_ashare',
                            version: '0.7.0',
                            description: 'A-share evidence-backed professional research pack.',
                            capabilities: [{ capability: 'finance.uzi.native.analyze_stock' }],
                          },
                        ]
                    ).map((dp) => (
                      <div key={dp.domain_id} className="flex items-center justify-between rounded-lg border border-[var(--border)] bg-[var(--surface)] px-3 py-2">
                        <div>
                          <div className="font-semibold text-[var(--fg)] tabular-mono">
                            {dp.domain_id} · v{dp.version}
                          </div>
                          <div className="text-[var(--muted)]">{dp.description}</div>
                        </div>
                        <span className="rounded bg-[color-mix(in_srgb,var(--primary)_14%,transparent)] px-2 py-0.5 text-[var(--primary)] tabular-mono">
                          {dp.capabilities?.length ?? 1} caps
                        </span>
                      </div>
                    ))}
                  </div>

                  <div className="linear-surface space-y-2.5 rounded-xl p-3">
                    <div className="flex items-center justify-between">
                      <span className="font-semibold text-[var(--fg)]">Agent OS 长期记忆池 ({memories.length})</span>
                      <TactileButton
                        size="sm"
                        variant="secondary"
                        onClick={async () => {
                          if (!requireLive()) return
                          try {
                            await cognitradeApi.expireMemory()
                            onRefresh?.()
                            toast.success('已清理过期记忆条目')
                          } catch (err) {
                            toast.error('清理失败', { description: err instanceof Error ? err.message : '' })
                          }
                        }}
                      >
                        <Clock className="h-3 w-3" />
                        <span>清理过期记忆</span>
                      </TactileButton>
                    </div>

                    {memories.length > 0 ? (
                      <div className="max-h-64 space-y-2 overflow-y-auto">
                        {memories.map((m) => (
                          <div key={m.memory_id} className="space-y-1.5 rounded-lg border border-[var(--border)] bg-[var(--surface)] p-2.5">
                            <div className="flex items-center justify-between">
                              <span className="font-semibold text-[var(--fg)] tabular-mono">
                                {m.layer} · {m.memory_type || 'memory'}
                              </span>
                              <div className="flex gap-1">
                                <TactileButton
                                  size="sm"
                                  variant="secondary"
                                  onClick={async () => {
                                    if (!requireLive()) return
                                    try {
                                      await cognitradeApi.promoteMemory(m.memory_id)
                                      onRefresh?.()
                                      toast.success('记忆已晋升至语义层')
                                    } catch (err) {
                                      toast.error('晋升失败', { description: err instanceof Error ? err.message : '' })
                                    }
                                  }}
                                >
                                  <ArrowUpCircle className="h-3 w-3 text-[var(--success)]" />
                                  <span>晋升</span>
                                </TactileButton>
                                <TactileButton
                                  size="sm"
                                  variant="ghost"
                                  onClick={async () => {
                                    if (!requireLive()) return
                                    try {
                                      await cognitradeApi.revokeMemory(m.memory_id)
                                      onRefresh?.()
                                      toast.info('记忆已撤销')
                                    } catch (err) {
                                      toast.error('撤销失败', { description: err instanceof Error ? err.message : '' })
                                    }
                                  }}
                                >
                                  <Trash2 className="h-3 w-3 text-[var(--error)]" />
                                </TactileButton>
                              </div>
                            </div>
                            <div className="text-[var(--muted)]">
                              {String((m.content as { conclusion?: string })?.conclusion || JSON.stringify(m.content || {}).slice(0, 140))}
                            </div>
                          </div>
                        ))}
                      </div>
                    ) : (
                      <div className="rounded-lg border border-dashed border-[var(--border)] p-4 text-center text-[var(--muted)]">
                        连接 Live API 后可检视、晋升（Episodic → Semantic）或撤销 Agent 投研记忆。
                      </div>
                    )}
                  </div>
                </div>
              )}

              {/* TAB 4: DOCTOR & ADMIN OPS */}
              {tab === 'ops' && (
                <div className="space-y-3 text-xs">
                  <div className="grid grid-cols-1 gap-2 sm:grid-cols-2">
                    <TactileButton
                      variant="primary"
                      onClick={async () => {
                        if (!requireLive()) return
                        try {
                          const res = await cognitradeApi.runSystemDoctor()
                          setDiagOutput(JSON.stringify(res, null, 2))
                          toast.success('System Doctor 诊断完成')
                        } catch (err) {
                          toast.error('诊断失败', { description: err instanceof Error ? err.message : '' })
                        }
                      }}
                    >
                      <Stethoscope className="h-3.5 w-3.5" />
                      <span>运行 System Doctor</span>
                    </TactileButton>

                    <TactileButton
                      variant="secondary"
                      onClick={async () => {
                        if (!requireLive()) return
                        try {
                          const res = await cognitradeApi.runSystemChecks()
                          setDiagOutput(JSON.stringify(res, null, 2))
                          toast.success('系统完整性检查完成')
                        } catch (err) {
                          toast.error('自检失败', { description: err instanceof Error ? err.message : '' })
                        }
                      }}
                    >
                      <ShieldCheck className="h-3.5 w-3.5" />
                      <span>运行系统自检 Checks</span>
                    </TactileButton>

                    <TactileButton
                      variant="secondary"
                      onClick={async () => {
                        if (!requireLive()) return
                        try {
                          const res = await cognitradeApi.runSchedulerTick()
                          setDiagOutput(JSON.stringify(res, null, 2))
                          onRefresh?.()
                          toast.success(`调度器 Tick 已触发 · ${res.count ?? 0} 个任务`)
                        } catch (err) {
                          toast.error('Tick 触发失败', { description: err instanceof Error ? err.message : '' })
                        }
                      }}
                    >
                      <Activity className="h-3.5 w-3.5" />
                      <span>手动触发策略调度 Tick</span>
                    </TactileButton>

                    <TactileButton
                      variant="secondary"
                      onClick={async () => {
                        if (!requireLive()) return
                        try {
                          const res = await cognitradeApi.cleanupArtifacts()
                          setDiagOutput(JSON.stringify(res, null, 2))
                          toast.success('过期 Artifacts 已清理')
                        } catch (err) {
                          toast.error('清理失败', { description: err instanceof Error ? err.message : '' })
                        }
                      }}
                    >
                      <Trash2 className="h-3.5 w-3.5" />
                      <span>清理过期 Artifacts</span>
                    </TactileButton>

                    <TactileButton
                      variant="secondary"
                      className="sm:col-span-2"
                      onClick={async () => {
                        if (!requireLive()) return
                        try {
                          const res = await cognitradeApi.reindexQdrant()
                          setDiagOutput(JSON.stringify(res, null, 2))
                          toast.success('Qdrant 向量索引重建已触发')
                        } catch (err) {
                          toast.error('重建索引失败', { description: err instanceof Error ? err.message : '' })
                        }
                      }}
                    >
                      <Database className="h-3.5 w-3.5" />
                      <span>重建 Qdrant 向量索引 (/admin/qdrant/reindex)</span>
                    </TactileButton>
                  </div>

                  {diagOutput ? (
                    <pre className="max-h-72 overflow-auto rounded-xl border border-[var(--border)] bg-[var(--surface)] p-3 text-xs text-[var(--fg)] tabular-mono">
                      {diagOutput}
                    </pre>
                  ) : (
                    <div className="rounded-xl border border-dashed border-[var(--border)] p-5 text-center text-[var(--muted)]">
                      点击上方按钮即可运行 System Doctor、完整性自检、调度器 Tick 或 Qdrant 重建索引，返回结果将实时显示于此。
                    </div>
                  )}
                </div>
              )}
            </div>

            <TactileButton variant="secondary" className="mt-4 w-full" onClick={onClose}>
              返回工作台
            </TactileButton>
          </motion.aside>
        </motion.div>
      )}
    </AnimatePresence>
  )
}
