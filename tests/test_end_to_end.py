import json
from pathlib import Path
import tempfile
import threading
import unittest
import urllib.error
import urllib.request

from cold_vending_feats.cli import main as cli_main
from cold_vending_feats.http_service import run_http_server
from cold_vending_feats.pipeline import ColdVendingFeaturePipeline, load_json_file
from cold_vending_feats.sensor_outage_mux import (
    OutagePolicyConfig,
    PeerProbeSample,
    SensorOutageMux,
    StoreBaselineRecord,
)


def _repo_root() -> Path:
    return Path(__file__).resolve().parents[1]


class TestColdVendingEndToEnd(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self._tmp.name)
        self.db_path = self.tmp_dir / "e2e.sqlite3"
        self.export_path = self.tmp_dir / "audit_export.json"
        self.pipeline = ColdVendingFeaturePipeline(
            db_path=self.db_path,
            policy_path=_repo_root() / "configs" / "vending_feat_policy.json",
            baselines_path=_repo_root() / "configs" / "cabinet_baselines.json",
            audit_export_path=self.export_path,
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_sample_stream_truncation_conversion_and_batch_invariance(self) -> None:
        sample = load_json_file(_repo_root() / "sample_data" / "cabinet_telemetry_stream.json")
        res = self.pipeline.extract_restock_frames(
            events=sample["telemetry_events"],
            cutoff_ts=sample["cutoff_ts"],
            record_audit=True,
        )
        self.assertEqual(res["truncated_future_count"], 1)
        self.assertEqual(res["leading_zero_cabinet_count"], 3)
        self.assertLess(res["batch_invariance_max_diff"], 1e-6)

        by_id = {f["cabinet_id"]: f for f in res["frames"]}
        self.assertIn("00419", by_id)
        self.assertIn("00082", by_id)
        self.assertAlmostEqual(by_id["00419"]["resolved_temp_c"], 2.5, places=4)
        self.assertEqual(by_id["00419"]["door_open_freq_hr"], 12.0)
        self.assertEqual(by_id["00082"]["fallback_tier"], 2)
        self.assertIn("temp_delta_c", by_id["00082"]["zero_variance_channels"])

    def test_degraded_outage_sample_and_atomic_audit_export(self) -> None:
        outage = load_json_file(_repo_root() / "sample_data" / "probe_outage_scenarios.json")
        res = self.pipeline.extract_restock_frames(
            events=outage["outage_cases"],
            cutoff_ts=outage["cutoff_ts"],
            record_audit=True,
        )
        by_id = {f["cabinet_id"]: f for f in res["frames"]}
        self.assertEqual(by_id["00419"]["fallback_tier"], 2)
        self.assertTrue(by_id["00419"]["ood_rejected"])
        self.assertEqual(by_id["00905"]["fallback_tier"], 3)
        self.assertEqual(by_id["00999"]["fallback_tier"], 0)
        self.assertTrue(by_id["00999"]["ood_rejected"])

        # Store-facing restock disposition: faulty cabinets with usable estimates still
        # rank, while cabinets whose temp/humidity cannot be estimated go to inspection.
        self.assertEqual(by_id["00419"]["restock_status"], "restock_ready")
        self.assertTrue(by_id["00419"]["restock_eligible"])
        self.assertEqual(by_id["00905"]["restock_status"], "restock_ready")
        self.assertEqual(by_id["00999"]["restock_status"], "manual_inspection_pending")
        self.assertFalse(by_id["00999"]["restock_eligible"])
        self.assertFalse(by_id["00999"]["in_restock_ranking"])
        self.assertIsNone(by_id["00999"]["restock_urgency_score"])
        self.assertEqual(res["manual_inspection_pending_cabinets"], ["00999"])
        self.assertEqual(res["ranking_cabinet_count"], 2)

        export_res = self.pipeline.export_audit_snapshot()
        self.assertTrue(export_res["chain_valid"])
        self.assertTrue(self.export_path.is_file())

    def _wide_spread_mux(self) -> SensorOutageMux:
        policy = OutagePolicyConfig(
            config_hash=self.pipeline.outage_mux.active_config_hash,
            max_probe_staleness_sec=300.0,
            temp_ood_bounds_c={"chilled_fresh_0_4c": (-5.0, 14.0)},
            humidity_ood_bounds_pct=(15.0, 98.0),
            probe_zscore_ood_limit=4.5,
            min_qualified_peer_count=2,
            peer_temp_spread_limit_c=2.0,
            peer_humidity_spread_limit_pct=12.0,
        )
        baselines = {
            "ST-0012": StoreBaselineRecord(
                "ST-0012", "chilled_fresh_0_4c", 2.4, 0.65, 64.0, 8.5, 0.62
            ),
            "ST-0103": StoreBaselineRecord(
                "ST-0103", "dairy_cold_1_5c", 2.9, 0.55, 68.0, 6.4, 0.66
            ),
        }
        # Cutoff 2026-12-06T12:00+08 -> 1796529600; readings stay inside the 300s window.
        peers = {
            "east-cbd::CV-400Pro": [
                PeerProbeSample("00418", 1.6, 62.0, online=True, event_epoch_sec=1796529480.0),
                PeerProbeSample("00420", 4.8, 64.0, online=True, event_epoch_sec=1796529520.0),
                PeerProbeSample("00421", 2.0, 63.0, online=True, event_epoch_sec=1796529540.0),
            ]
        }
        return SensorOutageMux(policy, baselines, peers)

    def test_wide_peer_spread_holds_cabinet_out_of_restock_ranking(self) -> None:
        self.pipeline.outage_mux = self._wide_spread_mux()
        outage = load_json_file(_repo_root() / "sample_data" / "probe_outage_scenarios.json")
        res = self.pipeline.extract_restock_frames(
            events=outage["outage_cases"],
            cutoff_ts=outage["cutoff_ts"],
            record_audit=False,
        )
        by_id = {f["cabinet_id"]: f for f in res["frames"]}
        held = by_id["00419"]
        self.assertEqual(held["fallback_tier"], 2)
        self.assertFalse(held["peer_estimate_trustworthy"])
        self.assertGreater(held["peer_temp_spread_c"], 2.0)
        self.assertIn("PEER_TEMP_SPREAD_HIGH", held["probe_reasons"])
        self.assertEqual(held["restock_status"], "peer_review_hold")
        self.assertFalse(held["restock_eligible"])
        self.assertFalse(held["in_restock_ranking"])
        self.assertIsNone(held["restock_urgency_score"])
        self.assertEqual(held["probe_confidence"], 0.0)
        # The numerical estimate survives for diagnostics even though ranking is blocked.
        self.assertIsNotNone(held["resolved_temp_c"])
        self.assertEqual(res["peer_review_hold_cabinets"], ["00419"])
        self.assertNotIn("00419", res["manual_inspection_pending_cabinets"])
        # The other two cabinets: 00905 still ranks via Tier-3, 00999 stays pending review.
        self.assertEqual(res["ranking_cabinet_count"], 1)
        self.assertEqual(res["manual_inspection_pending_cabinets"], ["00999"])

    def test_peer_eligibility_fixture_separates_hold_and_inspection(self) -> None:
        fixture = load_json_file(_repo_root() / "sample_data" / "peer_eligibility_scenarios.json")
        res = self.pipeline.extract_restock_frames(
            events=fixture["outage_cases"],
            cutoff_ts=fixture["cutoff_ts"],
            record_audit=False,
            peer_group_overrides=fixture["peer_group_overrides"],
        )
        by_id = {f["cabinet_id"]: f for f in res["frames"]}

        held = by_id["00501"]
        self.assertEqual(held["restock_status"], "peer_review_hold")
        self.assertFalse(held["restock_eligible"])
        self.assertIsNone(held["restock_urgency_score"])
        self.assertGreater(held["peer_temp_spread_c"], 2.0)
        # Future-dated and offline peers never enter the qualified aggregate.
        self.assertEqual(held["qualified_peer_count"], 3)
        self.assertGreaterEqual(held["excluded_peer_count"], 2)
        self.assertIn("PEER_TEMP_SPREAD_HIGH", held["probe_reasons"])

        pending = by_id["00502"]
        # Every same-model peer is offline/stale and the store has no quiet baseline, so
        # neither temperature nor humidity can be estimated: pending inspection, no ranking.
        self.assertEqual(pending["fallback_tier"], 0)
        self.assertEqual(pending["restock_status"], "manual_inspection_pending")
        self.assertFalse(pending["restock_eligible"])
        self.assertIsNone(pending["restock_urgency_score"])
        self.assertIsNone(pending["resolved_temp_c"])
        self.assertIsNone(pending["resolved_humidity_pct"])
        # Both same-model peers were rejected (offline + stale), surfaced as diagnostics.
        self.assertEqual(pending["excluded_peer_count"], 2)
        self.assertIn("PEER_POOL_UNAVAILABLE", pending["probe_reasons"])

        self.assertEqual(res["peer_review_hold_cabinets"], ["00501"])
        self.assertEqual(res["manual_inspection_pending_cabinets"], ["00502"])
        # One cabinet is held for peer review and the other pending inspection, so the
        # normal restock ranking pool is empty for this extraction batch.
        self.assertEqual(res["ranking_cabinet_count"], 0)
        # Standing mux state is restored after the scoped override call.
        follow_up = self.pipeline.extract_restock_frames(
            events=load_json_file(
                _repo_root() / "sample_data" / "probe_outage_scenarios.json"
            )["outage_cases"],
            cutoff_ts=fixture["cutoff_ts"],
            record_audit=False,
        )
        follow_419 = {f["cabinet_id"]: f for f in follow_up["frames"]}["00419"]
        self.assertTrue(follow_419["restock_eligible"])

    def test_policy_republish_forces_peer_requalification(self) -> None:
        outage = load_json_file(_repo_root() / "sample_data" / "probe_outage_scenarios.json")
        first = self.pipeline.extract_restock_frames(
            events=outage["outage_cases"],
            cutoff_ts=outage["cutoff_ts"],
            record_audit=False,
        )
        first_419 = {f["cabinet_id"]: f for f in first["frames"]}["00419"]
        self.assertEqual(first_419["fallback_tier"], 2)
        self.assertTrue(first_419["peer_estimate_trustworthy"])

        new_policy = load_json_file(_repo_root() / "configs" / "vending_feat_policy.json")
        new_policy["policy_tag"] = "fresh-vending-peer-gate-tight"
        new_policy["peer_eligibility_gate"] = {
            "min_qualified_peer_count": 2,
            "peer_temp_spread_limit_c": 0.1,
            "peer_humidity_spread_limit_pct": 12.0,
        }
        pub = self.pipeline.publish_policy(new_policy, expected_version=1, actor="e2e_gate")
        self.assertEqual(pub["version"], 2)
        self.assertEqual(self.pipeline.outage_mux.peer_cache_size, 0)

        second = self.pipeline.extract_restock_frames(
            events=outage["outage_cases"],
            cutoff_ts=outage["cutoff_ts"],
            record_audit=False,
        )
        second_419 = {f["cabinet_id"]: f for f in second["frames"]}["00419"]
        self.assertEqual(second_419["config_hash"], pub["config_hash"])
        self.assertFalse(second_419["peer_estimate_trustworthy"])
        self.assertIn("PEER_TEMP_SPREAD_HIGH", second_419["probe_reasons"])
        self.assertEqual(second_419["restock_status"], "peer_review_hold")
        self.assertFalse(second_419["in_restock_ranking"])

        # Rolling back to the v1 payload restores the original gate and re-qualifies peers.
        rollback = self.pipeline.rollback_policy(target_version=1, expected_version=2)
        self.assertEqual(rollback["version"], 3)
        third = self.pipeline.extract_restock_frames(
            events=outage["outage_cases"],
            cutoff_ts=outage["cutoff_ts"],
            record_audit=False,
        )
        third_419 = {f["cabinet_id"]: f for f in third["frames"]}["00419"]
        self.assertTrue(third_419["peer_estimate_trustworthy"])
        self.assertEqual(third_419["restock_status"], "restock_ready")
        self.assertTrue(third_419["in_restock_ranking"])

    def test_policy_upgrade_invalidates_downstream_caches(self) -> None:
        sample = load_json_file(_repo_root() / "sample_data" / "cabinet_telemetry_stream.json")
        first = self.pipeline.extract_restock_frames(sample["telemetry_events"], sample["cutoff_ts"])
        old_hash = first["config_hash"]
        self.assertGreater(self.pipeline.schema_bridge.cache_size, 0)
        self.pipeline.audit_ledger.summarize()
        self.assertGreater(self.pipeline.audit_ledger.summary_cache_size, 0)

        new_policy = load_json_file(_repo_root() / "configs" / "vending_feat_policy.json")
        new_policy["policy_tag"] = "fresh-vending-v4-rebin"
        new_policy["temp_bin_edges_c"] = [-20.0, 0.0, 2.0, 5.0, 15.0]
        pub = self.pipeline.publish_policy(new_policy, expected_version=1, actor="e2e_test")
        self.assertEqual(pub["version"], 2)
        self.assertNotEqual(pub["config_hash"], old_hash)
        self.assertEqual(self.pipeline.schema_bridge.cache_size, 0)
        self.assertEqual(self.pipeline.outage_mux.peer_cache_size, 0)
        self.assertEqual(self.pipeline.audit_ledger.summary_cache_size, 0)
        self.assertEqual(
            set(pub["invalidated_modules"]),
            {"probe_schema_bridge", "sensor_outage_mux", "vending_feat_audit"},
        )

    def test_drift_eval_on_sample_slices(self) -> None:
        slices = load_json_file(_repo_root() / "sample_data" / "drift_eval_slices.json")
        report = self.pipeline.evaluate_drift(slices)
        self.assertEqual(report["psi"]["status_code"], "OK")
        self.assertEqual(report["overall_leak_count"], 1)
        self.assertEqual(report["cohort_status_summary"]["empty-maintenance-cohort"], "EMPTY_COHORT")
        self.assertEqual(report["cohort_status_summary"]["quiet-night-zero-pos"], "NO_POSITIVE_SAMPLES")
        self.assertIn("LEAKAGE_DETECTED", report["alert_codes"])

    def test_cli_demo_and_degraded_commands_succeed(self) -> None:
        rc_demo = cli_main(["--db-path", str(self.db_path), "demo"])
        rc_deg = cli_main(["--db-path", str(self.db_path), "degraded"])
        self.assertEqual(rc_demo, 0)
        self.assertEqual(rc_deg, 0)

    def test_http_api_roundtrip_and_conflict_status(self) -> None:
        server = run_http_server(self.pipeline, host="127.0.0.1", port=0)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/healthz", timeout=3) as resp:
                self.assertEqual(resp.status, 200)
                health = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(health["status"], "ok")

            with urllib.request.urlopen(f"http://127.0.0.1:{port}/routes", timeout=3) as resp:
                routes = json.loads(resp.read().decode("utf-8"))["routes"]
                self.assertGreaterEqual(len(routes), 12)

            new_policy = load_json_file(_repo_root() / "configs" / "vending_feat_policy.json")
            req = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/policy/publish",
                data=json.dumps({"expected_version": 99, "policy": new_policy}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with self.assertRaises(urllib.error.HTTPError) as http_err:
                urllib.request.urlopen(req, timeout=3)
            self.assertEqual(http_err.exception.code, 409)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)
