from __future__ import annotations

import math
from decimal import Decimal, InvalidOperation, localcontext
from typing import Any, Iterable, Mapping, Sequence

from bayer_mud_settle.floc_calibrate.contracts import (
    FEATURE_NAMES,
    CalibratedSlurryVector,
    CalibrationBatchSummary,
    FeatureScaleSpec,
    ScalerRuleProfile,
)
from bayer_mud_settle.slurry_window.contracts import MaskedSlurrySlot

CALC_PRECISION = 48
TINY_SPREAD_FLOOR = Decimal("1e-30")
EXTREME_MAGNITUDE_TRIGGER = Decimal("1e12")


def load_rule_profiles_from_dict(cfg: Mapping[str, Any]) -> dict[str, ScalerRuleProfile]:
    return {str(ver): ScalerRuleProfile.from_mapping(str(ver), raw) for ver, raw in cfg.get("rule_profiles", {}).items()}


def _safe_to_decimal(value: float) -> Decimal | None:
    if not isinstance(value, (int, float)) or not math.isfinite(value):
        return None
    try:
        return Decimal(repr(float(value)))
    except (InvalidOperation, ValueError):
        return None


class FlocCalibrateService:
    def __init__(self, profiles: Mapping[str, ScalerRuleProfile], active_version: str) -> None:
        if not profiles:
            raise ValueError("At least one scaler rule profile is required")
        self._profiles: dict[str, ScalerRuleProfile] = dict(profiles)
        if active_version not in self._profiles:
            raise KeyError(f"Unknown active rule version: {active_version}")
        self._active_version = active_version

    @property
    def active_version(self) -> str:
        return self._active_version

    @property
    def active_profile(self) -> ScalerRuleProfile:
        return self._profiles[self._active_version]

    def register_profile(self, profile: ScalerRuleProfile, activate: bool = False) -> None:
        self._profiles[profile.rule_version] = profile
        if activate:
            self._active_version = profile.rule_version

    def get_profile(self, rule_version: str | None = None) -> ScalerRuleProfile:
        ver = rule_version or self._active_version
        if ver not in self._profiles:
            raise KeyError(f"Rule version not registered: {ver}")
        return self._profiles[ver]

    def list_versions(self) -> list[str]:
        return sorted(self._profiles.keys())

    def _is_sentinel(self, dec_val: Decimal, profile: ScalerRuleProfile) -> bool:
        return any(abs(dec_val - s) <= Decimal("1e-9") for s in profile.sentinel_values)

    def _scale_single_feature(
        self, raw_val: float, spec: FeatureScaleSpec, profile: ScalerRuleProfile
    ) -> tuple[Decimal, bool, bool, bool]:
        dec_val = _safe_to_decimal(raw_val)
        if dec_val is None or self._is_sentinel(dec_val, profile):
            return Decimal("0"), True, False, False
        if spec.zero_variance or spec.spread <= TINY_SPREAD_FLOOR:
            return Decimal("0"), False, False, True

        with localcontext() as ctx:
            ctx.prec = CALC_PRECISION
            if abs(dec_val) >= EXTREME_MAGNITUDE_TRIGGER:
                sign = Decimal("-1") if dec_val < 0 else Decimal("1")
                log_scaled = (abs(dec_val) + Decimal("1")).ln()
                return sign * profile.scale_cap * (log_scaled / (log_scaled + Decimal("1"))), False, True, False

            z = (dec_val - spec.center) / spec.spread
            cap = profile.scale_cap
            soft_knee = cap * Decimal("0.85")
            if abs(z) <= soft_knee:
                return z, False, False, False
            sign = Decimal("-1") if z < 0 else Decimal("1")
            excess = abs(z) - soft_knee
            headroom = cap - soft_knee
            return sign * (soft_knee + headroom * (excess / (excess + headroom))), False, True, False

    def calibrate_slot(
        self, slot: MaskedSlurrySlot, rule_version: str | None = None
    ) -> tuple[CalibratedSlurryVector, int, int, int]:
        profile = self.get_profile(rule_version or slot.record.rule_version)
        rec = slot.record
        raw_values = (rec.floc_dosage_gpt, rec.solids_pct, rec.caustic_ratio, rec.temp_c, rec.si_al_ratio)
        scaled, missing_flags, clamped_flags = [], [], []
        sentinel_hits = clamp_hits = zero_var_hits = 0

        for name, raw_val in zip(FEATURE_NAMES, raw_values):
            val, is_miss, is_clamp, is_zvar = self._scale_single_feature(raw_val, profile.features[name], profile)
            scaled.append(val)
            missing_flags.append(is_miss)
            clamped_flags.append(is_clamp)
            sentinel_hits += int(is_miss)
            clamp_hits += int(is_clamp)
            zero_var_hits += int(is_zvar)

        target_dec = _safe_to_decimal(rec.settling_velocity_m_h)
        target_valid = (
            target_dec is not None
            and not self._is_sentinel(target_dec, profile)
            and abs(target_dec) < EXTREME_MAGNITUDE_TRIGGER
        )
        effective_valid = slot.valid_mask and target_valid
        vec = CalibratedSlurryVector(
            key=slot.key, rule_version=profile.rule_version, valid_mask=effective_valid,
            effective_weight=slot.effective_weight if effective_valid else Decimal("0"),
            scaled_features=tuple(scaled), missing_flags=tuple(missing_flags), clamped_flags=tuple(clamped_flags),
            target_velocity=target_dec if target_valid and target_dec is not None else Decimal("0"),
            target_valid=target_valid,
            raw_si_al_ratio=rec.si_al_ratio if math.isfinite(rec.si_al_ratio) else 0.0,
            ore_grade=rec.ore_grade,
        )
        return vec, sentinel_hits, clamp_hits, zero_var_hits

    def calibrate_slots(
        self, slots: Sequence[MaskedSlurrySlot], rule_version: str | None = None
    ) -> CalibrationBatchSummary:
        target_ver = rule_version or self._active_version
        vectors: list[CalibratedSlurryVector] = []
        total_sentinels = total_clamps = total_zvar = active_n = 0
        for slot in slots:
            vec, s_hit, c_hit, z_hit = self.calibrate_slot(slot, rule_version=target_ver)
            vectors.append(vec)
            total_sentinels += s_hit
            total_clamps += c_hit
            total_zvar += z_hit
            active_n += int(vec.valid_mask)
        return CalibrationBatchSummary(
            target_ver, len(slots), active_n, total_sentinels, total_clamps, total_zvar, tuple(vectors)
        )

    def fit_profile_from_slots(
        self,
        new_version: str,
        slots: Iterable[MaskedSlurrySlot],
        scale_cap: Decimal = Decimal("12.0"),
        sentinel_values: Sequence[Decimal] = (Decimal("-999"), Decimal("-9999"), Decimal("999999")),
    ) -> ScalerRuleProfile:
        sentinels = tuple(sentinel_values)
        buckets: dict[str, list[Decimal]] = {name: [] for name in FEATURE_NAMES}
        for slot in slots:
            if not slot.valid_mask:
                continue
            r = slot.record
            for name, raw_val in zip(FEATURE_NAMES, (r.floc_dosage_gpt, r.solids_pct, r.caustic_ratio, r.temp_c, r.si_al_ratio)):
                dec_val = _safe_to_decimal(raw_val)
                if dec_val is None or abs(dec_val) >= EXTREME_MAGNITUDE_TRIGGER:
                    continue
                if any(abs(dec_val - s) <= Decimal("1e-9") for s in sentinels):
                    continue
                buckets[name].append(dec_val)

        specs: dict[str, FeatureScaleSpec] = {}
        with localcontext() as ctx:
            ctx.prec = CALC_PRECISION
            for name in FEATURE_NAMES:
                vals = buckets[name]
                if not vals:
                    specs[name] = FeatureScaleSpec(name, Decimal("0"), Decimal("0"), True)
                    continue
                anchor, n_dec = vals[0], Decimal(len(vals))
                center = anchor + sum((v - anchor for v in vals), Decimal("0")) / n_dec
                variance = sum(((v - center) * (v - center) for v in vals), Decimal("0")) / n_dec
                if variance <= TINY_SPREAD_FLOOR * TINY_SPREAD_FLOOR:
                    specs[name] = FeatureScaleSpec(name, center, Decimal("0"), True)
                else:
                    specs[name] = FeatureScaleSpec(name, center, variance.sqrt(), False)
        return ScalerRuleProfile(new_version, scale_cap, sentinels, specs)
