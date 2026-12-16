"""Live and valuation quotes for installed and injected trading services."""

from pathlib import Path
from unittest.mock import Mock, patch

import pytest

from research_system.api.finance_market_data_service import FinanceMarketDataService
from research_system.api.paper_trading_service import (
    PaperTradingError,
    PaperTradingService,
)


def _service(path: Path, source: FinanceMarketDataService) -> PaperTradingService:
    return PaperTradingService(
        database_path=path, market_data=source, matcher=Mock(), trading_calendar=Mock()
    )


def test_installed_service_calls_live_and_realtime_in_their_original_order(
    tmp_path: Path,
) -> None:
    source = object.__new__(FinanceMarketDataService)
    service = _service(tmp_path / "ledger.db", source)
    with (
        patch.object(source, "infer_asset_type", return_value="stock") as classify,
        patch.object(
            source, "get_live_quote", return_value={"latest_price": 11}
        ) as live,
        patch.object(
            source, "get_realtime_quote", return_value={"latest_price": 10}
        ) as realtime,
    ):
        assert (
            service._resolve_asset_type(
                symbol="600001", asset_type=None, execution_profile=None
            )
            == "stock"
        )
        classify.assert_called_once_with("600001")
        assert (
            service._acquire_quote("600001", refresh=True, asset_type="stock")[
                "latest_price"
            ]
            == 11
        )
        assert (
            service._acquire_realtime_quote(
                "600001", refresh=False, asset_type="stock"
            )["latest_price"]
            == 10
        )
        assert list(live.call_args.kwargs.items()) == [
            ("refresh", True),
            ("asset_type", "stock"),
        ]
        assert list(realtime.call_args.kwargs.items()) == [
            ("asset_type", "stock"),
            ("refresh", False),
        ]


@pytest.mark.parametrize("installed", [True, False])
def test_refresh_only_quote_signature_is_preserved(
    tmp_path: Path, installed: bool
) -> None:
    source = object.__new__(FinanceMarketDataService) if installed else Mock()
    service = _service(tmp_path / "ledger.db", source)
    with patch.object(
        source,
        "get_live_quote",
        side_effect=[TypeError("unexpected asset_type"), {"latest_price": 8}],
    ) as live:
        assert service._acquire_quote("symbol", refresh=False, asset_type="stock") == {
            "latest_price": 8
        }
        assert [call.kwargs for call in live.call_args_list] == [
            {"refresh": False, "asset_type": "stock"},
            {"refresh": False},
        ]


def test_injected_stored_quote_is_available_only_for_valuation(tmp_path: Path) -> None:
    source = Mock(spec=["get_quote"])
    source.get_quote.return_value = {"latest_price": 12}
    service = _service(tmp_path / "ledger.db", source)
    assert (
        service._resolve_asset_type(symbol="s", asset_type=None, execution_profile=None)
        == "stock"
    )
    with pytest.raises(PaperTradingError) as error:
        service._acquire_quote("s", refresh=True, asset_type="stock")
    assert error.value.code == "quote_unavailable"
    assert error.value.status_code == 503
    source.get_quote.assert_not_called()
    assert service._acquire_realtime_quote("s", refresh=True, asset_type="stock") == {
        "latest_price": 12
    }
    source.get_quote.assert_called_once_with("s", refresh=False)
