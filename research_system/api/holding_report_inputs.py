"""Read fund disclosures and immutable report inputs without acquiring new data."""

from __future__ import annotations

import re
from abc import abstractmethod
from collections.abc import Iterable, Mapping
from datetime import date, datetime
from typing import Any, TypedDict, cast
from zoneinfo import ZoneInfo

from research_system.api.agent_os_run_service import AgentOSRunService
from research_system.contracts import FundInputs, HoldingReportInputs
from research_system.market_data import (
    ReportInputError,
    ReportInputService,
    normalize_manifest,
)
from research_system.runtime import Settings
from research_system.strategies import BacktestMode, normalize_strategy_code


class HoldingPreflight(TypedDict):
    can_start_analysis: bool
    input_blockers: list[dict[str, object]]


def _parse_portfolio_rows(rows: object) -> list[Mapping[str, Any]]:
    if not rows:
        return []
    return [dict(row) for row in cast(Iterable[object], rows) if isinstance(row, dict)]


def _project_disclosure(
    resolved: Mapping[str, Any], as_of_date: date | str
) -> FundInputs:
    payload = dict(resolved["payload"])
    target_date = date.fromisoformat(str(as_of_date)[:10])
    disclosure_date = date.fromisoformat(str(payload["disclosure_date"])[:10])
    age = (target_date - disclosure_date).days
    frozen = {
        **payload,
        "source_artifact_id": payload.get("source_artifact_id") or "",
        "fund_bundle_id": resolved["fund_bundle_id"],
        "fund_bundle_manifest_hash": resolved["bundle_manifest_hash"],
        "fund_snapshot_id": resolved["snapshot_id"],
        "top_n": 10,
        "disclosure_age_days": age,
        "stale_level": "confirmation_required"
        if age > 180
        else "warning"
        if age > 120
        else "current",
        "data_gap": [],
        "holdings": [
            {
                **dict(row),
                "canonical_symbol": row["symbol"],
                "symbol": row["code"],
                "market": "A",
                "supported": True,
                "status": "queued",
                "target_security_weight_pct": row.get("disclosed_weight_pct"),
            }
            for row in payload["holdings"]
        ],
    }
    return {
        "frozen": frozen,
        "fund_payload": {
            **payload,
            "fund_bundle_id": resolved["fund_bundle_id"],
            "fund_bundle_manifest_hash": resolved["bundle_manifest_hash"],
            "fund_snapshot_id": resolved["snapshot_id"],
            "disclosure_age_days": age,
            "stale_level": frozen["stale_level"],
            "report_allowed": True,
            "critical_count": 0,
            "point_in_time_verified": True,
            "availability": {
                "published_at": payload["availability_at"],
                "cutoff_at": payload["cutoff_at"],
                "source": "frozen_fund_bundle",
            },
            "research_mode": "asof_reconstruction"
            if target_date < datetime.now(ZoneInfo("Asia/Shanghai")).date()
            else "current_day",
        },
    }


