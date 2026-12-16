"""Projection and integrity checks for a frozen report manifest."""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any, cast

from research_system.common.records import (
    iter_mappings,
    parse_optional_mapping,
    parse_record,
    parse_required_mapping,
)
from research_system.common.symbols import SIX_DIGIT_CODE, normalize_code
from research_system.common.timeutil import as_aware_utc, parse_report_date
from research_system.market_data.commodity_pit import (
    commodity_empty_query_errors,
    commodity_fact_date_errors,
)
from research_system.market_data.contracts import is_supported_uzi_contract_version

_HEX_64 = re.compile(r"^[0-9a-f]{64}$")
_PASSING_STATUSES = frozenset({"available", "verified_empty"})


class ReportInputError(ValueError):
    """A formal report cannot obtain a complete immutable input manifest."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def _positive_int(value: Any) -> int:
    try:
        resolved = int(value)
    except (TypeError, ValueError) as exc:
        raise ReportInputError("bundle_dimension_count_invalid", "Bundle 缺少有效维度计数") from exc
    if resolved <= 0:
        raise ReportInputError("bundle_dimension_count_invalid", "Bundle 维度计数必须大于 0")
    return resolved


def report_symbol_key(value: str) -> str:
    normalized = normalize_code(value)
    match = SIX_DIGIT_CODE.search(normalized)
    return match.group(1) if match else normalized


def unique_report_symbols(values: Iterable[str]) -> list[str]:
    rows: list[str] = []
    seen: set[str] = set()
    for value in values:
        symbol = normalize_code(value)
        if not symbol:
            continue
        key = report_symbol_key(symbol)
        if key in seen:
            continue
        seen.add(key)
        rows.append(symbol)
    return rows


def _unique_refs(values: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    seen: set[tuple[str, str, str]] = set()
    for value in values:
        row = dict(value)
        key = (
            str(row.get("type") or ""),
            str(row.get("id") or ""),
            str(row.get("locator") or ""),
        )
        if key in seen:
            continue
        seen.add(key)
        rows.append(row)
    return rows


def normalize_manifest(
    payload: Mapping[str, Any],
    *,
    expected_symbols: Sequence[str] | None = None,
) -> dict[str, Any]:
    """Normalise the gateway result without weakening its strict contract."""

    manifest = parse_record(payload)
    manifest_id = str(manifest.get("manifest_id") or manifest.get("id") or "").strip()
    manifest_hash = str(manifest.get("manifest_hash") or "").strip().lower()
    contract_version = str(manifest.get("contract_version") or "").strip()
    status = str(manifest.get("status") or "").strip().lower()
    if not manifest_id:
        raise ReportInputError("report_manifest_not_persisted", "报告输入 manifest 未持久化")
    if not _HEX_64.fullmatch(manifest_hash):
        raise ReportInputError("report_manifest_hash_invalid", "报告输入 manifest hash 无效")
    if not contract_version:
        raise ReportInputError("report_manifest_contract_missing", "报告输入 manifest 缺少契约版本")
    if status != "frozen":
        raise ReportInputError(
            "report_manifest_not_frozen",
            f"报告输入 manifest 状态不可用：{status or 'unknown'}",
        )
    try:
        as_of = parse_report_date(manifest.get("as_of_date"))
    except (TypeError, ValueError) as exc:
        raise ReportInputError("report_manifest_as_of_invalid", "报告输入 manifest 缺少有效日期") from exc
    items = [dict(row) for row in manifest.get("items") or [] if isinstance(row, Mapping)]
    if not items:
        raise ReportInputError("report_manifest_empty", "报告输入 manifest 没有 Bundle")
    by_symbol = parse_manifest_items(items, contract_version)
    if expected_symbols:
        expected = {report_symbol_key(symbol) for symbol in expected_symbols}
        actual = by_symbol
        if expected != actual:
            missing = sorted(expected - actual)
            extra = sorted(actual - expected)
            raise ReportInputError(
                "report_manifest_symbol_mismatch",
                f"报告输入标的不一致，缺少={missing}，额外={extra}",
            )
    manifest.update(
        {
            "manifest_id": manifest_id,
            "manifest_hash": manifest_hash,
            "contract_version": contract_version,
            "status": status,
            "as_of_date": as_of.isoformat(),
            "kind": "single" if len(items) == 1 else "portfolio",
            "items": items,
        }
    )
    return manifest


def parse_manifest_items(items: list[dict[str, Any]], contract_version: str) -> set[str]:
    by_symbol: set[str] = set()
    for item in items:
        symbol = str(item.get("symbol") or "").strip()
        if not symbol:
            raise ReportInputError("report_manifest_symbol_missing", "报告输入 manifest 存在无标的 Bundle")
        key = report_symbol_key(symbol)
        if key in by_symbol:
            raise ReportInputError("report_manifest_symbol_duplicate", f"报告输入 manifest 重复标的：{symbol}")
        bundle = parse_record(item.get("bundle"))
        bundle.setdefault("bundle_id", item.get("bundle_id"))
        bundle.setdefault("symbol", symbol)
        item["bundle"] = bundle
        item["bundle_id"] = str(bundle.get("bundle_id") or "").strip()
        item["symbol"] = symbol
        item.setdefault("contract_version", contract_version)
        item["snapshots"] = [dict(row) for row in item.get("snapshots") or [] if isinstance(row, Mapping)]
        item["source_refs"] = [dict(row) for row in item.get("source_refs") or [] if isinstance(row, Mapping)]
        by_symbol.add(key)
    return by_symbol


def slots_for_manifest(
    manifest: Mapping[str, Any],
    *,
    symbols: Iterable[str] | None = None,
) -> dict[str, Any]:
    """Project a frozen manifest to immutable Agent OS request slots."""

    selected = {report_symbol_key(value) for value in symbols or ()}
    items = [
        dict(row)
        for row in manifest.get("items") or []
        if isinstance(row, Mapping)
        and (not selected or report_symbol_key(str(row.get("symbol") or "")) in selected)
    ]
    if not items:
        raise ReportInputError("report_manifest_item_missing", "冻结 manifest 中没有所选标的")
    snapshots = [dict(snapshot) for item in items for snapshot in item.get("snapshots") or []]
    source_refs = _unique_refs(
        [
            *(ref for item in items for ref in item.get("source_refs") or []),
            *[
                {
                    "type": "market_data_bundle",
                    "id": str(item.get("bundle_id") or ""),
                    "locator": str(manifest.get("manifest_id") or ""),
                }
                for item in items
            ],
        ]
    )
    bundles = [parse_record(item.get("bundle")) for item in items]
    bundle_slot: dict[str, Any]
    if len(bundles) == 1:
        bundle_slot = bundles[0]
        bundle_slot["report_manifest_id"] = manifest.get("manifest_id")
        bundle_slot["report_manifest_hash"] = manifest.get("manifest_hash")
    else:
        bundle_slot = {
            "kind": "portfolio",
            "manifest_id": manifest.get("manifest_id"),
            "manifest_hash": manifest.get("manifest_hash"),
            "as_of_date": manifest.get("as_of_date"),
            "bundles": bundles,
        }
    projected_manifest = dict(manifest)
    # The top-level slots own the materialized rows. Keep the dimension
    # count on each projected item even when only the snapshots supplied it.
    for item, bundle in zip(items, bundles, strict=True):
        count = (
            item.get("expected_dimension_count")
            or bundle.get("expected_dimension_count")
            or len(bundle.get("items") or [])
            or len(item.get("snapshots") or [])
        )
        if count:
            item["expected_dimension_count"] = count
        item.pop("snapshots", None)
        item.pop("source_refs", None)
    projected_manifest["items"] = items
    if manifest.get("dependencies"):
        projected_manifest["dependencies"] = [
            {key: value for key, value in row.items() if key not in {"snapshots", "source_refs"}}
            for row in manifest["dependencies"]
        ]
    projected_manifest["kind"] = "single" if len(items) == 1 else "portfolio"
    if selected and len(items) != len(manifest["items"]):
        projected_manifest["parent_manifest_hash"] = manifest.get("manifest_hash")
    return {
        "snapshots": snapshots,
        "market_data_bundle": bundle_slot,
        "report_data_manifest": projected_manifest,
        "source_refs": source_refs,
    }


def bundle_hashes_for_symbols(
    manifest: Mapping[str, Any] | None,
    symbols: Iterable[str],
) -> dict[str, str]:
    """Return request-symbol -> immutable per-security Bundle hash."""

    manifest = parse_optional_mapping(manifest)
    if manifest is None:
        return {}
    items = {
        report_symbol_key(str(item.get("symbol") or "")): item
        for item in iter_mappings(cast(Iterable[object], manifest.get("items") or ()))
    }
    resolved: dict[str, str] = {}
    for symbol in unique_report_symbols(symbols):
        item = items.get(report_symbol_key(symbol))
        if item is None:
            continue
        bundle = parse_section(item.get("bundle"))
        value = str(item.get("bundle_manifest_hash") or bundle.get("manifest_hash") or "").strip().lower()
        if _HEX_64.fullmatch(value):
            resolved[symbol] = value
    return resolved


def validate_bundle_only_input(
    *,
    snapshots: Sequence[Mapping[str, Any]],
    manifest: Mapping[str, Any] | None,
    bundle: Mapping[str, Any] | None,
    symbols: Iterable[str] | None = None,
) -> None:
    """Strictly validate supplied Bundle rows without contacting providers."""

    manifest = parse_required_mapping(manifest, lambda: ReportInputError("report_manifest_missing", "bundle_only 缺少冻结的报告 manifest"))
    normalized = normalize_manifest(manifest, expected_symbols=unique_report_symbols(symbols or ()))
    manifest_hash = str(normalized["manifest_hash"])
    if isinstance(bundle, Mapping):
        advertised = (
            str(
                bundle.get("report_manifest_hash")
                or (bundle.get("manifest_hash") if bundle.get("kind") == "portfolio" else "")
                or ""
            )
            .strip()
            .lower()
        )
        if advertised and advertised != manifest_hash:
            raise ReportInputError("report_manifest_hash_mismatch", "Bundle 与报告 manifest hash 不一致")
    all_rows = [dict(row) for row in snapshots if isinstance(row, Mapping)]
    if not all_rows:
        raise ReportInputError("bundle_snapshots_missing", "bundle_only 没有物化快照")
    expected_total = 0
    for item in normalized["items"]:
        expected_total += parse_manifest_item(item, all_rows)
    if len(all_rows) != expected_total:
        raise ReportInputError(
            "bundle_snapshot_total_mismatch",
            f"bundle_only 应有 {expected_total} 条快照，实际 {len(all_rows)} 条",
        )


@dataclass(frozen=True, slots=True)
class BundleScope:
    symbol: str
    contract: str
    native: bool
    degraded: bool
    as_of: date


def parse_manifest_item(item: Mapping[str, Any], all_rows: Sequence[Mapping[str, Any]]) -> int:
    symbol = item["symbol"]
    bundle = item["bundle"]
    bundle_id = str(bundle.get("bundle_id") or item.get("bundle_id") or "").strip()
    if not bundle_id:
        raise ReportInputError("bundle_id_missing", f"{symbol} 缺少 bundle_id")
    status = str(bundle.get("status") or "").strip().lower()
    if status != "published":
        raise ReportInputError("bundle_not_published", f"{symbol} Bundle 未发布：{status}")
    if bundle.get("report_ready") is not True and bundle.get("report_generatable") is not True:
        raise ReportInputError(
            "bundle_not_report_ready",
            f"{symbol} Bundle 已过期或结构不完整，无法作为 UZI Agent 输入",
        )
    degraded_bundle = bool(
        bundle.get("report_ready") is not True
        and bundle.get("report_generatable") is True
        and bundle.get("quality") == "degraded"
    )
    bundle_contract = str(bundle.get("contract_version") or "").strip()
    if not bundle_contract or bundle_contract != str(item.get("contract_version") or "").strip():
        raise ReportInputError("bundle_contract_mismatch", f"{symbol} Bundle 契约与报告 manifest 不一致")
    uses_uzi_gate = is_supported_uzi_contract_version(bundle_contract)
    # Native gaps are recovery input. The self-review gate controls final publication.
    expected_count = _positive_int(
        bundle.get("expected_dimension_count")
        or item.get("expected_dimension_count")
        or len(bundle.get("items") or [])
        or len(item["snapshots"])
    )
    expected_items = [dict(row) for row in bundle.get("items") or [] if isinstance(row, Mapping)]
    if not expected_items:
        raise ReportInputError("bundle_manifest_items_missing", f"{symbol} Bundle manifest 缺少维度引用")
    as_of = _verify_bundle_manifest(bundle, expected_items, symbol=symbol)
    # The top-level ``slots.snapshots`` is what the analysis node will actually
    # consume, so validation must never be satisfied by the manifest's embedded
    # audit copy when those supplied rows have been altered.
    item_rows = [
        dict(row) for row in all_rows if report_symbol_key(_snapshot_symbol(row)) == report_symbol_key(symbol)
    ]
    if len(item_rows) != expected_count:
        raise ReportInputError(
            "bundle_dimension_count_mismatch",
            f"{symbol} Bundle 应有 {expected_count} 槽，实际 {len(item_rows)} 槽",
        )
    scope = BundleScope(symbol, bundle_contract, uses_uzi_gate, degraded_bundle, as_of)
    actual = index_snapshots(item_rows, scope)
    verify_snapshot_hashes(symbol, expected_items, actual)
    return expected_count


def index_snapshots(item_rows: Sequence[Mapping[str, Any]], scope: BundleScope) -> dict[str, Mapping[str, Any]]:
    actual_by_dimension: dict[str, Mapping[str, Any]] = {}
    symbol = scope.symbol
    for row in item_rows:
        dimension = _snapshot_dimension(row)
        if not dimension:
            raise ReportInputError("bundle_snapshot_dimension_missing", f"{symbol} 快照缺少 dimension_id")
        if dimension in actual_by_dimension:
            raise ReportInputError("bundle_snapshot_dimension_duplicate", f"{symbol} 重复维度：{dimension}")
        parse_snapshot_row(scope, dimension, row)
        actual_by_dimension[dimension] = row
    return actual_by_dimension


def parse_snapshot_row(scope: BundleScope, dimension: str, row: Mapping[str, Any]) -> None:
    symbol = scope.symbol
    uses_uzi_gate = scope.native
    degraded_bundle = scope.degraded
    bundle_contract = scope.contract
    # A previously frozen envelope may carry the legacy false PIT-safe
    # stamp. Reject explicit future price facts before any model call;
    # do not truncate or relabel the immutable historical input.
    price_errors = commodity_fact_date_errors(
        row.get("facts") or {},
        dimension=dimension,
        as_of_date=scope.as_of,
    )
    if price_errors:
        raise ReportInputError(
            "bundle_snapshot_future_price_fact",
            f"{symbol}/{dimension} 存在截止日之后的商品价格事实，需重新采集并创建修订 Bundle："
            + "; ".join(price_errors[:4]),
        )
    quality = _snapshot_status(row)
    query_manifest = parse_section(row.get("query_manifest"))
    empty_errors = commodity_empty_query_errors(
        query_manifest,
        dimension=dimension,
        as_of_date=scope.as_of,
    )
    if empty_errors:
        raise ReportInputError(
            "bundle_snapshot_unproven_empty_result",
            f"{symbol}/{dimension} 历史空结果没有实际合约查询证明，需补采并创建修订 Bundle",
        )
    degradation = parse_section(query_manifest.get("degradation"))
    safe_degradation = bool(
        degraded_bundle
        and quality == "data_gap"
        and degradation.get("safe_for_report") is True
        and degradation.get("excluded_from_scoring") is True
    )
    if not uses_uzi_gate and quality not in _PASSING_STATUSES and not safe_degradation:
        raise ReportInputError(
            "bundle_snapshot_not_eligible",
            f"{symbol}/{dimension} 状态 {quality or 'unknown'} 不能用于正式报告",
        )
    evidence_grade = (
        str(row.get("evidence_grade") or (row.get("_market_data") or {}).get("evidence_grade") or "")
        .strip()
        .upper()
    )
    if not uses_uzi_gate and evidence_grade not in {"A", "B"} and not safe_degradation:
        raise ReportInputError(
            "bundle_snapshot_evidence_ineligible",
            f"{symbol}/{dimension} 证据等级 {evidence_grade} 不能用于正式报告",
        )
    row_contract = str(row.get("contract_version") or "").strip()
    if row_contract != bundle_contract:
        raise ReportInputError(
            "bundle_snapshot_contract_mismatch",
            f"{symbol}/{dimension} 快照契约与 Bundle 不一致",
        )
    if not uses_uzi_gate and not [ref for ref in row.get("source_refs") or [] if isinstance(ref, Mapping)]:
        raise ReportInputError(
            "bundle_snapshot_evidence_missing",
            f"{symbol}/{dimension} 快照没有可审计证据引用",
        )


def verify_snapshot_hashes(
    symbol: str,
    expected_items: Sequence[Mapping[str, Any]],
    actual_by_dimension: Mapping[str, Mapping[str, Any]],
) -> None:
    expected_by_dimension = {
        str(row.get("dimension_id") or row.get("snapshot_type") or "").strip(): row for row in expected_items
    }
    if "" in expected_by_dimension or set(expected_by_dimension) != set(actual_by_dimension):
        raise ReportInputError("bundle_dimension_set_mismatch", f"{symbol} Bundle 维度集合与 manifest 不一致")
    for dimension, expected in expected_by_dimension.items():
        actual = actual_by_dimension[dimension]
        expected_hash = str(expected.get("content_hash") or "").strip().lower()
        actual_hash = (
            str(actual.get("content_hash") or (actual.get("_market_data") or {}).get("content_hash") or "")
            .strip()
            .lower()
        )
        if not _HEX_64.fullmatch(expected_hash) or actual_hash != expected_hash:
            raise ReportInputError(
                "bundle_snapshot_hash_mismatch",
                f"{symbol}/{dimension} 快照 hash 与 Bundle manifest 不一致",
            )


def _verify_bundle_manifest(
    bundle: Mapping[str, Any],
    items: Sequence[Mapping[str, Any]],
    *,
    symbol: str,
) -> date:
    from research_system.market_data.bundles import bundle_manifest_hash

    try:
        cutoff_text = str(bundle.get("cutoff_at") or "").replace("Z", "+00:00")
        cutoff = datetime.fromisoformat(cutoff_text)
        as_of = parse_report_date(bundle.get("as_of_date"))
        calculated = bundle_manifest_hash(
            symbol=str(bundle.get("symbol") or symbol),
            market=str(bundle.get("market") or ""),
            as_of_date=as_of,
            cutoff_at=as_aware_utc(cutoff),
            contract_version=str(bundle.get("contract_version") or ""),
            items=[
                {
                    "dimension": row.get("dimension_id") or row.get("dimension"),
                    "ordinal": row.get("ordinal"),
                    "snapshot_id": row.get("snapshot_id"),
                    "content_hash": row.get("content_hash"),
                    "status": row.get("availability_status") or row.get("status"),
                    "evidence_grade": row.get("evidence_grade"),
                }
                for row in items
            ],
        )
    except (TypeError, ValueError, KeyError) as exc:
        raise ReportInputError(
            "bundle_manifest_invalid",
            f"{symbol} Bundle manifest 元数据无效",
        ) from exc
    advertised = str(bundle.get("manifest_hash") or "").strip().lower()
    if calculated != advertised:
        raise ReportInputError(
            "bundle_manifest_hash_mismatch",
            f"{symbol} Bundle manifest 自校验失败",
        )
    return as_of


def parse_section(value: object) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _snapshot_dimension(row: Mapping[str, Any]) -> str:
    metadata = parse_section(row.get("_market_data"))
    return str(
        row.get("dimension_id") or metadata.get("dimension_id") or row.get("snapshot_type") or ""
    ).strip()


def _snapshot_symbol(row: Mapping[str, Any]) -> str:
    metadata = parse_section(row.get("_market_data"))
    return str(row.get("symbol") or metadata.get("symbol") or "").strip()


def _snapshot_status(row: Mapping[str, Any]) -> str:
    metadata = parse_section(row.get("_market_data"))
    facts = parse_section(row.get("facts"))
    return (
        str(
            row.get("availability_status")
            or metadata.get("availability_status")
            or row.get("quality_status")
            or row.get("status")
            or facts.get("availability")
            or ""
        )
        .strip()
        .lower()
    )
