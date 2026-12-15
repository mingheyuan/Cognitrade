"""Pinned source policy must share the worker lock and deadline context."""

from domain_packs.finance_ashare import native_sources
from domain_packs.finance_ashare.vendor.uzi_3_9_2 import runtime, source_priority
from research_system.runtime import finance


def test_native_constructor_and_lock_retain_their_identity() -> None:
    assert finance.methodology.Uzi392FetcherRuntime is runtime.Uzi392FetcherRuntime
    assert finance.methodology.UZI_ENVIRONMENT_LOCK is runtime.UZI_ENVIRONMENT_LOCK
    assert finance.source_policy.source_policy_cache_key is source_priority.source_policy_cache_key


def test_native_deadline_is_shared_across_the_registration_boundary() -> None:
    sources = finance.native_sources
    initial = sources.SOURCE_DEADLINE.get()
    assert sources is native_sources
    with source_priority.source_deadline_scope(72.0):
        observed = sources.bounded_enrichment(
            lambda: {"deadline": sources.SOURCE_DEADLINE.get()}, timeout=4.0
        )
        assert observed == {"deadline": 72.0}
    assert sources.SOURCE_DEADLINE.get() == initial
