import { AlertOctagon, ExternalLink, FileKey2, RotateCcw } from 'lucide-react'
import { useState } from 'react'
import { dimensionStatusMeta, evidenceGradeLabel, formatDateTime, formatFreshness, shortHash } from './status'
import { EmptyState, LoadingState, StatusBadge } from './shared'
import { ProvenanceTable, QueryManifestView, StructuredPayloadView, ValidationChecklist } from './StructuredPayloadView'
import type { DimensionCoverage, DimensionDefinition, PageResult, SnapshotDetail, SnapshotSummary } from './types'

type AuditTabId = 'evidence' | 'provenance' | 'validation' | 'manifest'

export function DimensionInspector({
  definition,
  coverage,
  snapshots,
  selectedSnapshot,
  loading,
  onSelectSnapshot,
  onManual,
  onResolveConflict,
  onRevoke,
}: {
  definition: DimensionDefinition | null
  coverage: DimensionCoverage | null
  snapshots: PageResult<SnapshotSummary>
  selectedSnapshot: SnapshotDetail | null
  loading: boolean
  onSelectSnapshot: (snapshotId: string) => void
  onManual: () => void
  onResolveConflict: (conflictId: string) => void
  onRevoke: (snapshot: SnapshotDetail) => void
}) {
  const [auditTab, setAuditTab] = useState<AuditTabId>('evidence')

  if (!definition) return <EmptyState title="选择采集槽" detail="从完整度矩阵选择一个槽位查看版本、字段来源和证据。" />
  const status = dimensionStatusMeta(coverage?.status)
  const evidenceCount = selectedSnapshot?.evidence?.length || 0
  const provenanceCount = selectedSnapshot?.field_provenance ? Object.keys(selectedSnapshot.field_provenance).length : 0
  const validationCount = selectedSnapshot?.validation ? Object.keys(selectedSnapshot.validation).length : 0
  const manifestCount = selectedSnapshot?.query_manifest ? Object.keys(selectedSnapshot.query_manifest).length : 0

  return (
    <section className="mdc-inspector" aria-labelledby="mdc-inspector-title">
      <header className="mdc-panel-header">
        <div>
          <div className="mdc-inspector-title-row">
            <h2 id="mdc-inspector-title">{definition.label}</h2>
            <StatusBadge label={status.label} tone={status.tone} />
            <code className="mdc-dim-id-pill">{definition.id}</code>
          </div>
          <p>{definition.description || '按当前契约执行结构、时间与来源校验。'}</p>
        </div>
        <div className="mdc-panel-actions">
          <button className="secondary-button" type="button" onClick={onManual}><FileKey2 size={14} />手工证据</button>
        </div>
      </header>

      <div className="mdc-contract-bar">
        <div className="mdc-contract-item"><span>快照类型</span><strong>{definition.snapshot_type || '—'}</strong></div>
        <div className="mdc-contract-item"><span>时效要求</span><strong>{formatFreshness(definition.freshness_seconds)}</strong></div>
        <div className="mdc-contract-item"><span>最低证据</span><strong>{definition.min_evidence_count || 1} 份</strong></div>
        {definition.required_fields?.length ? (
          <div className="mdc-contract-item"><span>必需字段</span><code>{definition.required_fields.join(' · ')}</code></div>
        ) : null}
        {definition.verified_empty_policy && definition.verified_empty_policy !== 'never' ? (
          <div className="mdc-contract-item"><span>查证为空策略</span><code>{definition.verified_empty_requirement || definition.verified_empty_policy}</code></div>
        ) : null}
      </div>

      <div className="mdc-inspector-layout">
        <aside className="mdc-version-list" aria-label="不可变快照版本">
          <header><strong>快照版本</strong><span className="mdc-count-pill">{snapshots.total_count}</span></header>
          {loading && !snapshots.items.length ? <LoadingState label="正在读取快照…" /> : null}
          {!loading && !snapshots.items.length ? <EmptyState title="没有已落库版本" detail="可显式采集或录入带证据的历史数据。" /> : null}
          {snapshots.items.map((snapshot) => {
            const itemStatus = dimensionStatusMeta(snapshot.status)
            return (
              <button
                key={snapshot.snapshot_id}
                type="button"
                className={selectedSnapshot?.snapshot_id === snapshot.snapshot_id ? 'is-current' : undefined}
                onClick={() => onSelectSnapshot(snapshot.snapshot_id)}
              >
                <span>
                  <StatusBadge label={itemStatus.label} tone={itemStatus.tone} />
                  <small>{snapshot.evidence_grade || '—'} 级</small>
                </span>
                <strong>{formatDateTime(snapshot.published_at)}</strong>
                <div className="mdc-version-sub">
                  <span>{snapshot.source_provider || '—'}</span>
                  <code>{shortHash(snapshot.content_hash || snapshot.snapshot_id)}</code>
                </div>
              </button>
            )
          })}
        </aside>

        <div className="mdc-snapshot-detail">
          {loading && !selectedSnapshot ? <LoadingState label="正在验证快照内容…" /> : null}
          {!selectedSnapshot && !loading ? <EmptyState title="没有可审计快照" detail={coverage?.reason || '该槽位尚未落库。'} /> : null}
          {selectedSnapshot ? (
            <>
              <div className="mdc-trust-banner">
                <div className="mdc-trust-left">
                  <span className={`mdc-grade-shield is-${(selectedSnapshot.evidence_grade || 'none').toLowerCase()}`}>
                    {selectedSnapshot.evidence_grade || '—'}
                  </span>
                  <div className="mdc-trust-copy">
                    <strong>{evidenceGradeLabel(selectedSnapshot.evidence_grade)}</strong>
                    <span>
                      <span>来源：{selectedSnapshot.source_provider || '—'}</span>
                      <span>内容指纹：<code>{shortHash(selectedSnapshot.content_hash)}</code></span>
                      {selectedSnapshot.superseded_by_id ? <span>已被替代：<code>{shortHash(selectedSnapshot.superseded_by_id)}</code></span> : null}
                    </span>
                  </div>
                </div>
                {!selectedSnapshot.revoked_at && (
                  <button className="mdc-danger-button" type="button" onClick={() => onRevoke(selectedSnapshot)}>
                    <RotateCcw size={14} />撤销快照
                  </button>
                )}
              </div>

              {selectedSnapshot.revoked_at && (
                <div className="mdc-revoked-warning" role="alert">
                  <AlertOctagon size={17} />
                  <span>该版本已于 {formatDateTime(selectedSnapshot.revoked_at)} 撤销：{selectedSnapshot.revoke_reason || '未填写原因'}</span>
                </div>
              )}

              <div className="mdc-meta-strip">
                <div className="mdc-meta-cell"><small>经济生效时间</small><strong>{formatDateTime(selectedSnapshot.effective_at)}</strong></div>
                <div className="mdc-meta-cell"><small>首次公开时间</small><strong>{formatDateTime(selectedSnapshot.published_at)}</strong></div>
                <div className="mdc-meta-cell"><small>系统观测时间</small><strong>{formatDateTime(selectedSnapshot.observed_at)}</strong></div>
                <div className="mdc-meta-cell"><small>数据库写入时间</small><strong>{formatDateTime(selectedSnapshot.ingested_at)}</strong></div>
              </div>

              {!!selectedSnapshot.conflicts?.length && (
                <section className="mdc-conflict-list" aria-labelledby="mdc-conflict-title">
                  <h3 id="mdc-conflict-title"><AlertOctagon size={16} />未解决冲突</h3>
                  {selectedSnapshot.conflicts.map((conflict) => (
                    <article key={conflict.conflict_id}>
                      <div><strong>{conflict.field_path}</strong><span>{conflict.reason || `${conflict.candidates?.length || 0} 个候选值不一致`}</span></div>
                      <button className="secondary-button" type="button" onClick={() => onResolveConflict(conflict.conflict_id)}>查看并解决</button>
                    </article>
                  ))}
                </section>
              )}

              <StructuredPayloadView key={selectedSnapshot.snapshot_id} payload={selectedSnapshot.payload} />

              <section className="mdc-audit-tabs-card" aria-label="审计与证据明细">
                <nav className="mdc-audit-tab-nav" role="tablist" aria-label="快照审计维度">
                  <button
                    type="button"
                    role="tab"
                    aria-selected={auditTab === 'evidence'}
                    className={`mdc-audit-tab-btn ${auditTab === 'evidence' ? 'is-active' : ''}`}
                    onClick={() => setAuditTab('evidence')}
                  >
                    证据链 <span className="mdc-count-pill">{evidenceCount}</span>
                  </button>
                  <button
                    type="button"
                    role="tab"
                    aria-selected={auditTab === 'provenance'}
                    className={`mdc-audit-tab-btn ${auditTab === 'provenance' ? 'is-active' : ''}`}
                    onClick={() => setAuditTab('provenance')}
                  >
                    字段来源 <span className="mdc-count-pill">{provenanceCount}</span>
                  </button>
                  <button
                    type="button"
                    role="tab"
                    aria-selected={auditTab === 'validation'}
                    className={`mdc-audit-tab-btn ${auditTab === 'validation' ? 'is-active' : ''}`}
                    onClick={() => setAuditTab('validation')}
                  >
                    校验结果 <span className="mdc-count-pill">{validationCount}</span>
                  </button>
                  <button
                    type="button"
                    role="tab"
                    aria-selected={auditTab === 'manifest'}
                    className={`mdc-audit-tab-btn ${auditTab === 'manifest' ? 'is-active' : ''}`}
                    onClick={() => setAuditTab('manifest')}
                  >
                    查询证明 <span className="mdc-count-pill">{manifestCount}</span>
                  </button>
                </nav>

                <div className="mdc-audit-tab-body" role="tabpanel" hidden={auditTab !== 'evidence'}>
                  {!selectedSnapshot.evidence?.length ? (
                    <span className="mdc-json-empty">此版本没有关联证据，不能用于正式 Bundle。</span>
                  ) : (
                    <div className="mdc-evidence-cards">
                      {selectedSnapshot.evidence.map((evidence) => (
                        <article className="mdc-evidence-card" key={evidence.evidence_id}>
                          <span className={`mdc-grade-shield is-sm is-${(evidence.grade || 'none').toLowerCase()}`}>
                            {evidence.grade || '—'}
                          </span>
                          <div>
                            <strong>{evidence.provider || '未知来源'}</strong>
                            <small>公开 {formatDateTime(evidence.published_at)} · 观测 {formatDateTime(evidence.observed_at)} · <code>{shortHash(evidence.content_hash)}</code></small>
                          </div>
                          {evidence.source_url ? (
                            <a className="secondary-button mdc-evidence-link" href={evidence.source_url} target="_blank" rel="noreferrer" aria-label="打开原始证据">
                              查看原文 <ExternalLink size={13} />
                            </a>
                          ) : null}
                        </article>
                      ))}
                    </div>
                  )}
                </div>

                <div className="mdc-audit-tab-body" role="tabpanel" hidden={auditTab !== 'provenance'}>
                  <ProvenanceTable provenance={selectedSnapshot.field_provenance} />
                </div>

                <div className="mdc-audit-tab-body" role="tabpanel" hidden={auditTab !== 'validation'}>
                  <ValidationChecklist validation={selectedSnapshot.validation} />
                </div>

                <div className="mdc-audit-tab-body" role="tabpanel" hidden={auditTab !== 'manifest'}>
                  <QueryManifestView manifest={selectedSnapshot.query_manifest} />
                </div>
              </section>
            </>
          ) : null}
        </div>
      </div>
    </section>
  )
}
