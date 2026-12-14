from __future__ import annotations

import json
import logging
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from domain_packs.finance_ashare.subagents import uzi_qualitative_deep_dive as qdd


def test_qualitative_cache_key_unchanged_and_telemetry_emits_hit_and_miss(tmp_path, caplog):
    settings = SimpleNamespace(
        workspace_root=tmp_path,
        provider_name="deepseek",
        default_model="deepseek-reasoner",
        codex_reasoning_effort="medium",
    )
    provider = SimpleNamespace(settings=settings, available=True)

    # Verify _qualitative_stage_cache_path produces exact expected sha256 identity
    sys_prompt = "sys"
    user_prompt = "usr"
    path = qdd._qualitative_stage_cache_path(
        provider,
        group_label="A · Macro-Policy",
        system_prompt=sys_prompt,
        user_prompt=user_prompt,
    )
    expected_identity = {
        "schema_version": qdd._QUALITATIVE_STAGE_CACHE_SCHEMA_VERSION,
        "uzi_source_commit": qdd.LATEST_UZI_SOURCE_COMMIT,
        "group_label": "A · Macro-Policy",
        "model_provider": "deepseek",
        "model": "deepseek-reasoner",
        "reasoning_effort": "medium",
        "system_prompt": sys_prompt,
        "user_prompt": user_prompt,
    }
    expected_digest = sha256(
        json.dumps(
            expected_identity,
            ensure_ascii=False,
            separators=(",", ":"),
            sort_keys=True,
        ).encode("utf-8")
    ).hexdigest()
    assert path == Path(tmp_path) / "cache" / "uzi_qualitative_stages" / f"{expected_digest}.json"

    url = "https://www.cninfo.com.cn/finalpage/2026-11-01/123.pdf"
    snapshot_rows = [
        {
            "dimension_id": dim,
            "snapshot_id": f"snap-{dim}",
            "symbol": "688012.SH",
            "snapshot_date": "2026-11-09",
            "facts": {"availability": "available", "summary": f"data-{dim}"},
            "source_refs": [
                {
                    "id": f"ev-{dim}",
                    "type": "market_data_evidence",
                    "source_kind": "research_document",
                    "url": url,
                    "title": f"{dim} 公告",
                    "observed_at": "2026-11-09T00:00:00+00:00",
                    "published_at": "2026-11-01T00:00:00+00:00",
                    "content": f"{dim} 已核实披露事实一与披露事实二。",
                    "content_hash": f"hash-{dim}",
                    "content_ref": f"archive/{dim}",
                    "evidence_mode": "public_archive_reconstruction",
                }
            ],
            "query_manifest": {"pit_safe": True, "requested_as_of_date": "2026-11-09"},
        }
        for dim in ("0_basic", "3_macro", "13_policy", "7_industry", "15_events", "8_materials", "9_futures")
    ]
    deep_analysis = {
        "symbol": "688012.SH",
        "as_of_date": "2026-11-09",
        "dimensions": {},
    }

    def _fake_eval(provider_arg, *, group_label, dimensions, **kwargs):
        return qdd.QualitativeGroupResult.model_validate(
            {
                "agent_reviewed": True,
                "group_label": group_label,
                "dimensions": [
                    {
                        "dimension_id": dim,
                        "evidence": [
                            {
                                "source": "official",
                                "evidence_id": f"ev-{dim}",
                                "url": url,
                                "retrieved_at": "2026-11-09",
                                "finding": f"{dim} 已核实披露事实一。",
                            },
                            {
                                "source": "official",
                                "evidence_id": f"ev-{dim}",
                                "url": url,
                                "retrieved_at": "2026-11-09",
                                "finding": f"{dim} 已核实披露事实二。",
                            },
                        ],
                        "associations": [],
                        "conclusion": "依据冻结输入完成六维合规研究。",
                    }
                    for dim in dimensions
                ],
            }
        )

    caplog.set_level(logging.INFO, logger=qdd._LOGGER.name)
    with patch.object(qdd, "_evaluate_group", side_effect=_fake_eval):
        # 1st call: cold cache -> cache_hit=False for all 3 groups
        qdd.apply_qualitative_deep_dive(
            deep_analysis,
            snapshot_rows=snapshot_rows,
            llm_provider=provider,
        )
        miss_events = [
            json.loads(rec.message.split("UZI_QUALITATIVE_CACHE_TELEMETRY ", 1)[1])
            for rec in caplog.records
            if "UZI_QUALITATIVE_CACHE_TELEMETRY " in rec.message
        ]
        assert len(miss_events) == 3
        assert all(ev["cache_hit"] is False for ev in miss_events)
        for ev in miss_events:
            assert ev["symbol"] == "688012.SH"
            assert ev["as_of_date"] == "2026-11-09"
            assert ev["full_prompt_hash"]
            assert ev["system_prompt_hash"]
            assert ev["user_prompt_hash"]
            assert ev["company_context_hash"]
            assert set(ev["dim_hashes"].keys()) == {
                "3_macro",
                "13_policy",
                "7_industry",
                "15_events",
                "8_materials",
                "9_futures",
            }

        caplog.clear()
        # 2nd call: warm cache -> cache_hit=True for all 3 groups
        qdd.apply_qualitative_deep_dive(
            deep_analysis,
            snapshot_rows=snapshot_rows,
            llm_provider=provider,
        )
        hit_events = [
            json.loads(rec.message.split("UZI_QUALITATIVE_CACHE_TELEMETRY ", 1)[1])
            for rec in caplog.records
            if "UZI_QUALITATIVE_CACHE_TELEMETRY " in rec.message
        ]
        assert len(hit_events) == 3
        assert all(ev["cache_hit"] is True for ev in hit_events)
        assert [ev["full_prompt_hash"] for ev in hit_events] == [
            ev["full_prompt_hash"] for ev in miss_events
        ]
