from datetime import date
from hashlib import sha256
from unittest.mock import Mock, patch

import pytest

from domain_packs.finance_ashare.fund_master import FundSecurityMaster
from domain_packs.finance_ashare.skills.fund_snapshot.skill import FundSnapshotSkill


def _reports(code: str) -> list[dict[str, str]]:
    return [
        {
            "公告标题": "2025年第一季度报告",
            "公告日期": "2025-04-21",
            "报告ID": code + "old",
        },
        {
            "公告标题": "2025年第二季度报告",
            "公告日期": "2025-07-16",
            "报告ID": code + "new",
        },
        {
            "公告标题": "2025年第二季度报告",
            "公告日期": "2025-07-22",
            "报告ID": code + "later",
        },
    ]


def _rows(code: str, year: str) -> list[dict[str, object]]:
    return [
        {
            "季度": year + "年2季度",
            "股票代码": str(600000 + i),
            "股票名称": f"样本{i}",
            "占净值比例": 10.0 - i * 0.5,
        }
        for i in range(10)
    ]


def test_latest_disclosure_download_failure_is_retryable_and_does_not_use_older_pdf() -> (
    None
):
    pdf = Mock(side_effect=OSError("interrupted"))
    skill = FundSnapshotSkill(
        holdings_loader=_rows, announcement_loader=_reports, report_pdf_loader=pdf
    )
    rows, period, proof, errors = skill._historical_direct_equity_holdings(
        "020464",
        as_of_date=date(2025, 7, 20),
        source_type="fund_direct_equity_holdings",
        cancellation=None,
    )
    assert (rows, period, proof) == ([], None, None)
    assert errors == [
        {
            "stage": "fund_report_pdf:020464:020464new",
            "error_type": "OSError",
            "retryable": True,
        }
    ]
    pdf.assert_called_once_with("https://pdf.dfcfw.com/pdf/H2_020464new_1.pdf")


def test_parent_proof_survives_child_failure_without_live_inputs() -> None:
    master = Mock(spec=FundSecurityMaster)
    master.rows.return_value = [{"fund_code": "020464", "fund_name": "示例联接"}]
    current = Mock(side_effect=AssertionError("current data requested"))
    parent = b"%PDF fixture"
    pdf = Mock(side_effect=[parent, b"not a PDF"])
    text = (
        "基金代码 020464 本报告期自 2025年4月1日起至 6月30日"
        " 目标基金基本情况 基金名称 示例ETF 基金主代码 561980 目标基金产品说明"
        " 期末投资目标基金明细 561980 3,000.00 92.22"
    )
    page = Mock()
    page.extract_text.return_value = text
    skill = FundSnapshotSkill(
        fund_master=master,
        open_rank_loader=current,
        exchange_rank_loader=current,
        nav_loader=current,
        asset_holdings_loader=current,
        holdings_loader=_rows,
        announcement_loader=_reports,
        report_pdf_loader=pdf,
    )
    with patch(
        "domain_packs.finance_ashare.skills.fund_snapshot.skill.PdfReader",
        return_value=Mock(pages=[page]),
    ):
        result = skill.run_holdings_as_of(
            fund_code="020464", as_of_date=date(2025, 7, 20)
        )
    current.assert_not_called()
    assert [ref["content_hash"] for ref in result["source_refs"]] == [
        sha256(parent).hexdigest()
    ]
    assert result["historical_reconstruction"]["retryable"] is True
    assert result["provider_errors"][0]["stage"] == "fund_report_pdf:561980:561980new"
    assert result["funds"][0]["holdings_coverage"]["target_fund"] == "available"
    assert result["funds"][0]["lookthrough_holdings"] == []


def test_cancellation_after_announcement_precedes_archive_and_pdf() -> None:
    cancel = Mock()
    cancel.is_set.return_value = True
    reports = Mock(side_effect=_reports)
    pdf, holdings = Mock(), Mock()
    skill = FundSnapshotSkill(
        announcement_loader=reports, holdings_loader=holdings, report_pdf_loader=pdf
    )
    with pytest.raises(RuntimeError, match="reconstruction cancelled"):
        skill._historical_direct_equity_holdings(
            "020464",
            as_of_date=date(2025, 7, 20),
            source_type="fund_direct_equity_holdings",
            cancellation=cancel,
        )
    reports.assert_called_once_with("020464")
    pdf.assert_not_called()
    holdings.assert_not_called()


def test_zero_disclosed_target_weight_produces_zero_effective_exposure() -> None:
    skill = FundSnapshotSkill(
        holdings_loader=_rows,
        asset_holdings_loader=lambda code, day: {
            "chart_list": [{"type": "other", "type_desc": "其他", "percent": 20}]
        },
        target_fund_loader=lambda code: {
            "name": "示例ETF",
            "code": "561980",
            "weight_pct": 0,
        },
    )
    result = skill._latest_holdings("020464", is_fund_of_funds=True)
    assert result["top10_concentration_pct"] == 77.5
    assert [
        item["effective_weight_pct"] for item in result["lookthrough_holdings"]
    ] == [0.0] * 10
    assert result["asset_allocation"][0]["weight_pct"] == 0
