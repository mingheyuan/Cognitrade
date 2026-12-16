from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from datetime import date
from enum import StrEnum
from typing import TYPE_CHECKING, Annotated, Literal, TypeGuard, cast

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from research_system.strategies.trading_calendar import next_trading_day


class StrategyLifecycle(StrEnum):
    DRAFT = "draft"
    PUBLISHED = "published"
    ARCHIVED = "archived"


class GovernanceState(StrEnum):
    PUBLISHED = "published"
    VERIFIED = "verified"
    PROMOTED = "promoted"


class SignalState(StrEnum):
    ALLOW_BUY = "ALLOW_BUY"
    WATCH = "WATCH"
    AVOID = "AVOID"
    BLOCKED = "BLOCKED"


class BacktestMode(StrEnum):
    FUND_ONLY = "fund_only"
    HOLDINGS_PORTFOLIO = "holdings_portfolio"
    SINGLE_STOCK = "single_stock"


class JobStatus(StrEnum):
    QUEUED = "queued"
    RUNNING = "running"
    PAUSED = "paused"
    COMPLETED = "completed"
    COMPLETED_PARTIAL = "completed_partial"
    FAILED = "failed"
    CANCELLED = "cancelled"


class ReportSetStatus(StrEnum):
    BUILDING = "building"
    FINAL = "final"
    FINAL_PARTIAL = "final_partial"
    BLOCKED = "blocked"


Weight = Annotated[float, Field(ge=0.0, le=1.0)]
Percent = Annotated[float, Field(ge=0.0, le=100.0)]


REGISTERED_FUND_FACTORS = frozenset(
    {
        "year_1_return",
        "since_inception_annualized",
        "benchmark_excess_year_1",
        "max_drawdown",
        "volatility",
        "fee",
        "return_consistency",
    }
)
UZI_DIMENSION_FACTOR_SPECS: tuple[tuple[str, str, str], ...] = (
    ("uzi_dim_1_financials", "1_financials", "财务质量"),
    ("uzi_dim_2_kline", "2_kline", "技术形态"),
    ("uzi_dim_3_macro", "3_macro", "宏观周期"),
    ("uzi_dim_4_peers", "4_peers", "同业对比"),
    ("uzi_dim_5_chain", "5_chain", "产业链位势"),
    ("uzi_dim_6_research", "6_research", "卖方研报"),
    ("uzi_dim_7_industry", "7_industry", "行业景气"),
    ("uzi_dim_8_materials", "8_materials", "原材料成本"),
    ("uzi_dim_9_futures", "9_futures", "期货关联"),
    ("uzi_dim_10_valuation", "10_valuation", "估值分位"),
    ("uzi_dim_11_governance", "11_governance", "公司治理"),
    ("uzi_dim_12_capital_flow", "12_capital_flow", "资金流向"),
    ("uzi_dim_13_policy", "13_policy", "政策导向"),
    ("uzi_dim_14_moat", "14_moat", "护城河壁垒"),
    ("uzi_dim_15_events", "15_events", "事件催化"),
    ("uzi_dim_16_lhb", "16_lhb", "龙虎榜资金"),
    ("uzi_dim_17_sentiment", "17_sentiment", "市场情绪"),
    ("uzi_dim_18_trap", "18_trap", "防雷排雷"),
    ("uzi_dim_19_contests", "19_contests", "实盘组合热度"),
)
UZI_DIMENSION_FACTORS = frozenset(item[0] for item in UZI_DIMENSION_FACTOR_SPECS)

UZI_PANEL_FACTOR_SPECS: tuple[tuple[str, str], ...] = (
    ("uzi_overall_score", "UZI 综合总评"),
    ("uzi_fundamental_score", "基本面综合分"),
    ("uzi_panel_consensus", "51 评委共识分"),
    ("uzi_panel_bullish_ratio", "评委看多占比"),
    ("uzi_panel_bearish_ratio", "评委看空占比"),
    ("uzi_panel_net_sentiment", "评委净多空情绪"),
    ("uzi_panel_active_ratio", "评委有效表态率"),
)
UZI_PANEL_FACTORS = frozenset(item[0] for item in UZI_PANEL_FACTOR_SPECS)

