from __future__ import annotations

import random
import time
import tracemalloc
from decimal import Decimal
from typing import Sequence

from bayer_mud_settle.autoclave_agg.contracts import BASIS_DIM, ShardReductionSnapshot
from bayer_mud_settle.autoclave_agg.service import AutoclaveAggService
from bayer_mud_settle.clarify_step.contracts import ClarifyModelState, StepCommitOutcome
from bayer_mud_settle.clarify_step.service import ClarifyStepService
from bayer_mud_settle.floc_calibrate.service import FlocCalibrateService
from bayer_mud_settle.overflow_probe.contracts import (
    BenchmarkMetrics,
    FiveModeParityReport,
    ModeSnapshotSummary,
    ReconciliationReport,
)
from bayer_mud_settle.slurry_window.contracts import MaskedSlurrySlot, SlurryTelemetryRecord, WindowSpec
from bayer_mud_settle.slurry_window.service import SlurryWindowService
from bayer_mud_settle.thickener_fence.service import ThickenerFenceService


def generate_synthetic_slurries(
    count: int, window_start_ms: int = 1_700_000_000_000, rule_version: str = "floc-v1",
    seed: int = 1405, include_faults: bool = True,
) -> list[SlurryTelemetryRecord]:
    rng = random.Random(seed)
    autoclaves, thickeners = ("AC-HP1", "AC-HP2", "AC-HP3", "AC-HP4"), ("TH-01", "TH-02", "TH-03")
    records: list[SlurryTelemetryRecord] = []
    for idx in range(count):
        floc, solids = 48.0 + rng.uniform(-12.0, 14.0), 9.5 + rng.uniform(-2.0, 2.2)
        caustic, temp, si_al = 1.48 + rng.uniform(-0.14, 0.14), 96.0 + rng.uniform(-3.5, 4.0), 0.08 + rng.uniform(-0.02, 0.03)
        ore_grade, slot_kind, is_idle, bed_turnover = "STANDARD_BAUXITE", "ACTIVE", False, False
        feed_flow, rake_torque = 115.0 + rng.uniform(-20.0, 25.0), 44.0 + rng.uniform(-8.0, 12.0)
        pipe_kpa, density = 215.0 + rng.uniform(-25.0, 35.0), 1.38 + rng.uniform(-0.08, 0.08)
        vel = max(0.35, min(4.8, 1.75 + 0.028 * (floc - 48.0) - 0.11 * (solids - 9.5) + 0.45 * (caustic - 1.48) + 0.035 * (temp - 96.0) - 3.8 * (si_al - 0.08) + rng.uniform(-0.06, 0.06)))
        if include_faults:
            rem = idx % 23
            if rem == 5:
                slot_kind, is_idle = "PADDING", True
            elif rem == 11:
                ore_grade, si_al, vel = "HIGH_SI_AL", 0.165, 0.42
            elif rem == 17:
                bed_turnover, rake_torque, density, vel = True, 89.5, 1.66, 0.15
            elif rem == 21:
                pipe_kpa, feed_flow = 520.0, 2.5

        records.append(
            SlurryTelemetryRecord(
                window_start_ms + (idx * 250) % 290_000, autoclaves[idx % 4], thickeners[idx % 3], idx + 1,
                round(floc, 4), round(solids, 4), round(caustic, 4), round(temp, 4), round(si_al, 5), round(vel, 5),
                round(feed_flow, 3), round(rake_torque, 2), round(pipe_kpa, 2), round(density, 4),
                ore_grade, slot_kind, round(rng.uniform(0.7, 1.4), 4), is_idle, bed_turnover, rule_version,
            )
        )
    return records


def _percentile(sorted_vals: Sequence[float], pct: float) -> float:
    if not sorted_vals:
        return 0.0
    rank = (pct / 100.0) * (len(sorted_vals) - 1)
    low, high = int(rank), min(int(rank) + 1, len(sorted_vals) - 1)
    return sorted_vals[low] * (1.0 - (rank - low)) + sorted_vals[high] * (rank - low)


