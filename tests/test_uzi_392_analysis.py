from __future__ import annotations

import importlib
import json
import os
import re
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Lock
from time import sleep
from types import SimpleNamespace
from unittest.mock import patch

from jsonschema import Draft202012Validator

from domain_packs.finance_ashare.subagents.uzi_392_analysis import (
    AgentAnalysisPayload,
    AgentBuyZonePayload,
    AgentDimensionPayload,
    AgentNarrativeCorePayload,
    _align_feature_identity,
    _apply_scoring_exclusions,
    _canonical_evidence_path,
    _deep_methods_compatible_raw,
    _historical_pit_snapshot_rows,
    _initialize_native_imports,
    _normalize_evidence_paths,
    _normalize_payload_paths,
    _panel_with_roleplay_overrides,
    _profile_empty_dimension_issues,
    _profile_native_panel,
    _safe_error_detail,
    _self_review_compatible_raw,
    _snapshot_rows_for_symbol,
    _uzi_native_environment,
    _workflow_dimension_keys,
    execute_native_analysis,
    run_native_self_review,
)
from domain_packs.finance_ashare.vendor.uzi_3_9_2.runtime import Uzi392FetcherRuntime
from tests.test_uzi_392_native_methods import make_native_snapshots

_LITE_DIMENSIONS = {
    "0_basic",
    "1_financials",
    "2_kline",
    "10_valuation",
    "11_governance",
    "15_events",
    "16_lhb",
}


def make_lite_snapshots() -> list[dict]:
    rows = make_native_snapshots()
    rows.extend(
        [
            {
                "snapshot_type": "governance",
                "symbol": "600000",
                "facts": {
                    "_uzi_raw_result": {
                        "data": {"pledge": [], "insider_trades_1y": []},
                        "sources": [{"provider": "fixture"}],
                    }
                },
            },
            {
                "snapshot_type": "lhb",
                "symbol": "600000",
                "facts": {
                    "_uzi_raw_result": {
                        "data": {"lhb_count_30d": 0, "matched_youzi": []},
                        "sources": [{"provider": "fixture"}],
                    }
                },
            },
        ]
    )
    return rows


class LiteAgentProvider:
    available = True

    def __init__(self, *, timeout: bool = False) -> None:
        self.settings = SimpleNamespace(
            uzi_llm_request_timeout_seconds=480,
            uzi_llm_max_concurrency=2,
        )
        self.timeout = timeout
        self.calls = 0
        self.system_prompts: list[str] = []
        self.user_prompts: list[str] = []
        self.reasoning_efforts: list[str | None] = []

    def parse(self, **kwargs):
        self.calls += 1
        self.system_prompts.append(str(kwargs.get("system_prompt") or ""))
        self.user_prompts.append(str(kwargs.get("user_prompt") or ""))
        self.reasoning_efforts.append(kwargs.get("reasoning_effort"))
        if self.timeout:
            raise RuntimeError("llm_request_timeout: 480s")
        evidence_path = "raw.dimensions.0_basic.data.price"
        payload = {
            "agent_reviewed": True,
            "dim_commentary": {
                key: {
                    "text": f"{key} 基于当前 Lite 档位冻结证据完成核对，未使用任何模拟数据。",
                    "evidence_paths": [evidence_path],
                }
                for key in _LITE_DIMENSIONS
            },
            "panel_insights": "Lite 档位十位评委基于同一份冻结证据形成分歧，结论仅用于研究参考。",
            "panel_evidence_paths": ["panel.panel_consensus"],
            "narrative_override": {
                "core_conclusion": "基于当前冻结证据形成谨慎结论，真实风险和数据缺口必须继续保留。",
                "conclusion_evidence_paths": [evidence_path],
                "risks": [
                    {
                        "text": f"风险 {index} 仍需结合后续真实披露继续验证。",
                        "evidence_paths": [evidence_path],
                    }
                    for index in range(1, 4)
                ],
                "buy_zones": {
                    name: {
                        "price": 10.0,
                        "rationale": "仅使用冻结行情价格作为可审计计算基准。",
                        "basis_fields": [evidence_path],
                        "calculation": "冻结行情价格 10.0 乘以 1.0 得到 10.0。",
                    }
                    for name in ("value", "growth", "technical", "youzi")
                },
            },
            "data_gap_acknowledged": {},
        }
        schema = kwargs.get("schema")
        if schema is AgentDimensionPayload:
            requested_match = re.search(
                r"必须且只能是：([^；]+)；",
                str(kwargs.get("user_prompt") or ""),
            )
            requested_dimensions = (
                requested_match.group(1).split(",")
                if requested_match is not None
                else sorted(_LITE_DIMENSIONS)
            )
            return {
                "agent_reviewed": True,
                "dimensions": [
                    {
                        "dimension_id": key,
                        "commentary": {
                            "text": f"{key} 基于当前档位冻结证据完成核对，未使用任何模拟数据。",
                            "evidence_paths": [evidence_path],
                        },
                    }
                    for key in requested_dimensions
                ],
                "data_gaps": [],
            }
        if schema is AgentNarrativeCorePayload:
            if "Agent 工作流=full" in kwargs["system_prompt"]:
                payload["great_divide_override"] = {
                    "punchline": "冻结价格10支持不同判断，测试数据不能当作投资建议。",
                    **{side: [{"text": "仅根据冻结价格10审查分歧，不虚构其他事实。",
                               "evidence_paths": [evidence_path]} for _ in range(3)]
                       for side in ("bull_say_rounds", "bear_say_rounds")},
                }
            return {
                "panel_insights": payload["panel_insights"],
                "panel_evidence_paths": payload["panel_evidence_paths"],
                "great_divide_override": payload.get("great_divide_override"),
                "core_conclusion": payload["narrative_override"]["core_conclusion"],
                "conclusion_evidence_paths": payload["narrative_override"][
                    "conclusion_evidence_paths"
                ],
                "risks": payload["narrative_override"]["risks"],
            }
        if schema is AgentBuyZonePayload:
            prompt = str(kwargs.get("user_prompt") or "")
            zone_name = next(
                name
                for name in ("value", "growth", "technical", "youzi")
                if f" {name} 买入区间" in prompt
            )
            return {
                "zone": payload["narrative_override"]["buy_zones"][zone_name],
            }
        return payload


class _RepairingEvidenceProvider(LiteAgentProvider):
    def __init__(self) -> None:
        super().__init__()
        self.dimension_calls = 0

    def parse(self, **kwargs):
        result = super().parse(**kwargs)
        if kwargs.get("schema") is AgentDimensionPayload:
            self.dimension_calls += 1
            if self.dimension_calls == 1:
                result["dimensions"][0]["commentary"]["evidence_paths"] = [
                    "raw.dimensions.0_basic.data.price[0]"
                ]
        return result