UZI_SCHOOL_FACTOR_SPECS: tuple[tuple[str, str, str], ...] = (
    ("uzi_school_A_value", "A", "经典价值派共识"),
    ("uzi_school_B_growth", "B", "成长派共识"),
    ("uzi_school_C_macro", "C", "宏观派共识"),
    ("uzi_school_D_technical", "D", "技术派共识"),
    ("uzi_school_E_cn_value", "E", "中式价投共识"),
    ("uzi_school_F_youzi", "F", "A 股游资共识"),
    ("uzi_school_G_quant", "G", "量化派共识"),
    ("uzi_school_H_tech_leader", "H", "科技领袖派共识"),
    ("uzi_school_I_ai_bottleneck", "I", "AI 卡位/瓶颈共识"),
)
UZI_SCHOOL_FACTORS = frozenset(item[0] for item in UZI_SCHOOL_FACTOR_SPECS)

REGISTERED_HOLDING_FACTORS = (
    UZI_PANEL_FACTORS | UZI_DIMENSION_FACTORS | UZI_SCHOOL_FACTORS
)
REGISTERED_STRUCTURE_FACTORS = frozenset(
    {
        "count_coverage",
        "weight_coverage",
        "disclosure_freshness",
        "concentration_risk",
        "lookthrough_completeness",
        "unsupported_weight",
    }
)

FORMAL_FACTOR_CATALOG: tuple[dict[str, str], ...] = (
    *(
        {
            "key": key,
            "label": label,
            "group": "uzi_core",
            "group_label": "UZI 核心与 51 评委共识",
            "scale": "0-100",
            "source": "synthesis / panel",
        }
        for key, label in UZI_PANEL_FACTOR_SPECS
    ),
    *(
        {
            "key": key,
            "raw_key": dim_key,
            "label": f"{dim_key.split('_', 1)[0]}·{label}",
            "group": "uzi_dimension",
            "group_label": "UZI 22 维定量打分",
            "scale": "0-100 (原始 0-10 × 10)",
            "source": f"dimensions.dimensions.{dim_key}",
        }
        for key, dim_key, label in UZI_DIMENSION_FACTOR_SPECS
    ),
    *(
        {
            "key": key,
            "school_id": sid,
            "label": label,
            "group": "uzi_school",
            "group_label": "UZI 9 大投资流派共识",
            "scale": "0-100",
            "source": f"synthesis.school_scores.{sid}",
        }
        for key, sid, label in UZI_SCHOOL_FACTOR_SPECS
    ),
    {"key": "year_1_return", "label": "基金近1年收益", "group": "fund_performance_risk", "group_label": "基金绩效与风险", "scale": "0-100", "source": "fund_report.returns_pct.year_1"},
    {"key": "since_inception_annualized", "label": "成立以来年化收益", "group": "fund_performance_risk", "group_label": "基金绩效与风险", "scale": "0-100", "source": "fund_report.risk.annualized_return_pct"},
    {"key": "benchmark_excess_year_1", "label": "近1年基准超额", "group": "fund_performance_risk", "group_label": "基金绩效与风险", "scale": "0-100", "source": "fund_report.benchmark.excess_return_year_1_pct"},
    {"key": "max_drawdown", "label": "最大回撤控制", "group": "fund_performance_risk", "group_label": "基金绩效与风险", "scale": "0-100", "source": "fund_report.risk.max_drawdown_pct"},
    {"key": "volatility", "label": "波动率控制", "group": "fund_performance_risk", "group_label": "基金绩效与风险", "scale": "0-100", "source": "fund_report.risk.annualized_volatility_pct"},
    {"key": "fee", "label": "费率优势", "group": "fund_performance_risk", "group_label": "基金绩效与风险", "scale": "0-100", "source": "fund_report.fee_pct"},
    {"key": "return_consistency", "label": "收益稳定性", "group": "fund_performance_risk", "group_label": "基金绩效与风险", "scale": "0-100", "source": "fund_report.risk.positive_period_ratio"},
    {"key": "count_coverage", "label": "持仓数量覆盖度", "group": "holding_structure_quality", "group_label": "持仓结构与披露质量", "scale": "0-100", "source": "holdings.count"},
    {"key": "weight_coverage", "label": "持仓权重覆盖度", "group": "holding_structure_quality", "group_label": "持仓结构与披露质量", "scale": "0-100", "source": "holdings.weight"},
    {"key": "disclosure_freshness", "label": "披露新鲜度", "group": "holding_structure_quality", "group_label": "持仓结构与披露质量", "scale": "0-100", "source": "fund_report.disclosure_age_days"},
    {"key": "concentration_risk", "label": "集中度风险控制", "group": "holding_structure_quality", "group_label": "持仓结构与披露质量", "scale": "0-100", "source": "holdings.max_weight"},
    {"key": "lookthrough_completeness", "label": "穿透完整度", "group": "holding_structure_quality", "group_label": "持仓结构与披露质量", "scale": "0-100", "source": "fund_report.holding_source"},
    {"key": "unsupported_weight", "label": "可覆盖权重占比", "group": "holding_structure_quality", "group_label": "持仓结构与披露质量", "scale": "0-100", "source": "holdings.supported"},
)

