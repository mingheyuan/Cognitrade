from __future__ import annotations

import unittest
from datetime import date, datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from sqlalchemy.exc import OperationalError

from research_system.market_data import collection_resume, collection_store
from research_system.market_data.collection import MarketDataCollectionCoordinator
from research_system.market_data.fund_holding_collection import (
    FUND_HOLDING_JOB_TYPE,
)
from research_system.market_data.models import (
    MarketDataCollectionJob,
    MarketDataCollectionTask,
)
from research_system.market_data.service import (
    FUND_MULTIDAY_MAX_CALENDAR_SPAN_DAYS,
    FUND_MULTIDAY_MAX_TRADING_DAYS_FORCE_ALL,
    FUND_MULTIDAY_MAX_TRADING_DAYS_MISSING_OR_STALE,
    MarketDataCenterService,
    MarketDataServiceError,
)
from research_system.runtime.platform.settings import Settings
from research_system.strategies.database import StrategyDatabase

REPO_ROOT = Path(__file__).resolve().parents[2]


class _EquityCollectionStub:
    def list_jobs(self, **kwargs):
        return {"items": [], "total_count": 0, "limit": 50, "offset": 0}

    def close(self) -> None:
        return None


class _FundCollectionSubmitSpy:
    def __init__(self, *, today: date) -> None:
        self.today = today
        self.create_calls: list[dict] = []
        self.submit_calls: list[str] = []
        self.jobs: dict[str, dict] = {}

    def _local_today(self) -> date:
        return self.today

    def create_job(self, **kwargs):
        self.create_calls.append(dict(kwargs))
        as_of_date = kwargs["as_of_date"]
        job_id = f"fund-job-{len(self.create_calls)}-{as_of_date.isoformat()}"
        payload = {
            "id": job_id,
            "job_id": job_id,
            "job_type": FUND_HOLDING_JOB_TYPE,
            "status": "queued",
            "asset_family": "fund",
            "symbols": [kwargs["fund_code"]],
            "start_date": as_of_date.isoformat(),
            "end_date": as_of_date.isoformat(),
            "as_of_date": as_of_date.isoformat(),
            "mode": kwargs["mode"],
            "top_n": 10,
            "expanded_holdings": [],
            "child_collection_job_ids": [],
        }
        self.jobs[job_id] = payload
        return dict(payload)

    def submit(self, job_id: str) -> None:
        self.submit_calls.append(job_id)

    def get_job(self, job_id: str, **kwargs):
        del kwargs
        if job_id in self.jobs:
            return dict(self.jobs[job_id])
        return {
            "id": job_id,
            "job_id": job_id,
            "job_type": FUND_HOLDING_JOB_TYPE,
            "status": "queued",
            "asset_family": "fund",
            "symbols": ["020464"],
            "top_n": 10,
            "expanded_holdings": [],
            "child_collection_job_ids": [],
        }

    def close(self) -> None:
        return None


class FundMultiDayCollectionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = TemporaryDirectory()
        root = Path(self.temp_dir.name)
        self.settings = Settings.from_env(REPO_ROOT).model_copy(
            update={
                "workspace_root": root,
                "runs_root": root / "runs",
                "memory_root": root / "memory",
                "market_data_auto_collection_enabled": False,
            }
        )
        self.database = StrategyDatabase("sqlite://")
        self.database.create_schema()
        self.fund_collection = _FundCollectionSubmitSpy(today=date(2026, 12, 12))
        self.service = MarketDataCenterService(
            self.database,
            self.settings,
            collection=_EquityCollectionStub(),
            fund_collection=self.fund_collection,
        )

    def tearDown(self) -> None:
        self.service.close()
        self.database.close()
        self.temp_dir.cleanup()

    def test_single_day_fund_collection_unchanged(self) -> None:
        weekend_date = date(2026, 12, 6)
        created = self.service.create_collection_job(
            tenant_id="tenant",
            user_id="user",
            actor_id="actor",
            request={
                "symbols": ["020464"],
                "start_date": weekend_date,
                "end_date": weekend_date,
                "dimensions": "all",
                "mode": "missing_or_stale",
                "max_concurrency": 5,
                "publish_when_complete": False,
                "asset_family": "fund",
                "top_n": 10,
            },
        )
        self.assertEqual(len(self.fund_collection.create_calls), 1)
        self.assertNotIn("submit", self.fund_collection.create_calls[0])
        self.assertEqual(self.fund_collection.submit_calls, [])
        self.assertNotIn("created_jobs", created)
        self.assertEqual(created["as_of_date"], "2026-12-06")

    def test_multiday_fund_skips_non_trading_days_and_submits_ascending(self) -> None:
        result = self.service.create_collection_job(
            tenant_id="tenant",
            user_id="user",
            actor_id="actor",
            request={
                "symbols": ["020464"],
                "start_date": date(2026, 12, 4),
                "end_date": date(2026, 12, 8),
                "dimensions": "all",
                "mode": "missing_or_stale",
                "max_concurrency": 5,
                "publish_when_complete": False,
                "asset_family": "fund",
                "top_n": 10,
            },
        )
        self.assertEqual(
            [call["as_of_date"] for call in self.fund_collection.create_calls],
            [date(2026, 12, 4), date(2026, 12, 7), date(2026, 12, 8)],
        )
        self.assertTrue(
            all(call.get("submit") is False for call in self.fund_collection.create_calls)
        )
        self.assertEqual(
            self.fund_collection.submit_calls,
            [
                "fund-job-1-2026-12-04",
                "fund-job-2-2026-12-07",
                "fund-job-3-2026-12-08",
            ],
        )
        self.assertEqual(result["job_id"], "fund-job-1-2026-12-04")
        self.assertEqual(len(result["created_jobs"]), 3)
        self.assertEqual(result["reused_jobs"], [])
        self.assertEqual(
            result["skipped_non_trading_days"],
            ["2026-12-05", "2026-12-06"],
        )
        self.assertEqual(
            result["trading_dates"],
            ["2026-12-04", "2026-12-07", "2026-12-08"],
        )

    def test_multiday_fund_all_non_trading_days_returns_422(self) -> None:
        with self.assertRaises(MarketDataServiceError) as captured:
            self.service.create_collection_job(
                tenant_id="tenant",
                user_id="user",
                actor_id="actor",
                request={
                    "symbols": ["020464"],
                    "start_date": date(2026, 12, 5),
                    "end_date": date(2026, 12, 6),
                    "dimensions": "all",
                    "asset_family": "fund",
                },
            )
        self.assertEqual(captured.exception.status_code, 422)
        self.assertEqual(captured.exception.code, "fund_collection_no_trading_days")
        self.assertEqual(self.fund_collection.create_calls, [])

    def test_multiday_fund_future_date_rejected_atomically(self) -> None:
        with self.assertRaises(MarketDataServiceError) as captured:
            self.service.create_collection_job(
                tenant_id="tenant",
                user_id="user",
                actor_id="actor",
                request={
                    "symbols": ["020464"],
                    "start_date": date(2026, 12, 10),
                    "end_date": date(2026, 12, 15),
                    "dimensions": "all",
                    "asset_family": "fund",
                },
            )
        self.assertEqual(captured.exception.status_code, 422)
        self.assertEqual(captured.exception.code, "collection_future_date")
        self.assertEqual(self.fund_collection.create_calls, [])
        self.assertEqual(self.fund_collection.submit_calls, [])

    def test_multiday_fund_range_limits_enforced(self) -> None:
        self.assertEqual(FUND_MULTIDAY_MAX_TRADING_DAYS_MISSING_OR_STALE, 20)
        self.assertEqual(FUND_MULTIDAY_MAX_TRADING_DAYS_FORCE_ALL, 5)
        self.assertEqual(FUND_MULTIDAY_MAX_CALENDAR_SPAN_DAYS, 45)

        with self.assertRaises(MarketDataServiceError) as captured_missing:
            self.service.create_collection_job(
                tenant_id="tenant",
                user_id="user",
                actor_id="actor",
                request={
                    "symbols": ["020464"],
                    "start_date": date(2026, 11, 2),
                    "end_date": date(2026, 12, 4),
                    "dimensions": "all",
                    "mode": "missing_or_stale",
                    "asset_family": "fund",
                },
            )
        self.assertEqual(captured_missing.exception.status_code, 422)
        self.assertEqual(captured_missing.exception.code, "fund_collection_range_too_large")
        self.assertEqual(self.fund_collection.create_calls, [])

        with self.assertRaises(MarketDataServiceError) as captured_force:
            self.service.create_collection_job(
                tenant_id="tenant",
                user_id="user",
                actor_id="actor",
                request={
                    "symbols": ["020464"],
                    "start_date": date(2026, 12, 1),
                    "end_date": date(2026, 12, 8),
                    "dimensions": "all",
                    "mode": "force_all",
                    "asset_family": "fund",
                },
            )
        self.assertEqual(captured_force.exception.status_code, 422)
        self.assertEqual(captured_force.exception.code, "fund_collection_range_too_large")
        self.assertEqual(self.fund_collection.create_calls, [])

        with self.assertRaises(MarketDataServiceError) as captured_span:
            self.service.create_collection_job(
                tenant_id="tenant",
                user_id="user",
                actor_id="actor",
                request={
                    "symbols": ["020464"],
                    "start_date": date(2026, 10, 1),
                    "end_date": date(2026, 11, 20),
                    "dimensions": "all",
                    "mode": "missing_or_stale",
                    "asset_family": "fund",
                },
            )
        self.assertEqual(captured_span.exception.status_code, 422)
        self.assertEqual(captured_span.exception.code, "fund_collection_range_too_large")
        self.assertEqual(self.fund_collection.create_calls, [])

    def test_multiday_fund_reuses_existing_active_jobs(self) -> None:
        now = datetime(2026, 12, 12, 10, 0, tzinfo=timezone.utc)
        existing_job_id = "01EXISTINGACTIVEFUNDJOB01"
        with self.database.session() as session:
            session.add(
                MarketDataCollectionJob(
                    id=existing_job_id,
                    tenant_id="tenant",
                    user_id="user",
                    idempotency_key="existing-key-2026-12-07",
                    origin="manual",
                    subscription_id=None,
                    parent_job_id=None,
                    job_type=FUND_HOLDING_JOB_TYPE,
                    mode="missing_or_stale",
                    status="queued",
                    symbols_json=["020464"],
                    dimensions_json=["fund_top_holdings"],
                    start_date=date(2026, 12, 7),
                    end_date=date(2026, 12, 7),
                    max_concurrency=5,
                    publish_when_complete=False,
                    request_json={"asset_family": "fund", "fund_code": "020464"},
                    progress_json={"completed": 0, "total": 1},
                    checkpoint_json={},
                    requested_by="actor",
                    created_at=now,
                    updated_at=now,
                )
            )
        self.fund_collection.jobs[existing_job_id] = {
            "id": existing_job_id,
            "job_id": existing_job_id,
            "job_type": FUND_HOLDING_JOB_TYPE,
            "status": "queued",
            "asset_family": "fund",
            "symbols": ["020464"],
            "start_date": "2026-12-07",
            "end_date": "2026-12-07",
        }

        result = self.service.create_collection_job(
            tenant_id="tenant",
            user_id="user",
            actor_id="actor",
            request={
                "symbols": ["020464"],
                "start_date": date(2026, 12, 4),
                "end_date": date(2026, 12, 8),
                "dimensions": "all",
                "mode": "missing_or_stale",
                "asset_family": "fund",
            },
        )
        self.assertEqual(
            [call["as_of_date"] for call in self.fund_collection.create_calls],
            [date(2026, 12, 4), date(2026, 12, 8)],
        )
        self.assertEqual(
            self.fund_collection.submit_calls,
            ["fund-job-1-2026-12-04", "fund-job-2-2026-12-08"],
        )
        self.assertEqual(len(result["created_jobs"]), 2)
        self.assertEqual([item["job_id"] for item in result["reused_jobs"]], [existing_job_id])
        self.assertEqual(
            result["skipped_non_trading_days"],
            ["2026-12-05", "2026-12-06"],
        )

    def test_reconcile_terminal_jobs_skips_jobs_without_active_tasks(self) -> None:
        now = datetime(2026, 12, 12, 10, 0, tzinfo=timezone.utc)
        term_job_id = "01TERMJOBWITHOUTACTIVE01"
        with self.database.session() as session:
            session.add(
                MarketDataCollectionJob(
                    id=term_job_id,
                    tenant_id="tenant",
                    user_id="user",
                    idempotency_key="term-key-1",
                    origin="manual",
                    subscription_id=None,
                    parent_job_id=None,
                    job_type="historical_backfill",
                    mode="missing_or_stale",
                    status="partial",
                    symbols_json=["688012.SH"],
                    dimensions_json=["0_basic"],
                    start_date=date(2026, 11, 30),
                    end_date=date(2026, 11, 30),
                    max_concurrency=5,
                    publish_when_complete=False,
                    request_json={},
                    progress_json={"completed": 1, "total": 1},
                    checkpoint_json={},
                    requested_by="actor",
                    created_at=now,
                    updated_at=now,
                )
            )
            session.add(
                MarketDataCollectionTask(
                    job_id=term_job_id,
                    symbol="688012.SH",
                    market="CN_EQUITY",
                    exchange_timezone="Asia/Shanghai",
                    dimension="0_basic",
                    start_date=date(2026, 11, 30),
                    end_date=date(2026, 11, 30),
                    status="succeeded",
                )
            )
        coordinator = MarketDataCollectionCoordinator(
            self.database, collector=lambda **kwargs: []
        )
        try:
            with patch.object(collection_store, "lock_equity_job") as lock_spy:
                with self.database.session() as session:
                    collection_resume.reconcile_terminal_job_tasks(session, now=now)
                lock_spy.assert_not_called()
        finally:
            coordinator.close()

    def test_provider_progress_operational_error_does_not_abort_collection(self) -> None:
        today = date(2026, 12, 11)
        snapshots_returned = []

        def fake_collector(**kwargs):
            kwargs["progress_callback"](
                {"phase": "collecting", "snapshot_type": "kline", "completed": 1, "total": 1}
            )
            snapshots_returned.append("called")
            return []

        coordinator = MarketDataCollectionCoordinator(
            self.database, collector=fake_collector
        )
        try:
            job = coordinator.create_job(
                tenant_id="tenant",
                user_id="user",
                actor_id="actor",
                symbols=["688012.SH"],
                start_date=today,
                end_date=today,
                dimensions=["2_kline"],
                publish_when_complete=False,
                include_research_archive=False,
                submit=False,
            )
            with patch.object(
                coordinator,
                "_record_provider_progress",
                side_effect=OperationalError("stmt", {}, Exception("database is locked")),
            ):
                coordinator.run_job_now(job["id"])
            detail = coordinator.get_job(job["id"], tenant_id="tenant", user_id="user")
            self.assertEqual(snapshots_returned, ["called"])
            self.assertEqual(len(detail["tasks"]), 1)
            self.assertNotEqual(detail["tasks"][0].get("last_error_code"), "provider_error")
        finally:
            coordinator.close()