class OverflowProbeService:
    def __init__(
        self, calibrator: FlocCalibrateService, fence: ThickenerFenceService,
        aggregator: AutoclaveAggService, stepper: ClarifyStepService,
    ) -> None:
        self._calibrator, self._fence, self._aggregator, self._stepper = calibrator, fence, aggregator, stepper

    def reconcile_step(self, batch_id: str, snapshot: ShardReductionSnapshot, outcome: StepCommitOutcome) -> ReconciliationReport:
        pred_before = self._stepper.predict_velocity(outcome.previous_state, snapshot.mean_basis)
        pred_after = self._stepper.predict_velocity(outcome.updated_state, snapshot.mean_basis)
        return ReconciliationReport(
            batch_id, outcome.updated_state.rule_version, snapshot.valid_count, snapshot.weight_sum,
            outcome.pre_step_rmse, outcome.post_step_rmse, outcome.post_step_rmse - outcome.pre_step_rmse,
            snapshot.mean_target, pred_before, pred_after, outcome.post_step_rmse <= outcome.pre_step_rmse,
        )

    def _reduce_groups(
        self, groups: Sequence[tuple[str, Sequence[MaskedSlurrySlot]]], rule_version: str, merged_id: str
    ) -> tuple[list[ShardReductionSnapshot], ShardReductionSnapshot]:
        shards = [
            self._aggregator.reduce_shard(
                self._calibrator.calibrate_slots(slot_group, rule_version=rule_version).vectors,
                self._fence.evaluate_slots(slot_group).verdict_by_key(),
                shard_id, rule_version,
            )
            for shard_id, slot_group in groups
        ]
        return shards, self._aggregator.merge_tree(shards, rule_version=rule_version, merged_id=merged_id)

    def _run_mode(
        self, mode_name: str, records: Sequence[SlurryTelemetryRecord], window_spec: WindowSpec, initial_state: ClarifyModelState
    ) -> tuple[ShardReductionSnapshot, StepCommitOutcome]:
        ver, win_svc = initial_state.rule_version, SlurryWindowService(window_spec)
        if mode_name == "single":
            part = win_svc.partition_window(records, micro_batch_size=1)
            shards, merged = self._reduce_groups([(f"single-{mb.batch_index}", mb.slots) for mb in part.micro_batches], ver, "single")
        elif mode_name == "micro_uneven":
            part = win_svc.partition_window(records, size_schedule=(2, 5, 3, 7, 1))
            shards, merged = self._reduce_groups([(f"micro-{mb.batch_index}", mb.slots) for mb in part.micro_batches], ver, "micro")
        elif mode_name == "full_batch":
            part = win_svc.partition_window(records, micro_batch_size=max(1, len(records)))
            shards, merged = self._reduce_groups([("full", part.all_slots())], ver, "full")
        elif mode_name == "shuffled":
            shuffled = list(records)
            random.Random(9012).shuffle(shuffled)
            part = win_svc.partition_window(shuffled, size_schedule=(4, 3, 6))
            shards, merged = self._reduce_groups([(f"shuf-{mb.batch_index}", mb.slots) for mb in part.micro_batches], ver, "shuf")
        elif mode_name == "sharded_tree":
            part = win_svc.partition_window(records, micro_batch_size=max(1, len(records)))
            by_th: dict[str, list[MaskedSlurrySlot]] = {}
            for slot in part.all_slots():
                by_th.setdefault(slot.record.thickener_id, []).append(slot)
            _, merged = self._reduce_groups([(f"th-{k}", v) for k, v in sorted(by_th.items())], ver, "tree")
            shards = [merged]
        else:
            raise ValueError(f"Unsupported parity mode: {mode_name}")
        return merged, self._stepper.apply_micro_batches(initial_state, shards, reference_snapshot=merged)

    def verify_five_mode_parity(
        self, records: Sequence[SlurryTelemetryRecord], window_spec: WindowSpec,
        initial_state: ClarifyModelState, tolerance: Decimal = Decimal("1e-12"),
    ) -> FiveModeParityReport:
        mode_names = ("single", "micro_uneven", "full_batch", "shuffled", "sharded_tree")
        results = [(m, *self._run_mode(m, records, window_spec, initial_state)) for m in mode_names]
        _, ref_snap, ref_out = results[2]
        max_moment_diff = max_param_diff = Decimal("0")
        digests_match = True
        summaries: list[ModeSnapshotSummary] = []

        for mode, snap, out in results:
            digests_match = digests_match and (snap.canonical_digest == ref_snap.canonical_digest)
            max_moment_diff = max(
                max_moment_diff,
                abs(snap.weight_sum - ref_snap.weight_sum), abs(snap.mean_target - ref_snap.mean_target),
                abs(snap.m2_target - ref_snap.m2_target),
                *(abs(snap.mean_basis[j] - ref_snap.mean_basis[j]) for j in range(BASIS_DIM)),
                *(abs(snap.m2_basis[j] - ref_snap.m2_basis[j]) for j in range(BASIS_DIM)),
                *(abs(snap.cov_basis_target[j] - ref_snap.cov_basis_target[j]) for j in range(BASIS_DIM)),
            )
            max_param_diff = max(
                max_param_diff,
                abs(out.updated_state.bias - ref_out.updated_state.bias),
                *(abs(out.updated_state.weights[j] - ref_out.updated_state.weights[j]) for j in range(BASIS_DIM)),
            )
            summaries.append(ModeSnapshotSummary(mode, snap.valid_count, snap.weight_sum, snap.canonical_digest, snap.mean_target, snap.target_variance, out.updated_state.bias, out.updated_state.weights))
        passed = digests_match and max_moment_diff <= tolerance and max_param_diff <= tolerance
        return FiveModeParityReport(passed, tolerance, max_moment_diff, max_param_diff, digests_match, ref_snap.canonical_digest, tuple(summaries))

    def run_benchmark(self, slurries: int = 600, window_size: int = 60, rule_version: str = "floc-v1") -> BenchmarkMetrics:
        if slurries < 1 or window_size < 1:
            raise ValueError("slurries and window_size must be positive")
        records = generate_synthetic_slurries(slurries, rule_version=rule_version, seed=1405)
        state = self._stepper.create_initial_state(rule_version)
        latencies_ms: list[float] = []
        w_spec = WindowSpec(1_700_000_000_000, 1_700_000_300_000, default_micro_batch_size=16)

        tracemalloc.start()
        t_start, windows_run = time.perf_counter(), 0
        for offset in range(0, len(records), window_size):
            t0 = time.perf_counter()
            part = SlurryWindowService(w_spec).partition_window(records[offset : offset + window_size])
            shards, merged = self._reduce_groups([(f"bench-{windows_run}-{mb.batch_index}", mb.slots) for mb in part.micro_batches], rule_version, f"bench-{windows_run}")
            state = self._stepper.apply_micro_batches(state, shards, reference_snapshot=merged).updated_state
            latencies_ms.append((time.perf_counter() - t0) * 1000.0)
            windows_run += 1

        total_ms, (_, peak_bytes) = (time.perf_counter() - t_start) * 1000.0, tracemalloc.get_traced_memory()
        tracemalloc.stop()
        sorted_lat = sorted(latencies_ms)
        return BenchmarkMetrics(len(records), window_size, windows_run, total_ms, slurries / max(total_ms / 1000.0, 1e-9), _percentile(sorted_lat, 50.0), _percentile(sorted_lat, 95.0), peak_bytes / 1024.0)
