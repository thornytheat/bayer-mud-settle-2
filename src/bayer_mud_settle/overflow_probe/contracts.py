from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any


@dataclass(frozen=True)
class ReconciliationReport:
    batch_id: str
    rule_version: str
    valid_samples: int
    effective_weight: Decimal
    pre_step_rmse: Decimal
    post_step_rmse: Decimal
    rmse_delta: Decimal
    mean_target_velocity: Decimal
    mean_predicted_before: Decimal
    mean_predicted_after: Decimal
    improved: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "batch_id": self.batch_id, "rule_version": self.rule_version, "valid_samples": self.valid_samples,
            "effective_weight": str(self.effective_weight), "pre_step_rmse": str(self.pre_step_rmse),
            "post_step_rmse": str(self.post_step_rmse), "rmse_delta": str(self.rmse_delta),
            "mean_target_velocity": str(self.mean_target_velocity),
            "mean_predicted_before": str(self.mean_predicted_before),
            "mean_predicted_after": str(self.mean_predicted_after), "improved": self.improved,
        }


@dataclass(frozen=True)
class ModeSnapshotSummary:
    mode: str
    valid_count: int
    weight_sum: Decimal
    canonical_digest: str
    mean_target: Decimal
    target_variance: Decimal
    post_bias: Decimal
    post_weights: tuple[Decimal, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "mode": self.mode, "valid_count": self.valid_count, "weight_sum": str(self.weight_sum),
            "canonical_digest": self.canonical_digest, "mean_target": str(self.mean_target),
            "target_variance": str(self.target_variance), "post_bias": str(self.post_bias),
            "post_weights": [str(w) for w in self.post_weights],
        }


@dataclass(frozen=True)
class FiveModeParityReport:
    passed: bool
    tolerance: Decimal
    max_moment_diff: Decimal
    max_param_diff: Decimal
    all_digests_identical: bool
    reference_digest: str
    modes: tuple[ModeSnapshotSummary, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "passed": self.passed, "tolerance": str(self.tolerance),
            "max_moment_diff": str(self.max_moment_diff), "max_param_diff": str(self.max_param_diff),
            "all_digests_identical": self.all_digests_identical,
            "reference_digest": self.reference_digest, "modes": [m.to_dict() for m in self.modes],
        }


@dataclass(frozen=True)
class BenchmarkMetrics:
    slurries_processed: int
    window_size: int
    windows_executed: int
    elapsed_ms: float
    throughput_slurries_per_sec: float
    p50_ms: float
    p95_ms: float
    peak_kb: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "slurries_processed": self.slurries_processed, "window_size": self.window_size,
            "windows_executed": self.windows_executed, "elapsed_ms": round(self.elapsed_ms, 3),
            "throughput_slurries_per_sec": round(self.throughput_slurries_per_sec, 2),
            "p50_ms": round(self.p50_ms, 4), "p95_ms": round(self.p95_ms, 4), "peak_kb": round(self.peak_kb, 2),
        }
