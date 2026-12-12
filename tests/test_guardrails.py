from __future__ import annotations

import unittest
from decimal import Decimal

from bayer_mud_settle.pipeline import BayerMudSettlePipeline
from bayer_mud_settle.overflow_probe import generate_synthetic_slurries
from bayer_mud_settle.slurry_window import MaskedSlurrySlot, SlurryTelemetryRecord
from bayer_mud_settle.thickener_fence import OreBoundsConfig, ThickenerFenceService

W_START = 1_700_000_000_000


def _slot(seq: int = 1, **overrides) -> MaskedSlurrySlot:
    params: dict[str, object] = dict(
        event_ts_ms=W_START + seq * 1000,
        autoclave_id="AC-HP1",
        thickener_id="TH-01",
        sample_seq=seq,
        floc_dosage_gpt=52.0,
        solids_pct=9.8,
        caustic_ratio=1.5,
        temp_c=96.5,
        si_al_ratio=0.085,
        settling_velocity_m_h=1.9,
    )
    params.update(overrides)
    rec = SlurryTelemetryRecord(**params)  # type: ignore[arg-type]
    return MaskedSlurrySlot(rec.canonical_key(), rec, True, Decimal("1.0"), "ACTIVE")


class TestFaultExtremeTailGuard(unittest.TestCase):
    def setUp(self) -> None:
        self.fence = ThickenerFenceService(OreBoundsConfig())

    def test_fault_extreme_si_al_with_high_rake_does_not_lift_tail(self) -> None:
        for kwargs in (
            {"si_al_ratio": 999999.0, "rake_torque_pct": 79.0, "settling_velocity_m_h": 0.42},
            {"si_al_ratio": 1e120, "rake_torque_pct": 82.0, "settling_velocity_m_h": 0.50},
            {"si_al_ratio": 999999.0, "rake_torque_pct": 45.0, "settling_velocity_m_h": 0.42},
            {"si_al_ratio": -999.0, "rake_torque_pct": 45.0, "settling_velocity_m_h": 0.42},
        ):
            with self.subTest(kwargs=kwargs):
                verdict = self.fence.evaluate_slot(_slot(seq=100 + len(kwargs), **kwargs))
                self.assertFalse(verdict.long_tail_preserved)
                self.assertNotEqual(verdict.action, "LONG_TAIL_PRESERVED")
                self.assertIn("SI_AL_ANALYZER_FAULT", verdict.reasons)

    def test_fault_extreme_weight_never_exceeds_normal_counterfactual(self) -> None:
        attack = self.fence.evaluate_slot(
            _slot(seq=111, si_al_ratio=999999.0, rake_torque_pct=79.0, settling_velocity_m_h=0.42)
        )
        normal = self.fence.evaluate_slot(
            _slot(seq=111, si_al_ratio=0.085, rake_torque_pct=79.0, settling_velocity_m_h=0.42)
        )
        self.assertLessEqual(attack.weight_multiplier, normal.weight_multiplier)
        self.assertLess(attack.weight_multiplier, Decimal("0.85"))

    def test_genuine_long_tail_still_protected_above_floor(self) -> None:
        tagged = self.fence.evaluate_slot(
            _slot(seq=201, settling_velocity_m_h=0.32, si_al_ratio=0.168, ore_grade="HIGH_SI_AL")
        )
        ratio_only = self.fence.evaluate_slot(
            _slot(seq=202, settling_velocity_m_h=0.50, si_al_ratio=0.150)
        )
        self.assertEqual(tagged.action, "LONG_TAIL_PRESERVED")
        self.assertTrue(tagged.long_tail_preserved)
        self.assertGreaterEqual(tagged.weight_multiplier, Decimal("0.85"))
        self.assertEqual(ratio_only.action, "LONG_TAIL_PRESERVED")
        self.assertGreaterEqual(ratio_only.weight_multiplier, Decimal("0.85"))

    def test_mechanical_stress_blocks_full_tail_floor(self) -> None:
        verdict = self.fence.evaluate_slot(
            _slot(seq=203, settling_velocity_m_h=0.42, si_al_ratio=0.168,
                  ore_grade="HIGH_SI_AL", rake_torque_pct=79.0)
        )
        self.assertEqual(verdict.action, "LONG_TAIL_PRESERVED")
        self.assertLess(verdict.weight_multiplier, Decimal("0.85"))
        self.assertIn("ELEVATED_RAKE_TORQUE", verdict.reasons)

    def test_tag_corroborated_faulty_analyzer_gets_discounted_suspected_tail(self) -> None:
        for si in (1e120, 999999.0, float("nan")):
            with self.subTest(si=si):
                verdict = self.fence.evaluate_slot(
                    _slot(seq=210, settling_velocity_m_h=0.42, si_al_ratio=si, ore_grade="HIGH_SI_AL")
                )
                self.assertEqual(verdict.action, "LONG_TAIL_SUSPECTED")
                self.assertEqual(verdict.weight_multiplier, Decimal("0.5"))
                self.assertFalse(verdict.quarantined)


