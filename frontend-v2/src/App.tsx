import { useEffect, useMemo, useState } from 'react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { AnimatePresence, MotionConfig, motion } from 'motion/react'
import { Toaster, toast } from 'sonner'
import { cognitradeApi } from './lib/api'
import { useQuantWorkspaceData } from './lib/hooks'
import { useWorkspaceNavigation } from './lib/workspaceNavigation'
import type { DraftOrderInput, HoldingItem, PaperOrderItem, WorkspaceId } from './types/quant'
import { CommandPalette } from './components/drawers/CommandPalette'
import { DraftOrderDrawer } from './components/drawers/DraftOrderDrawer'
import { GovernanceDrawer } from './components/drawers/GovernanceDrawer'
import { NewTaskDrawer, type NewTaskTab } from './components/drawers/NewTaskDrawer'
import { RunInspectorDrawer } from './components/drawers/RunInspectorDrawer'
import { StrategyStudioDrawer } from './components/drawers/StrategyStudioDrawer'
import { LeftNavRail } from './components/shell/LeftNavRail'
import { TopTelemetryBar } from './components/shell/TopTelemetryBar'
import { AlphaStrategyLab } from './components/workspaces/AlphaStrategyLab'
import { CommandDeck } from './components/workspaces/CommandDeck'
import { PaperTradingDesk } from './components/workspaces/PaperTradingDesk'
import { PitDataWorkspace } from './components/workspaces/PitDataWorkspace'
import { UziResearchDesk } from './components/workspaces/UziResearchDesk'

const THEME_STORAGE_KEY = 'cognitrade_theme'

const queryClient = new QueryClient({
  defaultOptions: {
    queries: {
      refetchOnWindowFocus: false,
    },
  },
})

