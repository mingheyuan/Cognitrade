"""Pin the parent fund disclosure and verify the ordered ten-stock portfolio."""

from __future__ import annotations

from collections.abc import Mapping, MutableMapping, Sequence
from datetime import date, datetime
from typing import TYPE_CHECKING, Any

from research_system.common.records import parse_record
from research_system.common.timeutil import as_aware_utc
from research_system.market_data.report_manifests import (
    ReportInputError,
    report_symbol_key,
)

if TYPE_CHECKING:
    from research_system.market_data.contracts import MaterializedBundle
    from research_system.market_data.fund_holdings_contracts import (
        FundTopHoldingsPayload,
    )
    from research_system.market_data.models import (
        MarketDataBundle,
        MarketDataBundleItem,
        ReportDataManifest,
    )
    from research_system.market_data.repository import MarketDataRepository


def dependency_hash_row(item: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "ordinal": int(item["ordinal"]),
        "dependency_kind": str(item["dependency_kind"]),
        "symbol": str(item["symbol"]),
        "market": str(item["market"]),
        "bundle_id": str(item["bundle_id"]),
        "bundle_manifest_hash": str(item["bundle_manifest_hash"]),
        "snapshot_id": str(item["snapshot_id"]),
        "snapshot_content_hash": str(item["snapshot_content_hash"]),
        "context": parse_record(item.get("context")),
    }


def validate_fund_report_manifest(
    manifest: Mapping[str, Any],
    *,
    fund_code: str,
) -> None:
    """Require an exact parent-derived ten-stock manifest, including lineage."""

    items = [dict(item) for item in manifest.get("items") or [] if isinstance(item, Mapping)]
    dependencies = [dict(item) for item in manifest.get("dependencies") or [] if isinstance(item, Mapping)]
    if str(manifest.get("report_kind") or "") != "fund_top_holdings":
        raise ReportInputError(
            "fund_report_kind_mismatch",
            "基金持仓报告 manifest 类型必须是 fund_top_holdings",
        )
    if len(items) != 10:
        raise ReportInputError(
            "fund_top_ten_required",
            "基金持仓报告必须且只能包含十只股票",
        )
    if len(dependencies) != 1 or str(dependencies[0].get("dependency_kind") or "") != "fund_top_holdings":
        raise ReportInputError(
            "fund_report_dependency_required",
            "基金持仓报告必须钉住一个父基金 PIT Bundle",
        )
    dependency = dependencies[0]
    context = parse_record(dependency.get("context"))
    expected_code = report_symbol_key(fund_code)
    if (
        str(dependency.get("market") or "").upper() != "CN_FUND"
        or report_symbol_key(str(dependency.get("symbol") or "")) != expected_code
        or report_symbol_key(str(context.get("fund_code") or "")) != expected_code
    ):
        raise ReportInputError(
            "fund_report_dependency_scope_mismatch",
            "基金报告 manifest 的父基金依赖与请求基金不一致",
        )
    try:
        selected_count = int(context["selected_top_n"])
    except (TypeError, ValueError, KeyError) as exc:
        raise ReportInputError(
            "fund_report_dependency_integrity_mismatch",
            "基金报告 manifest 缺少父披露持仓数量承诺",
        ) from exc
    if selected_count != 10:
        raise ReportInputError(
            "fund_top_ten_required",
            "基金持仓报告的父披露必须精确选择十只股票",
        )
    validate_fund_portfolio(items, context)


def validate_fund_portfolio(items: Sequence[Mapping[str, Any]], context: Mapping[str, Any]) -> None:
    item_symbols = [report_symbol_key(str(item.get("symbol") or "")) for item in items]
    holding_symbols = [report_symbol_key(str(symbol)) for symbol in context.get("holding_symbols") or []]
    if item_symbols != holding_symbols:
        raise ReportInputError(
            "fund_holding_portfolio_mismatch",
            "报告股票组合必须与父基金披露的前十大持仓顺序完全一致",
        )
    holding_weights = context.get("holding_weights")
    if not isinstance(holding_weights, Mapping):
        raise ReportInputError(
            "fund_report_dependency_integrity_mismatch",
            "基金报告 manifest 缺少父披露权重承诺",
        )
    for item in items:
        symbol = str(item.get("symbol") or "")
        expected_weight = holding_weights.get(
            symbol,
            holding_weights.get(report_symbol_key(symbol)),
        )
        try:
            matches = abs(float(item["weight"]) - float(expected_weight)) <= 1e-8
        except (TypeError, ValueError, KeyError):
            matches = False
        if not matches:
            raise ReportInputError(
                "fund_holding_weight_mismatch",
                f"{symbol} 的报告权重与父基金披露不一致",
            )


