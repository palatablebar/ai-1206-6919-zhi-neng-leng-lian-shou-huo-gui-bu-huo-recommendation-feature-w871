"""Public contracts for sensor_outage_mux."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Mapping


@dataclass(frozen=True)
class OutagePolicyConfig:
    """Thresholds and fallback confidence weights bound to active policy config_hash."""

    config_hash: str
    max_probe_staleness_sec: float
    temp_ood_bounds_c: Mapping[str, tuple[float, float]]
    humidity_ood_bounds_pct: tuple[float, float]
    probe_zscore_ood_limit: float = 4.5
    tier1_confidence: float = 1.0
    tier2_confidence: float = 0.78
    tier3_confidence: float = 0.52
    # Minimum number of qualified online peers required for a trustworthy Tier-2 estimate.
    min_qualified_peer_count: int = 2
    # Max acceptable spread (max-min across qualified peers) for each environmental channel.
    # When the observed spread exceeds the limit, the peer average may drive a wrong restock
    # decision and the cabinet must be held for manual review instead of normal ranking.
    peer_temp_spread_limit_c: float = 2.0
    peer_humidity_spread_limit_pct: float = 12.0


@dataclass(frozen=True)
class PeerProbeSample:
    """Online peer cabinet probe observation within the same zone and cabinet model.

    ``event_epoch_sec`` carries the observation timestamp so out-of-order arrivals can be
    filtered against the request cutoff. Samples without a timestamp are treated as legacy
    snapshots whose ``fresh`` flag was pre-computed by the upstream collector.
    """

    cabinet_id: str
    temp_c: float
    humidity_pct: float
    fresh: bool = True
    online: bool = True
    event_epoch_sec: float | None = None


@dataclass(frozen=True)
class StoreBaselineRecord:
    """Quiet-state store baseline fallback parameters."""

    store_id: str
    zone_type: str
    baseline_temp_c: float
    temp_std_c: float
    baseline_humidity_pct: float
    baseline_door_open_hr: float
    baseline_fill_ratio: float


@dataclass(frozen=True)
class PeerAggregate:
    """Qualified-peer aggregate with dispersion diagnostics used by the restock gate."""

    avg_temp_c: float
    avg_humidity_pct: float
    sample_count: int
    temp_spread_c: float
    humidity_spread_pct: float
    excluded_count: int
    spread_trustworthy: bool
    cache_hit: bool


@dataclass(frozen=True)
class ProbeResolutionResult:
    """Resolved environmental feature frame with outage tier and OOD diagnostics."""

    cabinet_id: str
    store_id: str
    config_hash: str
    resolved_temp_c: float | None
    resolved_humidity_pct: float | None
    fallback_tier: int
    tier_label: str
    confidence: float
    ood_rejected: bool
    reason_codes: tuple[str, ...] = field(default_factory=tuple)
    peer_sample_count: int = 0
    peer_cache_hit: bool = False
    # Dispersion of qualified online peers; None when Tier-2 peer aggregation never ran.
    peer_temp_spread_c: float | None = None
    peer_humidity_spread_pct: float | None = None
    qualified_peer_count: int = 0
    excluded_peer_count: int = 0
    # True when same-zone/same-model online peers back the estimate and their spread is
    # within the active policy limits. A False peer gate means the estimate must not drive
    # an automated restock ranking even if a numerical average is still returned.
    peer_estimate_trustworthy: bool = False
