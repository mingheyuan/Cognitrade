import { AlertTriangle, CheckCircle2, X } from 'lucide-react'
import { AnimatePresence, motion } from 'motion/react'
import { Suspense, useCallback, useEffect, useRef, useState } from 'react'
import { useCognitrade } from './CognitradeContext'
import { Sidebar } from './components/Sidebar'
import { Topbar } from './components/Topbar'
import { WorkspaceView } from './components/WorkspaceView'
import { PageTransition } from './components/motion/MotionPrimitives'
import { SPRING_SMOOTH } from './components/motion/motion-config'
import { AmbientBackdrop } from './components/ui/AmbientBackdrop'
import { ErrorBoundary } from './components/ui/ErrorBoundary'
import { useSpotlightTracker } from './hooks/useSpotlightTracker'
import { pathForView, useViewNavigation } from './hooks/useViewNavigation'
import type { MarketDataViewState } from './components/MarketData'
import type { ResearchIntent } from './research-contracts'
import type { ViewId } from './data'
import type { StrategyWorkspaceContext } from './strategy-contracts'

function App() {
  const {
    submitting,
    createRun,
    selectRun,
    error,
    clearError,
  } = useCognitrade()
  const { activeView, navigate } = useViewNavigation()
  useSpotlightTracker()

  const [marketDataState, setMarketDataState] = useState<MarketDataViewState>({
    query: '600519',
    data: null,
    loading: false,
    error: '',
  })
  const [selectedEvidence, setSelectedEvidence] = useState('')
  const [strategyContext, setStrategyContext] = useState<StrategyWorkspaceContext | null>(null)
  const [sidebarCollapsed, setSidebarCollapsed] = useState(false)
  const [toast, setToast] = useState('')
  const toastTimer = useRef<number | undefined>(undefined)

  const showToast = useCallback((message: string) => {
    if (toastTimer.current) window.clearTimeout(toastTimer.current)
    setToast(message)
    toastTimer.current = window.setTimeout(() => setToast(''), 4200)
  }, [])

  const focusComposer = useCallback(() => {
    navigate('workbench')
    window.requestAnimationFrame(() => document.querySelector<HTMLTextAreaElement>('#research-composer')?.focus())
  }, [navigate])

  const handleResearch = useCallback(
    async (query: string, intent?: ResearchIntent, constraints?: Record<string, unknown>) => {
      navigate('workbench')
      setSelectedEvidence('')
      try {
        const response = await createRun(query, intent, constraints)
        showToast(
          ['completed', 'completed_partial'].includes(String(response.status))
            ? '研究运行已完成，已加载真实报告与证据链。'
            : response.clarification?.question || response.message,
        )
      } catch {
        // The shared context renders the transport error with its request id.
      }
    },
    [createRun, navigate, showToast],
  )

  const openRun = useCallback(
    (runId: string) => {
      selectRun(runId)
      setSelectedEvidence('')
      navigate('workbench')
    },
    [navigate, selectRun],
  )

  const openStrategy = useCallback((context: StrategyWorkspaceContext) => {
    setStrategyContext(context)
    navigate('strategies')
    const query = new URLSearchParams()
    Object.entries(context).forEach(([key, value]) => {
      if (value != null && value !== '') query.set(key.replace(/[A-Z]/g, (letter) => `_${letter.toLowerCase()}`), String(value))
    })
    window.history.replaceState({ view: 'strategies' }, '', `${pathForView('strategies')}?${query}`)
  }, [navigate])

  const navigateView = useCallback((view: ViewId) => {
    if (view === 'strategies') setStrategyContext(null)
    navigate(view)
  }, [navigate])

  useEffect(() => {
    const onKeyDown = (event: KeyboardEvent) => {
      if ((event.metaKey || event.ctrlKey) && event.key.toLowerCase() === 'k') {
        event.preventDefault()
        focusComposer()
      }
    }
    window.addEventListener('keydown', onKeyDown)
    return () => {
      window.removeEventListener('keydown', onKeyDown)
      if (toastTimer.current) window.clearTimeout(toastTimer.current)
    }
  }, [focusComposer])

  return (
    <div className={`app-shell ${sidebarCollapsed ? 'is-sidebar-collapsed' : ''}`}>
      <AmbientBackdrop />
      <Sidebar
        activeView={activeView}
        collapsed={sidebarCollapsed}
        onToggleCollapsed={() => setSidebarCollapsed((collapsed) => !collapsed)}
        onNavigate={navigateView}
        onNewResearch={focusComposer}
        onOpenRun={openRun}
      />
      <section className="app-workspace">
        <Topbar activeView={activeView} onOpenRun={openRun} />
        <AnimatePresence>
          {error && (
            <motion.div
              className="api-error-banner"
              role="alert"
              initial={{ opacity: 0, y: -10 }}
              animate={{ opacity: 1, y: 0 }}
              exit={{ opacity: 0, y: -8 }}
              transition={SPRING_SMOOTH}
            >
              <AlertTriangle size={16} />
              <span>{error}</span>
              <button onClick={clearError} aria-label="关闭错误"><X size={14} /></button>
            </motion.div>
          )}
        </AnimatePresence>
        <ErrorBoundary resetKey={activeView}>
          <Suspense fallback={<div className="page-loader" role="status"><span /><strong>正在载入研究视图</strong></div>}>
            <PageTransition viewKey={activeView}>
              <WorkspaceView
                activeView={activeView}
                navigate={navigateView}
                marketDataState={marketDataState}
                setMarketDataState={setMarketDataState}
                selectedEvidence={selectedEvidence}
                setSelectedEvidence={setSelectedEvidence}
                onResearch={handleResearch}
                onOpenRun={openRun}
                strategyContext={strategyContext}
                onOpenStrategy={openStrategy}
              />
            </PageTransition>
          </Suspense>
        </ErrorBoundary>
      </section>

      <AnimatePresence>
        {toast && (
          <motion.div
            className="toast"
            role="status"
            initial={{ opacity: 0, y: 16, scale: 0.96 }}
            animate={{ opacity: 1, y: 0, scale: 1 }}
            exit={{ opacity: 0, y: 12, scale: 0.96 }}
            transition={SPRING_SMOOTH}
          >
            <CheckCircle2 size={17} /><span>{toast}</span>
            <button onClick={() => setToast('')} aria-label="关闭提示"><X size={14} /></button>
          </motion.div>
        )}
      </AnimatePresence>
      <AnimatePresence>
        {submitting && (
          <motion.div
            className="global-run-indicator"
            initial={{ opacity: 0, y: 16, scale: 0.95 }}
            animate={{ opacity: 1, y: 0, scale: 1 }}
            exit={{ opacity: 0, y: 12, scale: 0.95 }}
            transition={SPRING_SMOOTH}
          >
            <span />
            <strong>Agent OS 正在后台执行研究任务</strong>
            <small>可通过实时事件流查看分析进度</small>
          </motion.div>
        )}
      </AnimatePresence>
    </div>
  )
}

export default App
