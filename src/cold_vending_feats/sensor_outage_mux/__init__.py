"""sensor_outage_mux package exports."""

from .contracts import (
    OutagePolicyConfig,
    PeerAggregate,
    PeerProbeSample,
    ProbeResolutionResult,
    StoreBaselineRecord,
)
from .service import SensorOutageMux

__all__ = [
    "OutagePolicyConfig",
    "PeerAggregate",
    "PeerProbeSample",
    "ProbeResolutionResult",
    "SensorOutageMux",
    "StoreBaselineRecord",
]
