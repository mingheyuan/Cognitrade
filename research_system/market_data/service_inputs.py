"""Request parsing and client-visible errors shared by market data operations."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime
from typing import Any

from research_system.common.records import parse_record, parse_values
from research_system.common.symbols import normalize_code
from research_system.common.timeutil import parse_date
from research_system.contracts.instruments import AssetType
from research_system.market_data.collection_jobs import market_scope
from research_system.market_data.contracts import EvidenceInput, SnapshotIngestInput


class MarketDataServiceError(RuntimeError):
    def __init__(
        self,
        code: str,
        message: str,
        *,
        status_code: int = 400,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.code = str(code)
        self.message = str(message)
        self.status_code = int(status_code)
        self.details = {} if details is None else dict(details)


def parse_market_symbol(value: object) -> str:
    symbol = normalize_code(value)
    if not symbol:
        raise MarketDataServiceError("market_data_symbol_missing", "缺少证券代码")
    return symbol


def parse_market_scope(symbol: str, market: str) -> tuple[str, str]:
    inferred_market, inferred_timezone = market_scope(symbol)
    normalized = str(market or "").strip().upper()
    aliases = {
        "CN": "CN_EQUITY",
        "A": "CN_EQUITY",
        "A_SHARE": "CN_EQUITY",
        "FUND": "CN_FUND",
        "CN_FUND": "CN_FUND",
        "HK": "HK_EQUITY",
        "US": "US_EQUITY",
    }
    resolved_market = aliases.get(normalized, normalized or inferred_market)
    timezone_by_market = {
        "CN_EQUITY": "Asia/Shanghai",
        "HK_EQUITY": "Asia/Hong_Kong",
        "US_EQUITY": "America/New_York",
        "CN_FUND": "Asia/Shanghai",
    }
    return resolved_market, timezone_by_market.get(resolved_market, inferred_timezone)


def parse_asset_type(value: str) -> AssetType | None:
    normalized = str(value or "auto").strip().lower()
    if normalized == "auto":
        return None
    if normalized == "equity":
        return AssetType.STOCK
    if normalized == "fund":
        # A family can contain both exchange and OTC funds; fund_type supplies
        # the namespace hint while the resolver determines the exact subtype.
        return None
    raise MarketDataServiceError(
        "asset_family_invalid",
        "asset_family 必须是 auto、equity 或 fund",
        status_code=422,
    )


def parse_market_date(value: object) -> date:
    try:
        return parse_date(value)
    except ValueError as exc:
        raise MarketDataServiceError(
            "market_data_date_invalid", "日期格式必须为 YYYY-MM-DD"
        ) from exc


def parse_market_timestamp(value: object, field_name: str) -> datetime:
    if isinstance(value, datetime):
        parsed = value
    else:
        try:
            # Keep the accepted legacy separators in addition to the UTC suffix.
            normalized = str(value or "").replace("Z", "+00:00")
            parsed = datetime.fromisoformat(normalized)
        except ValueError as exc:
            raise MarketDataServiceError(
                "market_data_datetime_invalid", f"{field_name} 必须为带时区的 ISO 时间"
            ) from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise MarketDataServiceError(
            "market_data_datetime_naive", f"{field_name} 必须包含时区"
        )
    return parsed.astimezone(UTC)


def _field_sources(raw: object, evidence: list[dict[str, object]]) -> dict[str, object]:
    if isinstance(raw, Mapping) and raw:
        return dict(raw)
    if evidence:
        return {
            "$": [item.get("provider") for item in evidence if item.get("provider")]
        }
    return {}


@dataclass(frozen=True)
class ManualSnapshotInput:
    request: Mapping[str, Any]
    actor_id: str
    now: datetime
    cutoff: datetime
    published_at: datetime
    evidence: list[dict[str, object]]
    field_sources: dict[str, object]

    @classmethod
    def from_request(
        cls, request: Mapping[str, Any], actor_id: str, now: datetime
    ) -> ManualSnapshotInput:
        cutoff = parse_market_timestamp(request.get("cutoff_at"), "cutoff_at")
        published_at = parse_market_timestamp(
            request.get("published_at"), "published_at"
        )
        if published_at > cutoff:
            raise MarketDataServiceError(
                "manual_snapshot_future_leak",
                "证据发布时间晚于所选 cutoff，不能写入该历史时点",
                status_code=409,
            )
        raw_evidence = parse_values(request.get("evidence"))
        evidence: list[dict[str, object]] = []
        for item in raw_evidence:
            if not isinstance(item, Mapping):
                raise MarketDataServiceError(
                    "manual_evidence_invalid", "人工证据格式无效"
                )
            row = dict(item)
            row.update({"grade": "B", "is_manual": True})
            row.setdefault("immutable_proof", False)
            row.setdefault("published_at", published_at)
            row.setdefault("observed_at", now)
            evidence_published_at = parse_market_timestamp(
                row.get("published_at"), "evidence.published_at"
            )
            if evidence_published_at > cutoff:
                raise MarketDataServiceError(
                    "manual_snapshot_future_leak",
                    "存在首次公开时间晚于所选 cutoff 的人工证据，不能写入该历史时点",
                    status_code=409,
                )
            row["published_at"] = evidence_published_at
            metadata = parse_record(row.get("metadata"))
            metadata.update(
                {
                    "manual_reason": str(request.get("reason") or ""),
                    "entered_by": actor_id,
                }
            )
            row["metadata"] = metadata
            evidence.append(row)
        field_sources = _field_sources(request.get("field_sources"), evidence)
        return cls(
            request, actor_id, now, cutoff, published_at, evidence, field_sources
        )

    def parse_ingest(
        self, *, symbol: str, market: str, exchange_timezone: str, contract_version: str
    ) -> SnapshotIngestInput:
        # Evidence errors are reported on EvidenceInput before validation of the snapshot.
        request, actor_id, now = self.request, self.actor_id, self.now
        cutoff, published_at = self.cutoff, self.published_at
        return SnapshotIngestInput.model_validate(
            {
                "symbol": symbol,
                "market": market,
                "exchange_timezone": exchange_timezone,
                "dimension": str(request.get("dimension_id") or ""),
                "contract_version": contract_version,
                "as_of_date": parse_market_date(request.get("as_of_date")),
                "status": str(request.get("status") or ""),
                "payload": parse_record(request.get("payload")),
                "effective_at": parse_market_timestamp(
                    request.get("effective_at"), "effective_at"
                )
                if request.get("effective_at")
                else published_at,
                "published_at": published_at,
                "observed_at": now,
                "ingested_at": now,
                "source_version": "manual-v1",
                "source_priority": 50,
                "origin": "manual",
                "query_manifest": parse_record(request.get("query_manifest")),
                "validation": {
                    "manual_reason": str(request.get("reason") or ""),
                    "entered_by": actor_id,
                    "requested_cutoff_at": cutoff.isoformat(),
                    "empty_reason": request.get("empty_reason"),
                },
                "field_sources": self.field_sources,
                "evidence": [
                    EvidenceInput.model_validate(row) for row in self.evidence
                ],
                "observation_metadata": {"entered_by": actor_id, "manual": True},
            }
        )
