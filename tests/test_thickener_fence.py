from __future__ import annotations

import unittest
from decimal import Decimal

from bayer_mud_settle.slurry_window import MaskedSlurrySlot, SlurryTelemetryRecord
from bayer_mud_settle.thickener_fence import OreBoundsConfig, ThickenerFenceService


def _slot(
    vel: float = 1.9,
    rake: float = 45.0,
    pipe_kpa: float = 220.0,
    flow: float = 120.0,
    density: float = 1.38,
    si_al: float = 0.08,
    ore_grade: str = "STANDARD_BAUXITE",
    turnover: bool = False,
    valid: bool = True,
    seq: int = 1,
) -> MaskedSlurrySlot:
    rec = SlurryTelemetryRecord(
        event_ts_ms=1_700_000_000_000 + seq * 100,
        autoclave_id="AC-HP1",
        thickener_id="TH-01",
        sample_seq=seq,
        floc_dosage_gpt=52.0,
        solids_pct=9.8,
        caustic_ratio=1.5,
        temp_c=96.5,
        si_al_ratio=si_al,
        settling_velocity_m_h=vel,
        feed_flow_m3h=flow,
        rake_torque_pct=rake,
        feed_pipe_kpa=pipe_kpa,
        underflow_density_kg_l=density,
        ore_grade=ore_grade,
        bed_turnover_flag=turnover,
    )
    return MaskedSlurrySlot(
        key=rec.canonical_key(),
        record=rec,
        valid_mask=valid,
        effective_weight=Decimal("1.0") if valid else Decimal("0"),
        mask_reason="ACTIVE" if valid else "IDLE_OR_PADDING_SLOT",
    )


class TestThickenerFence(unittest.TestCase):
    def test_nominal_bauxite_passes_with_unit_multiplier(self) -> None:
        svc = ThickenerFenceService(OreBoundsConfig())
        verdict = svc.evaluate_slot(_slot())
        self.assertEqual(verdict.action, "PASSED")
        self.assertEqual(verdict.weight_multiplier, Decimal("1"))
        self.assertFalse(verdict.quarantined)

    def test_high_si_al_long_tail_slow_settling_ore_preserved(self) -> None:
        svc = ThickenerFenceService(OreBoundsConfig())
        slot = _slot(vel=0.32, si_al=0.168, ore_grade="HIGH_SI_AL")
        verdict = svc.evaluate_slot(slot)
        self.assertEqual(verdict.action, "LONG_TAIL_PRESERVED")
        self.assertTrue(verdict.long_tail_preserved)
        self.assertFalse(verdict.quarantined)
        self.assertGreaterEqual(verdict.weight_multiplier, Decimal("0.85"))

    def test_standard_ore_low_velocity_anomaly_downweighted(self) -> None:
        svc = ThickenerFenceService(OreBoundsConfig())
        slot = _slot(vel=0.32, si_al=0.075, ore_grade="STANDARD_BAUXITE")
        verdict = svc.evaluate_slot(slot)
        self.assertEqual(verdict.action, "DOWNWEIGHTED")
        self.assertFalse(verdict.long_tail_preserved)
        self.assertLess(verdict.weight_multiplier, Decimal("0.85"))

    def test_pipe_plug_fault_quarantined(self) -> None:
        svc = ThickenerFenceService(OreBoundsConfig())
        slot = _slot(pipe_kpa=510.0, flow=3.0)
        verdict = svc.evaluate_slot(slot)
        self.assertEqual(verdict.action, "QUARANTINED")
        self.assertTrue(verdict.quarantined)
        self.assertEqual(verdict.weight_multiplier, Decimal("0"))
        self.assertIn("PIPE_PLUG_FAULT", verdict.reasons)

    def test_severe_bed_turnover_multi_indicator_quarantined_and_single_downweighted(self) -> None:
        svc = ThickenerFenceService(OreBoundsConfig())
        severe = _slot(turnover=True, rake=88.0, density=1.65)
        v_sev = svc.evaluate_slot(severe)
        self.assertTrue(v_sev.quarantined)
        self.assertEqual(v_sev.weight_multiplier, Decimal("0"))

        single = _slot(turnover=True, rake=55.0, density=1.40)
        v_one = svc.evaluate_slot(single)
        self.assertEqual(v_one.action, "DOWNWEIGHTED")
        self.assertEqual(v_one.weight_multiplier, Decimal("0.05"))

    def test_unphysical_settling_velocity_quarantined(self) -> None:
        svc = ThickenerFenceService(OreBoundsConfig())
        too_high = svc.evaluate_slot(_slot(vel=25.0))
        too_low = svc.evaluate_slot(_slot(vel=0.01))
        self.assertTrue(too_high.quarantined)
        self.assertTrue(too_low.quarantined)

    def test_batch_report_counts_all_categories(self) -> None:
        svc = ThickenerFenceService(OreBoundsConfig())
        slots = [
            _slot(seq=1),
            _slot(seq=2, vel=0.35, si_al=0.16, ore_grade="DIASPORE_HARD"),
            _slot(seq=3, pipe_kpa=520.0, flow=2.0),
            _slot(seq=4, rake=78.0),
            _slot(seq=5, valid=False),
        ]
        rep = svc.evaluate_slots(slots)
        self.assertEqual(rep.total_evaluated, 5)
        self.assertEqual(rep.long_tail_preserved_count, 1)
        self.assertEqual(rep.quarantined_count, 1)
        self.assertEqual(rep.downweighted_count, 1)
        self.assertEqual(rep.passed_count, 2)


if __name__ == "__main__":
    unittest.main()