export function TerminalShell() {
  const data = useQuantWorkspaceData()

  const [ws, setWs] = useWorkspaceNavigation()
  const [selectedCode, setSelectedCode] = useState<string>('002371.SZ')
  const [theme, setTheme] = useState<'dark' | 'light'>(() => {
    try {
      if (typeof window !== 'undefined' && typeof window.localStorage?.getItem === 'function') {
        const saved = window.localStorage.getItem(THEME_STORAGE_KEY)
        if (saved === 'dark' || saved === 'light') return saved
      }
    } catch {
      // ignore storage errors
    }
    return 'light'
  })
  const [reducedMotion, setReducedMotion] = useState<boolean>(false)
  const [mobileNavOpen, setMobileNavOpen] = useState<boolean>(false)
  const [govOpen, setGovOpen] = useState<boolean>(false)
  const [paletteOpen, setPaletteOpen] = useState<boolean>(false)
  const [draftCode, setDraftCode] = useState<string | null>(null)
  const [tunedDraft, setTunedDraft] = useState<DraftOrderInput | null>(null)

  const [selectedRunId, setSelectedRunId] = useState<string>('')
  const [newTaskOpen, setNewTaskOpen] = useState<boolean>(false)
  const [newTaskTab, setNewTaskTab] = useState<NewTaskTab>('run')
  const [runInspectorOpen, setRunInspectorOpen] = useState<boolean>(false)
  const [studioOpen, setStudioOpen] = useState<boolean>(false)
  const [studioStrategyId, setStudioStrategyId] = useState<string | null>(null)

  const [localHoldings, setLocalHoldings] = useState<HoldingItem[] | null>(null)
  const [simEquity, setSimEquity] = useState<number>(1184260)
  const [simCash, setSimCash] = useState<number>(312480)
  const [simOrders, setSimOrders] = useState<PaperOrderItem[]>([])
  const [cancelledIds, setCancelledIds] = useState<Set<string>>(new Set())

  const holdings = useMemo(() => localHoldings ?? data.holdings, [localHoldings, data.holdings])
  const focusedHolding = holdings.find((h) => h.code === selectedCode) || holdings[0]
  const draftHolding = draftCode ? holdings.find((h) => h.code === draftCode) || focusedHolding : null

  const activeRunId = selectedRunId || data.latestRun?.run_id || '01M9J1FHYWTPMNZD9C9JNCBZGZ'
  const activeRunRecord = data.runs.find((r) => r.run_id === activeRunId) || data.latestRun

  const activeEquity = data.isLiveConnected && typeof data.liveEquity === 'number' ? data.liveEquity : simEquity
  const activeCash = data.isLiveConnected && typeof data.liveCash === 'number' ? data.liveCash : simCash
  const activeOrders = useMemo(() => {
    const raw = data.hasLiveOrders ? data.liveOrders : [...simOrders, ...data.liveOrders]
    return raw.map((o) => (cancelledIds.has(o.id) ? { ...o, status: 'Cancelled 已撤单' } : o))
  }, [data.hasLiveOrders, data.liveOrders, simOrders, cancelledIds])

  useEffect(() => {
    const root = document.documentElement
    root.classList.toggle('dark', theme === 'dark')
    root.classList.toggle('light', theme === 'light')
    try {
      if (typeof window !== 'undefined' && typeof window.localStorage?.setItem === 'function') {
        window.localStorage.setItem(THEME_STORAGE_KEY, theme)
      }
    } catch {
      // ignore storage errors
    }
  }, [theme])

  useEffect(() => {
    document.documentElement.classList.toggle('reduced-motion', reducedMotion)
  }, [reducedMotion])

  useEffect(() => {
    const onKeyDown = (e: KeyboardEvent) => {
      if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === 'k') {
        e.preventDefault()
        setPaletteOpen((prev) => !prev)
        return
      }
      if (e.key === 'Escape') {
        setPaletteOpen(false)
        setDraftCode(null)
        setGovOpen(false)
        setNewTaskOpen(false)
        setRunInspectorOpen(false)
        setStudioOpen(false)
        setMobileNavOpen(false)
        return
      }
      const tag = (e.target as HTMLElement | null)?.tagName || ''
      if (['INPUT', 'SELECT', 'TEXTAREA'].includes(tag)) return
      const keyMap: Record<string, WorkspaceId> = {
        '1': 'command',
        '2': 'pit',
        '3': 'research',
        '4': 'alpha',
        '5': 'paper',
      }
      if (keyMap[e.key]) {
        setWs(keyMap[e.key])
      }
    }
    window.addEventListener('keydown', onKeyDown)
    return () => window.removeEventListener('keydown', onKeyDown)
  }, [setWs])

  const openNewTask = (tab: NewTaskTab = 'run') => {
    setNewTaskTab(tab)
    setNewTaskOpen(true)
  }

  const handleRefreshPulse = async () => {
    if (data.isLiveConnected) {
      const base = localHoldings ?? data.holdings
      const results = await Promise.allSettled(
        base.map((h) => cognitradeApi.getQuote(h.code, true)),
      )
      setLocalHoldings(
        base.map((h, idx) => {
          const res = results[idx]
          if (res.status === 'fulfilled') {
            const q = res.value
            const nextP = q.price ?? q.last_price ?? q.latest_price
            const nextChg = q.pct_change ?? q.change_pct
            return {
              ...h,
              price: typeof nextP === 'number' && nextP > 0 ? Number(nextP.toFixed(2)) : h.price,
              changePct: typeof nextChg === 'number' ? Number(nextChg.toFixed(2)) : h.changePct,
            }
          }
          return h
        }),
      )
      data.refreshAll()
      return
    }

    setLocalHoldings((prev) => {
      const base = prev ?? data.holdings
      return base.map((h) => {
        const delta = (Math.random() - 0.45) * 1.35
        return {
          ...h,
          price: Math.max(10, Number((h.price + delta).toFixed(2))),
          changePct: Number((h.changePct + delta * 0.25).toFixed(2)),
        }
      })
    })
    setSimEquity((prev) => Math.round(prev + (Math.random() - 0.42) * 3200))
  }

  const handleConfirmOrder = async (payload: {
    code: string
    name: string
    assetType?: 'stock' | 'exchange_fund' | 'otc_fund'
    side: 'BUY' | 'SELL'
    qty?: number
    amount?: number
    shares?: number
    orderType?: 'market' | 'limit' | 'nav_subscribe' | 'nav_redeem'
    price: number
    source: string
  }) => {
    const qtyVal = payload.qty ?? 100
    const notional =
      payload.assetType === 'otc_fund'
        ? payload.side === 'BUY'
          ? payload.amount ?? 0
          : (payload.shares ?? 0) * payload.price
        : payload.price * qtyVal
    if (data.isLiveConnected) {
      await cognitradeApi.placePaperOrder({
        symbol: payload.code,
        side: payload.side === 'SELL' ? 'sell' : 'buy',
        quantity: payload.assetType === 'otc_fund' ? undefined : qtyVal,
        amount: payload.amount,
        shares: payload.shares,
        asset_type: payload.assetType,
        client_order_id: `ctv2-${Date.now()}`,
        order_type: payload.orderType || 'limit',
        limit_price: payload.assetType === 'otc_fund' ? undefined : payload.price,
      })
      data.refreshAll()
      toast.success(`实盘仿真委托已提交`, {
        description:
          payload.assetType === 'otc_fund'
            ? `${payload.code} ${payload.name} · ${payload.side === 'BUY' ? `申购 ¥${(payload.amount ?? 0).toFixed(2)}` : `赎回 ${(payload.shares ?? 0).toFixed(2)}份`}`
            : `${payload.code} ${payload.name} · ${payload.side} ${qtyVal} @ ¥${payload.price.toFixed(2)}`,
      })
      return
    }

    const orderId = `VN-20261129-00${activeOrders.length + 1}`
    setSimCash((prev) =>
      payload.side === 'BUY' ? Math.max(0, Math.round(prev - notional)) : Math.round(prev + notional),
    )
    setSimOrders((prev) => [
      {
        id: orderId,
        code: payload.code,
        name: payload.name,
        assetType: payload.assetType,
        side: payload.side,
        qty: qtyVal,
        amount: payload.amount,
        shares: payload.shares,
        price: payload.price,
        source: payload.source,
        status: payload.assetType === 'otc_fund' ? 'pending_nav 待确认净值' : 'Working 已入簿',
      },
      ...prev,
    ])
    toast.success(`委托 ${orderId} 已入簿`, {
      description: `${payload.code} ${payload.name} · ${payload.side} · ¥${notional.toFixed(2)}`,
    })
  }

  const handleMatchOrders = async (forceConfirmOtc = false) => {
    if (data.isLiveConnected) {
      const res = await cognitradeApi.matchPaperOrders(forceConfirmOtc)
      data.refreshAll()
      toast.success('VeighNa 撮合与净值确认完成', {
        description: `匹配成交 ${res.matched_count ?? 0} 笔${res.otc_settled_count ? `（含场外净值确认 ${res.otc_settled_count} 笔）` : ''}`,
      })
      return
    }
    setSimOrders((prev) => prev.map((o) => (o.status.includes('Working') || o.status.includes('pending') ? { ...o, status: 'Filled 全部成交' } : o)))
    toast.success('仿真撮合已执行', { description: '当前挂单已按最新盘口价/净值模拟成交' })
  }

  const handleCancelOrder = async (orderId: string) => {
    if (data.isLiveConnected) {
      try {
        await cognitradeApi.cancelPaperOrder(orderId)
        data.refreshAll()
        toast.info(`委托 ${orderId} 已撤单`)
      } catch (err) {
        toast.error('撤单失败', { description: err instanceof Error ? err.message : '' })
      }
      return
    }
    setCancelledIds((prev) => new Set(prev).add(orderId))
    toast.info(`委托 ${orderId} 已撤单`)
  }

  const handleResetAccount = async (initialCash: number) => {
    if (data.isLiveConnected) {
      try {
        await cognitradeApi.resetPaperAccount(initialCash)
        data.refreshAll()
        toast.success(`仿真账户已重置为 ¥${initialCash.toLocaleString()}`)
      } catch (err) {
        toast.error('重置账户失败', { description: err instanceof Error ? err.message : '' })
      }
      return
    }
    setSimEquity(initialCash)
    setSimCash(initialCash)
    setSimOrders([])
    setCancelledIds(new Set())
    toast.success(`快照仿真资金已重置为 ¥${initialCash.toLocaleString()}`)
  }

  return (
    <MotionConfig reducedMotion={reducedMotion ? 'always' : 'user'}>
      <div className="flex min-h-screen flex-col bg-[var(--bg)] text-[var(--fg)]">
        <TopTelemetryBar
          connectionMode={data.connectionMode}
          systemStatus={data.systemStatus}
          runs={data.runs}
          activeRunId={activeRunId}
          onSelectRunId={(id) => {
            setSelectedRunId(id)
            toast.info(`已切换追踪 Run ${id.slice(0, 10)}`)
          }}
          onOpenNewTask={() => openNewTask('run')}
          onOpenRunInspector={() => setRunInspectorOpen(true)}
          theme={theme}
          onToggleTheme={() => setTheme((prev) => (prev === 'dark' ? 'light' : 'dark'))}
          reducedMotion={reducedMotion}
          onToggleReducedMotion={() => {
            setReducedMotion((prev) => {
              const next = !prev
              toast.info(next ? '已切换至精简动效模式' : '已开启完整动态反馈体验')
              return next
            })
          }}
          onOpenGov={() => setGovOpen(true)}
          onOpenPalette={() => setPaletteOpen(true)}
          onOpenMobileNav={() => setMobileNavOpen(true)}
        />

        <div className="flex w-full flex-1">
          <LeftNavRail
            activeWs={ws}
            onSwitchWs={setWs}
            focusedHolding={focusedHolding}
            orderCount={activeOrders.length}
            onOpenDraft={(code) => setDraftCode(code)}
            mobileOpen={mobileNavOpen}
            onCloseMobile={() => setMobileNavOpen(false)}
          />

          <main className="min-w-0 flex-1 bg-[var(--surface)] px-4 py-4 sm:px-6 sm:py-5 lg:px-8 lg:py-6">
            <AnimatePresence mode="wait">
              <motion.div
                key={ws}
                initial={{ opacity: 0, y: 6 }}
                animate={{ opacity: 1, y: 0 }}
                exit={{ opacity: 0, y: -4 }}
                transition={{ duration: 0.18, ease: [0.22, 1, 0.36, 1] }}
                className="mx-auto w-full max-w-[1600px]"
              >
                {ws === 'command' && (
                  <CommandDeck
                    holdings={holdings}
                    selectedCode={selectedCode}
                    onSelectCode={setSelectedCode}
                    onOpenDraft={(code) => setDraftCode(code)}
                    onOpenNewTask={() => openNewTask('run')}
                    onOpenInspector={() => setRunInspectorOpen(true)}
                    onSwitchWorkspace={setWs}
                    onRefreshPulse={handleRefreshPulse}
                    equity={activeEquity}
                    cash={activeCash}
                    theme={theme}
                    latestRun={activeRunRecord}
                    connectionMode={data.connectionMode}
                  />
                )}
                {ws === 'pit' && (
                  <PitDataWorkspace
                    bundles={data.bundles}
                    bundlesTotal={data.bundlesTotal}
                    collectionJobs={data.collectionJobs}
                    providers={data.providers}
                    subscriptions={data.subscriptions}
                    connectionMode={data.connectionMode}
                    onOpenNewPitJob={() => openNewTask('pit')}
                    onRefresh={() => data.refreshAll()}
                  />
                )}
                {ws === 'research' && (
                  <UziResearchDesk
                    holdings={holdings}
                    selectedCode={selectedCode}
                    onSelectCode={setSelectedCode}
                    onOpenDraft={(code) => setDraftCode(code)}
                    uziFactors={data.uziFactors}
                    factorCatalog={data.factorCatalog}
                    connectionMode={data.connectionMode}
                    theme={theme}
                    reducedMotion={reducedMotion}
                  />
                )}
                {ws === 'alpha' && (
                  <AlphaStrategyLab
                    selectedCode={selectedCode}
                    holdings={holdings}
                    onOpenDraft={(code) => setDraftCode(code)}
                    onOpenStudio={(strategyId) => {
                      setStudioStrategyId(strategyId)
                      setStudioOpen(true)
                    }}
                    strategies={data.strategies}
                    backtests={data.backtests}
                    assignments={data.assignments}
                    verifications={data.verifications}
                    dailyReportSets={data.dailyReportSets}
                    reportJobs={data.reportJobs}
                    paperBindings={data.paperBindings}
                    signals={data.signals}
                    uziFactors={data.uziFactors}
                    factorCatalog={data.factorCatalog}
                    connectionMode={data.connectionMode}
                    onRefresh={() => data.refreshAll()}
                    theme={theme}
                    reducedMotion={reducedMotion}
                  />
                )}
                {ws === 'paper' && (
                  <PaperTradingDesk
                    holdings={holdings}
                    equity={activeEquity}
                    cash={activeCash}
                    orders={activeOrders}
                    paperEngine={data.paperEngine}
                    paperSummary={data.paperSummary}
                    paperPositions={data.paperPositions}
                    paperEquityCurve={data.paperEquityCurve}
                    paperAsOf={data.paperPortfolio?.as_of}
                    paperFetching={data.paperPortfolioFetching}
                    paperBindings={data.paperBindings}
                    strategyPaperOrders={data.strategyPaperOrders}
                    signals={data.signals}
                    tunedDraft={tunedDraft}
                    onOpenDraft={(code) => setDraftCode(code)}
                    onSubmitOrder={handleConfirmOrder}
                    onMatchOrders={handleMatchOrders}
                    onCancelOrder={handleCancelOrder}
                    onResetAccount={handleResetAccount}
                    onRefreshPortfolio={() => void data.refreshPaperPortfolio()}
                    onRefresh={() => data.refreshAll()}
                    connectionMode={data.connectionMode}
                    theme={theme}
                    reducedMotion={reducedMotion}
                  />
                )}
              </motion.div>
            </AnimatePresence>
          </main>
        </div>

        <DraftOrderDrawer
          open={Boolean(draftCode)}
          holding={draftHolding}
          equity={activeEquity}
          cash={activeCash}
          onClose={() => setDraftCode(null)}
          onSaveToDesk={(draft) => {
            setTunedDraft(draft)
            setWs('paper')
            toast.info('草稿参数已同步至交易台', {
              description: `${draft.code} · 可在 05 仿真交易台继续微调后提交`,
            })
          }}
          onConfirmSubmit={handleConfirmOrder}
        />

        <NewTaskDrawer
          open={newTaskOpen}
          initialTab={newTaskTab}
          runs={data.runs}
          chatThreads={data.chatThreads}
          connectionMode={data.connectionMode}
          onClose={() => setNewTaskOpen(false)}
          onRunCreated={(runId) => {
            setSelectedRunId(runId)
            data.refreshAll()
            setRunInspectorOpen(true)
          }}
          onJobCreated={() => {
            data.refreshAll()
            setWs('pit')
          }}
          onBatchCreated={() => {
            data.refreshAll()
            setRunInspectorOpen(true)
          }}
        />

        <RunInspectorDrawer
          open={runInspectorOpen}
          runId={activeRunId}
          runRecord={activeRunRecord}
          connectionMode={data.connectionMode}
          onClose={() => setRunInspectorOpen(false)}
          onRefresh={() => data.refreshAll()}
        />

        <StrategyStudioDrawer
          open={studioOpen}
          strategyId={studioStrategyId}
          strategies={data.strategies}
          connectionMode={data.connectionMode}
          onClose={() => setStudioOpen(false)}
          onChanged={(nextId) => {
            if (nextId) setStudioStrategyId(nextId)
            data.refreshAll()
          }}
        />

        <GovernanceDrawer
          open={govOpen}
          connectionMode={data.connectionMode}
          systemStatus={data.systemStatus}
          runs={data.runs}
          activeRunId={activeRunId}
          domainPacks={data.domainPacks}
          memories={data.memories}
          onClose={() => setGovOpen(false)}
          onConnected={() => data.refreshAll()}
          onRefresh={() => data.refreshAll()}
        />

        <CommandPalette
          open={paletteOpen}
          holdings={holdings}
          onClose={() => setPaletteOpen(false)}
          onSelectDraft={(code) => {
            setSelectedCode(code)
            setDraftCode(code)
          }}
          onSwitchWorkspace={setWs}
        />

        <Toaster theme={theme} position="bottom-right" richColors closeButton />
      </div>
    </MotionConfig>
  )
}

export default function App() {
  return (
    <QueryClientProvider client={queryClient}>
      <TerminalShell />
    </QueryClientProvider>
  )
}
