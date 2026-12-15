"""Verify a report's original share price against its frozen snapshot and raw close."""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from typing import Any

from research_system.common.hashing import parse_sha256
from research_system.common.numbers import to_positive_float
from research_system.common.timeutil import parse_digit_date, parse_optional_date


@dataclass(frozen=True, slots=True)
class FrozenBasic:
    item: Mapping[str, Any]
    bundle: Mapping[str, Any]
    snapshot: Mapping[str, Any]

    def lineage(self, manifest: Mapping[str, Any]) -> dict[str, object]:
        return {
            "bundle_id": self.item.get("bundle_id"),
            "bundle_manifest_hash": self.item.get("bundle_manifest_hash") or self.bundle.get("manifest_hash"),
            "snapshot_id": self.snapshot.get("snapshot_id"),
            "snapshot_content_hash": self.snapshot.get("content_hash"),
            "report_manifest_id": manifest.get("manifest_id"),
            "report_manifest_hash": manifest.get("manifest_hash"),
            "as_of_date": manifest.get("as_of_date"),
        }

    def matches_binding(self, proof: Mapping[str, object]) -> bool:
        binding = parse_basic_row(self.bundle.get("items"))
        hashes = ("bundle_manifest_hash", "snapshot_content_hash", "report_manifest_hash")
        return bool(
            proof["bundle_id"]
            and proof["snapshot_id"]
            and all(valid_evidence_digest(proof[key]) for key in hashes)
            and binding is not None
            and binding.get("snapshot_id") == proof["snapshot_id"]
            and binding.get("content_hash") == proof["snapshot_content_hash"]
        )


def valid_evidence_digest(value: object) -> bool:
    # The binding itself is case-sensitive. Only the format check accepts uppercase hex.
    return isinstance(value, str) and parse_sha256(value.lower()) is not None


def parse_basic_row(rows: Sequence[Mapping[str, Any]] | None) -> Mapping[str, Any] | None:
    if rows is not None:
        for row in rows:
            if (row.get("dimension_id") or row.get("dimension")) == "0_basic":
                return row
    return None


def parse_native_rows(content: Mapping[str, Any], code: str) -> list[Mapping[str, Any]]:
    # Older native outputs were a single result at the root.
    rows = content.get("results") or [content]
    return [
        row for row in rows
        if isinstance(row, dict) and (not row.get("symbol") or str(row["symbol"]).partition(".")[0] == code)
    ]


def parse_native_price(rows: Sequence[Mapping[str, Any]]) -> float | None:
    if len(rows) != 1:
        return None
    dimensions = dict((rows[0].get("raw") or {}).get("dimensions") or {})
    basic = dict(dimensions.get("0_basic") or {})
    return to_positive_float((basic.get("data") or {}).get("price"))


def parse_frozen_basic(manifest: Mapping[str, Any], code: str) -> FrozenBasic | str:
    selected = [
        row for row in manifest.get("items") or []
        if str(row.get("symbol") or "").partition(".")[0] == code
    ]
    if len(selected) != 1:
        return "frozen_stock_bundle_missing"
    item = selected[0]
    bundle = dict(item.get("bundle") or {})
    snapshot = parse_basic_row(item.get("snapshots"))
    if not snapshot:
        return "frozen_basic_snapshot_missing"
    return FrozenBasic(item, bundle, snapshot)


def parse_bar_date(value: object) -> date | None:
    text = str(value or "")
    if len(text) == 8 and text.isdigit():
        return parse_digit_date(text)
    return parse_optional_date(text)


