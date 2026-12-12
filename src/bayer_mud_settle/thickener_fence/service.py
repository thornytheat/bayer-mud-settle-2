from __future__ import annotations

import math
from decimal import Decimal, localcontext
from typing import Any, Mapping, Sequence

from bayer_mud_settle.slurry_window.contracts import MaskedSlurrySlot
from bayer_mud_settle.thickener_fence.contracts import FenceBatchReport, FenceVerdict, OreBoundsConfig

FENCE_PREC = 28


def load_ore_bounds_from_dict(cfg: Mapping[str, Any]) -> OreBoundsConfig:
    return OreBoundsConfig.from_mapping(cfg)


class ThickenerFenceService:
    def __init__(self, config: OreBoundsConfig | None = None) -> None:
        self._cfg = config or OreBoundsConfig()

    @property
    def config(self) -> OreBoundsConfig:
        return self._cfg

    def _is_high_si_al_ore(self, slot: MaskedSlurrySlot) -> bool:
        rec = slot.record
        return (
            rec.ore_grade.strip().upper() in self._cfg.long_tail_ore_tags
            or (math.isfinite(rec.si_al_ratio) and rec.si_al_ratio >= self._cfg.si_al_long_tail_threshold)
        )

    def _compute_soft_penalty(self, excess: float, span: float) -> Decimal:
        with localcontext() as ctx:
            ctx.prec = FENCE_PREC
            if span <= 0.0:
                return self._cfg.fault_downweight_floor
            ratio = Decimal(repr(max(0.0, excess))) / Decimal(repr(span))
            factor = Decimal("1") / (Decimal("1") + ratio * ratio)
            clamped = max(self._cfg.fault_downweight_floor, min(Decimal("1"), factor))
            return clamped.quantize(Decimal("0.000001"))

    def evaluate_slot(self, slot: MaskedSlurrySlot) -> FenceVerdict:
        if not slot.valid_mask:
            return FenceVerdict(slot.key, "MASKED_PASSTHROUGH", Decimal("0"), (slot.mask_reason,))

        rec, cfg = slot.record, self._cfg
        if (
            not math.isfinite(rec.settling_velocity_m_h)
            or rec.settling_velocity_m_h < cfg.velocity_hard_min
            or rec.settling_velocity_m_h > cfg.velocity_hard_max
        ):
            return FenceVerdict(slot.key, "QUARANTINED", cfg.quarantine_weight, ("VELOCITY_OUT_OF_PHYSICAL_BOUNDS",), quarantined=True)

        if math.isfinite(rec.feed_pipe_kpa) and rec.feed_pipe_kpa >= cfg.pipe_plug_kpa and rec.feed_flow_m3h <= cfg.pipe_plug_flow_m3h:
            return FenceVerdict(slot.key, "QUARANTINED", cfg.quarantine_weight, ("PIPE_PLUG_FAULT",), quarantined=True)

        turnover_reasons: list[str] = []
        if rec.bed_turnover_flag:
            turnover_reasons.append("BED_TURNOVER_FLAG")
        if math.isfinite(rec.rake_torque_pct) and rec.rake_torque_pct >= cfg.rake_turnover_pct:
            turnover_reasons.append("RAKE_TORQUE_OVERLOAD")
        if math.isfinite(rec.underflow_density_kg_l) and rec.underflow_density_kg_l >= cfg.density_turnover_spike:
            turnover_reasons.append("UNDERFLOW_DENSITY_SPIKE")
        if turnover_reasons:
            if len(turnover_reasons) >= 2:
                return FenceVerdict(slot.key, "QUARANTINED", cfg.quarantine_weight, tuple(turnover_reasons), quarantined=True)
            return FenceVerdict(slot.key, "DOWNWEIGHTED", cfg.fault_downweight_floor, tuple(turnover_reasons))

        reasons: list[str] = []
        multiplier = Decimal("1")
        is_high_si = self._is_high_si_al_ore(slot)
        long_tail_preserved = False

        if not math.isfinite(rec.underflow_density_kg_l) or not (cfg.density_min <= rec.underflow_density_kg_l <= cfg.density_max):
            reasons.append("DENSITY_OUT_OF_RANGE")
            multiplier = min(multiplier, Decimal("0.20"))

        if math.isfinite(rec.rake_torque_pct) and rec.rake_torque_pct > cfg.rake_warn_pct:
            reasons.append("ELEVATED_RAKE_TORQUE")
            multiplier = min(multiplier, self._compute_soft_penalty(rec.rake_torque_pct - cfg.rake_warn_pct, cfg.rake_turnover_pct - cfg.rake_warn_pct))

        vel = rec.settling_velocity_m_h
        if vel < cfg.velocity_nominal_low:
            if is_high_si and cfg.long_tail_min_velocity <= vel <= cfg.long_tail_max_velocity:
                long_tail_preserved = True
                reasons.append("LONG_TAIL_HIGH_SI_AL_PRESERVED")
                if multiplier < cfg.long_tail_min_weight and "DENSITY_OUT_OF_RANGE" not in reasons:
                    multiplier = cfg.long_tail_min_weight
            else:
                reasons.append("LOW_SETTLING_VELOCITY_DRIFT")
                multiplier = min(multiplier, self._compute_soft_penalty(cfg.velocity_nominal_low - vel, cfg.velocity_nominal_low - cfg.velocity_hard_min))
        elif vel > cfg.velocity_nominal_high:
            reasons.append("HIGH_SETTLING_VELOCITY_SPIKE")
            multiplier = min(multiplier, self._compute_soft_penalty(vel - cfg.velocity_nominal_high, cfg.velocity_hard_max - cfg.velocity_nominal_high))
        elif is_high_si:
            long_tail_preserved = True
            reasons.append("LONG_TAIL_HIGH_SI_AL_PRESERVED")

        if multiplier < Decimal("1") and not long_tail_preserved:
            action = "DOWNWEIGHTED"
        elif long_tail_preserved:
            action = "LONG_TAIL_PRESERVED"
        else:
            action = "PASSED"
            reasons.append("NOMINAL")
        return FenceVerdict(slot.key, action, multiplier, tuple(reasons), long_tail_preserved=long_tail_preserved)

    def evaluate_slots(self, slots: Sequence[MaskedSlurrySlot]) -> FenceBatchReport:
        verdicts = [self.evaluate_slot(slot) for slot in slots]
        quarantined = sum(1 for v in verdicts if v.quarantined)
        downweighted = sum(1 for v in verdicts if not v.quarantined and v.action == "DOWNWEIGHTED")
        long_tail = sum(1 for v in verdicts if v.action == "LONG_TAIL_PRESERVED")
        passed = sum(1 for v in verdicts if v.action in {"PASSED", "LONG_TAIL_PRESERVED"})
        return FenceBatchReport(len(slots), passed, downweighted, quarantined, long_tail, tuple(verdicts))