class TestFullyMissingAndSignalGuards(unittest.TestCase):
    def setUp(self) -> None:
        self.fence = ThickenerFenceService(OreBoundsConfig())

    def test_all_channels_missing_quarantined(self) -> None:
        verdict = self.fence.evaluate_slot(_slot(
            seq=301, floc_dosage_gpt=-999.0, solids_pct=-9999.0, caustic_ratio=999999.0,
            temp_c=-999.0, si_al_ratio=-999.0, settling_velocity_m_h=-999.0,
        ))
        self.assertEqual(verdict.action, "QUARANTINED")
        self.assertTrue(verdict.quarantined)
        self.assertEqual(verdict.weight_multiplier, Decimal("0"))
        self.assertIn("FULLY_MISSING_TELEMETRY", verdict.reasons)

    def test_all_feature_channels_missing_but_target_present_quarantined(self) -> None:
        verdict = self.fence.evaluate_slot(_slot(
            seq=302, floc_dosage_gpt=-999.0, solids_pct=-999.0, caustic_ratio=-999.0,
            temp_c=-999.0, si_al_ratio=-999.0, settling_velocity_m_h=0.9,
        ))
        self.assertEqual(verdict.action, "QUARANTINED")
        self.assertEqual(verdict.weight_multiplier, Decimal("0"))
        self.assertIn("ALL_FEATURE_CHANNELS_MISSING", verdict.reasons)

    def test_nan_inf_frame_quarantined(self) -> None:
        verdict = self.fence.evaluate_slot(_slot(
            seq=303, floc_dosage_gpt=float("nan"), solids_pct=float("inf"),
            caustic_ratio=-9999.0, temp_c=float("nan"), si_al_ratio=float("nan"),
            settling_velocity_m_h=float("nan"),
        ))
        self.assertTrue(verdict.quarantined)
        self.assertEqual(verdict.weight_multiplier, Decimal("0"))

    def test_severe_single_rake_and_density_indicators_quarantined(self) -> None:
        rake = self.fence.evaluate_slot(_slot(seq=310, rake_torque_pct=96.0))
        density = self.fence.evaluate_slot(_slot(seq=311, underflow_density_kg_l=1.75))
        torque_spike = self.fence.evaluate_slot(_slot(seq=312, rake_torque_pct=1e120))
        for verdict, reason in (
            (rake, "RAKE_TORQUE_CRITICAL_OVERLOAD"),
            (density, "UNDERFLOW_DENSITY_CRITICAL_SPIKE"),
            (torque_spike, "RAKE_TORQUE_CRITICAL_OVERLOAD"),
        ):
            self.assertEqual(verdict.action, "QUARANTINED")
            self.assertTrue(verdict.quarantined)
            self.assertEqual(verdict.weight_multiplier, Decimal("0"))
            self.assertIn(reason, verdict.reasons)

    def test_torque_disconnect_sentinels_and_nan_detected(self) -> None:
        for rake in (-999.0, -9999.0, float("nan"), -3.0):
            with self.subTest(rake=rake):
                verdict = self.fence.evaluate_slot(_slot(seq=320, rake_torque_pct=rake))
                self.assertEqual(verdict.action, "DOWNWEIGHTED")
                self.assertEqual(verdict.weight_multiplier, Decimal("0.05"))
                self.assertTrue(any(r.startswith("RAKE_TORQUE_SIGNAL") for r in verdict.reasons))

    def test_torque_loss_plus_bed_turnover_quarantined(self) -> None:
        verdict = self.fence.evaluate_slot(
            _slot(seq=321, bed_turnover_flag=True, rake_torque_pct=-999.0)
        )
        self.assertEqual(verdict.action, "QUARANTINED")
        self.assertEqual(verdict.weight_multiplier, Decimal("0"))
        self.assertIn("RAKE_TORQUE_SIGNAL_LOST", verdict.reasons)
        self.assertIn("BED_TURNOVER_FLAG", verdict.reasons)

    def test_ordinary_single_turnover_still_floor_downweight(self) -> None:
        verdict = self.fence.evaluate_slot(
            _slot(seq=322, bed_turnover_flag=True, rake_torque_pct=55.0, underflow_density_kg_l=1.40)
        )
        self.assertEqual(verdict.action, "DOWNWEIGHTED")
        self.assertEqual(verdict.weight_multiplier, Decimal("0.05"))
        self.assertFalse(verdict.quarantined)

    def test_batch_report_exposes_new_guard_counts(self) -> None:
        slots = [
            _slot(seq=1),
            _slot(seq=2, settling_velocity_m_h=0.32, si_al_ratio=0.16, ore_grade="DIASPORE_HARD"),
            _slot(seq=3, floc_dosage_gpt=-999.0, solids_pct=-999.0, caustic_ratio=-999.0,
                  temp_c=-999.0, si_al_ratio=-999.0, settling_velocity_m_h=-999.0),
            _slot(seq=4, rake_torque_pct=97.0),
            _slot(seq=5, si_al_ratio=1e120, ore_grade="HIGH_SI_AL", settling_velocity_m_h=0.4),
        ]
        report = self.fence.evaluate_slots(slots)
        self.assertEqual(report.quarantined_count, 2)
        self.assertEqual(report.fully_missing_count, 1)
        self.assertEqual(report.critical_quarantine_count, 1)
        self.assertEqual(report.suspected_long_tail_count, 1)
        self.assertEqual(report.analyzer_fault_tail_blocked_count, 1)
        self.assertEqual(report.long_tail_preserved_count, 1)