def _canonical_fund_dependency_context(payload: FundTopHoldingsPayload) -> dict[str, Any]:
    from research_system.market_data.contracts import canonical_hash

    holdings = [item.model_dump(mode="json") for item in payload.holdings]
    return {
        "fund_code": payload.fund_code,
        "fund_name": payload.fund_name,
        "asset_type": payload.asset_type,
        "holding_source": payload.holding_source,
        "disclosure_date": payload.disclosure_date.isoformat(),
        "availability_at": payload.availability_at.isoformat(),
        "selected_top_n": len(holdings),
        "holding_symbols": [item["symbol"] for item in holdings],
        "holding_weights": {item["symbol"]: item["fund_weight_pct"] for item in holdings},
        "lineage_hash": canonical_hash([item.model_dump(mode="json") for item in payload.lineage]),
    }


def materialize_fund_dependency(
    repository: MarketDataRepository, bundle: MarketDataBundle
) -> tuple[MaterializedBundle, FundTopHoldingsPayload]:
    from research_system.market_data.bundles import (
        BundleIntegrityError,
        BundleMaterializer,
    )
    from research_system.market_data.fund_holdings_contracts import (
        FUND_HOLDINGS_CONTRACT_VERSION,
        FUND_TOP_HOLDINGS_DIMENSION,
        FUND_TOP_HOLDINGS_REGISTRY,
        validate_fund_top_holdings_payload,
    )

    if bundle.contract_version != FUND_HOLDINGS_CONTRACT_VERSION:
        raise ReportInputError(
            "fund_holding_bundle_contract_mismatch",
            "基金持仓 Bundle 契约版本不受当前运行时支持",
        )
    try:
        materialized = BundleMaterializer(
            repository,
            registry=FUND_TOP_HOLDINGS_REGISTRY,
        ).materialize(bundle.id)
    except BundleIntegrityError as exc:
        raise ReportInputError(
            "fund_holding_bundle_invalid",
            "基金持仓 Bundle 未通过完整性校验",
        ) from exc
    if len(materialized.snapshots) != 1:
        raise ReportInputError(
            "fund_holding_bundle_slot_mismatch",
            "基金持仓 Bundle 必须且只能包含一个持仓披露槽",
        )
    snapshot_payload = materialized.snapshots[0]
    if str(snapshot_payload.get("dimension_id") or "") != FUND_TOP_HOLDINGS_DIMENSION:
        raise ReportInputError(
            "fund_holding_bundle_slot_mismatch",
            "基金持仓 Bundle 槽位不正确",
        )
    try:
        payload = validate_fund_top_holdings_payload(parse_record(snapshot_payload.get("facts")))
    except (TypeError, ValueError) as exc:
        raise ReportInputError(
            "fund_holding_payload_invalid",
            "基金持仓披露未通过十只股票与 PIT 语义校验",
        ) from exc
    if (
        payload.fund_code != bundle.symbol
        or payload.market != bundle.market
        or payload.analysis_as_of_date != bundle.as_of_date
        or as_aware_utc(payload.cutoff_at) > as_aware_utc(bundle.cutoff_at)
    ):
        raise ReportInputError(
            "fund_holding_bundle_scope_mismatch",
            "基金持仓披露与 Bundle 的基金代码、市场、日期或 cutoff 不一致",
        )
    return materialized, payload


