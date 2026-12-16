export type WorkspaceId = 'command' | 'pit' | 'research' | 'alpha' | 'paper'

export type NavTimeframe = '1M' | '3M' | '6M' | 'YTD'

export type ResearchSubTab = 'dim22' | 'factors' | 'qual6' | 'panel12' | 'evidence'

export type AlphaVersionKey = 'v2.4-alpha-gate' | 'v2.3-momentum' | 'v2.1-baseline'

export interface QualDimension {
  title: string
  score: number
  note: string
}

export interface HoldingItem {
  code: string
  name: string
  weight: number
  price: number
  changePct: number
  uziScore: number
  auditStatus: string
  auditLevel: 'ok' | 'warn'
  criticalCount: number
  sourceGaps: string[]
  buyZone: [number, number, number, number]
  promptChars: number
  side: 'BUY' | 'SELL'
  suggestedQty: number
  signalTag: string
  signalId?: string
  panelVote: [number, number, number]
  qual6: QualDimension[]
}

export interface DraftOrderInput {
  code: string
  side: 'BUY' | 'SELL'
  price: number
  qty: number
}

export interface PaperOrderItem {
  id: string
  code: string
  name: string
  assetType?: 'stock' | 'exchange_fund' | 'otc_fund'
  side: 'BUY' | 'SELL'
  qty: number
  amount?: number | null
  shares?: number | null
  price: number
  source: string
  status: string
  confirmDate?: string
  createdAt?: string
}

// Live Cognitrade Backend Contracts
export interface SystemStatusResponse {
  provider_name?: string
  default_model?: string
  model_transport?: string
  total_runs?: number
  status_counts?: Record<string, number>
  recent_runs?: RunRecord[]
}

export interface RunRecord {
  run_id: string
  request_id?: string
  intent?: string
  domain_id?: string
  status: string
  current_phase?: string
  active_agent?: string
  updated_at?: string
  display_summary?: string
}

export interface CreateRunPayload {
  user_query: string
  intent?: string | null
  thread_id?: string | null
  slots?: Record<string, unknown>
  constraints?: Record<string, unknown>
}

export interface RunStepItem {
  step_index?: number
  node_id: string
  node_kind?: string
  capability?: string
  executor?: string
  status: string
  depends_on?: string[]
  error_summary?: string | null
}

export interface RunStepsResponse {
  run_id: string
  status: string
  intent?: string
  steps: RunStepItem[]
}

export interface RunEventItem {
  event_id?: string
  event_type?: string
  type?: string
  node_id?: string
  timestamp?: string
  message?: string
  payload?: unknown
}

export interface RunDetailResponse {
  run_id?: string
  status?: string
  mode?: string
  request?: {
    intent?: string
    user_query?: string
    constraints?: Record<string, unknown>
  }
  [key: string]: unknown
}

export interface ChatThreadRecord {
  thread_id: string
  thread_label?: string | null
  topic_title?: string | null
  topic_intent?: string | null
  turn_count?: number
  last_turn_at?: string
  archived?: boolean
}

export interface HoldingReportBatchRecord {
  batch_id: string
  source_run_id?: string
  fund_code: string
  fund_name?: string | null
  profile: string
  status: string
  top_n?: number
  completed_count?: number
  failed_count?: number
  total_count?: number
  created_at?: string
  items?: Array<{
    symbol: string
    name?: string
    status: string
    error?: string | null
  }>
}

export interface CreateHoldingReportsPayload {
  fund_code: string
  profile: 'fast' | 'medium' | 'deep'
  top_n?: number
  confirm_stale?: boolean
  force?: boolean
}

export interface MarketDataBundle {
  bundle_id: string
  symbol: string
  as_of_date: string
  status: string
  expected_dimension_count: number
  ready_dimension_count: number
  gap_count: number
  stale_count: number
  audit_ready: boolean
  manifest_hash: string
  uzi_integrity?: {
    ok?: boolean
    critical_count?: number
    warning_count?: number
    coverage_pct?: number
    fallback_dims?: Array<{ dim: string; reason: string }>
    gate_policy?: string
  }
}

