"""Both the legacy public name and the moved adapters use the client schedule."""

from unittest.mock import Mock, call, patch

import pytest

from research_system.adapters.akshare import capital_flow, catalyst, client, lhb, sector
from research_system.adapters.vendors import akshare_utils


def test_adapters_share_the_declared_retry_entry() -> None:
    assert akshare_utils.call_with_retry is client.call_with_retry
    for module in (capital_flow, catalyst, lhb, sector):
        assert module.call_with_retry is client.call_with_retry


def test_public_retry_entry_exhausts_specified_budget_and_preserves_error() -> None:
    failure = TimeoutError("offline")
    fetch = Mock(side_effect=[ConnectionError(), ValueError(), TimeoutError(), failure])
    with patch.object(client, "sleep") as wait, pytest.raises(TimeoutError) as caught:
        akshare_utils.call_with_retry(fetch, retries=4, delay_seconds=0.25)
    assert caught.value is failure
    assert fetch.call_count == 4
    assert wait.call_args_list == [call(0.25), call(0.5), call(0.75)]
