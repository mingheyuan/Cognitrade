import { BadgeCheck, Check, CircleAlert, ShieldCheck } from 'lucide-react'
import { useState } from 'react'
import type { CognitradeApiClient } from '../../api-client'
import type { useCognitrade } from '../../CognitradeContext'
import { asString, dashboardItems, dashboardValue } from '../../live-data'
import type {
  BacktestMode,
  PaperStrategyBinding,
  StrategyBacktest,
  StrategyEvent,
  StrategyRecord,
  StrategyVerification,
} from '../../strategy-contracts'
import { AppSelect } from '../AppSelect'
import { backtestModeLabel as modeLabel } from '../strategy-backtest-utils'
import { eventLabel, formatDate, governanceLabel, isNativeStrategyVersion } from './helpers'
import { CheckField, Field, NumberField, PanelTitle } from './shared'

export function GovernancePanel({
  client,
  detail,
  backtests,
  verifications,
  events,
  bindings,
  methodologyDashboard,
  reload,
  perform,
}: {
  client: CognitradeApiClient
  detail: StrategyRecord
  backtests: StrategyBacktest[]
  verifications: StrategyVerification[]
  events: StrategyEvent[]
  bindings: PaperStrategyBinding[]
  methodologyDashboard: ReturnType<typeof useCognitrade>['methodologyDashboard']
  reload: () => Promise<void>
  perform: (key: string, action: () => Promise<void>) => Promise<void>
}) {
  const completed = backtests.filter((row) => row.status === 'completed')
  const [versionId, setVersionId] = useState(detail.latest_version?.id || '')
  const nativeMode = isNativeStrategyVersion(detail, versionId)
  const [backtestId, setBacktestId] = useState(completed.find((row) => row.strategy_version_id === versionId)?.id || '')
  const [accountId, setAccountId] = useState('paper-default')
  const [fundCode, setFundCode] = useState(detail.assignments?.[0]?.fund_code || '')
  const [selectedMode, setMode] = useState<BacktestMode>(detail.assignments?.[0]?.mode || 'holdings_portfolio')
  const mode = nativeMode ? 'holdings_portfolio' : selectedMode
  const [verificationThresholds, setVerificationThresholds] = useState<Record<string, number | boolean>>({
    minimum_sample_days: 20,
    minimum_signal_count: 1,
    maximum_drawdown_pct: 40,
    minimum_annualized_return_pct: -100,
    minimum_sharpe: -10,
    minimum_excess_return_pct: -100,
    maximum_turnover_pct: 10000,
    maximum_fee_impact_pct: 10,
    require_deterministic_replay: true,
  })
  const profile = dashboardValue(methodologyDashboard, 'profile')
  const guardrails = Array.isArray(profile.guardrails) ? profile.guardrails.map((item) => asString(item)).filter(Boolean) : []
  const memories = dashboardItems(methodologyDashboard, 'verified_policy_memory')
  const setVerificationThreshold = (key: string, value: number | boolean) => setVerificationThresholds((current) => ({ ...current, [key]: value }))

  const verify = () => perform('verify', async () => {
    await client.createStrategyVerification({
      strategy_version_id: versionId,
      backtest_run_id: backtestId,
      thresholds: verificationThresholds,
    })
    await reload()
  })

  const promote = () => perform('promote', async () => {
    const version = detail.versions?.find((row) => row.id === versionId)
    if (!version || !['verified', 'promoted'].includes(version.governance_state)) {
      throw new Error('只有 Verified 或已 Promoted 的版本可以绑定模拟交易。')
    }
    await client.promoteStrategyVersion(detail.id, versionId, { account_id: accountId, fund_code: fundCode, mode })
    await reload()
  })

  return (
    <div className="strategy-panel-stack">
      <section className="strategy-subpanel">
        <PanelTitle
          kicker="METHOD CONTRACT"
          title={asString(profile.name, '方法论与治理边界')}
          description={asString(profile.description, 'DomainPack 契约、质量门和 Policy Memory 在这里作为策略治理依据。')}
        />
        <div className="governance-grid">
          <article><strong>DomainPack</strong><span>{asString(profile.version, '未声明版本')}</span><p>证据优先 · 禁止隐式补值 · point-in-time</p></article>
          <article><strong>治理约束</strong><span>{guardrails.length}</span><p>{guardrails.slice(0, 2).join('；') || '后端未返回 guardrails'}</p></article>
          <article><strong>Policy Memory</strong><span>{memories.length}</span><p>只展示 verified / promoted 记录</p></article>
        </div>
      </section>

      <section className="strategy-subpanel">
        <PanelTitle kicker="VERIFICATION" title="机器检查与人工确认" description="自动检查无前视、lineage、确定性复跑、coverage、样本、费用和绩效门槛；通过后仍需人工确认。" />
        <div className="strategy-inline-form">
          <Field label="策略版本">
            <AppSelect value={versionId} onChange={(event) => { setVersionId(event.target.value); setBacktestId('') }}>
              {detail.versions?.map((row) => <option key={row.id} value={row.id}>v{row.version_number} · {governanceLabel(row.governance_state)}</option>)}
            </AppSelect>
          </Field>
          <Field label="完成的回测">
            <AppSelect value={backtestId} onChange={(event) => setBacktestId(event.target.value)}>
              <option value="">选择同版本回测</option>
              {completed.filter((row) => row.strategy_version_id === versionId).map((row) => <option key={row.id} value={row.id}>{row.id} · {row.fund_code}</option>)}
            </AppSelect>
          </Field>
          <button className="secondary-button" disabled={!backtestId} onClick={verify}><ShieldCheck size={13} />运行机器检查</button>
        </div>
        <div className="strategy-form-grid is-four">
          <NumberField label="最少样本交易日" value={Number(verificationThresholds.minimum_sample_days)} min={1} max={100000} onChange={(value) => setVerificationThreshold('minimum_sample_days', value)} />
          <NumberField label="最少信号数" value={Number(verificationThresholds.minimum_signal_count)} min={1} max={100000} onChange={(value) => setVerificationThreshold('minimum_signal_count', value)} />
          <NumberField label="最大回撤上限 %" value={Number(verificationThresholds.maximum_drawdown_pct)} min={0} max={100} step="any" onChange={(value) => setVerificationThreshold('maximum_drawdown_pct', value)} />
          <NumberField label="最低年化收益 %" value={Number(verificationThresholds.minimum_annualized_return_pct)} min={-1000} max={1000} step="any" onChange={(value) => setVerificationThreshold('minimum_annualized_return_pct', value)} />
          <NumberField label="最低 Sharpe" value={Number(verificationThresholds.minimum_sharpe)} min={-20} max={20} step="any" onChange={(value) => setVerificationThreshold('minimum_sharpe', value)} />
          <NumberField label="最低超额收益 %" value={Number(verificationThresholds.minimum_excess_return_pct)} min={-1000} max={1000} step="any" onChange={(value) => setVerificationThreshold('minimum_excess_return_pct', value)} />
          <NumberField label="最大换手率 %" value={Number(verificationThresholds.maximum_turnover_pct)} min={0} max={100000} step="any" onChange={(value) => setVerificationThreshold('maximum_turnover_pct', value)} />
          <NumberField label="最大费用影响 %" value={Number(verificationThresholds.maximum_fee_impact_pct)} min={0} max={100} step="any" onChange={(value) => setVerificationThreshold('maximum_fee_impact_pct', value)} />
          <CheckField label="要求确定性复跑一致" checked={Boolean(verificationThresholds.require_deterministic_replay)} onChange={(value) => setVerificationThreshold('require_deterministic_replay', value)} />
        </div>
        <div className="verification-list">
          {verifications.map((row) => (
            <article key={row.id}>
              <header>
                <span className={`record-state is-${row.status}`}>{row.status}</span>
                <strong>{row.machine_passed ? '机器检查通过' : '机器检查失败'}</strong>
                <small>{formatDate(row.created_at)}</small>
              </header>
              <div>
                {Object.entries(row.checks).map(([key, check]) => (
                  <span key={key} className={check.passed ? 'is-pass' : 'is-fail'}>
                    {check.passed ? <Check size={11} /> : <CircleAlert size={11} />}{key}
                  </span>
                ))}
              </div>
              {row.machine_passed && !row.confirmed_at && (
                <button className="primary-button" onClick={() => void perform(`confirm-${row.id}`, async () => { await client.confirmStrategyVerification(row.id); await reload() })}>
                  <BadgeCheck size={13} />人工确认 Verified
                </button>
              )}
            </article>
          ))}
          {!verifications.length && <p className="strategy-inline-empty">暂无验证记录。</p>}
        </div>
      </section>

      <section className="strategy-subpanel">
        <PanelTitle kicker="PAPER PROMOTION" title="晋级模拟交易" description="Published 版本不能由策略链路下单；同一账户、基金和模式只能有一个 Promoted 主策略。" />
        <div className="strategy-inline-form">
          <Field label="账户"><input value={accountId} onChange={(event) => setAccountId(event.target.value)} /></Field>
          <Field label="基金"><input value={fundCode} onChange={(event) => setFundCode(event.target.value)} /></Field>
          <Field label="模式">
            <AppSelect value={mode} onChange={(event) => setMode(event.target.value as BacktestMode)}>
              {!nativeMode && <option value="fund_only">基金本体</option>}
              <option value="holdings_portfolio">持仓组合</option>
            </AppSelect>
          </Field>
          <button className="primary-button" onClick={promote} disabled={!fundCode}><BadgeCheck size={13} />人工晋级 Promoted</button>
        </div>
        <div className="strategy-binding-list">
          {bindings.map((row) => <span key={row.id}><BadgeCheck size={12} />{row.account_id} · {row.fund_code} · {modeLabel(row.mode)} · {row.strategy_version_id}</span>)}
          {!bindings.length && <p className="strategy-inline-empty">暂无模拟盘主策略。</p>}
        </div>
      </section>

      <section className="strategy-subpanel">
        <PanelTitle kicker="AUDIT TRAIL" title="策略审计事件" description="创建、保存、发布、绑定、验证与晋级均记录 actor 和时间。" />
        <div className="strategy-event-timeline">
          {events.map((row) => (
            <article key={row.id}>
              <span />
              <div>
                <strong>{eventLabel(row.event_type)}</strong>
                <small>{row.actor_id} · {formatDate(row.created_at)}</small>
                <code>{JSON.stringify(row.payload)}</code>
              </div>
            </article>
          ))}
          {!events.length && <p className="strategy-inline-empty">系统模板没有个人审计事件。</p>}
        </div>
      </section>
    </div>
  )
}