export interface CollectionJobRecord {
  job_id: string
  id?: string
  job_type?: string
  mode: string
  status: string
  asset_family: string
  symbols: string[]
  dimensions?: string[]
  start_date: string
  end_date: string
  proposal_hash?: string | null
  created_at?: string
  completed_tasks?: number
  failed_tasks?: number
  total_tasks?: number
  created_jobs?: CollectionJobRecord[]
  reused_jobs?: CollectionJobRecord[]
  skipped_non_trading_days?: string[]
  trading_dates?: string[]
}

export interface CreateCollectionJobPayload {
  symbols: string[]
  start_date: string
  end_date: string
  dimensions?: string[] | 'all'
  mode?: 'missing_or_stale' | 'force_all'
  max_concurrency?: number
  publish_when_complete?: boolean
  asset_family?: 'auto' | 'equity' | 'fund'
  include_research_archive?: boolean
}

export interface MarketDataProviderRecord {
  provider_id: string
  source_id?: string
  vendor_name?: string
  enabled: boolean
  priority?: number
  credential_configured?: boolean
  dependency_installed?: boolean
  notes?: string
}

export interface MarketDataSubscriptionRecord {
  symbol: string
  market: string
  enabled: boolean
  local_time?: string
  timezone?: string
  max_concurrency?: number
}

export interface CoverageResponse {
  symbol?: string
  as_of_date?: string
  status?: string
  dimensions?: Array<{
    dimension_id: string
    status: string
    source_id?: string
  }>
  [key: string]: unknown
}

export interface CreateReportManifestPayload {
  symbols: string[]
  as_of_date: string
  report_kind?: string
  asset_family?: string
}

export interface SecuritySearchResult {
  symbol: string
  name: string
  latest_price?: number | null
  pct_change?: number | null
  source?: string
}

export interface QuoteResponse {
  symbol: string
  name?: string
  price?: number | null
  last_price?: number | null
  latest_price?: number | null
  pct_change?: number | null
  change_pct?: number | null
  as_of?: string
  source?: string
}

export interface PaperEngineStatus {
  engine: string
  available: boolean
  versions?: {
    vnpy?: string
    vnpy_paperaccount?: string
  }
  mode?: string
  capabilities?: Record<string, boolean>
}

export interface UziFactorCatalogItem {
  key: string
  raw_key?: string
  school_id?: string
  label: string
  group: string
  group_label: string
  scale: string
  source: string
}

export interface UziStockDimensionDetail {
  factor_key: string
  dimension_key: string
  label: string
  raw_score: number | null
  score: number | null
  weight: number | null
  summary: string
}

export interface UziStockSchoolDetail {
  factor_key: string
  school_id: string
  label: string
  consensus: number | null
  avg_score: number | null
  verdict: string
  dominant_signal: string
  bullish: number
  neutral: number
  bearish: number
  skip: number
  active: number
  members: number
}

export interface UziStockFactorRecord {
  symbol: string
  name: string
  weight_pct: number | null
  verdict_label: string
  report_allowed: boolean | null
  quality_status: string
  factor_values: Record<string, number | null>
  dimensions: UziStockDimensionDetail[]
  panel_summary: {
    consensus: number | null
    consensus_valid: boolean
    bullish: number
    neutral: number
    bearish: number
    skip: number
    active: number
    total: number
  }
  schools: UziStockSchoolDetail[]
}

export interface UziFactorsResponse {
  source: {
    kind: string
    run_id?: string | null
    report_set_id?: string | null
    fund_code?: string
    fund_name?: string
    as_of_date?: string
    profile?: string
    methodology_version?: string
  }
  available_runs: Array<{ run_id: string; updated_at: string }>
  catalog: UziFactorCatalogItem[]
  portfolio_factors: Record<string, number | null>
  stocks: UziStockFactorRecord[]
}

