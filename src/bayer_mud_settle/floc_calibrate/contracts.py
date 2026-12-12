from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, Mapping

from bayer_mud_settle.slurry_window.contracts import CanonicalKey

FEATURE_NAMES: tuple[str, ...] = ("floc_dosage_gpt", "solids_pct", "caustic_ratio", "temp_c", "si_al_ratio")


@dataclass(frozen=True)
class FeatureScaleSpec:
    name: str
    center: Decimal
    spread: Decimal
    zero_variance: bool = False

    @classmethod
    def from_mapping(cls, name: str, raw: Mapping[str, Any]) -> FeatureScaleSpec:
        center, spread = Decimal(str(raw["center"])), Decimal(str(raw["spread"]))
        is_zero = abs(spread) <= Decimal("1e-30")
        return cls(name=name, center=center, spread=Decimal("0") if is_zero else abs(spread), zero_variance=is_zero)

    def to_dict(self) -> dict[str, Any]:
        return {"name": self.name, "center": str(self.center), "spread": str(self.spread), "zero_variance": self.zero_variance}


@dataclass(frozen=True)
class ScalerRuleProfile:
    rule_version: str
    scale_cap: Decimal
    sentinel_values: tuple[Decimal, ...]
    features: Mapping[str, FeatureScaleSpec]

    def __post_init__(self) -> None:
        if not self.rule_version.strip():
            raise ValueError("rule_version must be non-empty")
        if self.scale_cap <= Decimal("0"):
            raise ValueError("scale_cap must be positive")
        missing = [name for name in FEATURE_NAMES if name not in self.features]
        if missing:
            raise ValueError(f"Missing feature scale specs: {missing}")

    @classmethod
    def from_mapping(cls, version: str, raw: Mapping[str, Any]) -> ScalerRuleProfile:
        sentinels = tuple(Decimal(str(v)) for v in raw.get("sentinel_values", (-999.0, -9999.0)))
        feat_raw = raw.get("features", {})
        return cls(
            rule_version=version,
            scale_cap=Decimal(str(raw.get("scale_cap", "12.0"))),
            sentinel_values=sentinels,
            features={name: FeatureScaleSpec.from_mapping(name, feat_raw[name]) for name in FEATURE_NAMES},
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "rule_version": self.rule_version,
            "scale_cap": str(self.scale_cap),
            "sentinel_values": [str(v) for v in self.sentinel_values],
            "features": {name: self.features[name].to_dict() for name in FEATURE_NAMES},
        }


@dataclass(frozen=True)
class CalibratedSlurryVector:
    key: CanonicalKey
    rule_version: str
    valid_mask: bool
    effective_weight: Decimal
    scaled_features: tuple[Decimal, ...]
    missing_flags: tuple[bool, ...]
    clamped_flags: tuple[bool, ...]
    target_velocity: Decimal
    target_valid: bool
    raw_si_al_ratio: float
    ore_grade: str


@dataclass(frozen=True)
class CalibrationBatchSummary:
    rule_version: str
    total_slots: int
    active_slots: int
    sentinel_hits: int
    extreme_clamps: int
    zero_variance_hits: int
    vectors: tuple[CalibratedSlurryVector, ...] = field(default_factory=tuple)