def _bind_fund_holdings_to_stock_items(
    payload: FundTopHoldingsPayload, stock_items: Sequence[MutableMapping[str, Any]]
) -> None:
    expected = list(payload.holdings)
    if len(stock_items) != len(expected) or [
        report_symbol_key(str(item["symbol"])) for item in stock_items
    ] != [report_symbol_key(item.symbol) for item in expected]:
        raise ReportInputError(
            "fund_holding_portfolio_mismatch",
            "报告股票组合必须与基金披露中的前十大持仓顺序完全一致",
        )
    for item, holding in zip(stock_items, expected, strict=True):
        existing_weight = item.get("weight")
        if (
            existing_weight is not None
            and abs(float(existing_weight) - float(holding.fund_weight_pct)) > 1e-8
        ):
            raise ReportInputError(
                "fund_holding_weight_mismatch",
                f"{holding.symbol} 的报告权重与基金披露不一致",
            )
        item["weight"] = float(holding.fund_weight_pct)
        item_context = parse_record(item.get("context"))
        item_context.update(
            {
                "fund_rank": holding.rank,
                "source_rank": holding.source_rank,
                "holding_source": holding.holding_source,
                "disclosed_weight_pct": holding.disclosed_weight_pct,
                "disclosure_date": holding.disclosure_date.isoformat(),
            }
        )
        item["context"] = item_context


def freeze_manifest_dependencies(
    *,
    repository: MarketDataRepository,
    requested: Sequence[object],
    as_of_date: date,
    requested_evaluation_at: datetime | None,
    current_time: datetime,
    stock_items: Sequence[MutableMapping[str, Any]],
) -> list[dict[str, Any]]:
    if not requested:
        return []
    if len(requested) != 1 or not isinstance(requested[0], Mapping):
        raise ReportInputError(
            "report_dependency_invalid",
            "当前基金持仓报告必须且只能钉住一个父基金 Bundle",
        )
    raw = dict(requested[0])
    bundle, cutoff = resolve_fund_bundle(repository, raw, as_of_date, requested_evaluation_at, current_time)
    _, payload = materialize_fund_dependency(repository, bundle)
    _bind_fund_holdings_to_stock_items(payload, stock_items)
    bundle_item = verify_disclosure_slot(repository, bundle, raw)
    return [
        {
            "ordinal": 0,
            "dependency_kind": "fund_top_holdings",
            "symbol": bundle.symbol,
            "market": bundle.market,
            "bundle_id": bundle.id,
            "bundle_manifest_hash": bundle.manifest_hash,
            "snapshot_id": bundle_item.snapshot_id,
            "snapshot_content_hash": bundle_item.snapshot_content_hash,
            "cutoff_at": cutoff.isoformat(),
            "context": _canonical_fund_dependency_context(payload),
        }
    ]


def resolve_fund_bundle(
    repository: MarketDataRepository,
    raw: Mapping[str, Any],
    as_of_date: date,
    requested_evaluation_at: datetime | None,
    current_time: datetime,
) -> tuple[MarketDataBundle, datetime]:
    if str(raw.get("dependency_kind") or "fund_top_holdings") != "fund_top_holdings":
        raise ReportInputError(
            "report_dependency_kind_unsupported",
            "当前仅支持 fund_top_holdings 报告依赖",
        )
    bundle_id = str(raw.get("bundle_id") or "").strip()
    bundle = repository.get_bundle(bundle_id) if bundle_id else None
    if bundle is None:
        raise ReportInputError(
            "fund_holding_bundle_missing",
            "缺少已发布的基金持仓 Bundle；请先显式采集基金持仓",
        )
    if bundle.status != "published" or bundle.invalidated_at is not None:
        raise ReportInputError(
            "fund_holding_bundle_invalidated",
            "基金持仓 Bundle 已失效",
        )
    supplied_hash = str(raw.get("bundle_manifest_hash") or "").strip().lower()
    if supplied_hash and supplied_hash != bundle.manifest_hash:
        raise ReportInputError(
            "fund_holding_bundle_hash_mismatch",
            "基金持仓 Bundle hash 与数据库记录不一致",
        )
    if bundle.as_of_date != as_of_date:
        raise ReportInputError(
            "fund_holding_bundle_date_mismatch",
            "基金持仓 Bundle 与报告日期不一致",
        )
    cutoff = as_aware_utc(bundle.cutoff_at)
    if current_time < cutoff:
        raise ReportInputError(
            "fund_holding_cutoff_not_reached",
            "基金持仓 Bundle 的冻结 cutoff 尚未到达",
        )
    if requested_evaluation_at is not None and cutoff > requested_evaluation_at:
        raise ReportInputError(
            "fund_holding_after_report_evaluation",
            "基金持仓 Bundle cutoff 晚于报告 evaluation_at",
        )
    return bundle, cutoff