export interface TradeSignalRecord {
  id: string
  kind?: string
  subject_code: string
  strategy_version_id?: string
  as_of_date: string
  state: string
  confidence?: number
  coverage?: number
  reasons?: string[]
  execution_plan?: {
    native_verdict?: string
    native_verdict_label?: string
    native_overall_score?: number
    native_battle_plan?: {
      entry?: string
      position?: string
      stop?: string
      target?: string
    }
    prices?: {
      entry?: number
      stop?: number
      target?: number
    }
  }
}

export interface StrategyRecord {
  id: string
  name: string
  kind?: string
  lifecycle: string
  version_count: number
  latest_version?: {
    id: string
    version_number: number
    content_hash: string
    governance_state?: string
    research_profile?: string
    published_at?: string
  }
}

export interface StrategyBacktestEquityPoint {
  date: string
  equity: number
  cash: number
  market_value: number
}

export interface StrategyBacktestTrade {
  date: string
  order_date?: string
  symbol: string
  instrument_id?: string
  side: string
  quantity: number
  price: number
  gross_value?: number
  cash_after?: number
  condition?: string
  technical_reason?: string
  signal_id?: string
  fees?: {
    total?: number
    commission?: number
    transfer_fee?: number
    stamp_duty?: number
  }
}

export interface StrategyBacktestBenchmarkEntry {
  status?: string
  return_pct?: number
  invested_weight?: number
  cash_weight?: number
  reason?: string
}

export interface StrategyBacktestRecord {
  id: string
  strategy_id: string
  strategy_version_id: string
  fund_code: string
  fund_name?: string | null
  mode: string
  start_date: string
  end_date: string
  initial_cash?: number
  engine_version?: string
  report_policy?: string
  status: string
  error_summary?: string | null
  created_at?: string
  completed_at?: string | null
  metrics?: {
    initial_cash?: number
    final_equity?: number
    total_return_pct?: number
    annualized_return_pct?: number
    max_drawdown_pct?: number
    sharpe?: number
    turnover_pct?: number
    total_fees?: number
    trade_count?: number
  }
}

export interface StrategyBacktestDetailRecord extends StrategyBacktestRecord {
  result?: {
    equity_curve?: StrategyBacktestEquityPoint[]
    trades?: StrategyBacktestTrade[]
    ending_positions?: Record<string, number>
    pending_orders?: Array<Record<string, unknown>>
    benchmarks?: Record<string, StrategyBacktestBenchmarkEntry>
    execution_decisions?: Array<Record<string, unknown>>
    execution_limitations?: string[]
    metrics?: StrategyBacktestRecord['metrics']
  } | null
}

export interface PaperPositionRecord {
  symbol: string
  name?: string
  asset_type?: 'stock' | 'exchange_fund' | 'otc_fund'
  quantity: number
  shares?: number
  available_quantity?: number
  average_cost?: number
  avg_cost?: number
  latest_price?: number
  market_price?: number
  pct_change?: number | null
  market_value: number
  cost_basis?: number
  unrealized_pnl?: number
  unrealized_pnl_pct?: number | null
  day_pnl?: number
  quote_as_of?: string | null
  quote_stale?: boolean
}

export interface PaperEquityCurvePoint {
  as_of: string
  equity: number
  cash: number
  market_value: number
  total_pnl: number
  total_return_pct: number
}

export interface PaperPortfolioResponse {
  account: {
    account_id: string
    status: string
    currency: string
    initial_cash: number
    cash: number
    rules?: {
      matching_engine?: string
      timezone?: string
    }
  }
  summary?: {
    equity?: number
    total_equity?: number
    cash?: number
    cash_balance?: number
    frozen_cash?: number
    market_value?: number
    cost_basis?: number
    unrealized_pnl?: number
    realized_pnl?: number
    day_pnl?: number
    total_pnl?: number
    total_return_pct?: number | null
    position_count?: number
    open_order_count?: number
    pending_otc_count?: number
  }
  positions: PaperPositionRecord[]
  equity_curve?: PaperEquityCurvePoint[]
  as_of?: string
}