FORMAL_FACTOR_KEYS: frozenset[str] = frozenset(spec["key"] for spec in FORMAL_FACTOR_CATALOG)
UZI_STOCK_FACTOR_KEYS: frozenset[str] = frozenset(
    spec["key"]
    for spec in FORMAL_FACTOR_CATALOG
    if spec["group"] in {"uzi_core", "uzi_dimension", "uzi_school"}
)


# Pydantic accepts a float literal and a different version constant on the
# subclass. Static typing can only express the numeric type and both versions.
if TYPE_CHECKING:
    _MetadataVersion = Literal["1", "2"]
    _EntryFraction = float
else:
    _MetadataVersion = Literal["1"]
    _EntryFraction = Literal[0.5]


class StrategyMetadata(BaseModel):
    model_config = ConfigDict(extra="forbid")

    schema_version: _MetadataVersion = "1"
    description: str = Field(default="", max_length=2000)


class StrategyPins(BaseModel):
    model_config = ConfigDict(extra="forbid")

    uzi_methodology_version: str = "3.9.2"
    uzi_source_commit: str = "repository-current"
    model_id: str = "workspace-default"
    model_parameters: dict[str, str | int | float | bool | None] = Field(default_factory=dict)
    prompt_hash: str = "domain-pack-managed"
    output_schema_versions: dict[str, str] = Field(
        default_factory=lambda: {
            "fund_snapshot": "1",
            "fund_analysis": "1",
            "uzi_native_analysis": "1",
            "research_report": "1",
        }
    )
    snapshot_schema_version: str = "1"
    factor_extractor_version: str = "fund-composite-v1"

    @field_validator(
        "uzi_methodology_version",
        "uzi_source_commit",
        "model_id",
        "prompt_hash",
        "snapshot_schema_version",
        "factor_extractor_version",
    )
    @classmethod
    def non_empty_pin(cls, value: str) -> str:
        normalized = value.strip()
        if not normalized:
            raise ValueError("策略发布固定项不能为空")
        return normalized


class ReportInputs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    holding_uzi_required: Literal[True] = True
    research_profile: Literal["lite", "medium", "deep"] = "deep"
    top_n: int = Field(default=10, ge=5, le=20)
    independent_holding_signals_enabled: bool = True
    enabled_backtest_modes: list[BacktestMode] = Field(
        default_factory=lambda: [BacktestMode.FUND_ONLY, BacktestMode.HOLDINGS_PORTFOLIO]
    )
    supported_fund_types: list[str] = Field(
        default_factory=lambda: [
            "股票型",
            "偏股混合型",
            "A股指数型",
            "ETF",
            "ETF联接",
            "LOF",
            "可穿透FOF",
        ]
    )

    @field_validator("enabled_backtest_modes")
    @classmethod
    def unique_modes(cls, value: list[BacktestMode]) -> list[BacktestMode]:
        return list(dict.fromkeys(value))

    @field_validator("supported_fund_types")
    @classmethod
    def normalize_fund_types(cls, value: list[str]) -> list[str]:
        normalized = list(dict.fromkeys(clean for item in value if (clean := item.strip())))
        if not normalized:
            raise ValueError("至少需要一种受支持基金类型")
        return normalized


