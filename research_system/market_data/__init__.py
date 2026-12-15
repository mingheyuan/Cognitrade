"""Database-first Point-in-Time market-data contract and Bundle runtime."""

from typing import TYPE_CHECKING

from research_system.market_data.bundles import (
    BundleIntegrityError,
    BundleMaterializer,
    BundlePublicationError,
    BundlePublisher,
    IncompleteBundleError,
    bundle_manifest_hash,
)
from research_system.market_data.contracts import (
    CONTRACT_VERSION,
    BundleStatus,
    CollectionStatus,
    ConflictStatus,
    CoverageResult,
    DimensionCoverage,
    EvidenceGrade,
    EvidenceInput,
    ManifestStatus,
    MaterializedBundle,
    SeriesPointInput,
    SnapshotIngestInput,
    SnapshotStatus,
    canonical_hash,
    cutoff_at_for_date,
)
from research_system.market_data.dimension_contracts import (
    DEFAULT_DIMENSION_CONTRACTS,
    DEFAULT_DIMENSION_REGISTRY,
    DIMENSION_IDS,
    EXPECTED_DIMENSION_COUNT,
    AlternativeFieldRequirement,
    CoverageValueRequirement,
    DimensionContract,
    DimensionRegistry,
    FieldQueryRequirement,
    FieldValueRequirement,
    HistorySpanRequirement,
    ItemCountRequirement,
    ItemStatusRequirement,
    get_dimension_contract,
    registry,
)
from research_system.market_data.fund_holdings_adapter import (
    FundHoldingsAdapterError,
    FundHoldingsSnapshotAdapter,
    FundTopHoldingsSnapshotAdapter,
)
from research_system.market_data.fund_holdings_contracts import (
    FUND_HOLDINGS_CONTRACT_VERSION,
    FUND_TOP_HOLDINGS_CONTRACT,
    FUND_TOP_HOLDINGS_COUNT,
    FUND_TOP_HOLDINGS_DIMENSION,
    FUND_TOP_HOLDINGS_REGISTRY,
    FundHoldingsLineage,
    FundHoldingsSemanticError,
    FundTopHolding,
    FundTopHoldingsPayload,
    validate_fund_top_holdings_ingest,
    validate_fund_top_holdings_payload,
    validate_persisted_fund_top_holdings,
)
from research_system.market_data.ingestion import (
    SnapshotIngestionError,
    SnapshotIngestionService,
    snapshot_content_hash,
    validate_available_snapshot_payload,
    validate_persisted_snapshot_contract,
    validate_snapshot_contract_payload,
)
from research_system.market_data.instruments import (
    AssetType,
    FundSecurityMasterProtocol,
    SecurityIdentity,
    SecurityIdentityError,
    SecurityIdentityResolver,
)
from research_system.market_data.models import (
    MarketDataBundle,
    MarketDataBundleItem,
    MarketDataCollectionJob,
    MarketDataCollectionTask,
    MarketDataCollectionTaskResult,
    MarketDataConflict,
    MarketDataEvidence,
    MarketDataObservation,
    MarketDataSeriesPoint,
    MarketDataSnapshot,
    MarketDataSnapshotEvidence,
    MarketDataSnapshotSeriesPoint,
    MarketDataSubscription,
    ReportDataManifest,
    ReportDataManifestDependency,
    ReportDataManifestItem,
)
from research_system.market_data.repository import MarketDataRepository
from research_system.market_data.resolver import SnapshotResolver
from research_system.market_data.trading_calendar import (
    DEFAULT_CALENDAR_ID,
    is_trading_day,
    trading_dates,
)

if TYPE_CHECKING:
    from research_system.market_data.report_inputs import (
        DatabaseReportInputGateway,
        ReportInputError,
        ReportInputService,
        bundle_hashes_for_symbols,
        normalize_manifest,
        slots_for_manifest,
    )
    from research_system.market_data.research_readiness import report_start_preflight
    from research_system.market_data.service import (
        MarketDataCenterService,
        MarketDataServiceError,
    )

