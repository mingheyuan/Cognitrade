from __future__ import annotations

from datetime import date, timedelta

from research_system.adapters.akshare.catalyst import (
    AkShareCatalystAdapter,
)


class AkSharePolicyAdapter:
    vendor_name = "akshare"

    def __init__(self) -> None:
        self.catalyst = AkShareCatalystAdapter()

    def get_policy_snapshot(
        self,
        *,
        theme: str,
        constituents: list[dict[str, object]] | None = None,
        as_of_date: date | None = None,
    ) -> dict[str, object]:
        stocks = constituents if constituents is not None else []
        diagnostics: list[dict[str, object]] = []
        if as_of_date is None:
            policies = self.catalyst.get_policy_signals(theme=theme, constituents=stocks, limit=6)
            notices = self.catalyst.get_regulatory_signals(theme=theme, constituents=stocks, limit=6)
        else:
            # The current news feed cannot answer historical policy requests.
            policies = []
            notices = self.catalyst.get_regulatory_signals(
                theme=theme, constituents=stocks, limit=6, as_of_date=as_of_date, diagnostics=diagnostics
            )
            notices = self._bounded_rows(notices, as_of_date)
        digest = self.catalyst.build_catalyst_digest(
            theme=theme,
            constituents=stocks,
            catalyst_samples=[],
            theme_news=[],
            policy_signals=policies,
            regulatory_signals=notices,
        )
        result: dict[str, object] = {
            "theme": theme,
            "policy_signals": policies,
            "regulatory_signals": notices,
            "policy_digest": digest,
        }
        if as_of_date is None:
            if not policies and not notices:
                raise ValueError(f"no policy signals returned for theme {theme}")
            return result
        failed = any(d["status"] == "provider_unavailable" for d in diagnostics)
        if notices:
            status = "partial" if failed else "available"
            availability = "available"
        else:
            status = "failed" if failed else "empty"
            availability = "provider_unavailable" if failed else "no_data"
        result.update(
            policy_query_status=status,
            provider_attempts=diagnostics,
            query_window={
                "start": (as_of_date - timedelta(days=30)).isoformat(),
                "end": as_of_date.isoformat(),
            },
            availability=availability,
        )
        return result

    @staticmethod
    def _bounded_rows(rows: list[dict[str, object]], as_of_date: date) -> list[dict[str, object]]:
        start = as_of_date - timedelta(days=30)
        return [
            row
            for row in rows
            if (published := _parse_notice_date(row)) is not None and start <= published <= as_of_date
        ]


def _parse_notice_date(row: dict[str, object]) -> date | None:
    value = next(
        (
            row.get(key)
            for key in (
                "published_at",
                "publish_time",
                "date",
                "公告日期",
                "公告时间",
                "发布日期",
            )
            if row.get(key) not in (None, "")
        ),
        None,
    )
    text = str(value or "").strip().replace("/", "-")
    try:
        parsed = date.fromisoformat(text[:10])
    except ValueError:
        # An invalid notice date cannot establish cutoff visibility.
        parsed = None
    return parsed