def verify_disclosure_slot(
    repository: MarketDataRepository, bundle: MarketDataBundle, raw: Mapping[str, Any]
) -> MarketDataBundleItem:
    bundle_items = repository.list_bundle_items(bundle.id)
    if len(bundle_items) != 1:
        raise ReportInputError(
            "fund_holding_bundle_slot_mismatch",
            "基金持仓 Bundle 必须且只能包含一个持仓披露槽",
        )
    bundle_item = bundle_items[0]
    supplied_snapshot_id = str(raw.get("snapshot_id") or "").strip()
    supplied_snapshot_hash = str(raw.get("snapshot_content_hash") or "").strip().lower()
    if supplied_snapshot_id and supplied_snapshot_id != bundle_item.snapshot_id:
        raise ReportInputError(
            "fund_holding_snapshot_mismatch",
            "基金持仓 snapshot id 与 Bundle 不一致",
        )
    if supplied_snapshot_hash and supplied_snapshot_hash != bundle_item.snapshot_content_hash:
        raise ReportInputError(
            "fund_holding_snapshot_hash_mismatch",
            "基金持仓 snapshot hash 与 Bundle 不一致",
        )
    return bundle_item


def load_manifest_dependencies(
    *,
    repository: MarketDataRepository,
    manifest: ReportDataManifest,
    stock_items: Sequence[MutableMapping[str, Any]],
    reference_only: bool,
) -> list[dict[str, Any]]:
    stored = repository.list_report_manifest_dependencies(manifest.id)
    if not stored:
        return []
    if len(stored) != 1 or stored[0].dependency_kind != "fund_top_holdings":
        raise ReportInputError(
            "report_dependency_invalid",
            "冻结的报告依赖结构不受当前运行时支持",
        )
    dependency = stored[0]
    bundle = repository.get_bundle(dependency.bundle_id)
    if bundle is None or bundle.status != "published" or bundle.invalidated_at is not None:
        raise ReportInputError(
            "fund_holding_bundle_invalidated",
            "冻结的父基金持仓 Bundle 已失效",
        )
    if (
        bundle.symbol != dependency.symbol
        or bundle.market != dependency.market
        or bundle.manifest_hash != dependency.bundle_manifest_hash
        or bundle.as_of_date != manifest.as_of_date
    ):
        raise ReportInputError(
            "fund_holding_dependency_drift",
            "冻结的父基金持仓依赖与 Bundle 不一致",
        )
    stored_context = parse_record(dependency.context_json)
    if reference_only:
        from research_system.market_data.reference_validation import (
            validate_bundle_reference,
        )

        validate_bundle_reference(repository, bundle)
        # This immutable context was verified against the complete parent
        # payload on freeze/first consumption and is covered by Manifest hash.
        canonical_context = stored_context
    else:
        _, payload = materialize_fund_dependency(repository, bundle)
        _bind_fund_holdings_to_stock_items(payload, stock_items)
        canonical_context = _canonical_fund_dependency_context(payload)
    bundle_items = repository.list_bundle_items(bundle.id)
    if len(bundle_items) != 1:
        raise ReportInputError(
            "fund_holding_bundle_slot_mismatch",
            "冻结的父基金 Bundle 槽位数不正确",
        )
    item = bundle_items[0]
    if (
        item.snapshot_id != dependency.snapshot_id
        or item.snapshot_content_hash != dependency.snapshot_content_hash
        or (not reference_only and stored_context != canonical_context)
    ):
        raise ReportInputError(
            "fund_holding_dependency_integrity_mismatch",
            "冻结的父基金 snapshot 或持仓选择承诺已漂移",
        )
    return [
        {
            "ordinal": dependency.ordinal,
            "dependency_kind": dependency.dependency_kind,
            "symbol": dependency.symbol,
            "market": dependency.market,
            "bundle_id": dependency.bundle_id,
            "bundle_manifest_hash": dependency.bundle_manifest_hash,
            "snapshot_id": dependency.snapshot_id,
            "snapshot_content_hash": dependency.snapshot_content_hash,
            "cutoff_at": as_aware_utc(bundle.cutoff_at).isoformat(),
            "context": canonical_context,
        }
    ]