class FundCompositeWeights(BaseModel):
    model_config = ConfigDict(extra="forbid")

    fund_performance_risk: Weight = 0.40
    holding_stock_quality: Weight = 0.40
    holding_structure_quality: Weight = 0.20

    @model_validator(mode="after")
    def weights_sum_to_one(self) -> "FundCompositeWeights":
        total = self.fund_performance_risk + self.holding_stock_quality + self.holding_structure_quality
        if abs(total - 1.0) > 1e-8:
            raise ValueError("基金复合模型三个模块权重之和必须等于 1")
        return self


class FactorWeights(BaseModel):
    model_config = ConfigDict(extra="forbid")

    fund_performance_risk: dict[str, Weight] = Field(
        default_factory=lambda: {
            "year_1_return": 0.20,
            "since_inception_annualized": 0.15,
            "benchmark_excess_year_1": 0.15,
            "max_drawdown": 0.20,
            "volatility": 0.15,
            "fee": 0.05,
            "return_consistency": 0.10,
        }
    )
    holding_stock_quality: dict[str, Weight] = Field(
        default_factory=lambda: {"uzi_overall_score": 1.0}
    )
    holding_structure_quality: dict[str, Weight] = Field(
        default_factory=lambda: {
            "count_coverage": 0.25,
            "weight_coverage": 0.25,
            "disclosure_freshness": 0.20,
            "concentration_risk": 0.10,
            "lookthrough_completeness": 0.10,
            "unsupported_weight": 0.10,
        }
    )

    @model_validator(mode="after")
    def registered_and_normalized(self) -> "FactorWeights":
        groups = (
            ("fund_performance_risk", self.fund_performance_risk, REGISTERED_FUND_FACTORS),
            ("holding_stock_quality", self.holding_stock_quality, REGISTERED_HOLDING_FACTORS),
            ("holding_structure_quality", self.holding_structure_quality, REGISTERED_STRUCTURE_FACTORS),
        )
        for label, weights, registered in groups:
            unknown = set(weights) - registered
            if unknown:
                raise ValueError(f"{label} 包含未登记因子: {', '.join(sorted(unknown))}")
            if not weights or abs(sum(weights.values()) - 1.0) > 1e-8:
                raise ValueError(f"{label} 因子权重之和必须等于 1")
        return self


class SignalThresholds(BaseModel):
    model_config = ConfigDict(extra="forbid")

    buy: Percent = 70.0
    watch: Percent = 55.0
    minimum_confidence: Weight = 0.65
    missing_report_carry_days: int = Field(default=3, ge=0, le=20)

    @model_validator(mode="after")
    def ordered_thresholds(self) -> "SignalThresholds":
        if self.watch >= self.buy:
            raise ValueError("观察阈值必须低于买入阈值")
        return self


class QualityGates(BaseModel):
    model_config = ConfigDict(extra="forbid")

    normal_coverage: Weight = 0.80
    minimum_coverage: Weight = 0.60
    max_holding_staleness_days: int = Field(default=120, ge=1, le=730)
    require_report_allowed: bool = True
    require_no_critical: bool = True
    require_symbol_match: bool = True
    point_in_time_required: Literal[True] = True

    @model_validator(mode="after")
    def ordered_coverage(self) -> "QualityGates":
        if self.minimum_coverage >= self.normal_coverage:
            raise ValueError("最低 coverage 必须低于正常 coverage")
        return self


class ExecutionRules(BaseModel):
    model_config = ConfigDict(extra="forbid")

    technical_rule: Literal["ma_cross"] = "ma_cross"
    fast_period: int = Field(default=5, ge=2, le=120)
    slow_period: int = Field(default=20, ge=3, le=250)
    max_single_stock_pct: Percent = 20.0
    rebalance_drift_pct_points: Percent = 2.0

    @model_validator(mode="after")
    def valid_ma_periods(self) -> "ExecutionRules":
        if self.fast_period >= self.slow_period:
            raise ValueError("快均线周期必须小于慢均线周期")
        if self.max_single_stock_pct <= 0:
            raise ValueError("单只股票仓位上限必须大于 0")
        return self