def parse_bar_evidence(
    basic: FrozenBasic, facts: Mapping[str, Any], as_of_date: object, native_price: float,
) -> dict[str, object] | str:
    normalized = dict((facts.get("_market_data_audit") or {}).get("normalized_payload") or {})
    raw = dict(normalized.get("raw") or facts)
    history = dict(raw.get("market_hist") or {})
    latest = dict(history.get("latest_bar") or {})
    adjustment = history.get("adjust")
    if adjustment is None or str(adjustment).strip().lower() not in {
        "", "none", "raw", "unadjusted", "raw_unadjusted",
    }:
        return "basic_price_unadjusted_basis_unproven"
    actual_day = parse_bar_date(latest.get("date") or latest.get("trade_date"))
    as_of = parse_bar_date(as_of_date)
    if actual_day is None or as_of is None or actual_day > as_of:
        return "basic_price_trade_date_unproven"
    actual_close = to_positive_float(latest.get("close"))
    if actual_close is None or abs(actual_close - native_price) > 1e-9:
        return "basic_native_price_not_backed_by_raw_bar"
    provider = parse_provider_evidence(basic.snapshot)
    if provider is None:
        return "basic_price_provider_or_pit_proof_missing"
    market = str(basic.bundle.get("market") or basic.item.get("market") or "").upper()
    currency = str(raw.get("currency") or normalized.get("currency") or "").upper()
    if market != "CN_EQUITY" or currency != "CNY":
        return "basic_price_currency_or_share_unit_unproven"
    name, refs = provider
    return {
        "status": "verified",
        "trade_date": actual_day.isoformat(),
        "as_of_date": as_of.isoformat(),
        "provider": name,
        "basis": "raw_unadjusted",
        "currency": currency,
        "price_unit": "per_share",
        "currency_basis": "source_declared" if raw.get("currency") else "CN_EQUITY_instrument_contract",
        "price_unit_basis": "CN_EQUITY.market_hist.close",
        "source_evidence": refs,
    }


def parse_provider_evidence(snapshot: Mapping[str, Any]) -> tuple[str, list[dict[str, object]]] | None:
    query = dict(snapshot.get("query_manifest") or {})
    name = str(query.get("provider") or "")
    refs = [
        {"evidence_id": row["id"], "content_hash": row["content_hash"]}
        for row in snapshot.get("source_refs") or []
        if row.get("provider") == name and row.get("id") and valid_evidence_digest(row.get("content_hash"))
    ]
    if not name or not refs or query.get("pit_safe") is not True:
        return None
    return name, refs


def parse_price_anchor(
    basic: FrozenBasic, code: str, as_of: object, native_rows: Sequence[Mapping[str, Any]],
) -> tuple[Mapping[str, Any], float] | str:
    facts = dict(basic.snapshot.get("facts") or {})
    envelope = dict(facts.get("_uzi_raw_result") or {})
    data = dict(envelope.get("data") or {})
    identities = (
        basic.bundle.get("symbol"), basic.snapshot.get("symbol"), data.get("code") or envelope.get("ticker"),
    )
    if any(not value or str(value).partition(".")[0] != code for value in identities):
        return "frozen_basic_stock_identity_mismatch"
    if basic.bundle.get("as_of_date") != as_of or basic.snapshot.get("snapshot_date") != as_of:
        return "frozen_basic_as_of_date_mismatch"
    frozen_price = to_positive_float(data.get("price"))
    native_price = parse_native_price(native_rows)
    if native_price is None:
        return "native_basic_price_missing"
    if frozen_price is None:
        return "frozen_basic_price_missing"
    if abs(frozen_price - native_price) > 1e-9:
        return "native_basic_price_differs_from_frozen_input"
    return facts, native_price


def frozen_reference_price_evidence(
    manifest: Mapping[str, Any] | None, symbol: str, native_content: Mapping[str, Any],
) -> dict[str, object]:
    """Prove the actual native basic price from this batch's fixed input only."""
    code = symbol.partition(".")[0]
    proof: dict[str, object] = {
        "status": "unavailable",
        "subject_code": code,
        "source_field": "0_basic.data.price",
    }
    rows = parse_native_rows(native_content, code)
    # A preflight stop did not produce a native price to challenge.
    if not any(row.get("raw") or row.get("synthesis") for row in rows):
        return {**proof, "status": "not_evaluated", "reason": "missing_native_report"}
    proof["suggested_collection"] = {
        "symbol": symbol, "dimensions": ["0_basic"], "reason": "verify_native_reference_price",
    }
    if not manifest:
        return {**proof, "reason": "frozen_report_manifest_missing"}
    match parse_frozen_basic(manifest, code):
        case str() as reason:
            return {**proof, "reason": reason}
        case FrozenBasic() as basic:
            proof.update(basic.lineage(manifest))
    if not basic.matches_binding(proof):
        return {**proof, "reason": "frozen_reference_hash_or_binding_missing"}
    match parse_price_anchor(basic, code, proof["as_of_date"], rows):
        case str() as reason:
            return {**proof, "reason": reason}
        case facts, price:
            proof.update(
                price=price, native_anchor_price=price,
                native_source_path="results[].raw.dimensions.0_basic.data.price",
            )
    match parse_bar_evidence(basic, facts, proof["as_of_date"], price):
        case str() as reason:
            return {**proof, "reason": reason}
        case dict() as bar:
            del proof["suggested_collection"]
            return {**proof, **bar}
