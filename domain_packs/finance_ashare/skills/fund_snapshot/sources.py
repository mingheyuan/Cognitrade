"""Fetch fund tables and official reports with the configured source budgets."""

from __future__ import annotations

from collections.abc import Callable
from io import StringIO
from pathlib import Path
from typing import Any

import akshare as ak
import pandas as pd
import requests
from bs4 import BeautifulSoup

from research_system.adapters.akshare import queries
from research_system.adapters.vendors.akshare_utils import call_with_retry
from research_system.contracts.providers import ProviderError
from research_system.runtime.event_store import record_runtime_failure

# Older AKShare releases expose demjson, newer ones expose jsonish.
try:
    from akshare.utils import demjson as _demjson

    def _decode_jsonish(raw: str) -> Any:
        return _demjson.decode(raw)
except ImportError:
    from akshare.utils import jsonish as _jsonish

    def _decode_jsonish(raw: str) -> Any:
        return _jsonish.loads(raw)


def _parse_danjuan_data(payload: object) -> dict[str, object]:
    data = payload.get("data") if isinstance(payload, dict) else None
    return dict(data) if isinstance(data, dict) else {}


class FundSources:
    @staticmethod
    def _load_nav(code: str) -> pd.DataFrame:
        return call_with_retry(
            lambda: ak.fund_open_fund_info_em(symbol=code, indicator="单位净值走势", period="成立来"),
            retries=2,
            delay_seconds=0.25,
        )

    @staticmethod
    def _load_holdings(code: str, year: str) -> pd.DataFrame | list[dict[str, object]]:
        try:
            return queries.call_with_retry(
                lambda: ak.fund_portfolio_hold_em(symbol=code, date=year),
                retries=1,
                delay_seconds=1.0,
            )
        except ProviderError as exc:
            record_runtime_failure("fund.akshare_holdings", exc)
            url = "https://fundf10.eastmoney.com/FundArchivesDatas.aspx"
            response = requests.get(
                url,
                params={
                    "type": "jjcc",
                    "code": code,
                    "topline": "10000",
                    "year": year,
                    "month": "",
                    "rt": "0.913877030254846",
                },
                headers={
                    "User-Agent": "Mozilla/5.0",
                    "Referer": f"https://fundf10.eastmoney.com/ccmx_{code}.html",
                },
                timeout=20,
            )
            response.raise_for_status()
            text = response.text
            start = text.find("{")
            if start < 0:
                raise ValueError("EastMoney holdings response did not contain a data object") from None
            payload = _decode_jsonish(text[start:-1])
            content = str(payload.get("content") or "")
            if not content:
                return []
            soup = BeautifulSoup(content, features="lxml")
            periods = [item.get_text(" ", strip=True) for item in soup.find_all("h4", class_="t")]
            converters: dict[int | str, Callable[[str], str]] = {"股票代码": str}
            frames = pd.read_html(StringIO(content), converters=converters)
            return [
                {
                    "period": periods[index] if index < len(periods) else None,
                    "rows": frame.to_dict("records"),
                }
                for index, frame in enumerate(frames)
            ]

    @staticmethod
    def _load_asset_holdings(code: str, report_date: str) -> dict[str, object]:
        response = requests.get(
            "https://danjuanfunds.com/djapi/fundx/base/fund/record/asset/percent",
            params={"fund_code": code, "report_date": report_date},
            headers={"User-Agent": "Mozilla/5.0 (compatible; Cognitrade/1.0)"},
            timeout=20,
        )
        response.raise_for_status()
        return _parse_danjuan_data(response.json())

    @staticmethod
    def _download_report_pdf(source_ref: str) -> bytes:
        headers = {
            "User-Agent": "Mozilla/5.0 (compatible; Cognitrade/1.0)",
            "Referer": "https://fundf10.eastmoney.com/",
        }
        response = requests.get(source_ref, headers=headers, timeout=30)
        response.raise_for_status()
        if response.content.startswith(b"%PDF"):
            return response.content

        # EastMoney may return an EO_Bot JavaScript challenge instead of the
        # public report. Chromium completes that challenge and exposes the
        # resulting file as a download; no account, cookie, or private API is
        # involved.
        from playwright.sync_api import Error as PlaywrightError
        from playwright.sync_api import sync_playwright

        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True)
            try:
                context = browser.new_context(
                    accept_downloads=True,
                    user_agent=(
                        "Mozilla/5.0 (X11; Linux aarch64) AppleWebKit/537.36 Chrome/151 Safari/537.36"
                    ),
                    extra_http_headers={"Referer": "https://fundf10.eastmoney.com/"},
                )
                page = context.new_page()
                with page.expect_download(timeout=45_000) as pending:
                    try:
                        page.goto(source_ref, wait_until="domcontentloaded", timeout=45_000)
                    except PlaywrightError as exc:
                        if "Download is starting" not in str(exc):
                            raise
                download = pending.value
                if download.failure():
                    raise ValueError("EastMoney report download failed")
                download_path = download.path()
                if download_path is None:
                    raise ValueError("EastMoney report download path is unavailable")
                pdf_bytes = Path(download_path).read_bytes()
            finally:
                browser.close()
        if not pdf_bytes.startswith(b"%PDF"):
            raise ValueError("EastMoney report response is not a PDF")
        return pdf_bytes

    @staticmethod
    def _load_overview(code: str) -> pd.DataFrame:
        # Preserve the configured timeout and error path on SDK versions that reject it.
        return call_with_retry(
            lambda: ak.fund_individual_basic_info_xq(symbol=code, timeout=15),
            retries=2,
            delay_seconds=0.25,
        )

    @staticmethod
    def _load_achievement(code: str) -> dict[str, object]:
        response = requests.get(
            f"https://danjuanfunds.com/djapi/fundx/base/fund/achievement/{code}",
            headers={"User-Agent": "Mozilla/5.0 (compatible; Cognitrade/1.0)"},
            timeout=20,
        )
        response.raise_for_status()
        return _parse_danjuan_data(response.json())

    @staticmethod
    def _load_manager_tenure(code: str) -> pd.DataFrame:
        response = requests.get(
            f"https://fundf10.eastmoney.com/jjjl_{code}.html",
            headers={"User-Agent": "Mozilla/5.0 (compatible; Cognitrade/1.0)"},
            timeout=20,
        )
        response.raise_for_status()
        frames = pd.read_html(StringIO(response.text))
        return next(
            (
                frame
                for frame in frames
                if {"起始期", "截止期", "基金经理", "任职期间", "任职回报"}.issubset(
                    {str(column) for column in frame.columns}
                )
            ),
            pd.DataFrame(),
        )

    @staticmethod
    def _load_scale_history(code: str) -> list[dict[str, object]]:
        response = requests.get(
            "https://fundf10.eastmoney.com/FundArchivesDatas.aspx",
            params={"type": "gmbd", "mode": "0", "code": code, "rt": "0.1"},
            headers={
                "User-Agent": "Mozilla/5.0 (compatible; Cognitrade/1.0)",
                "Referer": f"https://fundf10.eastmoney.com/gmbd_{code}.html",
            },
            timeout=20,
        )
        response.raise_for_status()
        text = response.text
        start = text.find("{")
        if start < 0:
            return []
        payload = _decode_jsonish(text[start:-1])
        rows = payload.get("data") if isinstance(payload, dict) else None
        return [dict(row) for row in rows] if isinstance(rows, list) else []
