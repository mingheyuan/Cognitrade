import { LockKeyhole, ShieldCheck } from 'lucide-react'
import type {
  BacktestMode,
  ResearchProfile,
  StrategyDocument,
  StrategyDocumentV1,
  StrategyDocumentV2,
  StrategyRecord,
} from '../../strategy-contracts'
import { isReportConditionsDocument } from '../../strategy-contracts'
import { AppSelect } from '../AppSelect'
import {
  AdvancedDocumentEditor,
  AssetFeeEditor,
  CheckField,
  FactorGroup,
  Field,
  NumberField,
  PercentField,
  RuleSection,
} from './shared'

type RulesEditorProps<T extends StrategyDocument> = {
  detail: StrategyRecord
  name: string
  document: T
  setName: (value: string) => void
  mutate: (fn: (next: T) => void) => void
  onReplace: (value: StrategyDocument) => void
}

export function RulesEditor(props: RulesEditorProps<StrategyDocument>) {
  if (isReportConditionsDocument(props.document)) {
    return (
      <ReportConditionsEditor
        {...props}
        document={props.document}
        mutate={(fn) => props.mutate((next) => { if (isReportConditionsDocument(next)) fn(next) })}
      />
    )
  }
  return (
    <LegacyRulesEditor
      {...props}
      document={props.document}
      mutate={(fn) => props.mutate((next) => { if (!isReportConditionsDocument(next)) fn(next) })}
    />
  )
}

function ReportConditionsEditor({ detail, name, document, setName, mutate, onReplace }: RulesEditorProps<StrategyDocumentV2>) {
  const readOnly = detail.is_system_template || detail.lifecycle === 'archived'
  return (
    <div className={`strategy-rule-editor ${readOnly ? 'is-readonly' : ''}`}>
      {readOnly && <div className="strategy-readonly-note"><LockKeyhole size={15} />{detail.is_system_template ? '系统模板只读，请先复制为个人策略。' : '归档策略恢复后才能编辑。'}</div>}
      <RuleSection index="01" title="原生 UZI 报告条件回放 V2" description="研究结论直接取自冻结报告；V2 只回放持仓股票，不生成自定义基金复合信号。">
        <div className="strategy-form-grid">
          <Field label="策略名称"><input value={name} disabled={readOnly} onChange={(event) => setName(event.target.value)} /></Field>
          <Field label="持仓分析强度">
            <AppSelect
              aria-label="持仓分析强度"
              value={document.report_inputs.research_profile}
              disabled={readOnly}
              onChange={(event) => mutate((next) => { next.report_inputs.research_profile = event.target.value as ResearchProfile })}
            >
              <option value="lite">Lite · 完整 Agent 轻量深度</option>
              <option value="medium">Medium · 完整 Agent 标准深度</option>
              <option value="deep">Deep · 完整 Agent 深度研究</option>
            </AppSelect>
          </Field>
          <NumberField label="UZI 持仓数量" value={document.report_inputs.top_n} min={5} max={20} disabled={readOnly} onChange={(value) => mutate((next) => { next.report_inputs.top_n = value })} />
          <Field label="策略说明" wide><textarea value={document.metadata.description} disabled={readOnly} onChange={(event) => mutate((next) => { next.metadata.description = event.target.value })} /></Field>
        </div>
        <div className="strategy-lock-contract"><LockKeyhole size={14} /><span>数据中心冻结 Bundle → 完整 Agent 报告 → 原生评级与综合作战计划。数据与研究引用缺口交给 Agent 按原生规则判断，不单独禁止启动，也不用中性分补齐；冻结 hash、来源权限与 PIT 安全校验保持独立。</span></div>
      </RuleSection>
      <RuleSection index="02" title="已固定的报告执行约定" description="以下是回放成交约定，不改变 UZI 评分、评级、入场价、止损价或目标价。">
        <div className="publish-review-grid">
          <article><strong>信号来源</strong><code>{document.report_signal.source}</code><small>{document.report_signal.extractor_version}</small></article>
          <article><strong>首批仓位</strong><span>原始披露权重 × 50%</span><small>剩余资金保留现金，不归一化持仓权重</small></article>
          <article><strong>成交时点</strong><span>日线收盘触发，次交易日开盘</span><small>入场条件有效 3 个交易日</small></article>
          <article><strong>持仓计划</strong><span>入场后锁定原报告计划</span><small>开盘跳出止损/目标范围则取消入场</small></article>
        </div>
        <NumberField label="单票仓位上限 (%)" value={document.execution.max_single_stock_pct} min={1} max={100} disabled={readOnly} onChange={(value) => mutate((next) => { next.execution.max_single_stock_pct = value })} />
        <div className="strategy-checkbox-row"><CheckField label="仅持仓组合回测" checked disabled /><CheckField label="严格 point-in-time" checked disabled /><CheckField label="冻结报告及来源可追溯" checked disabled /></div>
      </RuleSection>
      <RuleSection index="03" title="调度与不可变来源" description="自动日报默认关闭；报告生成不会隐式联网补数。未冻结输入请先到数据中心补齐。">
        <div className="strategy-form-grid">
          <Field label="日报时间"><input type="time" disabled={readOnly} value={document.schedule_defaults.local_time} onChange={(event) => mutate((next) => { next.schedule_defaults.local_time = event.target.value })} /></Field>
          <Field label="模型 ID"><input disabled={readOnly} value={document.pins.model_id} onChange={(event) => mutate((next) => { next.pins.model_id = event.target.value })} /></Field>
          <Field label="UZI 方法版本"><input disabled value={document.pins.uzi_methodology_version} /></Field>
          <Field label="源码 commit"><input disabled value={document.pins.uzi_source_commit} /></Field>
        </div>
        <CheckField label="启用自动日报" checked={document.schedule_defaults.enabled} disabled={readOnly} onChange={(value) => mutate((next) => { next.schedule_defaults.enabled = value })} />
        {!readOnly && <AdvancedDocumentEditor document={document} onReplace={onReplace} />}
      </RuleSection>
    </div>
  )
}

