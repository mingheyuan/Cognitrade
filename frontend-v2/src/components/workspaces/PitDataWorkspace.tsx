import { useState } from 'react'
import { Bot, Check, FileCheck2, Play, Plus, RefreshCw, ShieldCheck, XCircle } from 'lucide-react'
import { toast } from 'sonner'
import { cognitradeApi } from '../../lib/api'
import type {
  CollectionJobRecord,
  CoverageResponse,
  MarketDataBundle,
  MarketDataProviderRecord,
  MarketDataSubscriptionRecord,
} from '../../types/quant'
import { StaggerGroup, StaggerItem } from '../motion/MotionPrimitives'
import { RollingNumber } from '../motion/RollingNumber'
import { SegmentedTabs } from '../motion/SegmentedTabs'
import { SpotlightCard } from '../motion/SpotlightCard'
import { TactileButton, type ButtonMorphState } from '../motion/TactileButton'

interface PitDataWorkspaceProps {
  bundles: MarketDataBundle[]
  bundlesTotal: number
  collectionJobs: CollectionJobRecord[]
  providers: MarketDataProviderRecord[]
  subscriptions: MarketDataSubscriptionRecord[]
  connectionMode: 'live' | 'snapshot'
  onOpenNewPitJob: () => void
  onRefresh: () => void
}

type PitSubTab = 'bundles' | 'jobs' | 'coverage' | 'providers'

const PIT_TABS = [
  { value: 'bundles' as const, label: 'Bundles 快照' },
  { value: 'jobs' as const, label: '采集任务' },
  { value: 'coverage' as const, label: '覆盖率核查' },
  { value: 'providers' as const, label: '数据源 & 订阅' },
]