class StockExecutionRules(BaseModel):
    model_config = ConfigDict(extra="forbid")

    board_lot: int = Field(default=100, ge=1)
    commission_rate: Weight = 0.00025
    minimum_commission: float = Field(default=5.0, ge=0.0)
    stamp_duty_rate: Weight = 0.0005
    transfer_fee_rate: Weight = 0.00001
    settlement: Literal["T+1"] = "T+1"


class ExchangeFundExecutionRules(BaseModel):
    model_config = ConfigDict(extra="forbid")

    board_lot: int = Field(default=100, ge=1)
    commission_rate: Weight = 0.00025
    minimum_commission: float = Field(default=5.0, ge=0.0)
    settlement: Literal["T+1"] = "T+1"


class OtcFundExecutionRules(BaseModel):
    model_config = ConfigDict(extra="forbid")

    subscription_fee_rate_fallback: Weight = 0.0015
    redemption_fee_rate_fallback: Weight = 0.005
    subscription_confirmation_days: int = Field(default=1, ge=1, le=10)
    redemption_confirmation_days: int = Field(default=2, ge=1, le=20)
    require_open_status: bool = True
    missing_open_status_policy: Literal["assume_open_degraded", "block"] = "assume_open_degraded"
    # Percentages are expressed as human-facing 0..100 values, matching
    # ExecutionRules.max_single_stock_pct.  The defaults deliberately preserve
    # every already-published strategy version's historical all-in behaviour.
    max_position_pct: float = Field(default=100.0, gt=0.0, le=100.0)
    entry_tranche_pct: float = Field(default=100.0, gt=0.0, le=100.0)
    max_entry_tranches: int = Field(default=1, ge=1, le=100)
    minimum_entry_interval_days: int = Field(default=0, ge=0, le=250)


class AssetExecutionRules(BaseModel):
    model_config = ConfigDict(extra="forbid")

    stock: StockExecutionRules = Field(default_factory=StockExecutionRules)
    exchange_fund: ExchangeFundExecutionRules = Field(default_factory=ExchangeFundExecutionRules)
    otc_fund: OtcFundExecutionRules = Field(default_factory=OtcFundExecutionRules)


