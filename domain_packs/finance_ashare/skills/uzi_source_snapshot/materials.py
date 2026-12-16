"""Bound material prices to their requested dates and verify futures linkage."""

from __future__ import annotations

from collections.abc import Callable, Hashable, Iterable, Mapping
from datetime import date, timedelta
from math import isfinite
from typing import Protocol, cast

from pandas import DataFrame

from domain_packs.finance_ashare.skills.uzi_source_snapshot.profiles import (
    ProfileSources,
    SnapshotQuery,
    parse_context_trace,
    parse_fields,
)
from domain_packs.finance_ashare.skills.uzi_source_snapshot.research import (
    parse_results,
    parse_trace,
)
from research_system.adapters.akshare.catalyst import describe_disclosure_error
from research_system.adapters.vendors.akshare_utils import (
    coerce_numeric,
    normalize_value,
)
from research_system.runtime.event_store import record_runtime_failure


class MaterialSources(ProfileSources, Protocol):
    def _material_contracts(self, industry: str) -> tuple[tuple[str, str], ...]: ...
    def _historical_material_row_safe(self, row: dict[str, object], *, as_of_date: date) -> bool: ...
    def _price_query_window(self, as_of_date: date, window_days: int) -> dict[str, str]: ...
    def _futures_rows(
        self,
        contracts: tuple[tuple[str, str], ...],
        *,
        as_of_date: date | None,
        window_days: int = ...,
        diagnostics: list[dict[str, object]],
    ) -> list[dict[str, object]]: ...


def collect_materials(self: MaterialSources, request: SnapshotQuery) -> dict[str, object]:
    query, as_of_date = request.query, request.as_of_date
    context = request.industry(self)
    industry = str(context.get("industry") or "").strip()
    contracts = self._material_contracts(industry)
    price_trace: list[dict[str, object]] = []
    rows = self._futures_rows(contracts, as_of_date=as_of_date, diagnostics=price_trace)
    search = self._historical_safe_search(
        query=f"{query} 原材料 价格 库存 基差",
        dimension="materials",
        historical=as_of_date is not None,
    )
    available = bool(rows or search.get("results"))
    trend_values = [
        float(cast(float, row["trend_pct_12m"])) for row in rows if row.get("trend_pct_12m") is not None
    ]
    return {
        "contracts": rows,
        "materials_detail": rows,
        # Native UZI exposes its first material's series at the top
        # level as well as within materials_detail.
        "price_history_12m": rows[0]["price_history_12m"] if rows else [],
        "price_history_dates_12m": rows[0]["price_history_dates_12m"] if rows else [],
        **({"query_window": self._price_query_window(as_of_date, 550)} if as_of_date else {}),
        "core_material": " / ".join(str(row["name"]) for row in rows if row.get("name")) or None,
        "price_trend": (
            f"12月均 {sum(trend_values) / len(trend_values):+.1f}%" if trend_values else None
        ),
        "industry_resolved": industry or None,
        "web_search": parse_results(search),
        "availability": "available" if available else "data_gap",
        "data_gap": []
        if available
        else (
            ["industry_material_mapping_missing"] if not contracts else ["materials_provider_missing"]
        ),
        "_source": {
            "vendor": "uzi_materials",
            "provider_id": "uzi_materials_multi",
            "source_id": "akshare" if rows else "ddgs",
        },
        "_source_trace": [
            *parse_context_trace(context),
            *price_trace,
            *parse_trace(search),
        ],
    }


def _linked_material(
    self: MaterialSources, request: SnapshotQuery
) -> tuple[dict[str, object], dict[str, object] | None]:
    dependencies, as_of_date = request.dependencies, request.as_of_date
    snapshot = parse_fields(dependencies.get("materials") or dependencies.get("8_materials"))
    facts = parse_fields(snapshot.get("facts") or snapshot.get("data") or snapshot)
    raw = facts.get("materials_detail")
    rows = [row for row in cast(Iterable[object], raw) if isinstance(row, dict)] if raw else []
    if as_of_date is not None:
        proof = cast(
            Mapping[str, object] | None,
            snapshot.get("historical_reconstruction") or snapshot.get("_pit_context"),
        )
        if (
            not proof
            or proof.get("safe") is not True
            or proof.get("requested_as_of_date") != as_of_date.isoformat()
        ):
            return snapshot, None
        proved_contracts = {
            code for _, code in self._material_contracts(str(facts.get("industry_resolved") or ""))
        }
        rows = [
            row
            for row in rows
            if (row.get("code") or row.get("contract")) in proved_contracts
            and self._historical_material_row_safe(row, as_of_date=as_of_date)
        ]
    linked = next((row for row in rows if row.get("code") or row.get("contract")), None)
    return snapshot, linked