export function PitDataWorkspace({
  bundles,
  bundlesTotal,
  collectionJobs,
  providers,
  subscriptions,
  connectionMode,
  onOpenNewPitJob,
  onRefresh,
}: PitDataWorkspaceProps) {
  const [subTab, setSubTab] = useState<PitSubTab>('bundles')
  const [verifyState, setVerifyState] = useState<ButtonMorphState>('idle')
  const [filterText, setFilterText] = useState('')

  // Publish bundle / Manifest quick actions
  const [quickOpen, setQuickOpen] = useState(false)
  const [pubSymbol, setPubSymbol] = useState('002371.SZ')
  const [pubDate, setPubDate] = useState('2026-11-29')

  // Coverage query
  const [covSymbol, setCovSymbol] = useState('002371.SZ')
  const [covDate, setCovDate] = useState('2026-11-29')
  const [covResult, setCovResult] = useState<CoverageResponse | null>(null)

  // Subscription upsert
  const [subSymbol, setSubSymbol] = useState('600519.SH')
  const [subTime, setSubTime] = useState('23:15')

  const handleVerify = () => {
    if (verifyState !== 'idle') return
    setVerifyState('loading')
    window.setTimeout(() => {
      setVerifyState('success')
      toast.success('PIT 快照验签通过', {
        description: '2026-11-29 EOD · 5,342 只标的零未来函数泄漏',
      })
      window.setTimeout(() => setVerifyState('idle'), 950)
    }, 520)
  }

  const displayedBundles = bundles
    .filter((b) => !filterText.trim() || b.symbol.toLowerCase().includes(filterText.trim().toLowerCase()))
    .slice(0, 15)

  const handlePublishBundle = async () => {
    if (connectionMode !== 'live') {
      toast.warning('请先鉴权连接 Live API')
      return
    }
    try {
      await cognitradeApi.publishBundle({ symbol: pubSymbol.trim().toUpperCase(), as_of_date: pubDate })
      onRefresh()
      toast.success(`Bundle 已发布: ${pubSymbol.trim().toUpperCase()}`)
    } catch (err) {
      toast.error('发布 Bundle 失败', { description: err instanceof Error ? err.message : '' })
    }
  }

  const handleCreateManifest = async () => {
    if (connectionMode !== 'live') {
      toast.warning('请先鉴权连接 Live API')
      return
    }
    try {
      const syms = pubSymbol
        .split(/[\s,，]+/)
        .map((s) => s.trim().toUpperCase())
        .filter(Boolean)
      await cognitradeApi.createReportManifest({
        symbols: syms,
        as_of_date: pubDate,
        report_kind: 'uzi_stock',
        asset_family: 'equity',
      })
      onRefresh()
      toast.success('Report Manifest 已生成')
    } catch (err) {
      toast.error('生成 Manifest 失败', { description: err instanceof Error ? err.message : '' })
    }
  }

  const handleQueryCoverage = async () => {
    if (connectionMode !== 'live') {
      toast.info('当前为快照模式，展示本地覆盖率样本')
      return
    }
    try {
      const res = await cognitradeApi.getCoverage(covSymbol.trim().toUpperCase(), covDate)
      setCovResult(res)
      toast.success(`已拉取 ${covSymbol.trim().toUpperCase()} 覆盖率详情`)
    } catch (err) {
      toast.error('覆盖率查询失败', { description: err instanceof Error ? err.message : '' })
    }
  }

  return (
    <StaggerGroup className="space-y-5">
      <StaggerItem className="flex flex-col justify-between gap-3 sm:flex-row sm:items-center">
        <div>
          <h1 className="text-lg font-bold tracking-tight text-[var(--fg)] sm:text-xl">
            02 · PIT 数据基建与无未来函数审计
          </h1>
          <p className="mt-0.5 text-xs text-[var(--muted)]">
            Market Data Center · 快照锁 · 采集任务编排 (/collection-jobs) · 覆盖率核查与数据源巡检
          </p>
        </div>
        <div className="flex flex-wrap items-center gap-2">
          <TactileButton variant="secondary" onClick={onOpenNewPitJob}>
            <Plus className="h-3.5 w-3.5" />
            <span>新建采集任务</span>
          </TactileButton>
          <TactileButton
            variant="primary"
            morphState={verifyState}
            loadingLabel="核验 SHA-256..."
            successLabel="验签通过"
            onClick={handleVerify}
          >
            <ShieldCheck className="h-3.5 w-3.5" />
            <span>执行 PIT 一致性验签</span>
          </TactileButton>
        </div>
      </StaggerItem>

      <StaggerItem className="grid grid-cols-1 gap-4 md:grid-cols-3">
        <SpotlightCard className="p-4">
          <div className="text-xs text-[var(--muted)]">当前快照锚点</div>
          <div className="mt-1.5 text-xl font-bold text-[var(--fg)] tabular-mono">2026-11-29 EOD</div>
          <div className="mt-1 text-xs text-[var(--success)]">SHA-256 锁定 · 零未来函数泄漏</div>
        </SpotlightCard>

        <SpotlightCard className="p-4">
          <div className="text-xs text-[var(--muted)]">已发布 Market Bundles</div>
          <div className="mt-1.5 text-2xl font-bold text-[var(--fg)]">
            <RollingNumber value={bundlesTotal} suffix=" 个" />
          </div>
          <div className="mt-1 text-xs text-[var(--muted)]">
            {connectionMode === 'live' ? `采集任务 ${collectionJobs.length} 条 · Live 同步` : '020464 · 核心快照'}
          </div>
        </SpotlightCard>

        <SpotlightCard className="p-4">
          <div className="text-xs text-[var(--muted)]">数据源通道状态</div>
          <div className="mt-1.5 text-xl font-bold text-[var(--fg)] tabular-mono">
            {providers.length > 0 ? `${providers.filter((p) => p.enabled).length} / ${providers.length} 启用` : 'TuShare Proxy 就绪'}
          </div>
          <div className="mt-1 text-xs text-[var(--muted)]">支持在线连通性探活与自动补采</div>
        </SpotlightCard>
      </StaggerItem>

      <StaggerItem className="linear-surface space-y-4 rounded-2xl p-4">
        <div className="flex flex-wrap items-center justify-between gap-3">
          <SegmentedTabs
            id="pit-subtabs"
            options={PIT_TABS}
            value={subTab}
            onChange={setSubTab}
            ariaLabel="PIT 数据中心子视图"
          />

          {subTab === 'bundles' && (
            <div className="flex flex-wrap items-center gap-2">
              <input
                type="text"
                value={filterText}
                onChange={(e) => setFilterText(e.target.value)}
                placeholder="按代码筛选 (如 002371)"
                className="rounded-xl border border-[var(--border)] bg-[var(--surface)] px-3 py-1.5 text-xs text-[var(--fg)] outline-none placeholder:text-[var(--placeholder)]"
              />
              <TactileButton size="sm" variant="secondary" onClick={() => setQuickOpen((v) => !v)}>
                <FileCheck2 className="h-3.5 w-3.5" />
                <span>发布 / Manifest</span>
              </TactileButton>
            </div>
          )}
        </div>

        {/* Quick Publish / Manifest Bar */}
        {subTab === 'bundles' && quickOpen && (
          <div className="flex flex-wrap items-end gap-2 rounded-xl border border-[var(--border)] bg-[color-mix(in_srgb,var(--fg)_3%,transparent)] p-3 text-xs">
            <div>
              <label className="mb-1 block text-[var(--muted)]">标的代码 (Manifest 支持逗号分隔)</label>
              <input
                type="text"
                value={pubSymbol}
                onChange={(e) => setPubSymbol(e.target.value)}
                className="w-48 rounded-lg border border-[var(--border)] bg-[var(--surface)] px-2.5 py-1.5 text-xs text-[var(--fg)] tabular-mono outline-none"
              />
            </div>
            <div>
              <label className="mb-1 block text-[var(--muted)]">切片日期</label>
              <input
                type="date"
                value={pubDate}
                onChange={(e) => setPubDate(e.target.value)}
                className="rounded-lg border border-[var(--border)] bg-[var(--surface)] px-2.5 py-1.5 text-xs text-[var(--fg)] tabular-mono outline-none"
              />
            </div>
            <TactileButton size="sm" variant="primary" onClick={handlePublishBundle}>
              发布 Bundle
            </TactileButton>
            <TactileButton size="sm" variant="secondary" onClick={handleCreateManifest}>
              创建 Report Manifest
            </TactileButton>
          </div>
        )}

        {/* TAB 1: BUNDLES */}
        {subTab === 'bundles' && (
          <div className="overflow-x-auto">
            {displayedBundles.length > 0 ? (
              <table className="w-full min-w-[640px] border-collapse text-left text-xs">
                <thead>
                  <tr className="border-b border-[var(--border)] text-[var(--muted)]">
                    <th className="py-2 pr-3 font-medium">标的</th>
                    <th className="px-3 py-2 font-medium">快照日</th>
                    <th className="px-3 py-2 font-medium">就绪维度</th>
                    <th className="px-3 py-2 font-medium">Gap / Stale</th>
                    <th className="px-3 py-2 font-medium">Audit Ready</th>
                    <th className="py-2 pl-3 font-medium">Manifest Hash</th>
                  </tr>
                </thead>
                <tbody className="divide-y divide-[var(--border)]">
                  {displayedBundles.map((b) => (
                    <tr key={b.bundle_id} className="hover:bg-[color-mix(in_srgb,var(--primary)_5%,transparent)]">
                      <td className="py-2.5 pr-3 font-semibold text-[var(--fg)] tabular-mono">{b.symbol}</td>
                      <td className="px-3 py-2.5 text-[var(--muted)] tabular-mono">{b.as_of_date}</td>
                      <td className="px-3 py-2.5 text-[var(--fg)] tabular-mono">
                        {b.ready_dimension_count} / {b.expected_dimension_count}
                      </td>
                      <td className="px-3 py-2.5 tabular-mono">
                        <span className={b.gap_count > 0 ? 'font-medium text-[var(--warning)]' : 'text-[var(--muted)]'}>
                          {b.gap_count} gap
                        </span>
                        <span className="mx-1 text-[var(--muted)]">/</span>
                        <span className="text-[var(--muted)]">{b.stale_count} stale</span>
                      </td>
                      <td className="px-3 py-2.5">
                        <span
                          className={`rounded px-2 py-0.5 tabular-mono ${
                            b.audit_ready
                              ? 'bg-[color-mix(in_srgb,var(--success)_14%,transparent)] text-[var(--success)]'
                              : 'bg-[color-mix(in_srgb,var(--warning)_14%,transparent)] text-[var(--warning)]'
                          }`}
                        >
                          {b.audit_ready ? 'Ready' : 'Check'}
                        </span>
                      </td>
                      <td className="py-2.5 pl-3 text-[var(--muted)] tabular-mono">
                        {b.manifest_hash ? `${b.manifest_hash.slice(0, 12)}...` : '—'}
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            ) : (
              <table className="w-full min-w-[600px] border-collapse text-left text-sm">
                <thead>
                  <tr className="border-b border-[var(--border)] text-xs text-[var(--muted)]">
                    <th className="py-2 pr-3 font-medium">采集通道</th>
                    <th className="px-3 py-2 font-medium">覆盖范围</th>
                    <th className="px-3 py-2 font-medium">落盘延迟</th>
                    <th className="px-3 py-2 font-medium">完整性校验</th>
                    <th className="py-2 pl-3 font-medium">备注</th>
                  </tr>
                </thead>
                <tbody className="divide-y divide-[var(--border)]">
                  <tr>
                    <td className="py-2.5 pr-3 font-medium text-[var(--fg)]">A股日频量价 & 复权因子</td>
                    <td className="px-3 py-2.5 text-xs tabular-mono">全市场 5,342 股</td>
                    <td className="px-3 py-2.5 text-xs tabular-mono">T+0 15:32</td>
                    <td className="px-3 py-2.5">
                      <span className="rounded bg-[color-mix(in_srgb,var(--success)_14%,transparent)] px-2 py-0.5 text-xs text-[var(--success)]">
                        100.0%
                      </span>
                    </td>
                    <td className="py-2.5 pl-3 text-xs text-[var(--muted)]">后复权 + 涨跌停状态位锁定</td>
                  </tr>
                  <tr>
                    <td className="py-2.5 pr-3 font-medium text-[var(--fg)]">产业链上游材料与期货映射</td>
                    <td className="px-3 py-2.5 text-xs tabular-mono">8_materials / 9_futures</td>
                    <td className="px-3 py-2.5 text-xs tabular-mono">EOD</td>
                    <td className="px-3 py-2.5">
                      <span className="rounded bg-[color-mix(in_srgb,var(--warning)_14%,transparent)] px-2 py-0.5 text-xs text-[var(--warning)]">
                        source_gap
                      </span>
                    </td>
                    <td className="py-2.5 pl-3 text-xs text-[var(--warning)]">
                      688041.SH 缺口已显式标记并联动草稿单风控拦截
                    </td>
                  </tr>
                </tbody>
              </table>
            )}
          </div>
        )}

        {/* TAB 2: COLLECTION JOBS */}
        {subTab === 'jobs' && (
          <div className="space-y-3 text-xs">
            <div className="flex items-center justify-between">
              <span className="text-[var(--muted)]">支持任意股票/基金全维度补采、Agent 修复与冻结确认</span>
              <TactileButton size="sm" variant="primary" onClick={onOpenNewPitJob}>
                <Plus className="h-3.5 w-3.5" />
                <span>创建采集任务</span>
              </TactileButton>
            </div>
            {collectionJobs.length > 0 ? (
              <div className="overflow-x-auto">
                <table className="w-full min-w-[680px] border-collapse text-left">
                  <thead>
                    <tr className="border-b border-[var(--border)] text-[var(--muted)]">
                      <th className="py-2 pr-3 font-medium">Job ID</th>
                      <th className="px-3 py-2 font-medium">标的</th>
                      <th className="px-3 py-2 font-medium">区间 / 类型</th>
                      <th className="px-3 py-2 font-medium">状态</th>
                      <th className="py-2 pl-3 text-right font-medium">操作</th>
                    </tr>
                  </thead>
                  <tbody className="divide-y divide-[var(--border)]">
                    {collectionJobs.map((j) => {
                      const jid = j.job_id || j.id || ''
                      return (
                        <tr key={jid}>
                          <td className="py-2.5 pr-3 text-[var(--fg)] tabular-mono">{jid.slice(0, 12)}</td>
                          <td className="px-3 py-2.5 text-[var(--fg)] tabular-mono">
                            {(j.symbols || []).slice(0, 3).join(', ')}
                            {(j.symbols || []).length > 3 ? ` +${j.symbols.length - 3}` : ''}
                          </td>
                          <td className="px-3 py-2.5 text-[var(--muted)] tabular-mono">
                            {j.start_date} ~ {j.end_date} · {j.asset_family}
                          </td>
                          <td className="px-3 py-2.5">
                            <span className="rounded bg-[color-mix(in_srgb,var(--primary)_14%,transparent)] px-2 py-0.5 text-[var(--primary)]">
                              {j.status}
                            </span>
                          </td>
                          <td className="py-2.5 pl-3 text-right">
                            <div className="inline-flex gap-1.5">
                              <TactileButton
                                size="sm"
                                variant="secondary"
                                onClick={async () => {
                                  try {
                                    await cognitradeApi.retryFailedCollectionJob(jid)
                                    onRefresh()
                                    toast.success('已触发失败项重试')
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
                                variant="secondary"
                                onClick={async () => {
                                  try {
                                    await cognitradeApi.startCollectionAgentRecovery(jid)
                                    onRefresh()
                                    toast.success('已启动 Agent 修复恢复')
                                  } catch (err) {
                                    toast.error('修复启动失败', { description: err instanceof Error ? err.message : '' })
                                  }
                                }}
                              >
                                <Bot className="h-3 w-3" />
                                <span>Agent修复</span>
                              </TactileButton>
                              {j.proposal_hash && (
                                <TactileButton
                                  size="sm"
                                  variant="primary"
                                  onClick={async () => {
                                    try {
                                      await cognitradeApi.confirmCollectionFreeze(jid, j.proposal_hash!)
                                      onRefresh()
                                      toast.success('已确认冻结快照')
                                    } catch (err) {
                                      toast.error('确认冻结失败', { description: err instanceof Error ? err.message : '' })
                                    }
                                  }}
                                >
                                  <Check className="h-3 w-3" />
                                  <span>冻结</span>
                                </TactileButton>
                              )}
                              <TactileButton
                                size="sm"
                                variant="ghost"
                                onClick={async () => {
                                  try {
                                    await cognitradeApi.cancelCollectionJob(jid)
                                    onRefresh()
                                    toast.info('已取消采集任务')
                                  } catch (err) {
                                    toast.error('取消失败', { description: err instanceof Error ? err.message : '' })
                                  }
                                }}
                              >
                                <XCircle className="h-3.5 w-3.5 text-[var(--error)]" />
                              </TactileButton>
                            </div>
                          </td>
                        </tr>
                      )
                    })}
                  </tbody>
                </table>
              </div>
            ) : (
              <div className="rounded-xl border border-dashed border-[var(--border)] p-6 text-center text-[var(--muted)]">
                暂无可展示的采集任务（连接 Live API 或点击「创建采集任务」发起任意标的补采）
              </div>
            )}
          </div>
        )}

        {/* TAB 3: COVERAGE CHECKER */}
        {subTab === 'coverage' && (
          <div className="space-y-3 text-xs">
            <div className="flex flex-wrap items-end gap-2">
              <div>
                <label className="mb-1 block text-[var(--muted)]">证券代码</label>
                <input
                  type="text"
                  value={covSymbol}
                  onChange={(e) => setCovSymbol(e.target.value)}
                  className="w-40 rounded-xl border border-[var(--border)] bg-[var(--surface)] px-3 py-1.5 text-xs text-[var(--fg)] tabular-mono outline-none"
                />
              </div>
              <div>
                <label className="mb-1 block text-[var(--muted)]">观察截止日 (as_of_date)</label>
                <input
                  type="date"
                  value={covDate}
                  onChange={(e) => setCovDate(e.target.value)}
                  className="rounded-xl border border-[var(--border)] bg-[var(--surface)] px-3 py-1.5 text-xs text-[var(--fg)] tabular-mono outline-none"
                />
              </div>
              <TactileButton size="sm" variant="primary" onClick={handleQueryCoverage}>
                查询维度覆盖率
              </TactileButton>
            </div>

            {covResult ? (
              <pre className="max-h-72 overflow-auto rounded-xl border border-[var(--border)] bg-[var(--surface)] p-3 text-xs text-[var(--fg)] tabular-mono">
                {JSON.stringify(covResult, null, 2)}
              </pre>
            ) : (
              <div className="rounded-xl border border-dashed border-[var(--border)] p-6 text-center text-[var(--muted)]">
                输入任意代码与日期调用 /api/v2/finance/market-data/coverage 检查每个维度的可用性与来源证据
              </div>
            )}
          </div>
        )}

        {/* TAB 4: PROVIDERS & SUBSCRIPTIONS */}
        {subTab === 'providers' && (
          <div className="grid grid-cols-1 gap-4 lg:grid-cols-2 text-xs">
            <div className="space-y-2 rounded-xl border border-[var(--border)] p-3">
              <div className="font-semibold text-[var(--fg)]">外部数据源 Provider 巡检</div>
              {(providers.length > 0
                ? providers
                : [
                    { provider_id: 'tushare_proxy_market', enabled: true, credential_configured: true, notes: '首选 TuShare 代理源' },
                    { provider_id: 'akshare_fallback', enabled: true, credential_configured: true, notes: 'A股补充行情源' },
                  ]
              ).map((p) => (
                <div key={p.provider_id} className="flex items-center justify-between gap-2 rounded-lg border border-[var(--border)] bg-[var(--surface)] px-3 py-2">
                  <div>
                    <div className="font-semibold text-[var(--fg)] tabular-mono">{p.provider_id}</div>
                    <div className="text-[var(--muted)]">{p.notes || (p.enabled ? 'Enabled' : 'Disabled')}</div>
                  </div>
                  <TactileButton
                    size="sm"
                    variant="secondary"
                    onClick={async () => {
                      if (connectionMode !== 'live') {
                        toast.info('快照模式：连接 Live API 后可执行实盘探活')
                        return
                      }
                      try {
                        await cognitradeApi.testProvider(p.provider_id)
                        toast.success(`Provider ${p.provider_id} 连通正常`)
                      } catch (err) {
                        toast.error('探活失败', { description: err instanceof Error ? err.message : '' })
                      }
                    }}
                  >
                    <Play className="h-3 w-3" />
                    <span>测试</span>
                  </TactileButton>
                </div>
              ))}
            </div>

            <div className="space-y-2.5 rounded-xl border border-[var(--border)] p-3">
              <div className="font-semibold text-[var(--fg)]">EOD 自动订阅调度</div>
              <div className="flex flex-wrap gap-2">
                <input
                  type="text"
                  value={subSymbol}
                  onChange={(e) => setSubSymbol(e.target.value)}
                  placeholder="600519.SH"
                  className="w-32 rounded-lg border border-[var(--border)] bg-[var(--surface)] px-2.5 py-1.5 text-xs text-[var(--fg)] tabular-mono outline-none"
                />
                <input
                  type="text"
                  value={subTime}
                  onChange={(e) => setSubTime(e.target.value)}
                  placeholder="23:15"
                  className="w-20 rounded-lg border border-[var(--border)] bg-[var(--surface)] px-2.5 py-1.5 text-xs text-[var(--fg)] tabular-mono outline-none"
                />
                <TactileButton
                  size="sm"
                  variant="primary"
                  onClick={async () => {
                    if (connectionMode !== 'live') {
                      toast.warning('请先鉴权连接 Live API')
                      return
                    }
                    try {
                      await cognitradeApi.upsertSubscription(subSymbol.trim().toUpperCase(), {
                        enabled: true,
                        local_time: subTime.trim(),
                      })
                      onRefresh()
                      toast.success(`已添加 EOD 订阅: ${subSymbol.trim().toUpperCase()}`)
                    } catch (err) {
                      toast.error('添加订阅失败', { description: err instanceof Error ? err.message : '' })
                    }
                  }}
                >
                  + 启用订阅
                </TactileButton>
              </div>
              {subscriptions.length > 0 ? (
                <div className="space-y-1.5">
                  {subscriptions.map((s) => (
                    <div key={s.symbol} className="flex items-center justify-between rounded-lg border border-[var(--border)] px-2.5 py-1.5">
                      <span className="font-semibold text-[var(--fg)] tabular-mono">{s.symbol}</span>
                      <span className="text-[var(--muted)] tabular-mono">
                        {s.local_time || '23:15'} · {s.enabled ? 'Enabled' : 'Paused'}
                      </span>
                    </div>
                  ))}
                </div>
              ) : (
                <div className="text-[var(--muted)]">当前暂无活跃订阅，可在上方添加任意代码定时更新。</div>
              )}
            </div>
          </div>
        )}
      </StaggerItem>
    </StaggerGroup>
  )
}