class ScheduleDefaults(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: bool = False
    timezone: Literal["Asia/Shanghai"] = "Asia/Shanghai"
    local_time: str = Field(default="16:30", pattern=r"^(?:[01]\d|2[0-3]):[0-5]\d$")
    settlement_cutoff: str = Field(default="08:30", pattern=r"^(?:[01]\d|2[0-3]):[0-5]\d$")
    skip_non_trading_days: Literal[True] = True


class StrategyDocumentV1(BaseModel):
    model_config = ConfigDict(extra="forbid")

    metadata: StrategyMetadata = Field(default_factory=StrategyMetadata)
    pins: StrategyPins = Field(default_factory=StrategyPins)
    report_inputs: ReportInputs = Field(default_factory=ReportInputs)
    fund_composite: FundCompositeWeights = Field(default_factory=FundCompositeWeights)
    factor_weights: FactorWeights = Field(default_factory=FactorWeights)
    signal_thresholds: SignalThresholds = Field(default_factory=SignalThresholds)
    quality_gates: QualityGates = Field(default_factory=QualityGates)
    execution: ExecutionRules = Field(default_factory=ExecutionRules)
    asset_execution: AssetExecutionRules = Field(default_factory=AssetExecutionRules)
    schedule_defaults: ScheduleDefaults = Field(default_factory=ScheduleDefaults)


class StrategyMetadataV2(StrategyMetadata):
    schema_version: Literal["2"] = "2"


class FactorEntryRule(BaseModel):
    """Formal UZI stock factor threshold rule for V2 entry permission."""

    model_config = ConfigDict(extra="forbid")

    factor_id: str = Field(min_length=1, max_length=64)
    op: Literal[">=", ">", "<=", "<"] = ">="
    threshold: float

    @field_validator("factor_id")
    @classmethod
    def validate_factor_id(cls, value: str) -> str:
        cleaned = value.strip()
        if cleaned not in UZI_STOCK_FACTOR_KEYS:
            raise ValueError(f"未知的正式 UZI 持仓因子: {cleaned}")
        return cleaned


class FactorEntryPolicy(BaseModel):
    """Optional factor-driven entry evaluation policy for V2 report conditions."""

    model_config = ConfigDict(extra="forbid")

    mode: Literal["native_verdict", "factor_all", "native_or_factor"] = "native_verdict"
    rules: list[FactorEntryRule] = Field(default_factory=list, max_length=8)
    min_active_panel_ratio: float | None = Field(default=50.0, ge=0.0, le=100.0)
    entry_price_mode: Literal["battle_plan_entry", "next_open_market"] = "battle_plan_entry"

    @model_validator(mode="after")
    def validate_rules_required(self) -> "FactorEntryPolicy":
        if self.mode in {"factor_all", "native_or_factor"} and not self.rules:
            raise ValueError("因子入场模式至少需要 1 条正式因子规则")
        return self


class ReportConditionRules(BaseModel):
    """Versioned execution interpretation; the UZI research verdict is immutable."""

    model_config = ConfigDict(extra="forbid")

    model: Literal["report_conditions_v1"] = "report_conditions_v1"
    source: Literal["dashboard.battle_plan"] = "dashboard.battle_plan"
    extractor_version: Literal["uzi-battle-plan-v1"] = "uzi-battle-plan-v1"
    entry_fraction: _EntryFraction = 0.5
    entry_valid_trading_days: Literal[3] = 3
    evaluation: Literal["daily_close_next_open"] = "daily_close_next_open"
    position_plan: Literal["lock_on_entry"] = "lock_on_entry"
    gap_policy: Literal["cancel_outside_stop_target"] = "cancel_outside_stop_target"
    weight_policy: Literal["original_disclosed_no_normalization"] = "original_disclosed_no_normalization"
    factor_entry: FactorEntryPolicy | None = None


class ReportExecutionRules(BaseModel):
    model_config = ConfigDict(extra="forbid")

    max_single_stock_pct: float = Field(default=20.0, gt=0.0, le=100.0)


def _native_report_pins() -> StrategyPins:
    from research_system.runtime.domain_packs.finance import finance

    source = finance.methodology
    return StrategyPins(
        uzi_methodology_version=source.UZI_REPORT_VERSION,
        uzi_source_commit=source.UZI_SOURCE_COMMIT,
        factor_extractor_version="uzi-battle-plan-v1",
    )


class StrategyDocumentV2(BaseModel):
    model_config = ConfigDict(extra="forbid")

    metadata: StrategyMetadataV2 = Field(default_factory=StrategyMetadataV2)
    pins: StrategyPins = Field(default_factory=_native_report_pins)
    report_inputs: ReportInputs = Field(default_factory=lambda: ReportInputs(
        research_profile="medium", enabled_backtest_modes=[BacktestMode.HOLDINGS_PORTFOLIO],
    ))
    report_signal: ReportConditionRules = Field(default_factory=ReportConditionRules)
    quality_gates: QualityGates = Field(default_factory=QualityGates)
    execution: ReportExecutionRules = Field(default_factory=ReportExecutionRules)
    asset_execution: AssetExecutionRules = Field(default_factory=AssetExecutionRules)
    schedule_defaults: ScheduleDefaults = Field(default_factory=ScheduleDefaults)

    @model_validator(mode="after")
    def holdings_only(self) -> "StrategyDocumentV2":
        modes = set(self.report_inputs.enabled_backtest_modes)
        if not modes or not modes.issubset({BacktestMode.HOLDINGS_PORTFOLIO, BacktestMode.SINGLE_STOCK}):
            raise ValueError("原生报告条件回放须启用持仓组合或单股回测，不支持基金净值择时")
        return self

    @property
    def signal_thresholds(self) -> SignalThresholds:
        # Compatibility for orchestration scheduling only; never used to score V2.
        return SignalThresholds(missing_report_carry_days=self.report_signal.entry_valid_trading_days)


StrategyDocument = StrategyDocumentV1 | StrategyDocumentV2


def parse_strategy_document(document: StrategyDocument | Mapping[str, object]) -> StrategyDocument:
    if isinstance(document, (StrategyDocumentV1, StrategyDocumentV2)):
        return document
    # Only inspect the discriminator here. The selected model validates the full document.
    metadata = cast(Mapping[str, object] | None, document.get("metadata"))
    version = str(metadata.get("schema_version") or "1") if metadata else "1"
    return (StrategyDocumentV2 if version == "2" else StrategyDocumentV1).model_validate(document)


def is_report_conditions(document: StrategyDocument) -> TypeGuard[StrategyDocumentV2]:
    return isinstance(document, StrategyDocumentV2)


REPORT_CONDITIONS_TEMPLATE_KEY = "uzi_report_conditions_v2"
REPORT_CONDITIONS_TEMPLATE_NAME = "原生 UZI 报告条件回放 V2"


def report_conditions_template_document() -> StrategyDocumentV2:
    return StrategyDocumentV2(metadata=StrategyMetadataV2(
        description="原生三档正向评级与综合作战计划；披露权重首批 50%，日线收盘触发、次交易日开盘成交。",
    ))


FACTOR_CONDITIONS_TEMPLATE_KEY = "uzi_factor_conditions_v2"
FACTOR_CONDITIONS_TEMPLATE_NAME = "UZI 量化因子条件回放 V2"


def factor_conditions_template_document() -> StrategyDocumentV2:
    return StrategyDocumentV2(
        metadata=StrategyMetadataV2(
            description="基于 UZI 正式量化因子阈值触发入场（默认综合分 ≥ 60、多空净情绪 ≥ 50、有效评委占比 ≥ 60%），次日开盘成交并沿用止损/止盈计划。",
        ),
        report_signal=ReportConditionRules(
            factor_entry=FactorEntryPolicy(
                mode="factor_all",
                rules=[
                    FactorEntryRule(factor_id="uzi_overall_score", op=">=", threshold=60.0),
                    FactorEntryRule(factor_id="uzi_panel_net_sentiment", op=">=", threshold=50.0),
                ],
                min_active_panel_ratio=60.0,
                entry_price_mode="next_open_market",
            )
        ),
    )


SYSTEM_TEMPLATE_KEY = "equity_fund_report_v1"
SYSTEM_TEMPLATE_NAME = "权益基金日报复合策略 V1"


def blank_strategy_document(*, description: str = "") -> StrategyDocumentV1:
    return StrategyDocumentV1(metadata=StrategyMetadata(description=description))


def system_template_document() -> StrategyDocumentV1:
    return blank_strategy_document(
        description="基金表现/风险、持仓 UZI 质量与持仓结构质量的 40/40/20 复合策略。"
    )


def canonical_strategy_json(document: StrategyDocument | Mapping[str, object]) -> str:
    # V1 model/serialization are intentionally unchanged: published hashes are immutable.
    validated = parse_strategy_document(document)
    payload = validated.model_dump(mode="json", exclude_none=False)
    if is_report_conditions(validated) and validated.report_signal.factor_entry is None:
        del payload["report_signal"]["factor_entry"]
    return json.dumps(
        payload,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )


def strategy_content_hash(document: StrategyDocument | Mapping[str, object]) -> str:
    return hashlib.sha256(canonical_strategy_json(document).encode("utf-8")).hexdigest()


def next_weekday(value: date) -> date:
    """Backward-compatible name for the next XSHG trading session."""

    return next_trading_day(value)


__all__ = [
    "BacktestMode",
    "FACTOR_CONDITIONS_TEMPLATE_KEY",
    "FACTOR_CONDITIONS_TEMPLATE_NAME",
    "FORMAL_FACTOR_KEYS",
    "FactorEntryPolicy",
    "FactorEntryRule",
    "GovernanceState",
    "JobStatus",
    "REGISTERED_FUND_FACTORS",
    "REGISTERED_HOLDING_FACTORS",
    "REGISTERED_STRUCTURE_FACTORS",
    "ReportSetStatus",
    "SYSTEM_TEMPLATE_KEY",
    "SYSTEM_TEMPLATE_NAME",
    "SignalState",
    "StrategyDocumentV1",
    "StrategyDocumentV2",
    "StrategyDocument",
    "StrategyLifecycle",
    "UZI_STOCK_FACTOR_KEYS",
    "blank_strategy_document",
    "canonical_strategy_json",
    "factor_conditions_template_document",
    "next_weekday",
    "parse_strategy_document",
    "is_report_conditions",
    "report_conditions_template_document",
    "strategy_content_hash",
    "system_template_document",
]
