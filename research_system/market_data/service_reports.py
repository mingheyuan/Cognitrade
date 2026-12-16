"""Convert a report request and its published fund dependency to gateway inputs."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date
from typing import Any

from research_system.common.records import parse_record
from research_system.common.timeutil import to_iso
from research_system.market_data.bundles import BundleIntegrityError, BundleMaterializer
from research_system.market_data.dimension_contracts import DimensionRegistry
from research_system.market_data.fund_holding_collection import FUND_MARKET
from research_system.market_data.fund_holdings_contracts import (
    FundTopHoldingsPayload,
    validate_fund_top_holdings_payload,
)
from research_system.market_data.repository import MarketDataRepository
from research_system.market_data.service_inputs import (
    MarketDataServiceError,
    parse_market_date,
    parse_market_symbol,
    parse_market_timestamp,
)
from research_system.persistence.database import StrategyDatabase


@dataclass(frozen=True)
class ReportManifestInput:
    symbols: list[str]
    as_of_date: date
    workflow_pins: dict[str, object]
    context: dict[str, object]

    @classmethod
    def from_request(
        cls,
        request: Mapping[str, Any],
        actor_id: str,
        database: StrategyDatabase,
        fund_registry: DimensionRegistry,
    ) -> ReportManifestInput:
        symbols = [parse_market_symbol(item) for item in request.get("symbols") or []]
        report_kind = str(request.get("report_kind") or "single_stock").strip()
        context: dict[str, object] = {
            "report_kind": report_kind,
            "markets": parse_record(request.get("market_by_symbol")),
            "weights": parse_record(request.get("weights")),
            "requested_by": actor_id,
            "requested_evaluation_at": (
                to_iso(
                    parse_market_timestamp(
                        request.get("evaluation_at"), "evaluation_at"
                    )
                )
                if request.get("evaluation_at")
                else None
            ),
        }
        asset_family = str(request.get("asset_family") or "equity").strip().lower()
        fund_bundle_id: str | None = None
        if asset_family == "fund":
            if report_kind != "fund_top_holdings":
                raise MarketDataServiceError(
                    "fund_report_kind_mismatch",
                    "基金持仓入口必须使用 fund_top_holdings 报告类型",
                    status_code=422,
                )
            fund_bundle_id = str(request.get("fund_bundle_id") or "").strip()
        elif asset_family != "equity":
            raise MarketDataServiceError(
                "report_asset_family_invalid",
                "报告 asset_family 必须是 equity 或 fund",
                status_code=422,
            )
        elif report_kind == "fund_top_holdings":
            raise MarketDataServiceError(
                "fund_report_dependency_required",
                "fund_top_holdings 必须通过基金入口并钉住父基金 Bundle",
                status_code=422,
            )
        as_of_date = parse_market_date(request.get("as_of_date"))
        if fund_bundle_id is not None:
            symbols, fund_context = _fund_report_inputs(
                database, fund_registry, symbols, fund_bundle_id, as_of_date
            )
            context.update(fund_context)
        return cls(
            symbols, as_of_date, parse_record(request.get("workflow_pins")), context
        )


def _read_holdings(
    repository: MarketDataRepository, registry: DimensionRegistry, bundle_id: str
) -> FundTopHoldingsPayload:
    try:
        materialized = BundleMaterializer(
            repository,
            registry=registry,
        ).materialize(bundle_id)
        return validate_fund_top_holdings_payload(materialized.snapshots[0]["facts"])
    except (BundleIntegrityError, ValueError, IndexError) as exc:
        raise MarketDataServiceError(
            "fund_holding_bundle_invalid",
            "基金持仓 Bundle 未通过 PIT 与十大持仓完整性校验",
            status_code=409,
        ) from exc


def _fund_report_inputs(
    database: StrategyDatabase,
    registry: DimensionRegistry,
    fund_symbols: list[str],
    fund_bundle_id: str,
    as_of_date: date,
) -> tuple[list[str], dict[str, object]]:
    if len(fund_symbols) != 1:
        raise MarketDataServiceError(
            "fund_report_single_parent_required",
            "基金十大持仓报告必须指定一只父基金",
            status_code=422,
        )
    if not fund_bundle_id:
        raise MarketDataServiceError(
            "fund_holding_bundle_required",
            "基金报告必须钉住已发布的基金持仓 Bundle",
            status_code=409,
        )
    with database.session() as session:
        repository = MarketDataRepository(session)
        bundle = repository.get_bundle(fund_bundle_id)
        if (
            bundle is None
            or bundle.status != "published"
            or bundle.invalidated_at is not None
        ):
            raise MarketDataServiceError(
                "fund_holding_bundle_missing",
                "基金持仓 Bundle 不存在或已经失效",
                status_code=409,
            )
        if (
            bundle.market != FUND_MARKET
            or bundle.as_of_date != as_of_date
            or parse_market_symbol(bundle.symbol) != fund_symbols[0].split(".", 1)[0]
        ):
            raise MarketDataServiceError(
                "fund_holding_bundle_scope_mismatch",
                "基金持仓 Bundle 与基金代码或报告日期不一致",
                status_code=409,
            )
        payload = _read_holdings(repository, registry, bundle.id)
        items = repository.list_bundle_items(bundle.id)
        if len(items) != 1:
            raise MarketDataServiceError(
                "fund_holding_bundle_invalid",
                "基金持仓 Bundle 槽位数不正确",
                status_code=409,
            )
        dependency = {
            "dependency_kind": "fund_top_holdings",
            "bundle_id": bundle.id,
            "bundle_manifest_hash": bundle.manifest_hash,
            "snapshot_id": items[0].snapshot_id,
            "snapshot_content_hash": items[0].snapshot_content_hash,
        }
    stock_symbols = [item.symbol for item in payload.holdings]
    return stock_symbols, {
        "report_kind": "fund_top_holdings",
        "markets": dict.fromkeys(stock_symbols, "CN_EQUITY"),
        "weights": {item.symbol: item.fund_weight_pct for item in payload.holdings},
        "item_context": {
            symbol: {"fund_code": payload.fund_code, "fund_name": payload.fund_name}
            for symbol in stock_symbols
        },
        "bundle_dependencies": [dependency],
    }
