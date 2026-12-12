from __future__ import annotations

import hashlib
import json
from decimal import Decimal
from pathlib import Path
from typing import Any, Mapping, Sequence

from bayer_mud_settle.autoclave_agg import AutoclaveAggService, ShardReductionSnapshot
from bayer_mud_settle.bauxite_ckpt import BauxiteCkptService
from bayer_mud_settle.clarify_step import ClarifyStepService, load_step_params_from_dict
from bayer_mud_settle.floc_calibrate import FlocCalibrateService, ScalerRuleProfile, load_rule_profiles_from_dict
from bayer_mud_settle.overflow_probe import BenchmarkMetrics, OverflowProbeService, generate_synthetic_slurries
from bayer_mud_settle.slurry_window import (
    SlurryTelemetryRecord,
    SlurryWindowService,
    WindowSpec,
    load_window_spec_from_dict,
)
from bayer_mud_settle.thickener_fence import ThickenerFenceService, load_ore_bounds_from_dict

DEFAULT_SLOT_ID = "thickener-main"


def load_default_configs(config_dir: str | Path | None = None) -> tuple[dict[str, Any], dict[str, Any]]:
    base = Path(config_dir) if config_dir is not None else Path(__file__).resolve().parents[2] / "config"
    with (base / "thickener_cfg.json").open("r", encoding="utf-8") as fh:
        thickener_cfg = json.load(fh)
    with (base / "ore_bounds.json").open("r", encoding="utf-8") as fh:
        ore_cfg = json.load(fh)
    return thickener_cfg, ore_cfg


def compute_payload_digest(
    records: Sequence[SlurryTelemetryRecord], rule_version: str, window_start_ms: int, window_end_ms: int
) -> str:
    canonical = [rec.to_dict() for rec in sorted(records, key=lambda item: item.canonical_key())]
    blob = json.dumps(
        {"rule_version": rule_version, "window_start_ms": window_start_ms, "window_end_ms": window_end_ms, "records": canonical},
        sort_keys=True, separators=(",", ":"),
    )
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:24]