__all__ = [
    "CONTRACT_VERSION",
    "DEFAULT_CALENDAR_ID",
    "DEFAULT_DIMENSION_CONTRACTS",
    "DEFAULT_DIMENSION_REGISTRY",
    "DIMENSION_IDS",
    "EXPECTED_DIMENSION_COUNT",
    "FUND_HOLDINGS_CONTRACT_VERSION",
    "FUND_TOP_HOLDINGS_CONTRACT",
    "FUND_TOP_HOLDINGS_COUNT",
    "FUND_TOP_HOLDINGS_DIMENSION",
    "FUND_TOP_HOLDINGS_REGISTRY",
    "AlternativeFieldRequirement",
    "AssetType",
    "BundleIntegrityError",
    "BundleMaterializer",
    "BundlePublicationError",
    "BundlePublisher",
    "BundleStatus",
    "CollectionStatus",
    "ConflictStatus",
    "CoverageResult",
    "CoverageValueRequirement",
    "DatabaseReportInputGateway",
    "DimensionContract",
    "DimensionCoverage",
    "DimensionRegistry",
    "EvidenceGrade",
    "EvidenceInput",
    "FieldQueryRequirement",
    "FieldValueRequirement",
    "FundHoldingsAdapterError",
    "FundHoldingsLineage",
    "FundHoldingsSemanticError",
    "FundHoldingsSnapshotAdapter",
    "FundSecurityMasterProtocol",
    "FundTopHolding",
    "FundTopHoldingsPayload",
    "FundTopHoldingsSnapshotAdapter",
    "HistorySpanRequirement",
    "IncompleteBundleError",
    "ItemCountRequirement",
    "ItemStatusRequirement",
    "ManifestStatus",
    "MarketDataBundle",
    "MarketDataBundleItem",
    "MarketDataCenterService",
    "MarketDataCollectionJob",
    "MarketDataCollectionTask",
    "MarketDataCollectionTaskResult",
    "MarketDataConflict",
    "MarketDataEvidence",
    "MarketDataObservation",
    "MarketDataRepository",
    "MarketDataSeriesPoint",
    "MarketDataServiceError",
    "MarketDataSnapshot",
    "MarketDataSnapshotEvidence",
    "MarketDataSnapshotSeriesPoint",
    "MarketDataSubscription",
    "MaterializedBundle",
    "ReportDataManifest",
    "ReportDataManifestDependency",
    "ReportDataManifestItem",
    "ReportInputError",
    "ReportInputService",
    "SecurityIdentity",
    "SecurityIdentityError",
    "SecurityIdentityResolver",
    "SeriesPointInput",
    "SnapshotIngestInput",
    "SnapshotIngestionError",
    "SnapshotIngestionService",
    "SnapshotResolver",
    "SnapshotStatus",
    "bundle_hashes_for_symbols",
    "bundle_manifest_hash",
    "canonical_hash",
    "cutoff_at_for_date",
    "get_dimension_contract",
    "is_trading_day",
    "normalize_manifest",
    "registry",
    "report_start_preflight",
    "slots_for_manifest",
    "snapshot_content_hash",
    "trading_dates",
    "validate_available_snapshot_payload",
    "validate_fund_top_holdings_ingest",
    "validate_fund_top_holdings_payload",
    "validate_persisted_fund_top_holdings",
    "validate_persisted_snapshot_contract",
    "validate_snapshot_contract_payload",
]


def __getattr__(name: str) -> object:
    # Service construction depends on models imported from this package.
    if name == "DatabaseReportInputGateway":
        from research_system.market_data.report_inputs import DatabaseReportInputGateway

        return DatabaseReportInputGateway
    if name == "ReportInputError":
        from research_system.market_data.report_inputs import ReportInputError

        return ReportInputError
    if name == "ReportInputService":
        from research_system.market_data.report_inputs import ReportInputService

        return ReportInputService
    if name == "bundle_hashes_for_symbols":
        from research_system.market_data.report_inputs import bundle_hashes_for_symbols

        return bundle_hashes_for_symbols
    if name == "normalize_manifest":
        from research_system.market_data.report_inputs import normalize_manifest

        return normalize_manifest
    if name == "slots_for_manifest":
        from research_system.market_data.report_inputs import slots_for_manifest

        return slots_for_manifest
    if name == "report_start_preflight":
        from research_system.market_data.research_readiness import (
            report_start_preflight,
        )

        return report_start_preflight
    if name == "MarketDataCenterService":
        from research_system.market_data.service import MarketDataCenterService

        return MarketDataCenterService
    if name == "MarketDataServiceError":
        from research_system.market_data.service import MarketDataServiceError

        return MarketDataServiceError
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(__all__))
