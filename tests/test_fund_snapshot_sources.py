import json
from datetime import date
from unittest.mock import Mock, patch

import pytest

from domain_packs.finance_ashare.skills.fund_snapshot.skill import FundSnapshotSkill


def test_report_selection_orders_by_period_then_publication_then_id() -> None:
    def announcement(identifier: str, title: str, publication: str) -> dict[str, str]:
        return {"公告标题": title, "公告日期": publication, "报告ID": identifier}

    records = [
        announcement("B", "2026年第二季度报告", "2026-07-06"),
        announcement("Q1", "2026年第一季度报告", "2026-07-08"),
        announcement("C", "2026年中期报告", "2026-07-06"),
        announcement("D", "2026年第二季度报告", "2026-07-09"),
        announcement("A", "2026年第二季度报告", "2026-07-08"),
    ]
    skill = FundSnapshotSkill(announcement_loader=lambda code: records)
    reports = skill._periodic_report_refs("020464", as_of_date=date(2026, 7, 8))
    assert [row["report_id"] for row in reports] == ["A", "C", "B", "Q1"]
    assert reports[0]["period_end"] == date(2026, 6, 30)


def test_target_code_and_market_value_must_be_in_the_same_section() -> None:
    target = FundSnapshotSkill._parse_target_fund_report(
        "目标基金基本情况 基金名称 示例ETF 基金主代码 561980 目标基金产品说明 "
        "期末投资目标基金明细 561980 2.4 后续章节 2,100,000.00 82.00",
        report_id="A",
        source_ref="fixture",
    )
    assert target == {}


def test_holdings_archive_preserves_leading_zero_and_period() -> None:
    table = (
        '<h4 class="t">2026年第二季度</h4><table><tr><th>股票代码</th><th>股票名称</th></tr>'
        "<tr><td>000003</td><td>示例</td></tr></table>"
    )
    response = Mock(
        text="var payload=" + json.dumps({"content": table}, ensure_ascii=False) + ";"
    )
    with (
        patch(
            "akshare.fund_portfolio_hold_em",
            side_effect=ValueError("table unavailable"),
        ) as sdk,
        patch("requests.get", return_value=response) as archive,
    ):
        rows = FundSnapshotSkill._load_holdings("020464", "2026")
    sdk.assert_called_once_with(symbol="020464", date="2026")
    assert archive.call_count == 1
    assert archive.call_args.kwargs["params"]["year"] == "2026"
    assert archive.call_args.kwargs["timeout"] == 20
    assert rows == [
        {
            "period": "2026年第二季度",
            "rows": [{"股票代码": "000003", "股票名称": "示例"}],
        }
    ]


def test_direct_pdf_uses_the_http_body() -> None:
    response = Mock(content=b"%PDF example")
    with patch("requests.get", return_value=response) as fetch:
        result = FundSnapshotSkill._download_report_pdf(
            "https://fixture.invalid/report"
        )
    response.raise_for_status.assert_called_once_with()
    assert result == response.content
    assert fetch.call_args.kwargs["timeout"] == 30


def test_failed_download_closes_browser_before_propagating() -> None:
    with (
        patch("requests.get", return_value=Mock(content=b"<html>")),
        patch("playwright.sync_api.sync_playwright") as client,
    ):
        browser = (
            client.return_value.__enter__.return_value.chromium.launch.return_value
        )
        page = browser.new_context.return_value.new_page.return_value
        pending = page.expect_download.return_value.__enter__.return_value.value
        pending.failure.return_value = "interrupted"
        with pytest.raises(ValueError, match="EastMoney report download failed"):
            FundSnapshotSkill._download_report_pdf("https://fixture.invalid/report")
    page.expect_download.assert_called_once_with(timeout=45000)
    browser.close.assert_called_once_with()
    pending.path.assert_not_called()
