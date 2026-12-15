from datetime import UTC, date, datetime

import pytest

from research_system.adapters import publication_dates as publisher
from research_system.common import timeutil
from research_system.market_data import (
    contracts,
    native_macro,
    publication_dates,
    research_archive,
)


def test_publishers_share_one_publication_clock() -> None:
    assert publication_dates.PublicationClient is publisher.PublicationClient
    assert (
        publication_dates.parse_publication_proof is publisher.parse_publication_proof
    )
    assert native_macro.verify_search_publication is publisher.verify_search_publication
    assert native_macro.TRUSTED_DOMAINS is publisher.TRUSTED_DOMAINS
    assert contracts.cutoff_at_for_date is timeutil.cutoff_at_for_date
    assert research_archive.parse_publication_time is timeutil.parse_publication_time


def test_date_only_publication_uses_the_end_of_the_exchange_day() -> None:
    cutoff = timeutil.cutoff_at_for_date(date(2026, 11, 12), "Asia/Shanghai")
    assert cutoff == datetime(2026, 11, 12, 15, 59, 59, 999999, tzinfo=UTC)
    assert timeutil.parse_publication_time("2026/11/12") == cutoff


def test_malformed_stamp_does_not_disclose_metadata(
    caplog: pytest.LogCaptureFixture,
) -> None:
    assert timeutil.parse_publication_time("malformed-private-value") is None
    assert "publication time invalid type=ValueError" in caplog.text
    assert "malformed-private-value" not in caplog.text


def test_trusted_publication_host_requires_a_domain_boundary() -> None:
    assert publisher.valid_source_url("https://www.pbc.gov.cn/x", trusted=True)
    assert not publisher.valid_source_url(
        "https://notpbc.gov.cn.example/x", trusted=True
    )
    assert not publisher.valid_source_url("https://u:p@www.pbc.gov.cn/x", trusted=True)