def collect_futures(self: MaterialSources, request: SnapshotQuery) -> dict[str, object]:
    query, as_of_date = request.query, request.as_of_date
    material_snapshot, linked = _linked_material(self, request)
    context = request.industry(self)
    industry = str(context.get("industry") or "").strip()
    contracts = (
        (
            (
                str(linked.get("name") or linked.get("contract")),
                str(linked.get("code") or linked.get("contract")),
            ),
        )
        if linked
        else self._material_contracts(industry)[:1]
    )
    price_trace: list[dict[str, object]] = []
    rows = self._futures_rows(
        contracts,
        as_of_date=as_of_date,
        window_days=180,
        diagnostics=price_trace,
    )
    search = self._historical_safe_search(
        query=f"{query} 期货 库存 仓单 现货 基差",
        dimension="futures",
        historical=as_of_date is not None,
    )
    available = bool(rows or search.get("results"))
    return {
        "contracts": rows,
        "linked_contract": rows[0].get("name") if rows else None,
        "contract_code": rows[0].get("code") if rows else None,
        "latest_price": rows[0].get("latest_price") if rows else None,
        "contract_trend": rows[0].get("trend_pct_60d") if rows else None,
        "price_history_60d": rows[0].get("price_history_60d") if rows else [],
        "price_history_dates_60d": rows[0].get("price_history_dates_60d") if rows else [],
        **({"query_window": self._price_query_window(as_of_date, 180)} if as_of_date else {}),
        "source_note": "8_materials 识别的原材料期货" if linked else "industry material mapping",
        "dependency_lineage": {
            "snapshot_type": "materials",
            "symbol": material_snapshot.get("symbol"),
            "snapshot_date": material_snapshot.get("snapshot_date"),
            "used": bool(linked),
        },
        "web_search": parse_results(search),
        "availability": "available" if available else "data_gap",
        "data_gap": []
        if available
        else ["futures_provider_missing" if contracts else "industry_material_mapping_missing"],
        "_source": {
            "vendor": "uzi_futures",
            "provider_id": "uzi_futures_multi",
            "source_id": "akshare" if rows else "ddgs",
        },
        "_source_trace": [
            *parse_context_trace(context),
            *price_trace,
            *parse_trace(search),
        ],
    }


def _dated_prices(
    records: list[dict[Hashable, object]],
    as_of_date: date | None,
    window_days: int,
    parse_date: Callable[[object], date | None],
) -> tuple[list[tuple[date | None, dict[Hashable, object]]], int]:
    dated: list[tuple[date | None, dict[Hashable, object]]] = []
    unknown_dates = 0
    for record in records:
        record_date = next(
            (
                value
                for key in (
                    "日期",
                    "date",
                    "trade_date",
                    "交易日期",
                    "datetime",
                )
                if (value := parse_date(record.get(key))) is not None
            ),
            None,
        )
        if as_of_date is not None:
            if record_date is None:
                unknown_dates += 1
                continue
            if not as_of_date - timedelta(days=window_days) <= record_date <= as_of_date:
                continue
        dated.append((record_date, record))
    if all(item[0] is not None for item in dated):
        dated.sort(key=lambda item: cast(date, item[0]))
    return dated, unknown_dates


