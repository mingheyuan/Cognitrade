"""Public exports for the AKShare catalyst adapter."""

from research_system.adapters.akshare.catalyst import (
    AkShareCatalystAdapter,
    describe_disclosure_error,
)

__all__ = ["AkShareCatalystAdapter", "describe_disclosure_error"]