class RepairingBuyZoneProvider(LiteAgentProvider):
    def __init__(self) -> None:
        super().__init__()
        self.youzi_calls = 0

    def parse(self, **kwargs):
        result = super().parse(**kwargs)
        if (
            kwargs.get("schema") is AgentBuyZonePayload
            and " youzi 买入区间" in str(kwargs.get("user_prompt") or "")
        ):
            self.youzi_calls += 1
            if self.youzi_calls == 1:
                result["zone"]["basis_fields"] = [
                    "raw.dimensions.1_financials.data.revenue_history[0]"
                ]
        return result


class _RepairingNarrativeProvider(LiteAgentProvider):
    def __init__(self) -> None:
        super().__init__()
        self.narrative_calls = 0

    def parse(self, **kwargs):
        result = super().parse(**kwargs)
        if kwargs.get("schema") is AgentNarrativeCorePayload:
            self.narrative_calls += 1
            if self.narrative_calls == 1:
                result["panel_evidence_paths"] = [
                    "panel.consensus_final"
                ]
        return result


class _ConcurrencyProvider(LiteAgentProvider):
    def __init__(self) -> None:
        super().__init__()
        self._active_lock = Lock()
        self.active = 0
        self.max_active = 0

    def parse(self, **kwargs):
        with self._active_lock:
            self.active += 1
            self.max_active = max(self.max_active, self.active)
        try:
            sleep(0.02)
            return super().parse(**kwargs)
        finally:
            with self._active_lock:
                self.active -= 1


