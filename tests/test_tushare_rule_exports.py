from copy import deepcopy

from research_system.adapters.tushare import native_rules
from research_system.adapters.vendors import tushare_native_rules as exports


def test_pinned_consumers_share_rules_and_macro_constants() -> None:
    assert exports.MACRO_FIELDS is native_rules.MACRO_FIELDS
    assert exports.macro_evidence_status is native_rules.macro_evidence_status
    assert exports.macro_growth_signal is native_rules.macro_growth_signal
    assert exports.native_macro_signals is native_rules.native_macro_signals
    assert exports.native_policy_signals is native_rules.native_policy_signals
    assert exports.native_event_signals is native_rules.native_event_signals
    assert exports.native_similar_stocks is native_rules.native_similar_stocks
    assert exports.compile_native_functions is native_rules.compile_native_functions


def test_partial_evidence_preserves_explicit_pipeline_error() -> None:
    raw: dict[str, dict[str, object]] = {
        "data": {
            "rate_cycle": "中性",
            "web_search_snippets": {
                "rate_cycle": [
                    {"url": "https://[bad", "body": "PMI"},
                    {
                        "url": "https://pbc.gov.cn",
                        "body": "降息",
                        "_budget_exceeded": True,
                    },
                ]
            },
        },
        "_pipeline": {"quality": "error", "data_gaps": ["upstream"]},
    }
    original = deepcopy(raw)
    result = native_rules.macro_evidence_status(raw)
    assert raw == original
    assert result["_pipeline"] == original["_pipeline"]
    assert result["data"]["rate_cycle"] == "证据不足"


def test_holders_require_two_valid_endpoints_only() -> None:
    assert (
        exports.native_holders_trend([{"股东户数": "1,100"}, {}, {"股东户数": 1000}])
        == "3 季连升"
    )
    assert (
        exports.native_holders_trend([{"股东户数": "NaN"}, {"股东户数": 1000}]) is None
    )
