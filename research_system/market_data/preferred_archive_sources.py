"""TuShare acquisition before a historical native archive derivation.

Original archive replay and its evidence checks remain independent. A separate
bound provider receipt can add structured inputs even when no archive exists.
"""
from copy import deepcopy
from datetime import datetime, timezone

from research_system.common.records import parse_values
from research_system.market_data.contracts import canonical_hash, cutoff_at_for_date
from research_system.runtime.event_store import record_runtime_failure


def acquire_preferred_archive_source(*, dimension, symbol, as_of_date, settings):
    from research_system.adapters.vendors.tushare_dimension_router import collect_preferred_dimension
    trace = []
    result = collect_preferred_dimension(dimension, symbol, as_of_date=as_of_date, settings=settings, trace=trace)
    receipt = {"dimension": dimension, "symbol": symbol, "as_of_date": as_of_date.isoformat(),
               "result": result, "trace": trace}
    return {**receipt, "binding_hash": canonical_hash(receipt)}


def apply_macro_search_fallback(receipt, fallback):
    """Merge an already-acquired macro search result into a per-symbol receipt."""
    from research_system.runtime.domain_packs.finance import finance

    merge_native_missing = finance.native_sources.merge_native_missing

    value = {key: deepcopy(val) for key, val in receipt.items() if key != "binding_hash"}
    preferred, lower = value["result"], fallback["result"]
    value["result"] = merge_native_missing(preferred, lower) if preferred else deepcopy(lower)
    value["trace"] += deepcopy(fallback["trace"])
    if value["result"] is not None:
        value["result"]["_source_trace"] = deepcopy(value["trace"])
    value["native_search"] = deepcopy(fallback)
    return {**value, "binding_hash": canonical_hash(value)}


def rebind_macro_preferred_receipt(receipt, *, symbol: str):
    """Clone a market-wide 3_macro preferred receipt for another symbol."""
    value = {key: deepcopy(val) for key, val in receipt.items() if key != "binding_hash"}
    value["symbol"] = symbol
    if isinstance(value.get("result"), dict) and "ticker" in value["result"]:
        value["result"]["ticker"] = symbol
    return {**value, "binding_hash": canonical_hash(value)}


def complete_macro_source_fallback(receipt, *, basic, as_of_date, exchange_timezone,
                                   settings, deadline_at, cancellation):
    """TuShare first, then the native DDGS lane, including historical jobs."""
    from research_system.adapters.tushare.observations import has_data
    from research_system.market_data.native_macro import acquire_search_macro

    data = (receipt.get("result") or {}).get("data") or {}
    fields = ("rate_cycle", "fx_trend", "geo_risk", "commodity", "growth_momentum")
    if all(has_data(data.get(field)) for field in fields):
        return receipt
    try:
        fallback = acquire_search_macro(symbol=receipt["symbol"], basic=basic, as_of_date=as_of_date,
            cutoff_at=cutoff_at_for_date(as_of_date, exchange_timezone), workspace_root=settings.workspace_root,
            deadline_at=deadline_at, cancellation=cancellation)
    except Exception as exc:  # noqa: BLE001 - Record an unavailable external search independently of the retained receipt.
        record_runtime_failure("macro.search_fallback", exc)
        from research_system.market_data.native_macro import SEARCH_VERSION
        fallback = {"version": SEARCH_VERSION, "result": None, "evidence": [], "status": "failed",
                    "trace": [{"source_id": "ddgs", "provider_id": SEARCH_VERSION,
                               "status": "provider_unavailable", "error_type": type(exc).__name__}]}
    return apply_macro_search_fallback(receipt, fallback)


def _receipt(packet):
    receipt = packet.get("preferred_source")
    if receipt is None:
        return None
    value = {key: val for key, val in receipt.items() if key != "binding_hash"}
    scope = packet["scope"]
    if (canonical_hash(value) != receipt.get("binding_hash")
            or value["symbol"] != scope["symbol"] or value["as_of_date"] != scope["as_of_date"]
            or value["dimension"] not in {"3_macro", "14_moat"}):
        raise ValueError("preferred_archive_source_binding_invalid")
    return receipt


