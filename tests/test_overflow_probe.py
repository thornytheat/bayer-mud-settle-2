from __future__ import annotations

import unittest
from decimal import Decimal

from bayer_mud_settle.autoclave_agg import AutoclaveAggService
from bayer_mud_settle.clarify_step import ClarifyStepService, load_step_params_from_dict
from bayer_mud_settle.floc_calibrate import FlocCalibrateService, load_rule_profiles_from_dict
from bayer_mud_settle.overflow_probe import OverflowProbeService, generate_synthetic_slurries
from bayer_mud_settle.pipeline import load_default_configs
from bayer_mud_settle.slurry_window import SlurryWindowService, WindowSpec
from bayer_mud_settle.thickener_fence import ThickenerFenceService, load_ore_bounds_from_dict


def _make_probe() -> tuple[OverflowProbeService, ClarifyStepService, FlocCalibrateService, ThickenerFenceService, AutoclaveAggService]:
    th_cfg, ore_cfg = load_default_configs()
    cal = FlocCalibrateService(load_rule_profiles_from_dict(th_cfg), active_version="floc-v1")
    fence = ThickenerFenceService(load_ore_bounds_from_dict(ore_cfg))
    agg = AutoclaveAggService(precision=48)
    step = ClarifyStepService(load_step_params_from_dict(th_cfg), precision=48)
    probe = OverflowProbeService(cal, fence, agg, step)
    return probe, step, cal, fence, agg


class TestOverflowProbe(unittest.TestCase):
    def test_five_mode_parity_passes_within_1e_minus_12_tolerance(self) -> None:
        probe, step, _, _, _ = _make_probe()
        w_start = 1_700_000_000_000
        records = generate_synthetic_slurries(45, window_start_ms=w_start, seed=1405, include_faults=True)
        w_spec = WindowSpec(window_start_ms=w_start, window_end_ms=w_start + 300_000)
        init = step.create_initial_state("floc-v1")

        report = probe.verify_five_mode_parity(records, w_spec, init, tolerance=Decimal("1e-12"))
        self.assertTrue(report.passed)
        self.assertTrue(report.all_digests_identical)
        self.assertLessEqual(report.max_moment_diff, Decimal("1e-12"))
        self.assertLessEqual(report.max_param_diff, Decimal("1e-12"))
        self.assertEqual(len(report.modes), 5)

    def test_reconciliation_reports_pre_and_post_step_rmse_improvement(self) -> None:
        probe, step, cal, fence, agg = _make_probe()
        w_start = 1_700_000_000_000
        records = generate_synthetic_slurries(30, window_start_ms=w_start, seed=303, include_faults=False)
        w_spec = WindowSpec(window_start_ms=w_start, window_end_ms=w_start + 300_000)
        part = SlurryWindowService(w_spec).partition_window(records)
        slots = part.all_slots()
        cal_res = cal.calibrate_slots(slots, rule_version="floc-v1")
        f_res = fence.evaluate_slots(slots)
        snap = agg.reduce_shard(cal_res.vectors, f_res.verdict_by_key(), shard_id="rec-1")
        init = step.create_initial_state("floc-v1")
        out = step.apply_micro_batches(init, [snap], reference_snapshot=snap)

        rec = probe.reconcile_step("rec-1", snap, out)
        self.assertTrue(rec.improved)
        self.assertLessEqual(rec.post_step_rmse, rec.pre_step_rmse)
        self.assertEqual(rec.valid_samples, snap.valid_count)

    def test_benchmark_reports_throughput_p95_and_tracemalloc_memory(self) -> None:
        probe, _, _, _, _ = _make_probe()
        metrics = probe.run_benchmark(slurries=90, window_size=30)
        self.assertEqual(metrics.slurries_processed, 90)
        self.assertEqual(metrics.windows_executed, 3)
        self.assertGreater(metrics.throughput_slurries_per_sec, 0.0)
        self.assertGreaterEqual(metrics.p95_ms, metrics.p50_ms)
        self.assertGreater(metrics.peak_kb, 0.0)

    def test_synthetic_generator_includes_padding_high_si_al_and_faults(self) -> None:
        records = generate_synthetic_slurries(50, seed=1405, include_faults=True)
        self.assertEqual(len(records), 50)
        self.assertTrue(any(r.is_idle_slot for r in records))
        self.assertTrue(any(r.ore_grade == "HIGH_SI_AL" for r in records))
        self.assertTrue(any(r.bed_turnover_flag for r in records))
        self.assertTrue(any(r.feed_pipe_kpa >= 480.0 and r.feed_flow_m3h <= 6.0 for r in records))

    def test_benchmark_scales_linearly_without_quadratic_explosion(self) -> None:
        probe, _, _, _, _ = _make_probe()
        small = probe.run_benchmark(slurries=60, window_size=30)
        large = probe.run_benchmark(slurries=180, window_size=30)
        self.assertEqual(large.windows_executed, 6)
        self.assertGreater(large.throughput_slurries_per_sec, small.throughput_slurries_per_sec * 0.25)

    def test_invalid_benchmark_arguments_rejected(self) -> None:
        probe, _, _, _, _ = _make_probe()
        with self.assertRaises(ValueError):
            probe.run_benchmark(slurries=0, window_size=10)
        with self.assertRaises(ValueError):
            probe.run_benchmark(slurries=10, window_size=0)


if __name__ == "__main__":
    unittest.main()