export interface PaperOrderBackendRecord {
  order_id?: string
  id?: string
  client_order_id?: string
  symbol: string
  name?: string
  asset_type?: 'stock' | 'exchange_fund' | 'otc_fund'
  side: string
  quantity: number
  amount?: number | null
  shares?: number | null
  limit_price?: number | null
  fill_price?: number | null
  avg_fill_price?: number | null
  order_type?: string
  status: string
  confirm_date?: string
  created_at?: string
}

export interface PlacePaperOrderPayload {
  symbol: string
  side: 'buy' | 'sell'
  quantity?: number
  amount?: number
  shares?: number
  asset_type?: 'stock' | 'exchange_fund' | 'otc_fund'
  client_order_id: string
  order_type: 'market' | 'limit' | 'nav_subscribe' | 'nav_redeem'
  limit_price?: number
}

// Phase 2 (P1): Strategy Lifecycle, Assignments, Backtests, Reports, Signals & Verifications
export type BacktestMode = 'fund_only' | 'holdings_portfolio' | 'single_stock'

export interface StrategyVersionRecord {
  id: string
  strategy_id?: string
  version_number: number
  content_hash: string
  governance_state?: string
  research_profile?: string
  document?: Record<string, unknown>
  published_at?: string
  published_by?: string
}

export interface StrategyDetailResponse extends StrategyRecord {
  draft: { document: Record<string, unknown> } | null
  draft_revision: number
  versions: StrategyVersionRecord[]
}

export interface StrategyEventRecord {
  id?: string
  event_type: string
  actor_id?: string
  created_at?: string
  payload?: Record<string, unknown>
}

export interface StrategyAssignmentRecord {
  id: string
  strategy_id: string
  fund_code: string
  fund_name?: string | null
  mode: BacktestMode
  active_version_id?: string | null
  pending_version_id?: string | null
  effective_from?: string
  enabled?: boolean
  paused?: boolean
  schedule?: Record<string, unknown> | null
}

export interface StrategyVerificationRecord {
  id: string
  strategy_version_id: string
  backtest_run_id: string
  status: string
  confirmed_at?: string | null
  created_at?: string
  summary?: Record<string, unknown>
  thresholds?: Record<string, unknown>
}

export interface PaperStrategyBindingRecord {
  id: string
  account_id: string
  fund_code: string
  mode: BacktestMode
  strategy_id: string
  strategy_version_id: string
  status: string
  created_at?: string
}

export interface DailyReportSetRecord {
  id: string
  assignment_id: string
  fund_code: string
  fund_name?: string | null
  as_of_date: string
  effective_date?: string
  revision: number
  status: string
}

export interface ReportJobRecord {
  id: string
  job_type: string
  status: string
  request?: Record<string, unknown>
  created_at?: string
}

export interface StrategyPaperOrderRecord {
  id?: string
  order_id?: string
  binding_id?: string
  signal_id?: string
  symbol?: string
  side?: string
  quantity?: number
  technical_reason?: string
  status?: string
  created_at?: string
}

// Phase 3 (P2): Governance, Domain Packs, Memory & Admin Ops
export interface DomainPackRecord {
  domain_id: string
  version: string
  payload_sha256?: string
  description?: string
  capabilities?: Array<{
    subagent_type?: string
    capability?: string
  }>
}

export interface MemoryRecord {
  memory_id: string
  layer: string
  domain_id?: string
  memory_type?: string
  status?: string
  created_at?: string
  content?: Record<string, unknown>
}

export interface RunApprovalRecord {
  approval_id: string
  run_id?: string
  node_id: string
  capability?: string
  status: string
  reason?: string
  created_at?: string
}