class Uzi392AnalysisGateTests(unittest.TestCase):
    def test_mechanical_reviews_match_native_for_every_profile_even_with_pit_markers(self) -> None:
        _initialize_native_imports()
        raw = {"ticker": "600000", "market": "A", "dimensions": {
            "0_basic": {"data": {"industry": "半导体"}},
            "19_contests": {"data": {}, "_excluded_from_scoring": True},
            "12_capital_flow": {"data": {}, "error": "real_provider_failure"},
        }}
        agent = {"agent_reviewed": True, "dim_commentary": {}}
        panel = {"investors": [{"signal": "neutral", "score": 50}]}
        compatible = _self_review_compatible_raw(raw)
        ctx = {"ticker": "600000", "market": "A", "raw": compatible, "dims": compatible["dimensions"],
               "syn": {}, "panel": panel, "ag": agent}
        native = importlib.import_module("lib.self_review")
        for profile in ("lite", "medium", "deep"):
            with self.subTest(profile=profile):
                with _uzi_native_environment(profile=profile, school=None):
                    expected = [issue.to_dict() for check in native.CHECKS for issue in check(ctx)]
                actual = run_native_self_review(symbol="600000", profile=profile, school=None, raw=raw,
                    dimensions={}, panel=panel, synthesis={}, agent_analysis=agent, agent_validation_issues=[],
                    roleplay={"required": False}, qualitative_execution={"required": False}, computation_error=None,
                    historical_pit=True)
                self.assertEqual(actual["issues"], expected)

    def test_root_market_identity_overrides_suffix_only_feature_inference(self) -> None:
        aligned = _align_feature_identity(
            {"ticker": "688041", "market": "US", "code": "688041"},
            {"ticker": "688041", "full": "688041.SH", "market": "A", "code": "688041"},
        )

        self.assertEqual(aligned["ticker"], "688041.SH")
        self.assertEqual(aligned["market"], "A")

    def test_grounded_roleplay_recomputes_hollow_consensus_metadata(self) -> None:
        panel = {
            "ticker": "688041",
            "panel_consensus": 50.0,
            "consensus_valid": False,
            "hollow_verdicts": 1,
            "hollow_pct": 50.0,
            "hollow_ids": ["grounded"],
            "investors": [
                {
                    "investor_id": "grounded",
                    "group": "A",
                    "signal": "bearish",
                    "score": 0.0,
                    "pass": [],
                    "fail": [],
                },
                {
                    "investor_id": "rule_backed",
                    "group": "A",
                    "signal": "neutral",
                    "score": 50.0,
                    "pass": ["真实规则证据"],
                    "fail": [],
                },
            ],
        }
        profile_rows = [{"id": "grounded"}, {"id": "rule_backed"}]
        with patch(
            "domain_packs.finance_ashare.subagents.uzi_392_analysis.panel_for_profile",
            return_value=profile_rows,
        ):
            native = _profile_native_panel(panel, "deep")
            overridden = _panel_with_roleplay_overrides(
                panel,
                {
                    "grounded": {
                        "signal": "bearish",
                        "score": 0.0,
                        "headline": "PE 181.82 且规则证据不足",
                        "reasoning": "冻结特征中的估值和盈利规则均未通过，因此维持有证据的看空判断。",
                    }
                },
                profile="deep",
            )

        self.assertFalse(native["consensus_valid"])
        self.assertEqual(native["hollow_ids"], ["grounded"])
        self.assertTrue(overridden["consensus_valid"])
        self.assertEqual(overridden["hollow_verdicts"], 0)
        self.assertIsNone(overridden["consensus_warning"])

    def test_historical_pit_does_not_bypass_native_full_agent_evidence_gate(self) -> None:
        _initialize_native_imports()
        execution = {
            "required": True,
            "status": "evidence_preflight_failed",
            "agent_reviewed": False,
            "errors": [
                "3_macro:requires_two_cited_sources",
                "13_policy:requires_two_cited_sources",
            ],
        }
        kwargs = {
            "symbol": "600000",
            "profile": "deep",
            "school": None,
            "raw": {"ticker": "600000", "market": "A", "dimensions": {}},
            "dimensions": {},
            "panel": {"investors": [{"signal": "neutral", "score": 50}]},
            "synthesis": {},
            "agent_analysis": {"agent_reviewed": True, "dim_commentary": {}},
            "agent_validation_issues": [],
            "roleplay": {"required": True, "status": "completed", "agent_reviewed": True},
            "qualitative_execution": execution,
            "computation_error": None,
            "full_agent_workflow": True,
        }

        current = run_native_self_review(**kwargs, historical_pit=False)
        historical = run_native_self_review(**kwargs, historical_pit=True)
        current_issue = next(
            row for row in current["issues"]
            if row.get("dim") == "qualitative_deep_dive"
        )
        historical_issue = next(
            row for row in historical["issues"]
            if row.get("dim") == "qualitative_deep_dive"
        )
        self.assertEqual(current_issue["severity"], "critical")
        self.assertEqual(historical_issue, current_issue)
        self.assertTrue(
            _historical_pit_snapshot_rows([
                {"query_manifest": {"pit_mode": "historical_reconstruction"}}
            ])
        )
        # Removing a startup gate never removes the final native gate: both
        # zero citations and one citation plus an honest disclosure remain
        # incomplete after an actual Agent attempt.
        for reason in (
            "3_macro:no_grounded_citation_after_analysis",
            "3_macro:grounded_citations_below_two_after_analysis:1",
        ):
            with self.subTest(reason=reason):
                kwargs["qualitative_execution"] = {
                    "required": True, "status": "incomplete",
                    "agent_reviewed": False, "completed_group_count": 3,
                    "errors": [reason],
                }
                reviewed = run_native_self_review(**kwargs, historical_pit=True)
                self.assertFalse(reviewed["passed"])
                self.assertTrue(any(
                    row.get("dim") == "qualitative_deep_dive" and row.get("severity") == "critical"
                    for row in reviewed["issues"]
                ))

    def test_terminal_historical_gap_preserves_exact_native_score_and_weight(self) -> None:
        _initialize_native_imports()
        raw = {
            "ticker": "600000",
            "dimensions": {
                "1_financials": {
                    "data": {
                        "roe": 12,
                        "roe_history": [10, 11, 12],
                        "revenue_history": [100, 110],
                    }
                },
                "12_capital_flow": {
                    "data": {},
                    "error": "historical_reconstruction_no_proof",
                    "_excluded_from_scoring": True,
                    "_degradation": {
                        "reason_code": "historical_reconstruction_no_proof",
                        "message": "目标日没有可验证记录",
                    },
                },
            },
        }
        score_fns = importlib.import_module("lib.pipeline.score_fns")

        scored = _apply_scoring_exclusions(score_fns.score_dimensions(raw), raw)

        self.assertEqual(scored, score_fns.score_dimensions(raw))
        self.assertGreater(scored["dimensions"]["12_capital_flow"]["weight"], 0)

    def test_terminal_historical_gap_degrades_but_does_not_block_report(self) -> None:
        rows = [row for row in make_lite_snapshots() if row["snapshot_type"] != "lhb"]
        rows.append(
            {
                "snapshot_type": "lhb",
                "symbol": "600000",
                "quality_status": "data_gap",
                "facts": {"availability": "historically_unavailable"},
                "query_manifest": {
                    "degradation": {
                        "safe_for_report": True,
                        "excluded_from_scoring": True,
                        "reason_code": "historical_reconstruction_no_proof",
                        "message": "目标日没有可验证龙虎榜记录",
                    }
                },
            }
        )

        result = execute_native_analysis(
            rows,
            ["600000"],
            profile="lite",
            llm_provider=LiteAgentProvider(),
        )

        self.assertTrue(result["report_allowed"])
        self.assertEqual(result["quality_status"], "degraded")
        stock = result["results"][0]
        self.assertEqual(stock["quality_status"], "degraded")
        native = importlib.import_module("lib.pipeline.score_fns").score_dimensions(stock["raw"])
        self.assertEqual(stock["dimensions"]["dimensions"]["16_lhb"]["weight"], native["dimensions"]["16_lhb"]["weight"])
        disclosures = stock["synthesis"]["data_gaps"]["tasks"]
        self.assertTrue(
            any(
                row.get("dim") == "16_lhb"
                and row.get("status") == "historically_unavailable"
                for row in disclosures
            )
        )

    def test_independent_agent_stages_honor_configured_parallelism(self) -> None:
        provider = _ConcurrencyProvider()

        result = execute_native_analysis(
            make_lite_snapshots(),
            ["600000"],
            profile="lite",
            llm_provider=provider,
        )

        self.assertTrue(result["report_allowed"])
        self.assertEqual(provider.max_active, 2)

    def test_full_agent_workflow_expands_lite_to_all_dimensions_and_hard_gates(self) -> None:
        self.assertEqual(len(_workflow_dimension_keys("lite", full_agent_workflow=True)), 20)

        result = execute_native_analysis(
            make_lite_snapshots(),
            ["600000"],
            profile="lite",
            llm_provider=None,
            full_agent_workflow=True,
        )

        analysis = result["results"][0]
        self.assertEqual(result["agent_workflow_mode"], "full")
        self.assertFalse(result["report_allowed"])
        self.assertTrue(analysis["roleplay"]["required"])
        self.assertTrue(analysis["qualitative_execution"]["required"])
        self.assertEqual(len(analysis["self_review"]["enabled_dimensions"]), 7)
        self.assertEqual(len(analysis["self_review"]["agent_dimensions"]), 20)

    def test_nullable_moat_scores_are_normalized_only_for_deep_methods(self) -> None:
        raw = {"dimensions": {"14_moat": {"data": {"scores": None}}}}

        compatible = _deep_methods_compatible_raw(raw)

        self.assertIsNone(raw["dimensions"]["14_moat"]["data"]["scores"])
        self.assertEqual(
            compatible["dimensions"]["14_moat"]["data"]["scores"],
            {},
        )

    def test_profile_empty_check_includes_native_number_six_bonus_dimension(self) -> None:
        issues = _profile_empty_dimension_issues(
            {
                "dimensions": {
                    "6_research": {"data": {"reports": ["ok"]}},
                    "6_fund_holders": {"data": {}, "error": "provider failed"},
                }
            },
            enabled_dimension_keys={"6_research"},
        )

        self.assertEqual(len(issues), 1)
        self.assertEqual(issues[0]["dim"], "6_fund_holders")
        self.assertEqual(issues[0]["severity"], "warning")

    def test_profile_empty_check_does_not_treat_historical_marker_as_native_error(self) -> None:
        issues = _profile_empty_dimension_issues(
            {
                "dimensions": {
                    "19_contests": {
                        "data": {},
                        "_excluded_from_scoring": True,
                        "_degradation": {
                            "reason_code": "historical_reconstruction_no_proof"
                        },
                    }
                }
            },
            enabled_dimension_keys={"19_contests"},
        )

        self.assertEqual(len(issues), 1)
        self.assertEqual(issues[0]["severity"], "critical")
        self.assertNotIn("已排除评分", issues[0]["issue"])

    def test_lite_analysis_accepts_nullable_optional_moat_scores(self) -> None:
        rows = make_lite_snapshots()
        rows.append(
            {
                "snapshot_type": "moat",
                "symbol": "600000",
                "facts": {
                    "_uzi_raw_result": {
                        "data": {"scores": None},
                        "sources": [{"provider": "fixture"}],
                    }
                },
            }
        )

        result = execute_native_analysis(
            rows,
            ["600000"],
            profile="lite",
            llm_provider=LiteAgentProvider(),
        )

        analysis = result["results"][0]
        self.assertIsNone(
            analysis["raw"]["dimensions"]["14_moat"]["data"]["scores"]
        )
        self.assertNotIn("computation_error", analysis)
        self.assertTrue(result["report_allowed"])

    def test_multi_symbol_qualitative_rows_are_isolated(self) -> None:
        rows = [
            {
                "snapshot_type": "policy",
                "symbol": "600519",
                "facts": {"evidence": [{"url": "https://example.test/maotai"}]},
            },
            {
                "snapshot_type": "policy",
                "symbol": "000858.SZ",
                "facts": {"evidence": [{"url": "https://example.test/wuliangye"}]},
            },
            {
                "snapshot_type": "macro",
                "symbol": None,
                "facts": {"evidence": [{"url": "https://example.test/global"}]},
            },
        ]

        selected = _snapshot_rows_for_symbol(rows, "600519.SH")

        self.assertEqual(
            [row.get("symbol") for row in selected],
            ["600519", None],
        )
        self.assertNotIn("wuliangye", str(selected))

    def test_multi_symbol_analysis_keeps_success_when_a_peer_pipeline_fails(self) -> None:
        successful = {
            "symbol": "600519",
            "raw": {"ticker": "600519.SH", "dimensions": {}},
            "self_review": {
                "critical_count": 0,
                "warning_count": 0,
                "issues": [],
            },
            "report_allowed": True,
            "recovery_history": [],
        }
        with patch(
            "domain_packs.finance_ashare.subagents.uzi_392_analysis._execute_symbol",
            side_effect=[successful, RuntimeError("https://provider.test?q=1&token=secret")],
        ):
            result = execute_native_analysis(
                [],
                ["600519", "000858"],
                profile="lite",
                llm_provider=None,
            )

        self.assertEqual(len(result["results"]), 2)
        self.assertTrue(result["results"][0]["report_allowed"])
        self.assertFalse(result["results"][1]["report_allowed"])
        self.assertEqual(result["results"][1]["self_review"]["critical_count"], 1)
        self.assertNotIn("secret", str(result["results"][1]))
        self.assertEqual(result["quality_status"], "degraded")
        self.assertFalse(result["report_allowed"])
        schema = json.loads(
            (
                Path(__file__).resolve().parents[1]
                / "domain_packs/finance_ashare/artifact_schemas/uzi_native_analysis.json"
            ).read_text(encoding="utf-8")
        )
        Draft202012Validator(schema).validate(result)

    def test_multi_root_collection_failure_skips_native_analysis(self) -> None:
        snapshots = [{
            "snapshot_type": "capital_flow",
            "symbol": "000858",
            "facts": {
                "availability": "data_gap",
                "_uzi_symbol_route_failed": True,
            },
            "quality_status": "data_gap",
        }]
        with patch(
            "domain_packs.finance_ashare.subagents.uzi_392_analysis._execute_symbol",
        ) as execute_symbol:
            result = execute_native_analysis(
                snapshots,
                ["000858"],
                profile="lite",
                llm_provider=None,
            )

        execute_symbol.assert_not_called()
        failed = result["results"][0]
        self.assertFalse(failed["report_allowed"])
        self.assertEqual(failed["computation_error"], "RootCollectionError: analysis_unavailable")
        self.assertEqual(result["quality_status"], "quality_gate_blocked")

    def test_multi_symbol_recovery_history_is_scoped_and_not_duplicated(self) -> None:
        received: dict[str, list[dict]] = {}

        def execute_symbol(_rows, symbol, **kwargs):
            received[symbol] = list(kwargs["recovery_history"])
            return {
                "symbol": symbol,
                "raw": {"ticker": symbol, "dimensions": {}},
                "self_review": {"critical_count": 0, "warning_count": 0, "issues": []},
                "report_allowed": True,
                "recovery_history": [
                    *kwargs["recovery_history"],
                    {"stage": "self_review", "symbol": symbol, "status": "passed"},
                ],
            }

        source_history = [
            {"stage": "global", "status": "completed"},
            {"stage": "fetch", "symbol": "600519.SH", "status": "recovered"},
            {"stage": "fetch", "symbol": "000858.SZ", "status": "recovered"},
        ]
        with patch(
            "domain_packs.finance_ashare.subagents.uzi_392_analysis._execute_symbol",
            side_effect=execute_symbol,
        ):
            result = execute_native_analysis(
                [],
                ["600519", "000858"],
                profile="lite",
                llm_provider=None,
                recovery_history=source_history,
            )

        self.assertEqual(
            received["600519"],
            [{"stage": "fetch", "symbol": "600519.SH", "status": "recovered"}],
        )
        self.assertEqual(
            received["000858"],
            [{"stage": "fetch", "symbol": "000858.SZ", "status": "recovered"}],
        )
        self.assertEqual(
            sum(1 for row in result["recovery_history"] if row["stage"] == "global"),
            1,
        )
        self.assertEqual(len(result["recovery_history"]), 5)

    def test_self_review_view_normalizes_nullable_strings_and_dcf_key_only(self) -> None:
        raw = {
            "dimensions": {
                "0_basic": {"data": {"industry": None}},
                "7_industry": {
                    "data": {"cninfo_metrics": {"industry_name_match": None}}
                },
                "20_valuation_models": {
                    "data": {"dcf": {"intrinsic_per_share": 42.5}}
                },
            }
        }

        compatible = _self_review_compatible_raw(raw)

        self.assertIsNone(raw["dimensions"]["0_basic"]["data"]["industry"])
        self.assertEqual(compatible["dimensions"]["0_basic"]["data"]["industry"], "")
        self.assertEqual(
            compatible["dimensions"]["7_industry"]["data"]["cninfo_metrics"][
                "industry_name_match"
            ],
            "",
        )
        self.assertEqual(
            compatible["dimensions"]["20_valuation_models"]["data"]["dcf"][
                "intrinsic_value_per_share"
            ],
            42.5,
        )
        self.assertNotIn(
            "intrinsic_value_per_share",
            raw["dimensions"]["20_valuation_models"]["data"]["dcf"],
        )
        Uzi392FetcherRuntime(
            workspace_root=Path(__file__).resolve().parents[1] / "workspace"
        )
        self_review = importlib.import_module("lib.self_review")
        ctx = {
            "raw": compatible,
            "dims": compatible["dimensions"],
            "syn": {},
            "panel": {},
            "market": "A",
        }
        self.assertEqual(self_review.check_industry_mapping_sanity(ctx), [])
        self.assertEqual(self_review.check_metals_materials_populated(ctx), [])
        self.assertFalse(
            any(
                "DCF 内在价值" in issue.issue
                for issue in self_review.check_valuation_sanity(ctx)
            )
        )

    def test_unknown_dimension_evidence_retries_only_the_failed_stage(self) -> None:
        provider = _RepairingEvidenceProvider()

        result = execute_native_analysis(
            make_lite_snapshots(),
            ["600000"],
            profile="lite",
            llm_provider=provider,
        )

        self.assertTrue(result["report_allowed"])
        self.assertEqual(provider.dimension_calls, 3)
        self.assertTrue(
            any(
                "MECHANICAL_EVIDENCE_REPAIR=" in prompt
                for prompt in provider.user_prompts
            )
        )

    def test_unknown_buy_zone_evidence_retries_only_the_failed_stage(self) -> None:
        provider = RepairingBuyZoneProvider()
        progress: list[dict] = []

        result = execute_native_analysis(
            make_lite_snapshots(),
            ["600000"],
            profile="lite",
            llm_provider=provider,
            progress_callback=progress.append,
        )

        self.assertTrue(result["report_allowed"])
        self.assertEqual(provider.calls, 8)
        self.assertEqual(provider.youzi_calls, 2)
        self.assertEqual(
            sum(
                row.get("stage") == "buy_zone_youzi_repair"
                for row in progress
            ),
            1,
        )

    def test_unknown_narrative_evidence_retries_only_narrative_stage(self) -> None:
        provider = _RepairingNarrativeProvider()
        progress: list[dict] = []

        result = execute_native_analysis(
            make_lite_snapshots(),
            ["600000"],
            profile="lite",
            llm_provider=provider,
            progress_callback=progress.append,
        )

        self.assertTrue(result["report_allowed"])
        self.assertEqual(provider.calls, 8)
        self.assertEqual(provider.narrative_calls, 2)
        self.assertEqual(
            sum(
                row.get("stage") == "narrative_core_repair"
                for row in progress
            ),
            1,
        )
        self.assertTrue(
            any(
                "MECHANICAL_EVIDENCE_REPAIR=" in prompt
                for prompt in provider.user_prompts
            )
        )

    def test_validated_agent_stages_resume_from_persistent_cache(self) -> None:
        snapshots = make_lite_snapshots()
        # The complete prompt now includes native random signature copy.
        # Fix that input for an identical-input cache regression.
        with TemporaryDirectory() as temporary, patch("random.choice", side_effect=lambda choices: choices[0]):
            first_provider = LiteAgentProvider()
            first_provider.settings.workspace_root = Path(temporary)
            first = execute_native_analysis(
                snapshots,
                ["600000"],
                profile="lite",
                llm_provider=first_provider,
            )
            second_provider = LiteAgentProvider()
            second_provider.settings.workspace_root = Path(temporary)
            second = execute_native_analysis(
                snapshots,
                ["600000"],
                profile="lite",
                llm_provider=second_provider,
            )

        self.assertTrue(first["report_allowed"])
        self.assertTrue(second["report_allowed"])
        self.assertGreater(first_provider.calls, 0)
        self.assertEqual(second_provider.calls, 0)

    def test_lite_profile_drives_native_panel_agent_schema_and_self_review(self) -> None:
        provider = LiteAgentProvider()
        progress: list[dict] = []

        with patch.dict(os.environ, {"UZI_DEPTH": "medium", "UZI_LITE": "0"}):
            result = execute_native_analysis(
                make_lite_snapshots(),
                ["600000"],
                profile="lite",
                llm_provider=provider,
                progress_callback=progress.append,
            )

        analysis = result["results"][0]
        missing_dimensions = {
            str(issue.get("dim") or "")
            for issue in analysis["self_review"]["issues"]
            if "完全缺失" in str(issue.get("issue") or "")
        }
        self.assertEqual(missing_dimensions, set())
        self.assertEqual(len(analysis["panel"]["investors"]), 66)
        self.assertEqual(
            set(analysis["agent_analysis"]["dim_commentary"]),
            _LITE_DIMENSIONS,
        )
        self.assertEqual(analysis["self_review"]["profile"], "lite")
        self.assertEqual(
            set(analysis["self_review"]["enabled_dimensions"]),
            _LITE_DIMENSIONS,
        )
        self.assertTrue(
            all(
                str(task.get("dim") or "") in _LITE_DIMENSIONS
                for task in analysis["recovery_tasks"]
            )
        )
        self.assertEqual(
            set(analysis["integrity"]["profile_enabled_dimensions"]),
            _LITE_DIMENSIONS,
        )
        self.assertNotIn("great_divide_override", analysis["agent_analysis"])
        self.assertEqual(provider.calls, 7)
        self.assertEqual(provider.reasoning_efforts, ["low"] * 7)
        self.assertNotIn('"panel":', provider.system_prompts[0])
        self.assertIn(
            "cited_real_evidence_values_by_original_path",
            provider.system_prompts[-5],
        )
        self.assertIn(
            "ALLOWED_NUMERIC_BASIS_VALUES",
            provider.system_prompts[-4],
        )
        self.assertIn(
            "raw.dimensions.1_financials.",
            provider.system_prompts[-4],
        )
        self.assertNotIn(
            "raw.dimensions.16_lhb.",
            provider.system_prompts[-4],
        )
        self.assertIn(
            "raw.dimensions.16_lhb.",
            provider.system_prompts[-2],
        )
        self.assertNotIn(
            "raw.dimensions.1_financials.",
            provider.system_prompts[-2],
        )
        # All 66 actual rule messages / persona rationales are now required
        # input. The former 100k cap excluded them; do not drop methodology
        # merely to preserve that incomplete-prompt size expectation.
        self.assertLess(max(map(len, provider.system_prompts)), 125_000)
        self.assertTrue(any(row.get("stage") == "dimensions_1_5" for row in progress))
        self.assertTrue(any(row.get("stage") == "self_review" for row in progress))
        self.assertTrue(all(0 <= int(row.get("progress_percent") or 0) <= 100 for row in progress))

    def test_school_lock_applies_to_native_panel_synthesis_and_agent_prompt(self) -> None:
        provider = LiteAgentProvider()

        result = execute_native_analysis(
            make_lite_snapshots(),
            ["600000"],
            profile="lite",
            school="A",
            llm_provider=provider,
        )

        analysis = result["results"][0]
        self.assertEqual(result["school"], "A")
        self.assertEqual(analysis["synthesis"]["school_lock"], {"group": "A", "label": "价值派"})
        self.assertTrue(all(
            row.get("signal") == "skip"
            for row in analysis["panel"]["investors"]
            if row.get("group") != "A"
        ))
        self.assertTrue(all("UZI_SCHOOL=A" in prompt for prompt in provider.system_prompts))

    def test_native_panel_obeys_all_profile_seat_counts(self) -> None:
        for profile, expected in (("lite", 66), ("medium", 66), ("deep", 66)):
            with self.subTest(profile=profile):
                result = execute_native_analysis(
                    make_lite_snapshots(),
                    ["600000"],
                    profile=profile,
                    llm_provider=None,
                )
                panel = result["results"][0]["panel"]
                self.assertEqual(len(panel["investors"]), expected)
                short_total = panel["short_consensus"]["total"]
                self.assertEqual(short_total, 2)
                self.assertEqual(
                    sum(panel["signal_distribution"].values()) + short_total,
                    expected,
                )
                self.assertEqual(
                    sum(panel["vote_distribution"].values()) + short_total,
                    expected,
                )

    def test_lite_transport_timeout_is_a_native_warning_without_content_retry(self) -> None:
        provider = LiteAgentProvider(timeout=True)

        result = execute_native_analysis(
            make_lite_snapshots(),
            ["600000"],
            profile="lite",
            llm_provider=provider,
        )

        analysis = result["results"][0]
        self.assertGreaterEqual(provider.calls, 1)
        self.assertLessEqual(
            provider.calls,
            provider.settings.uzi_llm_max_concurrency,
        )
        self.assertEqual(len(analysis["recovery_history"]), 1)
        self.assertEqual(analysis["recovery_history"][0]["status"], "passed")
        self.assertTrue(result["report_allowed"])
        timeout_issues = [
            issue
            for issue in analysis["self_review"]["issues"]
            if issue.get("evidence") == "llm_transport_timeout"
        ]
        self.assertEqual(len(timeout_issues), 1)
        self.assertEqual(timeout_issues[0]["severity"], "warning")

    def test_medium_prerequisite_timeout_stops_new_model_waves_and_recovery(self) -> None:
        provider = LiteAgentProvider(timeout=True)

        result = execute_native_analysis(
            make_lite_snapshots(),
            ["600000"],
            profile="medium",
            llm_provider=provider,
        )

        analysis = result["results"][0]
        # Three independent qualitative groups may attempt the fixed input;
        # an exhausted request never starts narrative/dimension requests or a
        # second analysis cycle. Concurrency is not a total-call count.
        self.assertEqual(provider.calls, 3)
        self.assertTrue(all(prompt.startswith("负责分组：") for prompt in provider.user_prompts))
        self.assertFalse(result["report_allowed"])
        self.assertEqual(len(analysis["recovery_history"]), 1)
        self.assertEqual(
            analysis["recovery_history"][0]["exhausted_reason"],
            "no_remaining_agent_recovery_action",
        )

    def test_qualitative_repair_precedes_first_agent_analysis(self) -> None:
        provider = LiteAgentProvider()
        qualitative_gap = {
            "qualitative_agent_execution": {
                "required": True,
                "status": "incomplete",
                "agent_reviewed": False,
                "errors": [
                    "B · Industry-Events:ValueError:qualitative evidence URL not in frozen bundle"
                ],
            },
            "qualitative_deep_dive": {},
        }
        qualitative_complete = {
            "qualitative_agent_execution": {
                "required": True,
                "status": "completed",
                "agent_reviewed": True,
            },
            "qualitative_deep_dive": {},
        }
        qualitative_critical = {
            "severity": "critical",
            "category": "agent-os-boundary",
            "dim": "qualitative_deep_dive",
            "issue": "六维定性研究未满足 UZI 证据门",
            "evidence": "status=incomplete",
            "suggested_fix": "完成三组分析后重算",
        }
        reviews = [
            {
                "issues": [qualitative_critical],
                "critical_count": 1,
                "warning_count": 0,
                "info_count": 0,
            },
            {
                "issues": [],
                "critical_count": 0,
                "warning_count": 0,
                "info_count": 0,
            },
        ]

        with (
            patch(
                "domain_packs.finance_ashare.subagents.uzi_392_analysis.apply_qualitative_deep_dive",
                side_effect=[qualitative_gap, qualitative_complete],
            ) as qualitative_mock,
            patch(
                "domain_packs.finance_ashare.subagents.uzi_392_analysis.run_native_self_review",
                side_effect=reviews,
            ),
            patch(
                "domain_packs.finance_ashare.subagents.uzi_392_analysis._validate_agent_analysis",
                return_value=[],
            ),
        ):
            result = execute_native_analysis(
                make_lite_snapshots(),
                ["600000"],
                profile="medium",
                llm_provider=provider,
            )

        self.assertEqual(provider.calls, 9)
        self.assertEqual(qualitative_mock.call_count, 2)
        self.assertEqual(
            qualitative_mock.call_args_list[1].kwargs["repair_feedback"],
            ["B · Industry-Events:ValueError:qualitative evidence URL not in frozen bundle"],
        )
        history = result["results"][0]["recovery_history"]
        self.assertFalse(history[0]["reused_agent_analysis"])
        self.assertFalse(history[1]["reused_agent_analysis"])
        self.assertTrue(result["report_allowed"])

    def test_content_repair_continues_when_the_exact_critical_changes(self) -> None:
        def critical(issue: str) -> dict[str, object]:
            return {
                "severity": "critical",
                "category": "agent-os-boundary",
                "dim": "agent_analysis",
                "issue": issue,
                "evidence": "agent_content_invalid",
                "suggested_fix": "按自审问题修正结构化 Agent 分析后重算",
            }

        reviews = [
            {"issues": [critical("unknown evidence path A")], "critical_count": 1, "warning_count": 0, "info_count": 0},
            {"issues": [critical("unknown evidence path B")], "critical_count": 1, "warning_count": 0, "info_count": 0},
            {"issues": [], "critical_count": 0, "warning_count": 0, "info_count": 0},
        ]
        with (
            patch(
                "domain_packs.finance_ashare.subagents.uzi_392_analysis._generate_agent_analysis",
                return_value=None,
            ) as generate_mock,
            patch(
                "domain_packs.finance_ashare.subagents.uzi_392_analysis.run_native_self_review",
                side_effect=reviews,
            ),
        ):
            result = execute_native_analysis(
                make_lite_snapshots(),
                ["600000"],
                profile="lite",
                llm_provider=LiteAgentProvider(),
            )

        self.assertEqual(generate_mock.call_count, 3)
        self.assertEqual(len(result["results"][0]["recovery_history"]), 3)
        self.assertTrue(result["report_allowed"])

    def test_enabled_empty_dimension_remains_a_non_bypassable_critical(self) -> None:
        rows = make_lite_snapshots()
        governance = next(
            row for row in rows if row.get("snapshot_type") == "governance"
        )
        governance["facts"]["_uzi_raw_result"]["data"] = {}

        with patch.dict(os.environ, {"UZI_DEPTH": "deep", "UZI_SKIP_REVIEW": "1"}):
            result = execute_native_analysis(
                rows,
                ["600000"],
                profile="lite",
                llm_provider=LiteAgentProvider(),
            )

        issues = result["results"][0]["self_review"]["issues"]
        governance_issues = [
            issue
            for issue in issues
            if issue.get("dim") == "11_governance"
            and issue.get("severity") == "critical"
        ]
        self.assertTrue(governance_issues)
        self.assertFalse(result["report_allowed"])

    def test_recovery_stops_when_only_critical_evidence_text_changes(self) -> None:
        provider = LiteAgentProvider()

        def critical(evidence: str) -> dict:
            return {
                "severity": "critical",
                "category": "panel",
                "dim": "panel",
                "issue": "共识分包含无证据空判",
                "evidence": evidence,
                "suggested_fix": "补齐证据后重算",
            }

        reviews = [
            {"issues": [critical("hollow_pct=35%")], "critical_count": 1, "warning_count": 0, "info_count": 0},
            {"issues": [critical("hollow_pct=36%")], "critical_count": 1, "warning_count": 0, "info_count": 0},
        ]
        with (
            patch(
                "domain_packs.finance_ashare.subagents.uzi_392_analysis._generate_agent_analysis",
                return_value=None,
            ) as generate_mock,
            patch(
                "domain_packs.finance_ashare.subagents.uzi_392_analysis.run_native_self_review",
                side_effect=reviews,
            ),
        ):
            result = execute_native_analysis(
                make_lite_snapshots(),
                ["600000"],
                profile="lite",
                llm_provider=provider,
            )

        history = result["results"][0]["recovery_history"]
        self.assertEqual(generate_mock.call_count, 2)
        self.assertEqual(len(history), 2)
        self.assertEqual(
            history[-1]["exhausted_reason"],
            "unchanged_recovery_state_after_recompute",
        )
        self.assertEqual(
            history[-1]["critical_issues"][0]["evidence"],
            "hollow_pct=36%",
        )

    def test_missing_agent_stage_stops_at_critical_gate_without_report_permission(self) -> None:
        result = execute_native_analysis(
            make_native_snapshots(),
            ["600000"],
            profile="lite",
            llm_provider=None,
        )

        self.assertGreater(result["critical_count"], 0)
        self.assertFalse(result["report_allowed"])
        self.assertEqual(result["quality_status"], "quality_gate_blocked")
        self.assertEqual(
            result["recovery_history"][-1]["exhausted_reason"],
            "no_remaining_agent_recovery_action",
        )

    def test_environment_cannot_bypass_native_self_review(self) -> None:
        with patch.dict(os.environ, {"UZI_SKIP_REVIEW": "1"}):
            result = execute_native_analysis(
                make_native_snapshots(),
                ["600000"],
                profile="lite",
                llm_provider=None,
            )

        self.assertGreater(result["critical_count"], 0)
        self.assertFalse(result["report_allowed"])
        self.assertEqual(result["quality_status"], "quality_gate_blocked")

    def test_profile_is_an_explicit_user_choice(self) -> None:
        for profile in ("", "mid", "automatic"):
            with (
                self.subTest(profile=profile),
                self.assertRaisesRegex(ValueError, "research_profile is required"),
            ):
                execute_native_analysis(
                    make_native_snapshots(),
                    ["600000"],
                    profile=profile,
                    llm_provider=None,
                )

    def test_plain_and_exchange_suffixed_symbols_are_analyzed_once(self) -> None:
        rows = make_native_snapshots()
        rows[0]["symbol"] = "600000.SH"

        result = execute_native_analysis(
            rows,
            ["600000.SH", "600000"],
            profile="lite",
            llm_provider=None,
        )

        self.assertEqual(len(result["results"]), 1)
        self.assertEqual(result["results"][0]["raw"]["ticker"], "600000.SH")

    def test_agent_error_detail_is_preserved_without_credentials(self) -> None:
        detail = _safe_error_detail(
            RuntimeError("llm_request_timeout: 25s token=super-secret")
        )

        self.assertIn("llm_request_timeout: 25s", detail)
        self.assertNotIn("super-secret", detail)
        self.assertIn("<redacted>", detail)

    def test_model_dot_index_paths_are_canonicalized_before_grounding(self) -> None:
        self.assertEqual(
            _canonical_evidence_path(
                "raw.dimensions.1_financials.data.revenue_history.5"
            ),
            "raw.dimensions.1_financials.data.revenue_history[5]",
        )
        self.assertEqual(
            _canonical_evidence_path("recovery_tasks.0.suggested_actions.2"),
            "recovery_tasks[0].suggested_actions[2]",
        )
        self.assertEqual(
            _canonical_evidence_path("0_basic.data.price"),
            "raw.dimensions.0_basic.data.price",
        )
        self.assertEqual(
            _canonical_evidence_path("dimensions.10_valuation.data.pe"),
            "raw.dimensions.10_valuation.data.pe",
        )
        self.assertEqual(
            _canonical_evidence_path(
                "raw.dimensions.10_valuation_models.data.dcf.intrinsic_per_share"
            ),
            "raw.dimensions.20_valuation_models.data.dcf.intrinsic_per_share",
        )
        self.assertEqual(
            _canonical_evidence_path("20_valuation_models.data.dcf.safety_margin_pct"),
            "raw.dimensions.20_valuation_models.data.dcf.safety_margin_pct",
        )
        self.assertEqual(
            _canonical_evidence_path("2_kline.data.indicators.ma_align"),
            "raw.dimensions.2_kline.data.ma_align",
        )

    def test_real_container_evidence_paths_expand_to_frozen_leaf_paths(self) -> None:
        payload = AgentAnalysisPayload.model_validate(
            LiteAgentProvider().parse()
        )
        payload.dim_commentary["0_basic"].evidence_paths = [
            "raw.dimensions.0_basic.data.history"
        ]

        _normalize_payload_paths(
            payload,
            allowed_paths={
                "raw.dimensions.0_basic.data.history[0].date",
                "raw.dimensions.0_basic.data.history[0].value",
                "raw.dimensions.0_basic.data.price",
            },
        )

        self.assertEqual(
            payload.dim_commentary["0_basic"].evidence_paths,
            [
                "raw.dimensions.0_basic.data.history[0].date",
                "raw.dimensions.0_basic.data.history[0].value",
            ],
        )

    def test_multiple_paths_in_one_model_element_are_split_only_when_grounded(self) -> None:
        allowed = {
            "raw.dimensions.0_basic.data.market_overview.latest_bar.close",
            "raw.dimensions.0_basic.data.market_overview.valuation.pe",
        }

        normalized = _normalize_evidence_paths(
            [
                "raw.dimensions.0_basic.data.market_overview.latest_bar、"
                "raw.dimensions.0_basic.data.market_overview.valuation"
            ],
            allowed_paths=allowed,
        )

        self.assertEqual(normalized, sorted(allowed))

    def test_expanded_evidence_paths_respect_the_destination_contract_limit(self) -> None:
        allowed = {
            f"panel.school_scores.group_{index}.consensus"
            for index in range(12)
        }

        normalized = _normalize_evidence_paths(
            ["panel.school_scores"],
            allowed_paths=allowed,
            max_items=10,
        )

        self.assertEqual(normalized, sorted(allowed)[:10])

    def test_explanatory_suffix_after_exact_leaf_path_is_removed(self) -> None:
        payload = AgentAnalysisPayload.model_validate(
            LiteAgentProvider().parse()
        )
        payload.panel_evidence_paths = [
            "panel.signal_distribution.bearish characteristic path unavailable; corrected below"
        ]

        _normalize_payload_paths(
            payload,
            allowed_paths={
                "panel.signal_distribution.bearish",
                "raw.dimensions.0_basic.data.price",
            },
        )

        self.assertEqual(
            payload.panel_evidence_paths,
            ["panel.signal_distribution.bearish"],
        )

    def test_non_path_suffix_after_exact_leaf_path_is_removed(self) -> None:
        normalized = _normalize_evidence_paths(
            ["panel.school_scores.C.verdictลง"],
            allowed_paths={"panel.school_scores.C.verdict"},
        )

        self.assertEqual(normalized, ["panel.school_scores.C.verdict"])

    def test_unknown_child_path_is_not_silently_rewritten(self) -> None:
        payload = AgentAnalysisPayload.model_validate(
            LiteAgentProvider().parse()
        )
        payload.panel_evidence_paths = [
            "panel.signal_distribution.bearish.unavailable"
        ]

        _normalize_payload_paths(
            payload,
            allowed_paths={"panel.signal_distribution.bearish"},
        )

        self.assertEqual(
            payload.panel_evidence_paths,
            ["panel.signal_distribution.bearish.unavailable"],
        )

    def test_portfolio_stock_concurrency_runs_in_parallel_and_preserves_order(self) -> None:
        from threading import Barrier
        from time import sleep
        from unittest.mock import patch

        from domain_packs.finance_ashare.subagents.uzi_392_analysis import (
            execute_native_analysis,
        )

        provider = LiteAgentProvider()
        provider.settings = SimpleNamespace(
            uzi_llm_max_concurrency=4,
            uzi_portfolio_stock_concurrency=3,
        )
        barrier = Barrier(3, timeout=2.0)

        def fake_execute_symbol(_rows, symbol, **_kwargs):
            barrier.wait()
            if symbol == "000858":
                sleep(0.03)
            return {
                "symbol": symbol,
                "report_allowed": True,
                "quality_status": "available",
                "self_review": {"critical_count": 0, "warning_count": 0},
                "recovery_history": [],
            }

        with patch(
            "domain_packs.finance_ashare.subagents.uzi_392_analysis._execute_symbol",
            side_effect=fake_execute_symbol,
        ):
            content = execute_native_analysis(
                [],
                ["600519", "000858", "600809"],
                profile="lite",
                llm_provider=provider,
            )

        self.assertEqual(
            [row["symbol"] for row in content["results"]],
            ["600519", "000858", "600809"],
        )

    def test_main_agent_compact_synthesis_facts_retains_all_portfolio_results(self) -> None:
        from research_system.runtime.core.main_agent import MainAgent

        results = [
            {
                "symbol": f"68800{idx}.SH",
                "report_allowed": idx < 3,
                "quality_status": "available" if idx < 3 else "quality_gate_blocked",
                "raw": {"ticker": f"68800{idx}.SH", "dimensions": {"0_basic": {"data": {"name": f"标的{idx}", "industry": "半导体设备"}}}, "huge_blob": "x" * 20_000},
                "synthesis": {"name": f"标的{idx}", "overall_score": 60.0 + idx, "verdict_label": "观望偏多"},
                "self_review": {"critical_count": 0 if idx < 3 else 1},
            }
            for idx in range(10)
        ]
        compacted = MainAgent._compact_synthesis_facts(
            {
                "delivery_type": "uzi_portfolio_3_9_4",
                "evidence": [{"id": i, "title": f"ev-{i}", "huge": "z" * 4000} for i in range(40)],
                "assessment": {
                    "summary": "s",
                    "status": "completed",
                    "factors": [{"title": f"fac-{i}", "payload": "p" * 4000} for i in range(25)],
                    "failed": [{"ticker": f"30000{i}.SZ", "reason": "gap", "trace": "t" * 4000} for i in range(10)],
                },
            },
            [
                {"artifact_type": "stock_snapshot_bundle", "content": {"huge": "y" * 50_000}},
                {"artifact_id": "a1", "artifact_type": "uzi_native_analysis", "content": {"results": results, "report_allowed": False}},
            ],
        )
        self.assertEqual(len(compacted["portfolio_constituent_results"]), 10)
        native_rows = compacted["active_board_artifacts"][0]["content"]["results"]
        self.assertEqual(len(native_rows), 10)
        self.assertEqual(sum(1 for r in native_rows if r["report_allowed"]), 3)
        self.assertEqual(native_rows[0]["industry"], "半导体设备")
        self.assertEqual(len(compacted["report"]["evidence"]), 13)
        self.assertLess(len(json.dumps(compacted, ensure_ascii=False)), 20_000)

    def test_artifact_board_and_agent_os_report_artifacts_skip_heavy_snapshots(self) -> None:
        from research_system.runtime.agent_os import AgentOS
        from research_system.runtime.core.artifact_board import ArtifactBoard
        from research_system.runtime.platform.settings import Settings
        from research_system.schemas.artifacts import ArtifactProducer, ArtifactRecord

        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            run_id = "01M9TESTREPORTFAST00000000"
            board_path = root / "runs" / run_id / "artifact_board.jsonl"
            board = ArtifactBoard(board_path)
            prod = ArtifactProducer(executor="test", capability="test", domain_id="finance_ashare")
            board.add_many([
                ArtifactRecord(artifact_id="a1", artifact_type="snapshot", run_id=run_id, thread_id="t1", request_id="r1", producer=prod, content={"big": "x" * 20000}),
                ArtifactRecord(
                    artifact_id="a2",
                    artifact_type="stock_snapshot_bundle",
                    run_id=run_id,
                    thread_id="t1",
                    request_id="r1",
                    producer=prod,
                    content={
                        "snapshots": [{"big": "y" * 80000}],
                        "collection": {"data_source_mode": "bundle_only", "as_of_date": "2026-11-29"},
                    },
                ),
                ArtifactRecord(
                    artifact_id="a3",
                    artifact_type="uzi_native_analysis",
                    run_id=run_id,
                    thread_id="t1",
                    request_id="r1",
                    producer=prod,
                    content={"results": [{"symbol": "688072.SH", "raw": {"dimensions": {"0_basic": {"data": {"industry": "半导体设备"}}}}}]},
                ),
                ArtifactRecord(artifact_id="a4", artifact_type="research_report", run_id=run_id, thread_id="t1", request_id="r1", producer=prod, content={"report_allowed": True}),
            ])
            bundle_hdr = board.read_bundle_collection_header(thread_id=None)
            self.assertIsNotNone(bundle_hdr)
            self.assertEqual(bundle_hdr["content"]["collection"]["as_of_date"], "2026-11-29")
            repo_settings = Settings.from_env(repo_root=Path(__file__).resolve().parents[1]).model_copy(
                update={"workspace_root": root, "runs_root": root / "runs", "reports_root": root / "reports", "memory_root": root / "memory"}
            )
            os_inst = AgentOS(repo_settings)
            rows = os_inst.report_artifacts(run_id)
            types = {row["artifact_type"]: row for row in rows}
            self.assertNotIn("snapshot", types)
            self.assertEqual(types["stock_snapshot_bundle"]["content"]["collection"]["data_source_mode"], "bundle_only")
            self.assertEqual(
                types["uzi_native_analysis"]["content"]["results"][0]["raw"]["dimensions"]["0_basic"]["data"]["industry"],
                "半导体设备",
            )


if __name__ == "__main__":
    unittest.main()