def _price_series(
    name: str,
    contract: str,
    valid: list[tuple[date | None, dict[Hashable, object], float]],
    attempt: dict[str, object],
    as_of_date: date | None,
    parse_partial: bool,
) -> dict[str, object]:
    retained = valid[-250:]
    closes = [item[2] for item in retained]
    dates = [item[0].isoformat() if item[0] else None for item in retained]
    attempt.update(
        status="parse_failed" if parse_partial else "available",
        bounded_query_completed=as_of_date is not None and not parse_partial,
        retained_count=len(retained),
        earliest_record_date=dates[0],
        latest_record_date=dates[-1],
    )
    history_60d = closes[-60:]
    return {
        "name": name,
        "code": contract,
        "contract": contract,
        "latest_price": round(closes[-1], 4),
        "price_history_60d": [round(value, 4) for value in history_60d],
        "price_history_12m": [round(value, 4) for value in closes],
        "price_history_dates_60d": dates[-60:],
        "price_history_dates_12m": dates,
        "latest_record_date": dates[-1],
        "trend_pct_60d": round((history_60d[-1] / history_60d[0] - 1) * 100, 2)
        if len(history_60d) >= 2
        else None,
        "trend_pct_12m": round((closes[-1] / closes[0] - 1) * 100, 2) if len(closes) >= 2 else None,
        "data_points": len(closes),
        "latest_record": {str(k): normalize_value(v) for k, v in retained[-1][1].items()},
    }


def _parse_contract(
    frame: DataFrame | None,
    name: str,
    contract: str,
    attempt: dict[str, object],
    as_of_date: date | None,
    window_days: int,
    parse_date: Callable[[object], date | None],
) -> dict[str, object] | None:
    if frame is None:
        attempt.update(status="provider_unavailable", reason_code="empty_provider_response")
        return None
    records = frame.to_dict("records")
    attempt["result_count"] = len(records)
    if not records:
        attempt.update(
            status="no_data",
            in_window_count=0,
            bounded_query_completed=as_of_date is not None,
        )
        return None
    close_column = next(
        (column for column in ("收盘价", "close", "收盘") if column in frame.columns),
        None,
    )
    dated, unknown_dates = _dated_prices(records, as_of_date, window_days, parse_date)
    attempt.update(in_window_count=len(dated), unparseable_date_count=unknown_dates)
    if not dated:
        attempt.update(
            status="parse_failed" if unknown_dates else "no_data",
            bounded_query_completed=as_of_date is not None and not unknown_dates,
            **({"reason_code": "historical_price_date_unproven"} if unknown_dates else {}),
        )
        return None
    valid = [
        (record_date, record, float(parsed))
        for record_date, record in dated
        if close_column
        and (parsed := coerce_numeric(record.get(close_column))) is not None
        and isfinite(float(parsed))
        and float(parsed) > 0
    ]
    if not valid:
        attempt.update(status="parse_failed", reason_code="historical_price_value_unproven")
        return None
    return _price_series(
        name, contract, valid, attempt, as_of_date, bool(unknown_dates or len(valid) != len(dated))
    )


def read_contracts(
    contracts: tuple[tuple[str, str], ...],
    trace: list[dict[str, object]],
    window: dict[str, str] | None,
    as_of_date: date | None,
    window_days: int,
    fetcher: Callable[..., DataFrame | None],
    fetch: Callable[[str], DataFrame | None],
    parse_date: Callable[[object], date | None],
) -> list[dict[str, object]]:
    rows: list[dict[str, object]] = []
    for name, contract in contracts[:3]:
        # Optional SDK callables may not have an exported function name.
        attempt: dict[str, object] = {
            "source_id": "akshare",
            "query_scope": "futures_prices",
            "interface": getattr(fetcher, "__name__", "futures_sina"),
            "symbol": contract,
            "request_executed": True,
            "bounded_query_completed": False,
            # Sina returns a full series. The date bound is applied here,
            # not passed to the server or inferred from observation time.
            **({"query_window": window, "date_filter": "client"} if window else {}),
        }
        trace.append(attempt)
        try:
            frame = fetch(contract)
        except Exception as exc:  # noqa: BLE001 - Each contract series has its own external request and trace.
            record_runtime_failure("snapshots.futures", exc)
            attempt.update(status="provider_unavailable", **describe_disclosure_error(exc))
            continue
        row = _parse_contract(frame, name, contract, attempt, as_of_date, window_days, parse_date)
        if row is not None:
            rows.append(row)
    return rows
