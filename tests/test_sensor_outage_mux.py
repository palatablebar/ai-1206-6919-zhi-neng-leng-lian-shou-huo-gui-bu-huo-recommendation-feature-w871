import unittest

from cold_vending_feats.sensor_outage_mux import (
    OutagePolicyConfig,
    PeerProbeSample,
    SensorOutageMux,
    StoreBaselineRecord,
)


class TestSensorOutageMux(unittest.TestCase):
    def setUp(self) -> None:
        self.policy = OutagePolicyConfig(
            config_hash="hash-outage-v1",
            max_probe_staleness_sec=300.0,
            temp_ood_bounds_c={
                "chilled_fresh_0_4c": (-5.0, 14.0),
                "frozen_dessert_minus18c": (-32.0, -4.0),
            },
            humidity_ood_bounds_pct=(15.0, 98.0),
            probe_zscore_ood_limit=4.5,
            min_qualified_peer_count=2,
            peer_temp_spread_limit_c=2.0,
            peer_humidity_spread_limit_pct=12.0,
        )
        self.baselines = {
            "ST-0012": StoreBaselineRecord("ST-0012", "chilled_fresh_0_4c", 2.4, 0.65, 64.0, 8.5, 0.62),
            "ST-0103": StoreBaselineRecord("ST-0103", "chilled_fresh_0_4c", 2.9, 0.55, 68.0, 6.4, 0.66),
        }
        self.peers = {
            "east-cbd::CV-400Pro": [
                PeerProbeSample("00418", 2.2, 63.0, fresh=True),
                PeerProbeSample("00420", 2.6, 65.0, fresh=True),
                PeerProbeSample("00422", -99.9, 145.0, fresh=True),
            ]
        }
        self.mux = SensorOutageMux(self.policy, self.baselines, self.peers)

    def test_tier1_healthy_primary_probe(self) -> None:
        res = self.mux.resolve_probe(
            cabinet_id="00419",
            store_id="ST-0012",
            zone_key="east-cbd",
            cabinet_model="CV-400Pro",
            zone_type="chilled_fresh_0_4c",
            primary_temp_c=2.5,
            primary_humidity_pct=64.5,
            event_epoch_sec=1000.0,
            cutoff_epoch_sec=1120.0,
        )
        self.assertEqual(res.fallback_tier, 1)
        self.assertEqual(res.confidence, 1.0)
        self.assertFalse(res.ood_rejected)
        self.assertEqual(res.resolved_temp_c, 2.5)
        # Tier-1 never consults peers, so the peer gate stays at its default empty state.
        self.assertFalse(res.peer_estimate_trustworthy)
        self.assertEqual(res.qualified_peer_count, 0)

    def test_ood_spike_rejected_and_tiered_fallback(self) -> None:
        res = self.mux.resolve_probe(
            cabinet_id="00419",
            store_id="ST-0012",
            zone_key="east-cbd",
            cabinet_model="CV-400Pro",
            zone_type="chilled_fresh_0_4c",
            primary_temp_c=-99.9,
            primary_humidity_pct=142.0,
            event_epoch_sec=1000.0,
            cutoff_epoch_sec=1050.0,
        )
        self.assertTrue(res.ood_rejected)
        self.assertEqual(res.fallback_tier, 2)
        self.assertAlmostEqual(res.resolved_temp_c, 2.4, places=5)
        self.assertEqual(res.peer_sample_count, 2)
        self.assertIn("OOD_PROBE_SPIKE", res.reason_codes)
        self.assertIn("TIER2_PEER_FALLBACK", res.reason_codes)
        self.assertTrue(res.peer_estimate_trustworthy)
        self.assertAlmostEqual(res.peer_temp_spread_c, 0.4, places=5)

    def test_stale_probe_without_peers_falls_to_tier3_store_baseline(self) -> None:
        res = self.mux.resolve_probe(
            cabinet_id="00905",
            store_id="ST-0103",
            zone_key="west-office",
            cabinet_model="CV-310Lite",
            zone_type="chilled_fresh_0_4c",
            primary_temp_c=3.0,
            primary_humidity_pct=66.0,
            event_epoch_sec=1000.0,
            cutoff_epoch_sec=2000.0,
        )
        self.assertEqual(res.fallback_tier, 3)
        self.assertEqual(res.resolved_temp_c, 2.9)
        self.assertEqual(res.resolved_humidity_pct, 68.0)
        self.assertIn("STALE_PROBE_READING", res.reason_codes)
        self.assertIn("TIER3_STORE_BASELINE", res.reason_codes)

    def test_unknown_store_and_ood_returns_unavailable_reject(self) -> None:
        res = self.mux.resolve_probe(
            cabinet_id="00999",
            store_id="ST-9999",
            zone_key="unknown",
            cabinet_model="CV-Unknown",
            zone_type="chilled_fresh_0_4c",
            primary_temp_c=185.0,
            primary_humidity_pct=-12.0,
            event_epoch_sec=1000.0,
            cutoff_epoch_sec=1020.0,
        )
        self.assertEqual(res.fallback_tier, 0)
        self.assertEqual(res.tier_label, "unavailable")
        self.assertTrue(res.ood_rejected)
        self.assertEqual(res.confidence, 0.0)
        self.assertIn("UNAVAILABLE_OOD_REJECT", res.reason_codes)
        self.assertIsNone(res.resolved_temp_c)
        self.assertIsNone(res.resolved_humidity_pct)

    def test_zscore_ood_gate_catches_in_bounds_anomaly(self) -> None:
        res = self.mux.resolve_probe(
            cabinet_id="00419",
            store_id="ST-0012",
            zone_key="east-cbd",
            cabinet_model="CV-400Pro",
            zone_type="chilled_fresh_0_4c",
            primary_temp_c=9.8,
            primary_humidity_pct=64.0,
            event_epoch_sec=1000.0,
            cutoff_epoch_sec=1020.0,
        )
        self.assertTrue(res.ood_rejected)
        self.assertIn("OOD_ZSCORE_EXCEEDED", res.reason_codes)
        self.assertEqual(res.fallback_tier, 2)

    def test_peer_cache_hit_and_policy_invalidation(self) -> None:
        first = self.mux.resolve_probe(
            "00419", "ST-0012", "east-cbd", "CV-400Pro", "chilled_fresh_0_4c",
            None, None, 1000.0, 1020.0,
        )
        second = self.mux.resolve_probe(
            "00419", "ST-0012", "east-cbd", "CV-400Pro", "chilled_fresh_0_4c",
            None, None, 1000.0, 1020.0,
        )
        self.assertFalse(first.peer_cache_hit)
        self.assertTrue(second.peer_cache_hit)
        cleared = self.mux.invalidate_for_policy(
            OutagePolicyConfig(
                config_hash="hash-outage-v2",
                max_probe_staleness_sec=180.0,
                temp_ood_bounds_c=self.policy.temp_ood_bounds_c,
                humidity_ood_bounds_pct=self.policy.humidity_ood_bounds_pct,
            )
        )
        self.assertEqual(cleared, 1)
        self.assertEqual(self.mux.peer_cache_size, 0)

    def test_offline_stale_and_future_peers_are_excluded(self) -> None:
        """Out-of-order arrivals only contribute readings still fresh before the cutoff."""
        peers = {
            "east-cbd::CV-400Pro": [
                # Fresh, within window, before cutoff -> qualified
                PeerProbeSample("00418", 2.2, 63.0, online=True, event_epoch_sec=950.0),
                PeerProbeSample("00420", 2.6, 65.0, online=True, event_epoch_sec=980.0),
                # Offline cabinet -> excluded
                PeerProbeSample("00423", 2.4, 64.0, online=False, event_epoch_sec=970.0),
                # Arrives after cutoff (out of order) -> excluded
                PeerProbeSample("00424", 2.5, 64.5, online=True, event_epoch_sec=1100.0),
                # Before cutoff but older than the freshness window -> excluded
                PeerProbeSample("00425", 2.3, 63.8, online=True, event_epoch_sec=600.0),
            ]
        }
        mux = SensorOutageMux(self.policy, self.baselines, peers)
        res = mux.resolve_probe(
            "00419", "ST-0012", "east-cbd", "CV-400Pro", "chilled_fresh_0_4c",
            None, None, event_epoch_sec=1000.0, cutoff_epoch_sec=1000.0,
        )
        self.assertEqual(res.fallback_tier, 2)
        self.assertEqual(res.qualified_peer_count, 2)
        self.assertEqual(res.excluded_peer_count, 3)
        self.assertIn("PEER_OFFLINE_EXCLUDED", self._collect_exclusion_reasons(mux))
        self.assertTrue(res.peer_estimate_trustworthy)

    def test_legacy_peer_without_timestamp_uses_fresh_flag(self) -> None:
        peers = {
            "east-cbd::CV-400Pro": [
                PeerProbeSample("00418", 2.2, 63.0, fresh=True, online=True, event_epoch_sec=None),
                PeerProbeSample("00420", 2.6, 65.0, fresh=True, online=True, event_epoch_sec=None),
                PeerProbeSample("00421", 2.5, 64.0, fresh=False, online=True, event_epoch_sec=None),
            ]
        }
        mux = SensorOutageMux(self.policy, self.baselines, peers)
        res = mux.resolve_probe(
            "00419", "ST-0012", "east-cbd", "CV-400Pro", "chilled_fresh_0_4c",
            None, None, 1000.0, 1020.0,
        )
        self.assertEqual(res.qualified_peer_count, 2)
        self.assertEqual(res.excluded_peer_count, 1)

    def test_large_peer_temp_spread_flags_untrustworthy_estimate(self) -> None:
        """Wide peer dispersion must block the estimate from normal restock ranking."""
        peers = {
            "east-cbd::CV-400Pro": [
                PeerProbeSample("00418", 1.5, 62.0, online=True, event_epoch_sec=950.0),
                PeerProbeSample("00420", 5.0, 64.0, online=True, event_epoch_sec=960.0),
                PeerProbeSample("00421", 2.1, 63.0, online=True, event_epoch_sec=970.0),
            ]
        }
        mux = SensorOutageMux(self.policy, self.baselines, peers)
        res = mux.resolve_probe(
            "00419", "ST-0012", "east-cbd", "CV-400Pro", "chilled_fresh_0_4c",
            None, None, 1000.0, 1000.0,
        )
        self.assertEqual(res.fallback_tier, 2)
        self.assertGreater(res.peer_temp_spread_c, 2.0)
        self.assertFalse(res.peer_estimate_trustworthy)
        self.assertEqual(res.confidence, 0.0)
        self.assertIn("PEER_TEMP_SPREAD_HIGH", res.reason_codes)
        self.assertIn("PEER_ESTIMATE_UNTRUSTWORTHY", res.reason_codes)
        # The numerical estimate is still returned for diagnostics.
        self.assertIsNotNone(res.resolved_temp_c)

    def test_large_peer_humidity_spread_flags_untrustworthy_estimate(self) -> None:
        peers = {
            "east-cbd::CV-400Pro": [
                PeerProbeSample("00418", 2.3, 45.0, online=True, event_epoch_sec=950.0),
                PeerProbeSample("00420", 2.5, 78.0, online=True, event_epoch_sec=960.0),
            ]
        }
        mux = SensorOutageMux(self.policy, self.baselines, peers)
        res = mux.resolve_probe(
            "00419", "ST-0012", "east-cbd", "CV-400Pro", "chilled_fresh_0_4c",
            None, None, 1000.0, 1000.0,
        )
        self.assertFalse(res.peer_estimate_trustworthy)
        self.assertIn("PEER_HUMIDITY_SPREAD_HIGH", res.reason_codes)

    def test_insufficient_qualified_peers_flags_untrustworthy(self) -> None:
        peers = {
            "east-cbd::CV-400Pro": [
                PeerProbeSample("00418", 2.3, 63.0, online=True, event_epoch_sec=950.0),
                PeerProbeSample("00424", 2.5, 64.5, online=True, event_epoch_sec=1100.0),
            ]
        }
        mux = SensorOutageMux(self.policy, self.baselines, peers)
        res = mux.resolve_probe(
            "00419", "ST-0012", "east-cbd", "CV-400Pro", "chilled_fresh_0_4c",
            None, None, 1000.0, 1000.0,
        )
        self.assertEqual(res.qualified_peer_count, 1)
        self.assertFalse(res.peer_estimate_trustworthy)
        self.assertIn("PEER_SAMPLE_INSUFFICIENT", res.reason_codes)

    def test_no_qualified_peers_falls_through_to_tier3(self) -> None:
        peers = {
            "east-cbd::CV-400Pro": [
                PeerProbeSample("00423", 2.4, 64.0, online=False, event_epoch_sec=970.0),
                PeerProbeSample("00425", 2.3, 63.8, online=True, event_epoch_sec=600.0),
            ]
        }
        mux = SensorOutageMux(self.policy, self.baselines, peers)
        res = mux.resolve_probe(
            "00419", "ST-0012", "east-cbd", "CV-400Pro", "chilled_fresh_0_4c",
            None, None, 1000.0, 1000.0,
        )
        self.assertEqual(res.fallback_tier, 3)
        self.assertEqual(res.excluded_peer_count, 2)
        self.assertIn("PEER_POOL_UNAVAILABLE", res.reason_codes)

    def test_policy_change_reevaluates_peer_eligibility_under_current_rules(self) -> None:
        """After a rule update/rollback, old peer qualification is void and re-judged."""
        peers = {
            "east-cbd::CV-400Pro": [
                PeerProbeSample("00418", 2.2, 63.0, online=True, event_epoch_sec=900.0),
                PeerProbeSample("00420", 2.6, 65.0, online=True, event_epoch_sec=920.0),
            ]
        }
        mux = SensorOutageMux(self.policy, self.baselines, peers)
        first = mux.resolve_probe(
            "00419", "ST-0012", "east-cbd", "CV-400Pro", "chilled_fresh_0_4c",
            None, None, 1000.0, 1000.0,
        )
        self.assertEqual(first.qualified_peer_count, 2)
        self.assertTrue(first.peer_estimate_trustworthy)

        # Tighten the freshness window: readings aged 80-100s become stale under new rules.
        tight_policy = OutagePolicyConfig(
            config_hash="hash-outage-v2-tight",
            max_probe_staleness_sec=50.0,
            temp_ood_bounds_c=self.policy.temp_ood_bounds_c,
            humidity_ood_bounds_pct=self.policy.humidity_ood_bounds_pct,
            min_qualified_peer_count=2,
        )
        mux.invalidate_for_policy(tight_policy)
        second = mux.resolve_probe(
            "00419", "ST-0012", "east-cbd", "CV-400Pro", "chilled_fresh_0_4c",
            None, None, 1000.0, 1000.0,
        )
        self.assertEqual(second.config_hash, "hash-outage-v2-tight")
        self.assertFalse(second.peer_cache_hit)
        # Both peers are now stale: Tier-2 pool is empty, fall through to Tier-3.
        self.assertEqual(second.fallback_tier, 3)
        self.assertEqual(second.excluded_peer_count, 2)

    def test_spread_limit_change_reevaluated_after_invalidation(self) -> None:
        peers = {
            "east-cbd::CV-400Pro": [
                PeerProbeSample("00418", 1.8, 60.0, online=True, event_epoch_sec=950.0),
                PeerProbeSample("00420", 3.2, 66.0, online=True, event_epoch_sec=960.0),
            ]
        }
        mux = SensorOutageMux(self.policy, self.baselines, peers)
        before = mux.resolve_probe(
            "00419", "ST-0012", "east-cbd", "CV-400Pro", "chilled_fresh_0_4c",
            None, None, 1000.0, 1000.0,
        )
        self.assertTrue(before.peer_estimate_trustworthy)

        loose_then_tight = OutagePolicyConfig(
            config_hash="hash-outage-v3-tight-spread",
            max_probe_staleness_sec=300.0,
            temp_ood_bounds_c=self.policy.temp_ood_bounds_c,
            humidity_ood_bounds_pct=self.policy.humidity_ood_bounds_pct,
            min_qualified_peer_count=2,
            peer_temp_spread_limit_c=1.0,
        )
        mux.invalidate_for_policy(loose_then_tight)
        after = mux.resolve_probe(
            "00419", "ST-0012", "east-cbd", "CV-400Pro", "chilled_fresh_0_4c",
            None, None, 1000.0, 1000.0,
        )
        self.assertAlmostEqual(after.peer_temp_spread_c, 1.4, places=5)
        self.assertFalse(after.peer_estimate_trustworthy)
        self.assertIn("PEER_TEMP_SPREAD_HIGH", after.reason_codes)

    def _collect_exclusion_reasons(self, mux: SensorOutageMux) -> list[str]:
        reasons: list[str] = []
        baseline = self.baselines["ST-0012"]
        for peer in mux._peer_groups["east-cbd::CV-400Pro"]:  # noqa: SLF001
            ok, reason = mux._is_peer_observation_eligible(  # noqa: SLF001
                peer=peer,
                zone_type="chilled_fresh_0_4c",
                store_baseline=baseline,
                cutoff_epoch_sec=1000.0,
            )
            if not ok:
                reasons.append(reason or "EXCLUDED")
        return reasons