class TestPipelineGuardrailReconciliation(unittest.TestCase):
    def test_fully_missing_frames_do_not_skew_batch_reconciliation(self) -> None:
        normal = generate_synthetic_slurries(24, window_start_ms=W_START, seed=77, include_faults=False)
        missing = [
            SlurryTelemetryRecord(W_START + 5000, "AC-HP1", "TH-01", 9001,
                                  -999.0, -9999.0, 999999.0, -999.0, -999.0, -999.0),
            SlurryTelemetryRecord(W_START + 5100, "AC-HP1", "TH-01", 9002,
                                  -999.0, -999.0, -999.0, -999.0, -999.0, 0.90),
        ]
        clean = BayerMudSettlePipeline(db_path=":memory:")
        dirty = BayerMudSettlePipeline(db_path=":memory:")
        try:
            r_clean = clean.align_batch("tg-clean", normal, slot_id="tg", window_start_ms=W_START, rule_version="floc-v1")
            r_dirty = dirty.align_batch("tg-dirty", normal + missing, slot_id="tg", window_start_ms=W_START, rule_version="floc-v1")
            self.assertEqual(r_dirty["fence"]["quarantined"], 2)
            self.assertEqual(r_clean["reduction"]["valid_count"], r_dirty["reduction"]["valid_count"])
            self.assertEqual(r_clean["reduction"]["weight_sum"], r_dirty["reduction"]["weight_sum"])
            self.assertEqual(r_clean["reduction"]["canonical_digest"], r_dirty["reduction"]["canonical_digest"])
            self.assertEqual(r_clean["receipt"]["model_state"]["weights"], r_dirty["receipt"]["model_state"]["weights"])
            self.assertEqual(r_clean["reconciliation"]["post_step_rmse"], r_dirty["reconciliation"]["post_step_rmse"])
        finally:
            clean.close()
            dirty.close()

    def test_null_encoded_fully_missing_mapping_frame_is_isolated(self) -> None:
        normal_dicts = [r.to_dict() for r in generate_synthetic_slurries(
            12, window_start_ms=W_START, seed=55, include_faults=False
        )]
        null_frame = {
            "event_ts_ms": W_START + 8800, "autoclave_id": "AC-HP1", "thickener_id": "TH-01",
            "sample_seq": 9901,
            "floc_dosage_gpt": None, "solids_pct": None, "caustic_ratio": None,
            "temp_c": None, "si_al_ratio": None, "settling_velocity_m_h": None,
        }
        pipeline = BayerMudSettlePipeline(db_path=":memory:")
        try:
            response = pipeline.align_batch(
                "tg-null-missing", normal_dicts + [null_frame], slot_id="tg-null",
                window_start_ms=W_START, rule_version="floc-v1",
            )
            self.assertGreaterEqual(response["fence"]["quarantined"], 1)
            self.assertGreaterEqual(response["fence"]["fully_missing"], 1)
            # 正常 12 条全部有效（合成记录无故障/掩码），空帧不增加有效计数
            self.assertEqual(response["reduction"]["valid_count"], 12)
        finally:
            pipeline.close()

    def test_guardrail_report_all_checks_pass(self) -> None:
        pipeline = BayerMudSettlePipeline(db_path=":memory:")
        try:
            report = pipeline.run_guardrail_check()
            failed = [c["id"] for c in report["checks"] if not c["passed"]]
            self.assertEqual(failed, [], msg=f"Failed guard checks: {failed}")
            self.assertTrue(report["overall_passed"])
            self.assertEqual(report["check_count"], report["passed_count"])
        finally:
            pipeline.close()


if __name__ == "__main__":
    unittest.main()
