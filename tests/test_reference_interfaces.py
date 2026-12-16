"""FX provenance and accounting in the offline reference comparison."""

from pathlib import Path
from types import SimpleNamespace

from research_system.adapters.tushare.fx import FxRates
from research_system.adapters.vendors.uzi_global_peer_adapter import apply_yearly_fx
from scripts.run_uzi_agent_comparison import Isolation, reference_result


def test_yearly_rates_keep_independent_evidence() -> None:
    proof: dict[str, object] = {"origin": "fixture", "direction": "inverse"}
    rates = FxRates({"2024": 0.25}, metadata={"2024": proof})
    financials = {"periods": {"2024-12": {"revenue": 100, "net_income": 0}}}
    result = apply_yearly_fx(financials, rates)
    period = result["periods"]["2024-12"]
    assert period["revenue_base"] == 25
    assert period["net_income_base"] == 0
    assert period["fx_rate_metadata"] == proof
    assert result["fx_provenance"] == {"2024": proof}
    period["fx_rate_metadata"]["origin"] = "local"
    assert proof["origin"] == result["fx_provenance"]["2024"]["origin"] == "fixture"


def test_plain_rates_do_not_supply_an_origin() -> None:
    result = apply_yearly_fx({"periods": {"2024": {"revenue": 100}}}, {"2024": 2.0})
    assert result["periods"]["2024"]["revenue_base"] == 200
    assert "fx_provenance" not in result
    assert "fx_rate_metadata" not in result["periods"]["2024"]


def test_reference_counts_and_qualitative_reuse_are_snapshots(tmp_path: Path) -> None:
    session = Isolation(tmp_path)
    session.new_model_requests = 3
    session.reused_reference_qualitative.append({"stage": "A"})
    result = reference_result({"status": "incomplete"}, session)
    session.reused_reference_qualitative.clear()
    assert result == {
        "status": "incomplete",
        "new_model_requests": 3,
        "model_requests": 3,
        "reused_reference_qualitative": [{"stage": "A"}],
        "reused_reference_roleplay": [],
    }


def test_external_reference_reports_only_the_supplied_evidence() -> None:
    session = SimpleNamespace(reused_reference_roleplay=[{"stage": "B"}])
    result = reference_result({}, session)
    assert result["new_model_requests"] == result["model_requests"] == 0
    assert result["reused_reference_qualitative"] == []
    assert result["reused_reference_roleplay"] == [{"stage": "B"}]
