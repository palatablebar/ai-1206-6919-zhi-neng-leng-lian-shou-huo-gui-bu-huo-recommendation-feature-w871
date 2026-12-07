"""Three-tier probe outage fallback mux and physical/statistical OOD spike rejection."""

from __future__ import annotations

import math
from typing import Any, Mapping, Sequence

from .contracts import (
    OutagePolicyConfig,
    PeerAggregate,
    PeerProbeSample,
    ProbeResolutionResult,
    StoreBaselineRecord,
)


class SensorOutageMux:
    """Arbitrates primary probe OOD rejection and Tier-1/2/3 environmental fallback."""

    def __init__(
        self,
        policy: OutagePolicyConfig,
        store_baselines: Mapping[str, StoreBaselineRecord] | None = None,
        peer_groups: Mapping[str, Sequence[PeerProbeSample]] | None = None,
    ) -> None:
        self._policy = policy
        self._store_baselines: dict[str, StoreBaselineRecord] = dict(store_baselines or {})
        self._peer_groups: dict[str, tuple[PeerProbeSample, ...]] = {
            k: tuple(v) for k, v in (peer_groups or {}).items()
        }
        # Cache key is bound to the active config_hash: a policy upgrade/rollback changes
        # the hash, so stale peer eligibility decisions can never be served afterwards.
        self._peer_aggregate_cache: dict[str, PeerAggregate] = {}
        self._invalidation_count = 0

    @classmethod
    def from_baseline_dict(
        cls,
        policy: OutagePolicyConfig,
        raw_baselines: Mapping[str, Any],
    ) -> "SensorOutageMux":
        stores: dict[str, StoreBaselineRecord] = {}
        for sid, row in (raw_baselines.get("store_baselines") or {}).items():
            stores[str(sid)] = StoreBaselineRecord(
                store_id=str(sid),
                zone_type=str(row.get("zone_type", "chilled_fresh_0_4c")),
                baseline_temp_c=float(row.get("baseline_temp_c", 2.5)),
                temp_std_c=max(0.1, float(row.get("temp_std_c", 0.75))),
                baseline_humidity_pct=float(row.get("baseline_humidity_pct", 60.0)),
                baseline_door_open_hr=float(row.get("baseline_door_open_hr", 8.0)),
                baseline_fill_ratio=float(row.get("baseline_fill_ratio", 0.6)),
            )

        peers: dict[str, list[PeerProbeSample]] = {}
        for gkey, gval in (raw_baselines.get("peer_groups") or {}).items():
            samples: list[PeerProbeSample] = []
            for p in gval.get("peers") or []:
                raw_ts = p.get("event_epoch_sec")
                samples.append(
                    PeerProbeSample(
                        cabinet_id=str(p["cabinet_id"]),
                        temp_c=float(p["temp_c"]),
                        humidity_pct=float(p["humidity_pct"]),
                        fresh=bool(p.get("fresh", True)),
                        online=bool(p.get("online", True)),
                        event_epoch_sec=None if raw_ts is None else float(raw_ts),
                    )
                )
            peers[str(gkey)] = samples
        return cls(policy=policy, store_baselines=stores, peer_groups=peers)

    @property
    def active_config_hash(self) -> str:
        return self._policy.config_hash

    @property
    def peer_cache_size(self) -> int:
        return len(self._peer_aggregate_cache)

    @property
    def invalidation_count(self) -> int:
        return self._invalidation_count

    def invalidate_for_policy(self, new_policy: OutagePolicyConfig) -> int:
        """Drop cached peer aggregates and re-bind OOD/dispersion limits on policy switch.

        Peer qualification (online state, freshness window, OOD bounds, spread limits) is
        always re-evaluated from the raw peer snapshots under the currently active rules.
        """
        cleared = len(self._peer_aggregate_cache)
        self._peer_aggregate_cache.clear()
        self._policy = new_policy
        self._invalidation_count += 1
        return cleared

    def replace_peer_groups(
        self,
        peer_groups: Mapping[str, Sequence[PeerProbeSample]],
    ) -> int:
        """Swap raw peer snapshots (e.g. scenario fixtures) and void cached aggregates.

        Existing qualification results can never outlive the snapshot set they were built
        from; subsequent resolutions re-judge every peer under the active policy.
        """
        cleared = len(self._peer_aggregate_cache)
        self._peer_aggregate_cache.clear()
        self._peer_groups = {k: tuple(v) for k, v in peer_groups.items()}
        return cleared

    @staticmethod
    def parse_peer_group_overrides(
        raw_overrides: Mapping[str, Sequence[Mapping[str, Any]]],
    ) -> dict[str, tuple[PeerProbeSample, ...]]:
        """Build typed peer groups from a JSON-style override mapping."""
        groups: dict[str, tuple[PeerProbeSample, ...]] = {}
        for group_key, rows in raw_overrides.items():
            samples: list[PeerProbeSample] = []
            for row in rows:
                raw_ts = row.get("event_epoch_sec")
                samples.append(
                    PeerProbeSample(
                        cabinet_id=str(row["cabinet_id"]),
                        temp_c=float(row["temp_c"]),
                        humidity_pct=float(row["humidity_pct"]),
                        fresh=bool(row.get("fresh", True)),
                        online=bool(row.get("online", True)),
                        event_epoch_sec=None if raw_ts is None else float(raw_ts),
                    )
                )
            groups[str(group_key)] = tuple(samples)
        return groups

    def _is_temp_valid(
        self,
        temp_c: float | None,
        zone_type: str,
        store_baseline: StoreBaselineRecord | None,
    ) -> tuple[bool, str | None]:
        if temp_c is None or not math.isfinite(temp_c):
            return False, "PRIMARY_TEMP_MISSING"
        bounds = self._policy.temp_ood_bounds_c.get(zone_type) or (-35.0, 25.0)
        if temp_c < bounds[0] or temp_c > bounds[1]:
            return False, "OOD_PROBE_SPIKE"
        if store_baseline is not None:
            z = abs(temp_c - store_baseline.baseline_temp_c) / max(store_baseline.temp_std_c, 0.25)
            if z > self._policy.probe_zscore_ood_limit:
                return False, "OOD_ZSCORE_EXCEEDED"
        return True, None

    def _is_humidity_valid(self, humidity_pct: float | None) -> tuple[bool, str | None]:
        if humidity_pct is None or not math.isfinite(humidity_pct):
            return False, "PRIMARY_HUMIDITY_MISSING"
        low, high = self._policy.humidity_ood_bounds_pct
        if humidity_pct < low or humidity_pct > high:
            return False, "OOD_HUMIDITY_SPIKE"
        return True, None

    def _is_peer_observation_eligible(
        self,
        peer: PeerProbeSample,
        zone_type: str,
        store_baseline: StoreBaselineRecord | None,
        cutoff_epoch_sec: float,
    ) -> tuple[bool, str | None]:
        """Apply current-rule qualification to a single same-zone/same-model peer reading."""
        if not peer.online:
            return False, "PEER_OFFLINE_EXCLUDED"
        if peer.event_epoch_sec is not None:
            # Out-of-order arrivals: only readings at or before the cutoff remain admissible.
            if peer.event_epoch_sec > cutoff_epoch_sec:
                return False, "PEER_FUTURE_READING_EXCLUDED"
            age_sec = cutoff_epoch_sec - peer.event_epoch_sec
            if age_sec > self._policy.max_probe_staleness_sec:
                return False, "PEER_STALE_READING_EXCLUDED"
        elif not peer.fresh:
            # Legacy snapshots without timestamps rely on the upstream freshness flag.
            return False, "PEER_STALE_READING_EXCLUDED"
        t_ok, t_reason = self._is_temp_valid(peer.temp_c, zone_type, store_baseline)
        if not t_ok:
            return False, t_reason
        h_ok, h_reason = self._is_humidity_valid(peer.humidity_pct)
        if not h_ok:
            return False, h_reason
        return True, None

    def _resolve_peer_group(
        self,
        cabinet_id: str,
        zone_key: str,
        cabinet_model: str,
        zone_type: str,
        store_baseline: StoreBaselineRecord | None,
        cutoff_epoch_sec: float,
    ) -> PeerAggregate:
        """Aggregate qualified peers; an empty pool still carries exclusion diagnostics."""
        group_key = f"{zone_key}::{cabinet_model}"
        cache_key = f"{self._policy.config_hash}:{group_key}:{cabinet_id}:{cutoff_epoch_sec}"
        cached = self._peer_aggregate_cache.get(cache_key)
        if cached is not None:
            return PeerAggregate(
                avg_temp_c=cached.avg_temp_c,
                avg_humidity_pct=cached.avg_humidity_pct,
                sample_count=cached.sample_count,
                temp_spread_c=cached.temp_spread_c,
                humidity_spread_pct=cached.humidity_spread_pct,
                excluded_count=cached.excluded_count,
                spread_trustworthy=cached.spread_trustworthy,
                cache_hit=True,
            )

        peers = self._peer_groups.get(group_key) or ()
        valid_temps: list[float] = []
        valid_hums: list[float] = []
        excluded = 0
        for peer in peers:
            if peer.cabinet_id == cabinet_id:
                # A cabinet can never be its own fallback peer.
                excluded += 1
                continue
            eligible, _reason = self._is_peer_observation_eligible(
                peer=peer,
                zone_type=zone_type,
                store_baseline=store_baseline,
                cutoff_epoch_sec=cutoff_epoch_sec,
            )
            if not eligible:
                excluded += 1
                continue
            valid_temps.append(peer.temp_c)
            valid_hums.append(peer.humidity_pct)

        if not valid_temps:
            # Remember the negative result too, so repeated resolutions stay deterministic
            # and policy invalidation remains the only way eligibility can change.
            aggregate = PeerAggregate(
                avg_temp_c=math.nan,
                avg_humidity_pct=math.nan,
                sample_count=0,
                temp_spread_c=0.0,
                humidity_spread_pct=0.0,
                excluded_count=excluded,
                spread_trustworthy=False,
                cache_hit=False,
            )
        else:
            temp_spread = round(max(valid_temps) - min(valid_temps), 6)
            hum_spread = round(max(valid_hums) - min(valid_hums), 6)
            enough_peers = len(valid_temps) >= max(1, self._policy.min_qualified_peer_count)
            spread_ok = (
                temp_spread <= self._policy.peer_temp_spread_limit_c
                and hum_spread <= self._policy.peer_humidity_spread_limit_pct
            )
            aggregate = PeerAggregate(
                avg_temp_c=round(sum(valid_temps) / len(valid_temps), 6),
                avg_humidity_pct=round(sum(valid_hums) / len(valid_hums), 6),
                sample_count=len(valid_temps),
                temp_spread_c=temp_spread,
                humidity_spread_pct=hum_spread,
                excluded_count=excluded,
                spread_trustworthy=bool(enough_peers and spread_ok),
                cache_hit=False,
            )
        self._peer_aggregate_cache[cache_key] = aggregate
        return aggregate

    def resolve_probe(
        self,
        cabinet_id: str,
        store_id: str,
        zone_key: str,
        cabinet_model: str,
        zone_type: str,
        primary_temp_c: float | None,
        primary_humidity_pct: float | None,
        event_epoch_sec: float,
        cutoff_epoch_sec: float,
    ) -> ProbeResolutionResult:
        """Resolve temperature and humidity with OOD gating and three-tier fallback."""
        store_baseline = self._store_baselines.get(store_id)
        reasons: list[str] = []
        ood_rejected = False

        age_sec = cutoff_epoch_sec - event_epoch_sec
        is_stale = age_sec > self._policy.max_probe_staleness_sec
        if is_stale:
            reasons.append("STALE_PROBE_READING")

        t_ok, t_reason = self._is_temp_valid(primary_temp_c, zone_type, store_baseline)
        h_ok, h_reason = self._is_humidity_valid(primary_humidity_pct)
        if t_reason:
            reasons.append(t_reason)
            if t_reason.startswith("OOD_"):
                ood_rejected = True
        if h_reason:
            reasons.append(h_reason)
            if h_reason.startswith("OOD_"):
                ood_rejected = True

        # Tier 1: Primary probe (both fresh and valid)
        if not is_stale and t_ok and h_ok:
            return ProbeResolutionResult(
                cabinet_id=cabinet_id,
                store_id=store_id,
                config_hash=self._policy.config_hash,
                resolved_temp_c=round(float(primary_temp_c), 6),
                resolved_humidity_pct=round(float(primary_humidity_pct), 6),
                fallback_tier=1,
                tier_label="tier1_primary",
                confidence=self._policy.tier1_confidence,
                ood_rejected=False,
                reason_codes=("PRIMARY_HEALTHY",),
                peer_sample_count=0,
                peer_cache_hit=False,
            )

        # Tier 2: Same-zone & same-model online peer cabinet average.
        # Qualification (online, pre-cutoff freshness, OOD) and the dispersion gate are
        # evaluated under the currently active policy rules.
        peer_agg = self._resolve_peer_group(
            cabinet_id=cabinet_id,
            zone_key=zone_key,
            cabinet_model=cabinet_model,
            zone_type=zone_type,
            store_baseline=store_baseline,
            cutoff_epoch_sec=cutoff_epoch_sec,
        )
        if peer_agg.sample_count > 0:
            reasons.append("TIER2_PEER_FALLBACK")
            trustworthy = peer_agg.spread_trustworthy
            if peer_agg.sample_count < max(1, self._policy.min_qualified_peer_count):
                reasons.append("PEER_SAMPLE_INSUFFICIENT")
            if peer_agg.temp_spread_c > self._policy.peer_temp_spread_limit_c:
                reasons.append("PEER_TEMP_SPREAD_HIGH")
            if peer_agg.humidity_spread_pct > self._policy.peer_humidity_spread_limit_pct:
                reasons.append("PEER_HUMIDITY_SPREAD_HIGH")
            if not trustworthy:
                # The numerical estimate is retained for diagnostics, but it must not feed
                # the normal restock ranking: acting on it could replenish the wrong cabinet.
                reasons.append("PEER_ESTIMATE_UNTRUSTWORTHY")
            return ProbeResolutionResult(
                cabinet_id=cabinet_id,
                store_id=store_id,
                config_hash=self._policy.config_hash,
                resolved_temp_c=peer_agg.avg_temp_c,
                resolved_humidity_pct=peer_agg.avg_humidity_pct,
                fallback_tier=2,
                tier_label="tier2_zone_peer",
                confidence=self._policy.tier2_confidence if trustworthy else 0.0,
                ood_rejected=ood_rejected,
                reason_codes=tuple(dict.fromkeys(reasons)),
                peer_sample_count=peer_agg.sample_count,
                peer_cache_hit=peer_agg.cache_hit,
                peer_temp_spread_c=peer_agg.temp_spread_c,
                peer_humidity_spread_pct=peer_agg.humidity_spread_pct,
                qualified_peer_count=peer_agg.sample_count,
                excluded_peer_count=peer_agg.excluded_count,
                peer_estimate_trustworthy=trustworthy,
            )

        reasons.append("PEER_POOL_UNAVAILABLE")

        # Tier 3: Store quiet baseline
        if store_baseline is not None:
            reasons.append("TIER3_STORE_BASELINE")
            return ProbeResolutionResult(
                cabinet_id=cabinet_id,
                store_id=store_id,
                config_hash=self._policy.config_hash,
                resolved_temp_c=round(store_baseline.baseline_temp_c, 6),
                resolved_humidity_pct=round(store_baseline.baseline_humidity_pct, 6),
                fallback_tier=3,
                tier_label="tier3_store_baseline",
                confidence=self._policy.tier3_confidence,
                ood_rejected=ood_rejected,
                reason_codes=tuple(dict.fromkeys(reasons)),
                peer_sample_count=0,
                peer_cache_hit=peer_agg.cache_hit,
                excluded_peer_count=peer_agg.excluded_count,
            )

        # Tier 0 / Unavailable: neither temperature nor humidity can be estimated.
        reasons.append("UNAVAILABLE_OOD_REJECT")
        return ProbeResolutionResult(
            cabinet_id=cabinet_id,
            store_id=store_id,
            config_hash=self._policy.config_hash,
            resolved_temp_c=None,
            resolved_humidity_pct=None,
            fallback_tier=0,
            tier_label="unavailable",
            confidence=0.0,
            ood_rejected=True,
            reason_codes=tuple(dict.fromkeys(reasons)),
            peer_sample_count=0,
            peer_cache_hit=peer_agg.cache_hit,
            excluded_peer_count=peer_agg.excluded_count,
            peer_estimate_trustworthy=False,
        )