class FundReportInputReader(HoldingReportInputs):
    """The batch owner supplies the original snapshot and its private manifest."""

    settings: Settings
    run_service: AgentOSRunService

    @abstractmethod
    def _load_batch(
        self, batch_id: str, *, user_id: str | None, tenant_id: str | None
    ) -> dict[str, object]: ...

    @abstractmethod
    def _manifest_for_state(
        self, state: Mapping[str, object]
    ) -> dict[str, object] | None: ...

    @property
    def report_input_service(self) -> ReportInputService | None:
        """Resolve the optional DB-backed Bundle boundary lazily.

        The API lifespan binds it after the shared database is constructed, so
        the holding coordinator must not snapshot the value in ``__init__``.
        """

        if type(self.run_service) is AgentOSRunService:
            return cast(
                ReportInputService | None, self.run_service.report_input_service
            )
        return cast(
            ReportInputService | None,
            getattr(self.run_service, "report_input_service", None),
        )

    def _has_fund_report_lineage(self) -> bool:
        service = self.report_input_service
        if type(service) is ReportInputService:
            return service.has_fund_report_lineage
        # Run-only services can lack the fund lineage hook.
        return bool(
            service is not None and getattr(service, "has_fund_report_lineage", False)
        )

    def resolve_fund_input(
        self,
        *,
        fund_code: str,
        as_of_date: date | str,
        fund_bundle_id: str | None = None,
        user_id: str | None = None,
        tenant_id: str | None = None,
    ) -> FundInputs | None:
        """Read the authoritative fund disclosure without acquiring any data.

        Non-database test/legacy gateways retain their old run-based entry.
        Once the database boundary is configured, an unavailable Bundle is an
        explicit input error, never a reason to fall back to a stale run.
        """

        service = self.report_input_service
        if type(service) is ReportInputService:
            if not self._has_fund_report_lineage():
                return None
            resolver = service.resolve_fund_report_parent
        else:
            candidate = getattr(service, "resolve_fund_report_parent", None)
            if not self._has_fund_report_lineage() or not callable(candidate):
                return None
            resolver = candidate
        resolved = resolver(
            fund_code=fund_code,
            as_of_date=as_of_date,
            fund_bundle_id=fund_bundle_id,
            user_id=user_id,
            tenant_id=tenant_id,
        )
        return _project_disclosure(resolved, as_of_date)

    def resolve_single_stock_input(
        self,
        symbol: str,
        as_of_date: date | str,
        user_id: str | None = None,
        tenant_id: str | None = None,
        stock_name: str | None = None,
    ) -> FundInputs:
        canonical = normalize_strategy_code(symbol, BacktestMode.SINGLE_STOCK)
        code = canonical.split(".")[0]
        frozen = {
            "fund_code": canonical,
            "fund_name": stock_name or canonical,
            "disclosure_date": str(as_of_date)[:10],
            "holding_source": "single_stock_equity_bundle",
            "is_fund_of_funds": False,
            "source_artifact_id": "",
            "fund_bundle_id": None,
            "fund_bundle_manifest_hash": None,
            "top_n": 1,
            "disclosure_age_days": 0,
            "stale_level": "current",
            "data_gap": [],
            "holdings": [{
                "rank": 1,
                "symbol": code,
                "canonical_symbol": canonical,
                "name": stock_name or code,
                "market": "A",
                "supported": True,
                "status": "queued",
                "disclosed_weight_pct": 100.0,
                "fund_weight_pct": 100.0,
                "target_security_weight_pct": 100.0,
            }],
        }
        return {
            "frozen": frozen,
            "fund_payload": {
                **frozen,
                "report_allowed": True,
                "critical_count": 0,
                "point_in_time_verified": True,
            },
        }

    def _trusted_fund_manifest(
        self,
        manifest: dict[str, object],
        *,
        fund_code: str,
        symbols: Iterable[str],
        user_id: str | None,
        tenant_id: str | None,
        single_stock: bool = False,
    ) -> dict[str, object]:
        if single_stock:
            return normalize_manifest(manifest, expected_symbols=[fund_code])
        service = self.report_input_service
        if type(service) is ReportInputService:
            loader = service.load_fund_report_manifest
        else:
            # A legacy external gateway may accept only the inline manifest.
            candidate = getattr(service, "load_fund_report_manifest", None)
            if not callable(candidate):
                return normalize_manifest(manifest, expected_symbols=list(symbols))
            loader = candidate
        return loader(
            manifest,
            fund_code=fund_code,
            expected_symbols=symbols,
            user_id=user_id,
            tenant_id=tenant_id,
        )

    @staticmethod
    def _supported_symbols(state: Mapping[str, object]) -> list[str]:
        holdings = cast(Iterable[Mapping[str, object]] | None, state.get("holdings"))
        if not holdings:
            return []
        return [
            symbol
            for item in holdings
            if item.get("supported")
            and (symbol := str(item.get("symbol") or "").strip())
        ]

    @staticmethod
    def _assert_source_matches_fund_manifest(
        frozen: dict[str, object],
        manifest: dict[str, object],
    ) -> None:
        """Keep the legacy display artifact aligned with the DB authority."""

        holdings = _parse_portfolio_rows(frozen.get("holdings"))
        manifest_items = _parse_portfolio_rows(manifest.get("items"))

        def code(value: object) -> str:
            match = re.search(r"(?<!\d)(\d{6})(?!\d)", str(value or "").upper())
            return match.group(1) if match else str(value or "").strip().upper()

        if (
            len(holdings) != 10
            or any(not item.get("supported") for item in holdings)
            or [code(item.get("symbol")) for item in holdings]
            != [code(item.get("symbol")) for item in manifest_items]
        ):
            raise ReportInputError(
                "fund_holding_portfolio_mismatch",
                "原基金快照必须与父基金 PIT Bundle 的前十大 A 股顺序完全一致",
            )
        for holding, item in zip(holdings, manifest_items, strict=True):
            try:
                original = holding.get("fund_weight_pct")
                weight = item.get("weight")
                disclosed = float(original) if original is not None else None
                matches = (
                    disclosed is not None
                    and weight is not None
                    and abs(disclosed - float(weight)) <= 1e-8
                )
            except (TypeError, ValueError):
                matches = False
            if not matches:
                raise ReportInputError(
                    "fund_holding_weight_mismatch",
                    f"{holding.get('symbol')} 的原基金快照权重与父基金 Bundle 不一致",
                )

    def freeze_report_inputs(
        self,
        symbols: Iterable[str],
        *,
        as_of_date: date | str,
        profile: str,
        pin_set_hash: str,
        user_id: str | None,
        tenant_id: str | None,
        context: dict[str, object] | None = None,
    ) -> dict[str, object] | None:
        service = self.report_input_service
        if service is None:
            return None
        resolved_context = (
            dict(context) if context else {}
        )  # Gateways receive an explicit context even for unpinned runs.
        from research_system.strategies import deployed_workflow_pins

        runtime_pins: Mapping[str, object] = deployed_workflow_pins(self.settings)
        published = cast(
            Mapping[str, object] | None, resolved_context.get("published_workflow_pins")
        )
        for key, value in dict(published).items() if published else ():
            if key in runtime_pins and runtime_pins[key] != value:
                raise ReportInputError(
                    "published_workflow_changed",
                    f"已发布策略 {key} 与当前运行版本不同，请使用对应运行环境或发布新版本",
                )
        workflow_pins = {
            **runtime_pins,
            "strategy_pin_set_hash": pin_set_hash,
            "research_profile": profile,
        }
        fund_code = str(resolved_context.get("fund_code") or "").strip()
        # An injected stock-only provider cannot freeze the parent fund.
        if fund_code and (
            type(service) is ReportInputService
            or callable(getattr(service, "freeze_fund_holdings", None))
        ):
            return service.freeze_fund_holdings(
                fund_code=fund_code,
                expected_symbols=symbols,
                as_of_date=as_of_date,
                tenant_id=tenant_id,
                user_id=user_id,
                workflow_pins=workflow_pins,
                context=resolved_context,
                fund_bundle_id=str(resolved_context.get("fund_bundle_id") or "").strip()
                or None,
            )
        return service.freeze_symbols(
            symbols,
            as_of_date=as_of_date,
            tenant_id=tenant_id,
            user_id=user_id,
            workflow_pins=workflow_pins,
            context=resolved_context,
        )

    def frozen_report_manifest(
        self,
        batch_id: str,
        *,
        user_id: str | None = None,
        tenant_id: str | None = None,
    ) -> dict[str, object] | None:
        """Return the original immutable manifest for node-level recovery."""

        state = self._load_batch(batch_id, user_id=user_id, tenant_id=tenant_id)
        manifest = self._manifest_for_state(state)
        if manifest is None:
            return None
        self._trusted_fund_manifest(
            manifest,
            fund_code=str(state.get("fund_code") or ""),
            single_stock=bool(state.get("single_stock")),
            symbols=self._supported_symbols(state),
            user_id=user_id,
            tenant_id=tenant_id,
        )
        # Trust checks may materialise current projections of the same DB
        # records; recovery still consumes the exact original frozen body.
        return manifest

    def revise_report_inputs(
        self,
        batch_id: str,
        *,
        symbols: list[str],
        user_id: str | None = None,
        tenant_id: str | None = None,
    ) -> dict[str, object]:
        original = self.frozen_report_manifest(
            batch_id, user_id=user_id, tenant_id=tenant_id
        )
        if original is None or self.report_input_service is None:
            raise ReportInputError(
                "report_manifest_missing", "原报告没有可修订的冻结输入"
            )
        revised = self.report_input_service.revise_manifest(
            manifest_id=cast(str, original["manifest_id"]),
            manifest_hash=cast(str, original["manifest_hash"]),
            symbols=symbols,
            tenant_id=tenant_id,
            user_id=user_id,
        )
        return {
            "manifest_id": revised["manifest_id"],
            "manifest_hash": revised["manifest_hash"],
        }

    def load_revised_report_inputs(
        self,
        reference: dict[str, object],
        *,
        fund_code: str,
        symbols: list[str],
        single_stock: bool = False,
        user_id: str | None = None,
        tenant_id: str | None = None,
    ) -> dict[str, object]:
        # A persisted revision is resolved only by the bound report input service.
        service = cast(ReportInputService, self.report_input_service)
        manifest = service.load_manifest_reference(
            manifest_id=cast(str, reference["manifest_id"]),
            manifest_hash=cast(str, reference["manifest_hash"]),
            tenant_id=tenant_id,
            user_id=user_id,
        )
        return self._trusted_fund_manifest(
            manifest,
            single_stock=single_stock,
            fund_code=fund_code,
            symbols=symbols,
            tenant_id=tenant_id,
            user_id=user_id,
        )

    def _assert_deployed_manifest_pins(
        self, state: Mapping[str, object]
    ) -> dict[str, object]:
        manifest = self._manifest_for_state(state)
        recorded = (
            cast(Mapping[str, object] | None, manifest.get("workflow_pins"))
            if manifest is not None
            else None
        )
        if not recorded:
            return {}
        pins = dict(recorded)
        if not all(
            pins.get(key) for key in ("workflow_commit", "model_id", "prompt_hash")
        ):
            # Legacy manifests did not pin the complete execution identity.
            # Preserve compatibility without claiming an exact pinned replay.
            return {}
        from research_system.strategies import deployed_workflow_pins

        deployed = deployed_workflow_pins(self.settings)
        mismatches = [
            key for key, value in deployed.items() if key in pins and pins[key] != value
        ]
        if pins.get("research_profile") and pins["research_profile"] != state.get(
            "profile"
        ):
            mismatches.append("research_profile")
        if mismatches:
            raise ReportInputError(
                "report_workflow_version_mismatch",
                "冻结报告执行版本与当前部署不一致（"
                + "、".join(mismatches)
                + "）；请使用对应运行环境，或新建修订任务，不能原地换模型恢复。",
            )
        return {
            key: pins[key] for key in (*deployed, "research_profile") if key in pins
        }

    def _holding_input_preflight(
        self, state: Mapping[str, object], symbol: str
    ) -> HoldingPreflight | None:
        from research_system.market_data import (
            report_start_preflight,
        )

        manifest = self._manifest_for_state(state)
        if manifest is None:
            return None
        preflight = cast(Mapping[str, Any] | None, manifest.get("input_preflight"))
        stocks = dict(preflight).get("stocks") if preflight else None
        if not stocks:
            return None
        return next(
            (
                cast(HoldingPreflight, report_start_preflight(row))
                for row in stocks
                if isinstance(row, dict)
                and str(row.get("symbol") or "").split(".", 1)[0]
                == symbol.split(".", 1)[0]
            ),
            None,
        )
