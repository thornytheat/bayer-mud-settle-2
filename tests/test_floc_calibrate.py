from __future__ import annotations

import math
import unittest
from decimal import Decimal

from bayer_mud_settle.floc_calibrate import (
    FEATURE_NAMES,
    FeatureScaleSpec,
    FlocCalibrateService,
    ScalerRuleProfile,
)
from bayer_mud_settle.slurry_window import MaskedSlurrySlot, SlurryTelemetryRecord


def _default_profiles() -> dict[str, ScalerRuleProfile]:
    v1 = ScalerRuleProfile(
        rule_version="floc-v1",
        scale_cap=Decimal("12.0"),
        sentinel_values=(Decimal("-999"), Decimal("-9999")),
        features={
            "floc_dosage_gpt": FeatureScaleSpec("floc_dosage_gpt", Decimal("48"), Decimal("14")),
            "solids_pct": FeatureScaleSpec("solids_pct", Decimal("9.5"), Decimal("2.4")),
            "caustic_ratio": FeatureScaleSpec("caustic_ratio", Decimal("1.48"), Decimal("0.16")),
            "temp_c": FeatureScaleSpec("temp_c", Decimal("96.0"), Decimal("4.5")),
            "si_al_ratio": FeatureScaleSpec("si_al_ratio", Decimal("0.085"), Decimal("0.035")),
        },
    )
    v2 = ScalerRuleProfile(
        rule_version="floc-v2",
        scale_cap=Decimal("10.0"),
        sentinel_values=(Decimal("-999"), Decimal("-9999")),
        features={
            "floc_dosage_gpt": FeatureScaleSpec("floc_dosage_gpt", Decimal("56"), Decimal("12")),
            "solids_pct": FeatureScaleSpec("solids_pct", Decimal("10.2"), Decimal("2.0")),
            "caustic_ratio": FeatureScaleSpec("caustic_ratio", Decimal("1.52"), Decimal("0.14")),
            "temp_c": FeatureScaleSpec("temp_c", Decimal("98.0"), Decimal("3.8")),
            "si_al_ratio": FeatureScaleSpec("si_al_ratio", Decimal("0.095"), Decimal("0.04")),
        },
    )
    return {"floc-v1": v1, "floc-v2": v2}


def _slot(
    floc: float = 48.0,
    solids: float = 9.5,
    caustic: float = 1.48,
    temp: float = 96.0,
    si_al: float = 0.085,
    vel: float = 1.8,
    ver: str = "floc-v1",
) -> MaskedSlurrySlot:
    rec = SlurryTelemetryRecord(
        event_ts_ms=1_700_000_000_100,
        autoclave_id="AC-HP1",
        thickener_id="TH-01",
        sample_seq=1,
        floc_dosage_gpt=floc,
        solids_pct=solids,
        caustic_ratio=caustic,
        temp_c=temp,
        si_al_ratio=si_al,
        settling_velocity_m_h=vel,
        rule_version=ver,
    )
    return MaskedSlurrySlot(
        key=rec.canonical_key(),
        record=rec,
        valid_mask=True,
        effective_weight=Decimal("1.0"),
        mask_reason="ACTIVE",
    )


class TestFlocCalibrate(unittest.TestCase):
    def test_sentinel_and_non_finite_values_isolated(self) -> None:
        svc = FlocCalibrateService(_default_profiles(), active_version="floc-v1")
        slot = _slot(floc=-999.0, solids=float("nan"), caustic=float("inf"))
        summary = svc.calibrate_slots([slot], rule_version="floc-v1")
        vec = summary.vectors[0]
        self.assertEqual(summary.sentinel_hits, 3)
        self.assertEqual(vec.missing_flags[:3], (True, True, True))
        self.assertEqual(vec.scaled_features[:3], (Decimal("0"), Decimal("0"), Decimal("0")))
        self.assertTrue(vec.valid_mask)

    def test_extreme_scale_1e120_and_1e_minus_120_stay_finite_and_bounded(self) -> None:
        svc = FlocCalibrateService(_default_profiles(), active_version="floc-v1")
        slot = _slot(floc=1e120, solids=-1e120, caustic=1e-120, temp=96.0 + 1e-12)
        summary = svc.calibrate_slots([slot], rule_version="floc-v1")
        vec = summary.vectors[0]
        self.assertGreaterEqual(summary.extreme_clamps, 2)
        self.assertGreater(vec.scaled_features[0], Decimal("0"))
        self.assertLess(vec.scaled_features[1], Decimal("0"))
        for val in vec.scaled_features:
            fval = float(val)
            self.assertTrue(math.isfinite(fval))
            self.assertLessEqual(abs(val), Decimal("12.0"))
            self.assertTrue(math.isfinite(fval * fval))

    def test_zero_variance_feature_prevents_division_by_zero(self) -> None:
        profiles = _default_profiles()
        z_feats = dict(profiles["floc-v1"].features)
        z_feats["temp_c"] = FeatureScaleSpec("temp_c", Decimal("96.0"), Decimal("0.0"), zero_variance=True)
        profiles["floc-zvar"] = ScalerRuleProfile(
            rule_version="floc-zvar",
            scale_cap=Decimal("12.0"),
            sentinel_values=(Decimal("-999"),),
            features=z_feats,
        )
        svc = FlocCalibrateService(profiles, active_version="floc-zvar")
        summary = svc.calibrate_slots([_slot(temp=102.5, ver="floc-zvar")], rule_version="floc-zvar")
        self.assertEqual(summary.zero_variance_hits, 1)
        self.assertEqual(summary.vectors[0].scaled_features[3], Decimal("0"))

    def test_versioned_profiles_produce_distinct_calibrations(self) -> None:
        svc = FlocCalibrateService(_default_profiles(), active_version="floc-v1")
        s = _slot(floc=56.0, solids=10.2)
        v1 = svc.calibrate_slots([s], rule_version="floc-v1").vectors[0]
        v2 = svc.calibrate_slots([s], rule_version="floc-v2").vectors[0]
        self.assertNotEqual(v1.scaled_features[0], v2.scaled_features[0])
        self.assertEqual(v2.scaled_features[0], Decimal("0"))
        self.assertEqual(v2.rule_version, "floc-v2")

    def test_non_finite_target_velocity_invalidates_slot(self) -> None:
        svc = FlocCalibrateService(_default_profiles(), active_version="floc-v1")
        bad_target = _slot(vel=-999.0)
        summary = svc.calibrate_slots([bad_target], rule_version="floc-v1")
        self.assertFalse(summary.vectors[0].target_valid)
        self.assertFalse(summary.vectors[0].valid_mask)
        self.assertEqual(summary.vectors[0].effective_weight, Decimal("0"))

    def test_fit_profile_marks_constant_column_and_ignores_sentinels(self) -> None:
        svc = FlocCalibrateService(_default_profiles(), active_version="floc-v1")
        slots = [
            _slot(floc=44.0, solids=9.0, temp=96.0),
            _slot(floc=52.0, solids=10.0, temp=96.0),
            _slot(floc=-999.0, solids=1e120, temp=96.0),
        ]
        fitted = svc.fit_profile_from_slots("floc-fit", slots)
        self.assertEqual(set(fitted.features.keys()), set(FEATURE_NAMES))
        self.assertTrue(fitted.features["temp_c"].zero_variance)
        self.assertEqual(fitted.features["floc_dosage_gpt"].center, Decimal("48"))
        self.assertEqual(fitted.features["floc_dosage_gpt"].spread, Decimal("4"))


if __name__ == "__main__":
    unittest.main()
