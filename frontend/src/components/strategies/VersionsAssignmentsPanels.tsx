import { BadgeCheck, FileDiff, Pause, Play, Plus, Trash2 } from 'lucide-react'
import { type FormEvent, useState } from 'react'
import type { CognitradeApiClient } from '../../api-client'
import type {
  BacktestMode,
  StrategyRecord,
  StrategyWorkspaceContext,
  VersionDiff,
} from '../../strategy-contracts'
import { AppSelect } from '../AppSelect'
import { backtestModeLabel as modeLabel } from '../strategy-backtest-utils'
import { errorMessage, formatDate, governanceLabel, isNativeStrategyVersion } from './helpers'
import { EmptyPanel, Field, PanelTitle } from './shared'

export function VersionsPanel({ client, detail }: { client: CognitradeApiClient; detail: StrategyRecord }) {
  const versions = detail.versions || []
  const [fromId, setFromId] = useState(versions[1]?.id || '')
  const [toId, setToId] = useState(versions[0]?.id || '')
  const [diff, setDiff] = useState<VersionDiff | null>(null)
  const [error, setError] = useState('')

  const compare = async () => {
    try {
      setError('')
      setDiff(await client.getStrategyVersionDiff(detail.id, fromId, toId))
    } catch (value) {
      setError(errorMessage(value))
    }
  }

  return (
    <div className="strategy-panel-stack">
      <section className="strategy-subpanel">
        <PanelTitle kicker="IMMUTABLE VERSIONS" title="已发布版本" description="发布快照不可编辑和删除；每个版本都有稳定 content hash 与 Artifact 来源。" />
        <div className="strategy-version-grid">
          {versions.map((version) => (
            <article key={version.id}>
              <span>v{version.version_number}</span>
              <strong>{governanceLabel(version.governance_state)}</strong>
              <code>{version.content_hash.slice(0, 16)}…</code>
              <small>{formatDate(version.published_at)} · {version.published_by}</small>
            </article>
          ))}
          {!versions.length && <p className="strategy-inline-empty">尚未发布任何版本。</p>}
        </div>
      </section>
      {versions.length >= 2 && (
        <section className="strategy-subpanel">
          <PanelTitle kicker="VERSION DIFF" title="版本比较" description="比较完整结构化合同，不只比较页面上可见字段。" />
          <div className="strategy-inline-form">
            <Field label="基准版本">
              <AppSelect value={fromId} onChange={(event) => setFromId(event.target.value)}>
                {versions.map((row) => <option key={row.id} value={row.id}>v{row.version_number}</option>)}
              </AppSelect>
            </Field>
            <Field label="目标版本">
              <AppSelect value={toId} onChange={(event) => setToId(event.target.value)}>
                {versions.map((row) => <option key={row.id} value={row.id}>v{row.version_number}</option>)}
              </AppSelect>
            </Field>
            <button className="secondary-button" onClick={() => void compare()} disabled={!fromId || !toId || fromId === toId}><FileDiff size={13} />比较</button>
          </div>
          {error && <p className="strategy-inline-error">{error}</p>}
          {diff && (
            <div className="strategy-diff-list">
              {diff.changes.map((change, index) => (
                <article key={`${change.path}-${index}`}>
                  <code>{change.path}</code>
                  <del>{JSON.stringify(change.before)}</del>
                  <ins>{JSON.stringify(change.after)}</ins>
                </article>
              ))}
            </div>
          )}
        </section>
      )}
    </div>
  )
}

export function AssignmentsPanel({
  client,
  detail,
  context,
  reload,
  perform,
}: {
  client: CognitradeApiClient
  detail: StrategyRecord
  context: StrategyWorkspaceContext | null
  reload: () => Promise<void>
  perform: (key: string, action: () => Promise<void>) => Promise<void>
}) {
  const nativeMode = isNativeStrategyVersion(detail, detail.latest_version?.id)
  const [fundCode, setFundCode] = useState(context?.fundCode || '')
  const [fundName, setFundName] = useState(context?.fundName || '')
  const [selectedMode, setMode] = useState<BacktestMode>(context?.mode || 'holdings_portfolio')
  const mode = nativeMode ? 'holdings_portfolio' : selectedMode

  const create = (event: FormEvent) => {
    event.preventDefault()
    void perform('assignment', async () => {
      await client.createStrategyAssignment({ strategy_id: detail.id, fund_code: fundCode, fund_name: fundName, mode })
      setFundCode('')
      setFundName('')
      await reload()
    })
  }

  if (!detail.latest_version || detail.is_system_template) {
    return (
      <EmptyPanel
        icon={BadgeCheck}
        title="发布后才能绑定基金"
        text={detail.is_system_template ? '请先复制系统模板并发布个人版本。' : 'Assignment 固定到已发布版本，草稿不能直接运行日报。'}
      />
    )
  }

  return (
    <div className="strategy-panel-stack">
      <section className="strategy-subpanel">
        <PanelTitle kicker="ASSIGNMENT" title="创建基金绑定" description="新策略默认回放披露持仓组合；原生报告条件策略不生成基金本体交易信号。绑定不覆盖版本执行规则。" />
        <form className="strategy-inline-form" onSubmit={create}>
          <Field label="基金代码"><input value={fundCode} onChange={(event) => setFundCode(event.target.value)} required /></Field>
          <Field label="基金名称"><input value={fundName} onChange={(event) => setFundName(event.target.value)} /></Field>
          <Field label="回测模式">
            <AppSelect value={mode} onChange={(event) => setMode(event.target.value as BacktestMode)}>
              {!nativeMode && <option value="fund_only">基金本体（旧策略）</option>}
              <option value="holdings_portfolio">披露持仓组合（高级）</option>
            </AppSelect>
          </Field>
          <button className="primary-button"><Plus size={13} />创建绑定</button>
        </form>
      </section>
      <section className="strategy-subpanel">
        <PanelTitle kicker="ACTIVE TARGETS" title="已绑定基金" description="暂停不会删除历史日报和信号；已有信号的绑定删除时只会禁用。" />
        <div className="strategy-record-list">
          {detail.assignments?.map((row) => {
            const inactive = row.paused || !row.enabled
            return (
              <article key={row.id}>
                <span className={`record-state ${inactive ? 'is-paused' : 'is-completed'}`}>
                  {row.paused ? 'paused' : row.enabled ? 'active' : 'disabled'}
                </span>
                <div>
                  <strong>{row.fund_name || row.fund_code}</strong>
                  <small>{row.fund_code} · {modeLabel(row.mode)} · {row.active_version_id}</small>
                  <p>下次生效 {row.effective_from}{row.pending_version_id ? ` · 待切换 ${row.pending_version_id}` : ''}</p>
                </div>
                <div className="record-actions">
                  <button onClick={() => void perform(`toggle-${row.id}`, async () => {
                    if (inactive) await client.updateStrategyAssignment(row.id, { enabled: true, paused: false })
                    else await client.setStrategyAssignmentPaused(row.id, true)
                    await reload()
                  })}>{inactive ? <Play size={12} /> : <Pause size={12} />}{inactive ? '恢复' : '暂停'}</button>
                  <button onClick={() => {
                    if (window.confirm('确认删除或禁用该绑定？')) {
                      void perform(`delete-${row.id}`, async () => { await client.deleteStrategyAssignment(row.id); await reload() })
                    }
                  }}><Trash2 size={12} />删除</button>
                </div>
              </article>
            )
          })}
          {!detail.assignments?.length && <p className="strategy-inline-empty">尚未绑定基金。</p>}
        </div>
      </section>
    </div>
  )
}