class BayerMudSettlePipeline:
    def __init__(
        self,
        db_path: str | Path = ":memory:",
        thickener_cfg: Mapping[str, Any] | None = None,
        ore_cfg: Mapping[str, Any] | None = None,
    ) -> None:
        if thickener_cfg is None or ore_cfg is None:
            def_th, def_ore = load_default_configs()
            thickener_cfg, ore_cfg = thickener_cfg or def_th, ore_cfg or def_ore

        self._thickener_cfg, self._ore_cfg = dict(thickener_cfg), dict(ore_cfg)
        self._ckpt = BauxiteCkptService(db_path=db_path)
        base_profiles = load_rule_profiles_from_dict(self._thickener_cfg)
        default_active = str(self._thickener_cfg.get("active_rule_version", "floc-v1"))

        persisted_profiles, persisted_active = self._ckpt.load_rule_profiles()
        merged_profiles = {**base_profiles, **persisted_profiles}
        active_ver = persisted_active or default_active
        for ver, prof in base_profiles.items():
            if ver not in persisted_profiles:
                self._ckpt.save_rule_profile(prof, activate=(ver == active_ver))

        prec = int(self._thickener_cfg.get("decimal_precision", 48))
        self._calibrator = FlocCalibrateService(merged_profiles, active_version=active_ver)
        self._fence = ThickenerFenceService(load_ore_bounds_from_dict(self._ore_cfg))
        self._aggregator = AutoclaveAggService(precision=prec)
        self._stepper = ClarifyStepService(load_step_params_from_dict(self._thickener_cfg), precision=prec)
        self._probe = OverflowProbeService(self._calibrator, self._fence, self._aggregator, self._stepper)

    @property
    def ckpt(self) -> BauxiteCkptService:
        return self._ckpt

    @property
    def calibrator(self) -> FlocCalibrateService:
        return self._calibrator

    @property
    def probe(self) -> OverflowProbeService:
        return self._probe

    def close(self) -> None:
        self._ckpt.close()

    def _ensure_slot_state(self, slot_id: str, rule_version: str):
        return self._ckpt.ensure_slot(slot_id, self._stepper.create_initial_state(rule_version))

    def upsert_rule_profile(
        self, rule_version: str, profile_mapping: Mapping[str, Any], activate: bool = True
    ) -> dict[str, Any]:
        profile = ScalerRuleProfile.from_mapping(rule_version, profile_mapping)
        self._calibrator.register_profile(profile, activate=activate)
        self._ckpt.save_rule_profile(profile, activate=activate)
        return {
            "rule_version": profile.rule_version,
            "active_rule_version": self._calibrator.active_version,
            "registered_versions": self._calibrator.list_versions(),
            "profile": profile.to_dict(),
        }

    def align_batch(
        self,
        batch_id: str,
        records: Sequence[SlurryTelemetryRecord | Mapping[str, Any]],
        slot_id: str = DEFAULT_SLOT_ID,
        window_start_ms: int | None = None,
        window_end_ms: int | None = None,
        watermark_ms: int | None = None,
        micro_batch_size: int | None = None,
        size_schedule: Sequence[int] | None = None,
        rule_version: str | None = None,
        expected_revision: int | None = None,
        allow_version_upgrade: bool = True,
    ) -> dict[str, Any]:
        parsed = [r if isinstance(r, SlurryTelemetryRecord) else SlurryTelemetryRecord.from_mapping(r) for r in records]
        target_ver = rule_version or self._calibrator.active_version
        w_start = window_start_ms if window_start_ms is not None else (min(r.event_ts_ms for r in parsed) if parsed else 1_700_000_000_000)
        if window_end_ms is not None:
            w_spec = WindowSpec(
                w_start, window_end_ms, watermark_ms,
                int(self._thickener_cfg.get("allowed_lateness_ms", 60_000)),
                int(self._thickener_cfg.get("default_micro_batch_size", 16)),
            )
        else:
            w_spec = load_window_spec_from_dict(self._thickener_cfg, w_start, watermark_ms=watermark_ms)

        payload_digest = compute_payload_digest(parsed, target_ver, w_spec.window_start_ms, w_spec.window_end_ms)
        slot_record = self._ensure_slot_state(slot_id, target_ver)
        part = SlurryWindowService(w_spec).partition_window(parsed, micro_batch_size, size_schedule, keep_masked_slots=True)

        shards: list[ShardReductionSnapshot] = []
        s_hits = c_hits = z_hits = q_cnt = dw_cnt = lt_cnt = 0
        for mb in part.micro_batches:
            cal = self._calibrator.calibrate_slots(mb.slots, rule_version=target_ver)
            f_rep = self._fence.evaluate_slots(mb.slots)
            s_hits, c_hits, z_hits = s_hits + cal.sentinel_hits, c_hits + cal.extreme_clamps, z_hits + cal.zero_variance_hits
            q_cnt, dw_cnt, lt_cnt = q_cnt + f_rep.quarantined_count, dw_cnt + f_rep.downweighted_count, lt_cnt + f_rep.long_tail_preserved_count
            shards.append(self._aggregator.reduce_shard(cal.vectors, f_rep.verdict_by_key(), f"{batch_id}-mb{mb.batch_index}", target_ver))

        merged_snap = self._aggregator.merge_tree(shards, rule_version=target_ver, merged_id=batch_id)
        outcome = self._stepper.apply_micro_batches(
            slot_record.model_state, shards, allow_version_upgrade=allow_version_upgrade, reference_snapshot=merged_snap
        )
        reconcile = self._probe.reconcile_step(batch_id, merged_snap, outcome)
        receipt = self._ckpt.commit_batch(
            slot_id, batch_id, payload_digest, slot_record.model_state, outcome.updated_state, merged_snap, expected_revision
        )
        return {
            "receipt": receipt.to_dict(),
            "window": {
                "window_start_ms": w_spec.window_start_ms, "window_end_ms": w_spec.window_end_ms,
                "total_ingested": part.total_ingested, "valid_slots": part.valid_count,
                "padding_masked": part.padding_masked_count, "out_of_window": part.out_of_window_count,
                "late_expired": part.late_expired_count, "micro_batch_count": len(part.micro_batches),
            },
            "calibration": {"rule_version": target_ver, "sentinel_hits": s_hits, "extreme_clamps": c_hits, "zero_variance_hits": z_hits},
            "fence": {"quarantined": q_cnt, "downweighted": dw_cnt, "long_tail_preserved": lt_cnt},
            "reduction": {
                "valid_count": merged_snap.valid_count, "masked_count": merged_snap.masked_count,
                "weight_sum": str(merged_snap.weight_sum), "mean_target": str(merged_snap.mean_target),
                "target_variance": str(merged_snap.target_variance), "canonical_digest": merged_snap.canonical_digest,
            },
            "reconciliation": reconcile.to_dict(),
            "version_reset": outcome.version_reset, "was_clipped": outcome.was_clipped,
        }

    def get_state(self, slot_id: str = DEFAULT_SLOT_ID) -> dict[str, Any]:
        ckpt = self._ckpt.load_checkpoint(slot_id) or self._ensure_slot_state(slot_id, self._calibrator.active_version)
        return {
            "checkpoint": ckpt.to_dict(), "active_rule_version": self._calibrator.active_version,
            "registered_versions": self._calibrator.list_versions(), "journal_mode": self._ckpt.journal_mode(),
            "batches": self._ckpt.list_batches(slot_id), "recent_audit": self._ckpt.list_audit_events(slot_id, limit=20),
        }

    def retract_batch(self, batch_id: str, slot_id: str = DEFAULT_SLOT_ID, expected_revision: int | None = None) -> dict[str, Any]:
        return self._ckpt.retract_batch(slot_id, batch_id, self._stepper, expected_revision).to_dict()

    def run_demo(self) -> dict[str, Any]:
        w_start = 1_700_000_000_000
        records = generate_synthetic_slurries(48, window_start_ms=w_start, rule_version="floc-v1", seed=1405)
        align_res = self.align_batch("demo-batch-001", records, slot_id="demo-slot", window_start_ms=w_start, micro_batch_size=12, rule_version="floc-v1")
        w_spec = load_window_spec_from_dict(self._thickener_cfg, w_start)
        parity = self._probe.verify_five_mode_parity(records, w_spec, self._stepper.create_initial_state("floc-v1"), Decimal("1e-12"))
        return {"project": "bayer_mud_settle", "demo_align": align_res, "five_mode_parity": parity.to_dict()}

    def run_benchmark(self, slurries: int = 600, window_size: int = 60) -> BenchmarkMetrics:
        return self._probe.run_benchmark(slurries=slurries, window_size=window_size, rule_version=self._calibrator.active_version)

    def run_fault_replay(self) -> dict[str, Any]:
        w_start = 1_700_000_000_000
        injected = list(generate_synthetic_slurries(36, window_start_ms=w_start, rule_version="floc-v1", seed=2048))
        injected.extend([
            SlurryTelemetryRecord(w_start + 1200, "AC-HP1", "TH-01", 9001, 1e120, -999.0, 1e-120, 96.2, 0.088, 1.92, rule_version="floc-v1"),
            SlurryTelemetryRecord(w_start + 1800, "AC-HP2", "TH-02", 9002, 64.0, 11.0, 1.51, 97.0, 0.172, 0.38, ore_grade="HIGH_SI_AL", rule_version="floc-v1"),
        ])
        b1_res = self.align_batch("fault-b1", injected[:20], slot_id="fault-slot", window_start_ms=w_start, rule_version="floc-v1")
        b2_res = self.align_batch("fault-b2", injected[20:], slot_id="fault-slot", window_start_ms=w_start, rule_version="floc-v1")
        replay_b2 = self.align_batch("fault-b2", injected[20:], slot_id="fault-slot", window_start_ms=w_start, rule_version="floc-v1")
        retract_res = self.retract_batch("fault-b1", slot_id="fault-slot")

        deltas = [Decimal(i) * Decimal("0.00125") for i in range(1, 21)]
        offset_var_diff = abs(
            self._aggregator.reduce_scalar_series([Decimal("1000000000") + d for d in deltas]).variance
            - self._aggregator.reduce_scalar_series(deltas).variance
        )
        return {
            "batch_1": b1_res["fence"], "batch_2_calibration": b2_res["calibration"],
            "idempotent_replay_detected": replay_b2["receipt"]["idempotent_replay"],
            "retract_outcome": retract_res, "high_offset_variance_diff": str(offset_var_diff),
            "high_offset_stable": offset_var_diff <= Decimal("1e-20"),
        }
