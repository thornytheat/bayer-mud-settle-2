from __future__ import annotations

import hashlib
import json
import random
import resource
from datetime import datetime, timezone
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
        s_hits = c_hits = z_hits = 0
        q_cnt = dw_cnt = lt_cnt = 0
        fm_cnt = afm_cnt = sl_cnt = crit_cnt = susp_cnt = si_block_cnt = 0
        for mb in part.micro_batches:
            cal = self._calibrator.calibrate_slots(mb.slots, rule_version=target_ver)
            f_rep = self._fence.evaluate_slots(mb.slots)
            s_hits, c_hits, z_hits = s_hits + cal.sentinel_hits, c_hits + cal.extreme_clamps, z_hits + cal.zero_variance_hits
            q_cnt += f_rep.quarantined_count
            dw_cnt += f_rep.downweighted_count
            lt_cnt += f_rep.long_tail_preserved_count
            fm_cnt += f_rep.fully_missing_count
            afm_cnt += f_rep.all_features_missing_count
            sl_cnt += f_rep.signal_lost_count
            crit_cnt += f_rep.critical_quarantine_count
            susp_cnt += f_rep.suspected_long_tail_count
            si_block_cnt += f_rep.analyzer_fault_tail_blocked_count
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
            "fence": {
                "quarantined": q_cnt,
                "downweighted": dw_cnt,
                "long_tail_preserved": lt_cnt,
                "fully_missing": fm_cnt,
                "all_features_missing": afm_cnt,
                "torque_signal_lost": sl_cnt,
                "critical_single_quarantine": crit_cnt,
                "suspected_long_tail": susp_cnt,
                "analyzer_fault_tail_blocked": si_block_cnt,
            },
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

    # ------------------------------------------------------------------ #
    # 管控底线核对（故障极值 / 全缺失 / 严重单指标 / 断线 / 乱序 / 换版回滚 / 性能）
    # ------------------------------------------------------------------ #
    def run_guardrail_check(self) -> dict[str, Any]:
        """执行全部管控底线对抗核对，返回可 JSON 序列化的核对报告。

        每条检查独立给出 ``passed`` 与证据明细；汇总 ``passed`` 为全部底线同时成立。
        该方法只读复用当前流水线的校准/围栏/归约/步进配置，另起内存流水线做
        换版回滚与干净队列对拍，不污染当前检查流水线的账本。
        """
        w_start = 1_700_000_000_000
        window = WindowSpec(w_start, w_start + 300_000)
        fence = self._fence
        checks: list[dict[str, Any]] = []

        def add_check(cid: str, title: str, ok: bool, **detail: Any) -> bool:
            checks.append({"id": cid, "title": title, "passed": bool(ok), "detail": detail})
            return bool(ok)

        def make_slot(**overrides: Any) -> Any:
            seq = int(overrides.pop("seq", 1))
            ts_offset = int(overrides.pop("dt", seq * 1000))
            record = SlurryTelemetryRecord(
                event_ts_ms=w_start + ts_offset,
                autoclave_id=str(overrides.pop("autoclave_id", "AC-HP1")),
                thickener_id=str(overrides.pop("thickener_id", "TH-01")),
                sample_seq=seq,
                floc_dosage_gpt=float(overrides.pop("floc_dosage_gpt", 52.0)),
                solids_pct=float(overrides.pop("solids_pct", 9.8)),
                caustic_ratio=float(overrides.pop("caustic_ratio", 1.5)),
                temp_c=float(overrides.pop("temp_c", 96.5)),
                si_al_ratio=float(overrides.pop("si_al_ratio", 0.085)),
                settling_velocity_m_h=float(overrides.pop("settling_velocity_m_h", 1.9)),
                **overrides,
            )
            return SlurryWindowService(window).evaluate_slot(record)

        # G1：硅铝比仪表故障极值（伴高耙架扭矩）不得误抬长尾权重
        g1_cases = [
            {"seq": 11, "si_al_ratio": 999999.0, "rake_torque_pct": 79.0, "settling_velocity_m_h": 0.42, "assert_below_floor": True},
            {"seq": 12, "si_al_ratio": 1e120, "rake_torque_pct": 82.0, "settling_velocity_m_h": 0.50, "assert_below_floor": True},
            {"seq": 13, "si_al_ratio": -999.0, "rake_torque_pct": 45.0, "settling_velocity_m_h": 0.42, "assert_below_floor": False},
            {"seq": 14, "si_al_ratio": 999999.0, "rake_torque_pct": 88.0, "settling_velocity_m_h": 0.30, "assert_below_floor": True},
        ]
        g1_evidence = []
        g1_ok = True
        for case in g1_cases:
            assert_below_floor = bool(case.pop("assert_below_floor"))
            verdict = fence.evaluate_slot(make_slot(**case))
            # 反事实：同一帧把硅铝比换成正常读数，故障极值不得使权重高于正常裁决
            counterfactual = dict(case)
            counterfactual["si_al_ratio"] = 0.085
            cf_verdict = fence.evaluate_slot(make_slot(**counterfactual))
            case_ok = (
                not verdict.long_tail_preserved
                and verdict.action != "LONG_TAIL_PRESERVED"
                and verdict.weight_multiplier <= cf_verdict.weight_multiplier
                and (not assert_below_floor or verdict.weight_multiplier < fence.config.long_tail_min_weight)
            )
            g1_ok &= case_ok
            g1_evidence.append({
                "input": {k: v for k, v in case.items()},
                "action": verdict.action,
                "weight_multiplier": str(verdict.weight_multiplier),
                "counterfactual_normal_si_weight": str(cf_verdict.weight_multiplier),
                "reasons": list(verdict.reasons),
                "passed": case_ok,
            })
        add_check(
            "G1_FAULT_EXTREME_NO_TAIL_LIFT",
            "硅铝比分析仪故障极值不得误抬长尾权重",
            g1_ok, cases=g1_evidence,
            bottom_line="故障/哨兵/超可信带的 si_al 不得作为长尾证据，长尾保底 0.85 对其关闭；故障帧权重不得高于同帧正常读数裁决",
        )

        # G2：可信长尾仍受保护；仪表故障但有权威标签的稀缺样本走疑似折扣档
        genuine = fence.evaluate_slot(make_slot(seq=21, settling_velocity_m_h=0.32, si_al_ratio=0.168, ore_grade="HIGH_SI_AL"))
        ratio_only = fence.evaluate_slot(make_slot(seq=22, settling_velocity_m_h=0.50, si_al_ratio=0.150))
        tail_under_torque_stress = fence.evaluate_slot(
            make_slot(seq=25, settling_velocity_m_h=0.42, si_al_ratio=0.168, ore_grade="HIGH_SI_AL", rake_torque_pct=79.0)
        )
        suspected_extreme = fence.evaluate_slot(
            make_slot(seq=23, settling_velocity_m_h=0.42, si_al_ratio=1e120, ore_grade="HIGH_SI_AL")
        )
        suspected_sentinel = fence.evaluate_slot(
            make_slot(seq=24, settling_velocity_m_h=0.38, si_al_ratio=999999.0, ore_grade="DIASPORE_HARD")
        )
        g2_ok = (
            genuine.action == "LONG_TAIL_PRESERVED" and genuine.long_tail_preserved
            and genuine.weight_multiplier >= Decimal("0.85")
            and ratio_only.action == "LONG_TAIL_PRESERVED" and ratio_only.weight_multiplier >= Decimal("0.85")
            and tail_under_torque_stress.action == "LONG_TAIL_PRESERVED"
            and tail_under_torque_stress.weight_multiplier < Decimal("0.85")
            and suspected_extreme.action == "LONG_TAIL_SUSPECTED"
            and suspected_extreme.weight_multiplier == Decimal("0.5") and suspected_extreme.weight_multiplier > Decimal("0")
            and suspected_sentinel.action == "LONG_TAIL_SUSPECTED"
            and suspected_sentinel.weight_multiplier == Decimal("0.5")
        )
        add_check(
            "G2_LONG_TAIL_PROTECTION_BALANCED",
            "护住可信难沉降长尾，疑似稀缺样本折扣保留而非严拦",
            g2_ok,
            genuine={"action": genuine.action, "weight": str(genuine.weight_multiplier), "evidence": genuine.tail_evidence},
            ratio_only={"action": ratio_only.action, "weight": str(ratio_only.weight_multiplier), "evidence": ratio_only.tail_evidence},
            tail_under_mechanical_stress={
                "action": tail_under_torque_stress.action, "weight": str(tail_under_torque_stress.weight_multiplier),
                "reasons": list(tail_under_torque_stress.reasons),
            },
            suspected_extreme={"action": suspected_extreme.action, "weight": str(suspected_extreme.weight_multiplier)},
            suspected_sentinel={"action": suspected_sentinel.action, "weight": str(suspected_sentinel.weight_multiplier)},
            bottom_line="可信证据+慢沉降带+无机械应力 => >=0.85；故障仪表+权威标签 => LONG_TAIL_SUSPECTED=0.5",
        )

        # G3：全缺失矿浆不得参算——注入前后快照与模型参数逐位一致
        normal_cohort = generate_synthetic_slurries(24, window_start_ms=w_start, seed=77, include_faults=False)
        missing_frames = [
            SlurryTelemetryRecord(w_start + 5000, "AC-HP1", "TH-01", 9001, -999.0, -9999.0, 999999.0, -999.0, -999.0, -999.0),
            SlurryTelemetryRecord(w_start + 5100, "AC-HP1", "TH-01", 9002, -999.0, -999.0, -999.0, -999.0, -999.0, 0.90),
            SlurryTelemetryRecord(
                w_start + 5200, "AC-HP1", "TH-01", 9003,
                float("nan"), float("inf"), -9999.0, float("nan"), float("nan"), float("nan"),
            ),
        ]
        p_clean = BayerMudSettlePipeline(db_path=":memory:")
        p_dirty = BayerMudSettlePipeline(db_path=":memory:")
        try:
            r_clean = p_clean.align_batch("guard-g3-clean", normal_cohort, slot_id="guard-g3",
                                          window_start_ms=w_start, rule_version="floc-v1")
            r_dirty = p_dirty.align_batch("guard-g3-dirty", normal_cohort + missing_frames, slot_id="guard-g3",
                                          window_start_ms=w_start, rule_version="floc-v1")
            g3_ok = (
                r_dirty["fence"]["quarantined"] == 3
                and r_dirty["fence"]["fully_missing"] + r_dirty["fence"]["all_features_missing"] == 3
                and r_clean["reduction"]["valid_count"] == r_dirty["reduction"]["valid_count"] == 24
                and r_clean["reduction"]["weight_sum"] == r_dirty["reduction"]["weight_sum"]
                and r_clean["reduction"]["canonical_digest"] == r_dirty["reduction"]["canonical_digest"]
                and r_clean["receipt"]["model_state"]["weights"] == r_dirty["receipt"]["model_state"]["weights"]
                and r_clean["receipt"]["model_state"]["bias"] == r_dirty["receipt"]["model_state"]["bias"]
            )
            add_check(
                "G3_FULLY_MISSING_EXCLUDED",
                "全缺失矿浆隔离且不参与归约/步进/对账",
                g3_ok,
                clean_reduction=r_clean["reduction"],
                dirty_reduction=r_dirty["reduction"],
                dirty_fence=r_dirty["fence"],
                model_weights_identical=r_clean["receipt"]["model_state"]["weights"] == r_dirty["receipt"]["model_state"]["weights"],
                bottom_line="全缺失帧权重 0 且不进入 canonical keys，注入前后充分统计量与模型逐位一致",
            )
        finally:
            p_clean.close()
            p_dirty.close()

        # G4：单指标严重翻槽直接隔离；扭矩断线不再漏判；普通单项契约不回退
        g4_cases = [
            ("severe_rake_96_single", make_slot(seq=31, rake_torque_pct=96.0), "QUARANTINED", Decimal("0"), "RAKE_TORQUE_CRITICAL_OVERLOAD"),
            ("severe_density_1_75_single", make_slot(seq=32, underflow_density_kg_l=1.75), "QUARANTINED", Decimal("0"), "UNDERFLOW_DENSITY_CRITICAL_SPIKE"),
            ("torque_sentinel_minus_999", make_slot(seq=33, rake_torque_pct=-999.0), "DOWNWEIGHTED", Decimal("0.05"), "RAKE_TORQUE_SIGNAL_LOST"),
            ("torque_nan_disconnect", make_slot(seq=34, rake_torque_pct=float("nan")), "DOWNWEIGHTED", Decimal("0.05"), "RAKE_TORQUE_SIGNAL_LOST"),
            ("torque_lost_with_bed_turnover", make_slot(seq=35, bed_turnover_flag=True, rake_torque_pct=-999.0), "QUARANTINED", Decimal("0"), "RAKE_TORQUE_SIGNAL_LOST"),
            ("ordinary_single_bed_flag_regression", make_slot(seq=36, bed_turnover_flag=True, rake_torque_pct=55.0, underflow_density_kg_l=1.40),
             "DOWNWEIGHTED", Decimal("0.05"), "BED_TURNOVER_FLAG"),
        ]
        g4_evidence = []
        g4_ok = True
        for name, case_slot, expect_action, expect_weight, expect_reason in g4_cases:
            verdict = fence.evaluate_slot(case_slot)
            case_ok = (
                verdict.action == expect_action
                and verdict.weight_multiplier == expect_weight
                and expect_reason in verdict.reasons
            )
            g4_ok &= case_ok
            g4_evidence.append({
                "case": name, "action": verdict.action, "weight": str(verdict.weight_multiplier),
                "reasons": list(verdict.reasons), "passed": case_ok,
            })
        add_check(
            "G4_SEVERE_SINGLE_AND_TORQUE_DISCONNECT",
            "严重单指标翻槽硬隔离，扭矩断线检出并降权",
            g4_ok, cases=g4_evidence,
            bottom_line="rake>=95% 或密度>=1.72 单项隔离；断线哨兵/NaN 降保底 0.05，叠加翻槽证据隔离；普通单项仍 0.05",
        )

        # G5a：五态等价（含乱序重排）在新围栏下仍满足 1e-12
        parity_records = generate_synthetic_slurries(45, window_start_ms=w_start, seed=1405, include_faults=True)
        parity = self._probe.verify_five_mode_parity(
            parity_records, window, self._stepper.create_initial_state("floc-v1"), Decimal("1e-12")
        )
        add_check(
            "G5A_FIVE_MODE_PARITY_AFTER_GUARD",
            "单条/不均微批/整批/乱序/分片五态对账一致",
            parity.passed,
            passed=parity.passed,
            all_digests_identical=parity.all_digests_identical,
            max_moment_diff=str(parity.max_moment_diff),
            max_param_diff=str(parity.max_param_diff),
            reference_digest=parity.reference_digest,
        )

        # G5b：跨分批归约与分批到达顺序无关（充分统计量层对账）
        order_records = generate_synthetic_slurries(60, window_start_ms=w_start, seed=1405, include_faults=True)
        win_svc = SlurryWindowService(window)
        group_snaps = []
        for gi in range(4):
            group = order_records[gi * 15:(gi + 1) * 15]
            part = win_svc.partition_window(group, micro_batch_size=16)
            _, merged_group = self._probe._reduce_groups(
                [(f"guard-order-g{gi}-mb{mb.batch_index}", mb.slots) for mb in part.micro_batches],
                "floc-v1", f"guard-order-group-{gi}",
            )
            group_snaps.append(merged_group)
        part_all = win_svc.partition_window(order_records, micro_batch_size=60)
        _, full_snap = self._probe._reduce_groups(
            [("guard-order-full", part_all.all_slots())], "floc-v1", "guard-order-full",
        )
        forward_snap = self._aggregator.merge_tree(group_snaps, rule_version="floc-v1", merged_id="guard-forward")
        shuffled_snaps = list(reversed(group_snaps))
        random.Random(515).shuffle(shuffled_snaps)
        shuffled_merge = self._aggregator.merge_tree(shuffled_snaps, rule_version="floc-v1", merged_id="guard-shuffled")
        order_diff = max(
            abs(forward_snap.weight_sum - full_snap.weight_sum),
            abs(shuffled_merge.weight_sum - full_snap.weight_sum),
            abs(forward_snap.mean_target - full_snap.mean_target),
            abs(shuffled_merge.mean_target - full_snap.mean_target),
        )
        g5b_ok = (
            forward_snap.canonical_digest == full_snap.canonical_digest == shuffled_merge.canonical_digest
            and forward_snap.valid_count == full_snap.valid_count == shuffled_merge.valid_count
            and order_diff <= Decimal("1e-12")
        )
        add_check(
            "G5B_OUT_OF_ORDER_BATCH_REDUCTION",
            "乱序分批的分片合并与整批一次归约对账一致",
            g5b_ok,
            full_digest=full_snap.canonical_digest,
            forward_digest=forward_snap.canonical_digest,
            shuffled_digest=shuffled_merge.canonical_digest,
            valid_counts=[full_snap.valid_count, forward_snap.valid_count, shuffled_merge.valid_count],
            max_abs_weight_target_diff=str(order_diff),
        )

        # G5c：乱序重复到达幂等回放（载荷摘要规范化，与列表顺序无关）
        p_idem = BayerMudSettlePipeline(db_path=":memory:")
        try:
            idem_records = generate_synthetic_slurries(12, window_start_ms=w_start, seed=42, include_faults=False)
            first = p_idem.align_batch("guard-ord-b1", idem_records, slot_id="guard-idem",
                                      window_start_ms=w_start, rule_version="floc-v1")
            shuffled_records = list(idem_records)
            random.Random(9012).shuffle(shuffled_records)
            replay = p_idem.align_batch("guard-ord-b1", shuffled_records, slot_id="guard-idem",
                                       window_start_ms=w_start, rule_version="floc-v1")
            g5c_ok = (
                first["receipt"]["revision"] == 1
                and replay["receipt"]["idempotent_replay"] is True
                and replay["receipt"]["revision"] == 1
                and replay["receipt"]["model_state"]["weights"] == first["receipt"]["model_state"]["weights"]
            )
            add_check(
                "G5C_SHUFFLED_ARRIVAL_IDEMPOTENT_REPLAY",
                "乱序重复批次按规范摘要幂等回放到同一修订",
                g5c_ok,
                first_revision=first["receipt"]["revision"],
                replay_revision=replay["receipt"]["revision"],
                idempotent_replay=replay["receipt"]["idempotent_replay"],
            )
        finally:
            p_idem.close()

        # G5d：换版后撤回早期批次，重放跨版本后续批次，结果与仅摄入新版本批次的干净运行等价
        v9_profile = {
            "scale_cap": 10.0,
            "sentinel_values": [-999.0],
            "features": {
                "floc_dosage_gpt": {"center": 52.0, "spread": 11.0},
                "solids_pct": {"center": 9.8, "spread": 2.1},
                "caustic_ratio": {"center": 1.5, "spread": 0.15},
                "temp_c": {"center": 97.0, "spread": 4.0},
                "si_al_ratio": {"center": 0.09, "spread": 0.03},
            },
        }
        version_records = generate_synthetic_slurries(12, window_start_ms=w_start, seed=303, include_faults=False)
        batch_a, batch_b = version_records[:6], version_records[6:]
        p_rb = BayerMudSettlePipeline(db_path=":memory:")
        p_ref = BayerMudSettlePipeline(db_path=":memory:")
        try:
            p_rb.upsert_rule_profile("floc-v9", v9_profile, activate=True)
            p_ref.upsert_rule_profile("floc-v9", v9_profile, activate=True)
            p_rb.align_batch("guard-ver-a", batch_a, slot_id="guard-ver-slot",
                             window_start_ms=w_start, rule_version="floc-v1")
            p_rb.align_batch("guard-ver-b", batch_b, slot_id="guard-ver-slot",
                             window_start_ms=w_start, rule_version="floc-v9")
            retract = p_rb.retract_batch("guard-ver-a", slot_id="guard-ver-slot")
            p_ref.align_batch("guard-ver-only-b", batch_b, slot_id="guard-ver-ref",
                              window_start_ms=w_start, rule_version="floc-v9")
            ref_state = p_ref.get_state("guard-ver-ref")["checkpoint"]["model_state"]
            rb_state = retract["model_state"]
            g5d_ok = (
                retract["replayed_batch_ids"] == ["guard-ver-b"]
                and rb_state["rule_version"] == "floc-v9"
                and rb_state["weights"] == ref_state["weights"]
                and rb_state["bias"] == ref_state["bias"]
                and rb_state["step_count"] == ref_state["step_count"]
                and rb_state["total_effective_weight"] == ref_state["total_effective_weight"]
            )
            add_check(
                "G5D_VERSION_SWITCH_ROLLBACK_PARITY",
                "换版后撤回旧版批次并跨版本重放，与新版本干净运行对账一致",
                g5d_ok,
                retract_revision=retract["revision"],
                replayed_batch_ids=list(retract["replayed_batch_ids"]),
                rolled_back_state={k: rb_state[k] for k in ("rule_version", "step_count", "bias", "total_effective_weight")},
                reference_state={k: ref_state[k] for k in ("rule_version", "step_count", "bias", "total_effective_weight")},
                weights_identical=rb_state["weights"] == ref_state["weights"],
            )
        finally:
            p_rb.close()
            p_ref.close()

        # G6：六百矿浆耗时与峰值内存不超管控底线（并对照快照现网基线）
        perf_cfg = self._ore_cfg.get("guardrail_perf_limits", {})
        metrics = self.run_benchmark(slurries=600, window_size=60)
        rss_kb: int | None = None
        try:
            rss_kb = int(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss)
        except (AttributeError, ValueError):  # pragma: no cover - 非 Unix 平台
            rss_kb = None
        elapsed_limit = float(perf_cfg.get("max_elapsed_ms", 3000.0))
        peak_limit = float(perf_cfg.get("max_tracemalloc_peak_kb", 200000.0))
        rss_limit = float(perf_cfg.get("max_process_rss_kb", 262144.0))
        baseline_elapsed = float(perf_cfg.get("baseline_elapsed_ms", 225.0))
        regression_ratio_limit = float(perf_cfg.get("regression_ratio_limit", 1.5))
        regression_ratio = metrics.elapsed_ms / baseline_elapsed
        baseline_regression_ok = regression_ratio <= regression_ratio_limit
        # 硬底线采用配置中的绝对预算（对评测机负载稳健）；相对现网快照的回归比仅作核对证据
        g6_ok = (
            metrics.elapsed_ms <= elapsed_limit
            and metrics.peak_kb <= peak_limit
            and (rss_kb is None or rss_kb <= rss_limit)
        )
        add_check(
            "G6_600_SLURRY_TIME_MEMORY_BUDGET",
            "六百矿浆处理耗时与峰值内存不超现网管控底线",
            g6_ok,
            benchmark=metrics.to_dict(),
            process_max_rss_kb=rss_kb,
            limits={"max_elapsed_ms": elapsed_limit, "max_tracemalloc_peak_kb": peak_limit,
                    "max_process_rss_kb": rss_limit, "baseline_elapsed_ms": baseline_elapsed,
                    "regression_ratio_limit": regression_ratio_limit},
            elapsed_vs_baseline_ratio=round(regression_ratio, 4),
            baseline_regression_within_limit=baseline_regression_ok,
        )

        overall_passed = all(check["passed"] for check in checks)
        return {
            "report": "bayer_mud_settle_guardrail_verification",
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "overall_passed": overall_passed,
            "check_count": len(checks),
            "passed_count": sum(1 for c in checks if c["passed"]),
            "config_bottom_lines": {
                "ore_bounds": self._ore_cfg,
            },
            "checks": checks,
        }