function LegacyRulesEditor({ detail, name, document, setName, mutate, onReplace }: RulesEditorProps<StrategyDocumentV1>) {
  const readOnly = detail.is_system_template || detail.lifecycle === 'archived'
  return (
    <div className={`strategy-rule-editor ${readOnly ? 'is-readonly' : ''}`}>
      {readOnly && <div className="strategy-readonly-note"><LockKeyhole size={15} />{detail.is_system_template ? '系统模板只读，请先复制为个人策略。' : '归档策略恢复后才能编辑。'}</div>}
      <RuleSection index="01" title="策略身份与报告输入" description="持仓个股 UZI 是权益基金策略的必需输入，不能关闭。">
        <div className="strategy-form-grid">
          <Field label="策略名称"><input value={name} disabled={readOnly} onChange={(event) => setName(event.target.value)} /></Field>
          <Field label="持仓分析强度">
            <AppSelect
              aria-label="持仓分析强度"
              value={document.report_inputs.research_profile}
              disabled={readOnly}
              onChange={(event) => mutate((next) => { next.report_inputs.research_profile = event.target.value as ResearchProfile })}
            >
              <option value="lite">Lite · 快速回测补跑</option>
              <option value="medium">Medium · 标准研究</option>
              <option value="deep">Deep · 完整深度研究</option>
            </AppSelect>
          </Field>
          <Field label="UZI 持仓数量"><input type="number" min="5" max="20" value={document.report_inputs.top_n} disabled={readOnly} onChange={(event) => mutate((next) => { next.report_inputs.top_n = Number(event.target.value) })} /></Field>
          <Field label="策略说明" wide><textarea value={document.metadata.description} disabled={readOnly} onChange={(event) => mutate((next) => { next.metadata.description = event.target.value })} /></Field>
        </div>
        <div className="strategy-lock-contract"><LockKeyhole size={14} /><span><strong>holding_uzi_required = true</strong>基金个股分析为强制合同；缺失时输出 BLOCKED，不用中性分填充。</span></div>
        <div className="strategy-checkbox-row">
          <CheckField label="生成独立个股信号" checked={document.report_inputs.independent_holding_signals_enabled} disabled={readOnly} onChange={(value) => mutate((next) => { next.report_inputs.independent_holding_signals_enabled = value })} />
          {(['fund_only', 'holdings_portfolio'] as BacktestMode[]).map((mode) => (
            <CheckField
              key={mode}
              label={mode === 'fund_only' ? '基金本体回测' : '持仓组合回测'}
              checked={document.report_inputs.enabled_backtest_modes.includes(mode)}
              disabled={readOnly}
              onChange={(value) => mutate((next) => {
                next.report_inputs.enabled_backtest_modes = value
                  ? [...new Set([...next.report_inputs.enabled_backtest_modes, mode])]
                  : next.report_inputs.enabled_backtest_modes.filter((item) => item !== mode)
              })}
            />
          ))}
        </div>
      </RuleSection>

      <RuleSection index="02" title="基金复合模型" description="默认 40 / 40 / 20；三组权重固定相加为 100%，缺失模块不重分配。">
        <div className="strategy-weight-grid">
          <PercentField label="基金表现/风险" value={document.fund_composite.fund_performance_risk} disabled={readOnly} onChange={(value) => mutate((next) => { next.fund_composite.fund_performance_risk = value })} />
          <PercentField label="持仓个股质量" value={document.fund_composite.holding_stock_quality} disabled={readOnly} onChange={(value) => mutate((next) => { next.fund_composite.holding_stock_quality = value })} />
          <PercentField label="持仓结构质量" value={document.fund_composite.holding_structure_quality} disabled={readOnly} onChange={(value) => mutate((next) => { next.fund_composite.holding_structure_quality = value })} />
        </div>
        <strong className={`weight-total ${Math.abs(Object.values(document.fund_composite).reduce((sum, value) => sum + value, 0) - 1) < 0.0001 ? 'is-valid' : 'is-invalid'}`}>
          当前合计 {(Object.values(document.fund_composite).reduce((sum, value) => sum + value, 0) * 100).toFixed(1)}%
        </strong>
        <div className="strategy-factor-columns">
          <FactorGroup title="基金表现/风险因子" weights={document.factor_weights.fund_performance_risk} disabled={readOnly} onChange={(key, value) => mutate((next) => { next.factor_weights.fund_performance_risk[key] = value })} />
          <FactorGroup title="持仓质量因子" weights={document.factor_weights.holding_stock_quality} disabled={readOnly} onChange={(key, value) => mutate((next) => { next.factor_weights.holding_stock_quality[key] = value })} />
          <FactorGroup title="持仓结构因子" weights={document.factor_weights.holding_structure_quality} disabled={readOnly} onChange={(key, value) => mutate((next) => { next.factor_weights.holding_structure_quality[key] = value })} />
        </div>
      </RuleSection>

      <RuleSection index="03" title="信号状态与质量门" description="四态状态机：ALLOW_BUY / WATCH / AVOID / BLOCKED；覆盖不足不会偷偷补分。">
        <div className="strategy-form-grid is-four">
          <NumberField label="买入阈值" value={document.signal_thresholds.buy} min={0} max={100} disabled={readOnly} onChange={(value) => mutate((next) => { next.signal_thresholds.buy = value })} />
          <NumberField label="观察阈值" value={document.signal_thresholds.watch} min={0} max={100} disabled={readOnly} onChange={(value) => mutate((next) => { next.signal_thresholds.watch = value })} />
          <PercentField label="最低置信度" value={document.signal_thresholds.minimum_confidence} disabled={readOnly} onChange={(value) => mutate((next) => { next.signal_thresholds.minimum_confidence = value })} />
          <NumberField label="缺报沿用天数" value={document.signal_thresholds.missing_report_carry_days} min={0} max={20} disabled={readOnly} onChange={(value) => mutate((next) => { next.signal_thresholds.missing_report_carry_days = value })} />
          <PercentField label="正常 coverage" value={document.quality_gates.normal_coverage} disabled={readOnly} onChange={(value) => mutate((next) => { next.quality_gates.normal_coverage = value })} />
          <PercentField label="最低 coverage" value={document.quality_gates.minimum_coverage} disabled={readOnly} onChange={(value) => mutate((next) => { next.quality_gates.minimum_coverage = value })} />
          <NumberField label="持仓披露最大陈旧天数" value={document.quality_gates.max_holding_staleness_days} min={1} max={730} disabled={readOnly} onChange={(value) => mutate((next) => { next.quality_gates.max_holding_staleness_days = value })} />
        </div>
        <div className="strategy-checkbox-row">
          <CheckField label="报告允许交付" checked={document.quality_gates.require_report_allowed} disabled={readOnly} onChange={(value) => mutate((next) => { next.quality_gates.require_report_allowed = value })} />
          <CheckField label="无关键问题" checked={document.quality_gates.require_no_critical} disabled={readOnly} onChange={(value) => mutate((next) => { next.quality_gates.require_no_critical = value })} />
          <CheckField label="标的代码一致" checked={document.quality_gates.require_symbol_match} disabled={readOnly} onChange={(value) => mutate((next) => { next.quality_gates.require_symbol_match = value })} />
          <CheckField label="严格 point-in-time" checked disabled />
        </div>
      </RuleSection>

      <RuleSection index="04" title="Hikyuu 技术规则与执行" description="报告决定交易许可，Hikyuu MA 交叉产生技术事件；费率按资产类型分别固化。">
        <div className="strategy-form-grid is-four">
          <NumberField label="快均线" value={document.execution.fast_period} min={2} max={120} disabled={readOnly} onChange={(value) => mutate((next) => { next.execution.fast_period = value })} />
          <NumberField label="慢均线" value={document.execution.slow_period} min={3} max={250} disabled={readOnly} onChange={(value) => mutate((next) => { next.execution.slow_period = value })} />
          <NumberField label="单票仓位上限 (%)" value={document.execution.max_single_stock_pct} min={1} max={100} disabled={readOnly} onChange={(value) => mutate((next) => { next.execution.max_single_stock_pct = value })} />
          <NumberField label="再平衡偏离百分点" value={document.execution.rebalance_drift_pct_points} min={0} max={100} disabled={readOnly} onChange={(value) => mutate((next) => { next.execution.rebalance_drift_pct_points = value })} />
        </div>
        <div className="strategy-form-grid is-four">
          <NumberField label="基金最大仓位 (%)" value={Number(document.asset_execution.otc_fund.max_position_pct ?? 100)} min={1} max={100} disabled={readOnly} onChange={(value) => mutate((next) => { next.asset_execution.otc_fund.max_position_pct = value })} />
          <NumberField label="单次建仓比例 (%)" value={Number(document.asset_execution.otc_fund.entry_tranche_pct ?? 100)} min={1} max={100} disabled={readOnly} onChange={(value) => mutate((next) => { next.asset_execution.otc_fund.entry_tranche_pct = value })} />
          <NumberField label="最大建仓次数" value={Number(document.asset_execution.otc_fund.max_entry_tranches ?? 1)} min={1} max={100} disabled={readOnly} onChange={(value) => mutate((next) => { next.asset_execution.otc_fund.max_entry_tranches = value })} />
          <NumberField label="建仓间隔估值日" value={Number(document.asset_execution.otc_fund.minimum_entry_interval_days ?? 0)} min={0} max={250} disabled={readOnly} onChange={(value) => mutate((next) => { next.asset_execution.otc_fund.minimum_entry_interval_days = value })} />
        </div>
        <div className="strategy-lock-contract"><ShieldCheck size={14} /><span>场外基金每批金额按当日账户权益计算，并受最大仓位约束；一个买入事件可按确认周期与间隔持续分批，直到达到仓位或次数上限。</span></div>
        <AssetFeeEditor document={document} disabled={readOnly} mutate={mutate} />
      </RuleSection>

      <RuleSection index="05" title="调度、数据 Pin 与完整合同" description="版本发布后这些值共同进入 content hash；回测不能临时覆盖。">
        <div className="strategy-form-grid is-four">
          <Field label="日报时间"><input type="time" disabled={readOnly} value={document.schedule_defaults.local_time} onChange={(event) => mutate((next) => { next.schedule_defaults.local_time = event.target.value })} /></Field>
          <Field label="结算截止"><input type="time" disabled={readOnly} value={document.schedule_defaults.settlement_cutoff} onChange={(event) => mutate((next) => { next.schedule_defaults.settlement_cutoff = event.target.value })} /></Field>
          <Field label="UZI 方法版本"><input disabled={readOnly} value={document.pins.uzi_methodology_version} onChange={(event) => mutate((next) => { next.pins.uzi_methodology_version = event.target.value })} /></Field>
          <Field label="模型 ID"><input disabled={readOnly} value={document.pins.model_id} onChange={(event) => mutate((next) => { next.pins.model_id = event.target.value })} /></Field>
          <Field label="源码 commit"><input disabled={readOnly} value={document.pins.uzi_source_commit} onChange={(event) => mutate((next) => { next.pins.uzi_source_commit = event.target.value })} /></Field>
          <Field label="Prompt hash"><input disabled={readOnly} value={document.pins.prompt_hash} onChange={(event) => mutate((next) => { next.pins.prompt_hash = event.target.value })} /></Field>
        </div>
        <CheckField label="启用自动日报" checked={document.schedule_defaults.enabled} disabled={readOnly} onChange={(value) => mutate((next) => { next.schedule_defaults.enabled = value })} />
        {!readOnly && <AdvancedDocumentEditor document={document} onReplace={onReplace} />}
      </RuleSection>
    </div>
  )
}