def expected_native_result(packet):
    from research_system.runtime.domain_packs.finance import finance

    merge_native_missing = finance.native_sources.merge_native_missing
    receipt = _receipt(packet)
    native = (packet.get("replay") or {}).get("native_result") if packet["status"] == "completed" else None
    preferred = receipt.get("result") if receipt else None
    is_macro = packet.get("scope", {}).get("dimension") == "3_macro" or (receipt and receipt["dimension"] == "3_macro")
    if is_macro:
        from research_system.adapters.tushare.native_rules import macro_evidence_status
        preferred, native = macro_evidence_status(preferred), macro_evidence_status(native)
    result = native if not preferred else (merge_native_missing(preferred, native) if native else deepcopy(preferred))
    if is_macro:
        result = macro_evidence_status(result, check_material=False)
    return result


def merge_preferred_archive_ingest(archive, *, packet, task, as_of_date, registry):
    from research_system.market_data.uzi_adapter import UziSnapshotAdapter
    receipt = _receipt(packet)
    if receipt is None:
        return archive
    if receipt["dimension"] != task.dimension:
        raise ValueError("preferred_archive_dimension_mismatch")
    if not receipt.get("result"):
        archive.query_manifest["source_trace"] = receipt["trace"] + parse_values(archive.query_manifest.get("source_trace"))
        archive.query_manifest["preferred_source_receipt"] = receipt
        if receipt.get("native_search"):
            archive.query_manifest["native_search"] = deepcopy(receipt["native_search"])
        return archive
    native = expected_native_result(packet)
    now = datetime.now(timezone.utc)
    source = deepcopy(receipt["result"].get("_source") or {})
    snapshot = {
        "snapshot_type": registry.get(task.dimension).snapshot_type,
        "symbol": task.symbol, "retrieved_at": now.isoformat(), "quality_status": "degraded",
        "facts": {"_uzi_raw_result": native}, "source": source,
        "source_trace": deepcopy(native.get("_source_trace") or receipt["trace"]),
        "field_sources": deepcopy(native.get("field_sources") or {}),
        "historical_reconstruction": {
            "safe": True, "requested_as_of_date": as_of_date.isoformat(),
            "cutoff_at": cutoff_at_for_date(as_of_date, task.exchange_timezone).isoformat(),
            "proof_basis": "date_bounded_provider_and_publisher_checked_search" if receipt.get("native_search", {}).get("result") else "date_bounded_structured_provider_response",
            "recoverable_fields": list(native.get("data") or {}), "current_only_fields": [],
        },
    }
    result = UziSnapshotAdapter(registry=registry).adapt(
        snapshot, symbol=task.symbol, market=task.market, exchange_timezone=task.exchange_timezone,
        as_of_date=as_of_date, collection_task_id=task.id,
        provider_attempt_id=f"preferred-archive:{task.id}:{task.attempt_count}",
    )
    # Keep independent archive receipts and immutable original documents. Do
    # not carry an archive-only DATA_GAP over actual preferred observations.
    for key in ("macro_derivation", "moat_derivation", "research_archive"):
        if key in archive.query_manifest:
            result.query_manifest[key] = deepcopy(archive.query_manifest[key])
    result.query_manifest["preferred_source_receipt"] = deepcopy(receipt)
    search = receipt.get("native_search")
    if search:
        from research_system.market_data.contracts import EvidenceGrade, EvidenceInput
        result.query_manifest["native_search"] = deepcopy(search)
        for proof in search["evidence"]:
            row = {key: proof[key] for key in ("title", "body", "url", "date")}
            if canonical_hash(row) != proof["content_hash"]:
                raise ValueError("native_search_evidence_hash_mismatch")
            published = datetime.fromisoformat(proof["date"])
            if published > result.cutoff_at:
                raise ValueError("native_search_evidence_after_cutoff")
            result.evidence.append(EvidenceInput(
                provider=search["version"], source_kind="web_search_summary", source_url=proof["url"],
                title=proof["title"], inline_content=proof["body"], content_hash=proof["content_hash"],
                published_at=published, observed_at=datetime.fromisoformat(proof["observed_at"]),
                grade=EvidenceGrade.B, immutable_proof=True,
                metadata={**proof["metadata"], "purpose": "native_macro_search_input", "origin": "derived",
                          "field_paths": ["raw.web_search_snippets"], "capture_storage": "immutable_snapshot_receipt"},
            ))
    if packet["status"] == "completed":
        result.evidence.extend(archive.evidence)
        result.payload["_uzi_archive_derivation_result"] = deepcopy(packet["replay"]["native_result"])
    else:
        result.query_manifest["archive_fallback"] = {
            "status": packet["status"], "reason_code": packet.get("reason_code"),
            "coverage_note": "Preferred structured observations retained; absent archive-dependent conclusions remain gaps.",
        }
    return result
