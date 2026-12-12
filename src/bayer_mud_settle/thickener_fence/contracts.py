from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, Mapping

from bayer_mud_settle.slurry_window.contracts import CanonicalKey

DEFAULT_MISSING_SENTINELS: tuple[float, ...] = (-999.0, -9999.0, 999999.0)
DEFAULT_CORE_CHANNEL_FIELDS: tuple[str, ...] = (
    "floc_dosage_gpt",
    "solids_pct",
    "caustic_ratio",
    "temp_c",
    "si_al_ratio",
    "settling_velocity_m_h",
)


@dataclass(frozen=True)
class OreBoundsConfig:
    # 以下 18 个字段保持历史顺序（含默认值），确保旧的位置参数构造仍然兼容
    velocity_hard_min: float = 0.05
    velocity_hard_max: float = 12.0
    velocity_nominal_low: float = 0.65
    velocity_nominal_high: float = 5.2
    rake_warn_pct: float = 68.0
    rake_turnover_pct: float = 84.0
    pipe_plug_kpa: float = 480.0
    pipe_plug_flow_m3h: float = 6.0
    density_min: float = 1.12
    density_max: float = 1.68
    density_turnover_spike: float = 1.62
    si_al_long_tail_threshold: float = 0.135
    long_tail_min_velocity: float = 0.18
    long_tail_max_velocity: float = 1.45
    long_tail_min_weight: Decimal = Decimal("0.85")
    long_tail_ore_tags: frozenset[str] = frozenset({"HIGH_SI_AL", "DIASPORE_HARD", "REFRACTORY_TAIL"})
    fault_downweight_floor: Decimal = Decimal("0.05")
    quarantine_weight: Decimal = Decimal("0.0")
    # 二期管控底线新增字段（全部带默认值，仅以关键字/配置映射注入）
    rake_critical_pct: float = 95.0
    rake_signal_valid_min: float = 0.0
    density_critical_spike: float = 1.72
    suspected_tail_weight: Decimal = Decimal("0.5")
    missing_sentinel_values: tuple[float, ...] = DEFAULT_MISSING_SENTINELS
    core_channel_fields: tuple[str, ...] = DEFAULT_CORE_CHANNEL_FIELDS
    feature_channel_count: int = 5
    min_present_core_channels: int = 1
    quarantine_all_features_missing: bool = True
    si_al_plausible_min: float = 0.0
    si_al_plausible_max: float = 1.0
    si_al_extreme_magnitude: float = 1e12

    def __post_init__(self) -> None:
        if self.velocity_hard_min <= 0 or self.velocity_hard_max <= self.velocity_hard_min:
            raise ValueError("Invalid settling velocity hard bounds")
        if self.rake_turnover_pct <= self.rake_warn_pct:
            raise ValueError("rake_turnover_pct must exceed rake_warn_pct")
        if self.rake_critical_pct <= self.rake_turnover_pct:
            raise ValueError("rake_critical_pct must exceed rake_turnover_pct")
        if self.density_critical_spike <= self.density_turnover_spike:
            raise ValueError("density_critical_spike must exceed density_turnover_spike")
        if self.si_al_plausible_max <= self.si_al_plausible_min:
            raise ValueError("Invalid si_al plausible range")
        if self.si_al_extreme_magnitude <= 0:
            raise ValueError("si_al_extreme_magnitude must be positive")
        if not (Decimal("0") <= self.quarantine_weight <= self.fault_downweight_floor <=
                self.suspected_tail_weight <= self.long_tail_min_weight <= Decimal("1")):
            raise ValueError("Invalid guard weight ordering")
        if self.min_present_core_channels < 1:
            raise ValueError("min_present_core_channels must be >= 1")
        if self.feature_channel_count < 1 or len(self.core_channel_fields) < self.feature_channel_count + 1:
            raise ValueError("Inconsistent core channel configuration")

    @classmethod
    def from_mapping(cls, raw: Mapping[str, Any]) -> OreBoundsConfig:
        vel, rake = raw.get("settling_velocity_m_h", {}), raw.get("rake_torque_pct", {})
        pipe, dens = raw.get("feed_pipe_kpa", {}), raw.get("underflow_density_kg_l", {})
        tail = raw.get("long_tail_high_si_al", {})
        signal = raw.get("signal_quality", {})
        si_guard = raw.get("si_al_analyzer_guard", {})
        tags = frozenset(str(t).upper() for t in tail.get("ore_tags", ("HIGH_SI_AL", "DIASPORE_HARD", "REFRACTORY_TAIL")))
        sentinels = tuple(float(v) for v in signal.get("missing_sentinel_values", DEFAULT_MISSING_SENTINELS))
        core_fields = tuple(str(f) for f in signal.get("core_channel_fields", DEFAULT_CORE_CHANNEL_FIELDS))
        return cls(
            velocity_hard_min=float(vel.get("hard_min", 0.05)), velocity_hard_max=float(vel.get("hard_max", 12.0)),
            velocity_nominal_low=float(vel.get("nominal_low", 0.65)), velocity_nominal_high=float(vel.get("nominal_high", 5.2)),
            rake_warn_pct=float(rake.get("warn_threshold", 68.0)), rake_turnover_pct=float(rake.get("turnover_limit", 84.0)),
            pipe_plug_kpa=float(pipe.get("plug_pressure", 480.0)), pipe_plug_flow_m3h=float(pipe.get("min_flow_for_pressure_m3h", 6.0)),
            density_min=float(dens.get("min_valid", 1.12)), density_max=float(dens.get("max_valid", 1.68)),
            density_turnover_spike=float(dens.get("turnover_spike", 1.62)),
            si_al_long_tail_threshold=float(tail.get("si_al_threshold", 0.135)),
            long_tail_min_velocity=float(tail.get("min_settling_velocity", 0.18)),
            long_tail_max_velocity=float(tail.get("max_settling_velocity", 1.45)),
            long_tail_min_weight=Decimal(str(tail.get("min_preserved_weight", "0.85"))),
            long_tail_ore_tags=tags,
            fault_downweight_floor=Decimal(str(raw.get("fault_downweight_floor", "0.05"))),
            quarantine_weight=Decimal(str(raw.get("quarantine_weight", "0.0"))),
            rake_critical_pct=float(rake.get("critical_limit", 95.0)),
            rake_signal_valid_min=float(rake.get("signal_valid_min", 0.0)),
            density_critical_spike=float(dens.get("critical_spike", 1.72)),
            suspected_tail_weight=Decimal(str(tail.get("suspected_tail_weight", "0.5"))),
            missing_sentinel_values=sentinels,
            core_channel_fields=core_fields,
            feature_channel_count=int(signal.get("feature_channel_count", 5)),
            min_present_core_channels=int(signal.get("min_present_core_channels", 1)),
            quarantine_all_features_missing=bool(signal.get("quarantine_all_features_missing", True)),
            si_al_plausible_min=float(si_guard.get("plausible_min", 0.0)),
            si_al_plausible_max=float(si_guard.get("plausible_max", 1.0)),
            si_al_extreme_magnitude=float(si_guard.get("extreme_magnitude", 1e12)),
        )


@dataclass(frozen=True)
class FenceVerdict:
    key: CanonicalKey
    action: str
    weight_multiplier: Decimal
    reasons: tuple[str, ...]
    long_tail_preserved: bool = False
    quarantined: bool = False
    tail_evidence: str = "NONE"
    quality_flags: tuple[str, ...] = ()


@dataclass(frozen=True)
class FenceBatchReport:
    total_evaluated: int
    passed_count: int
    downweighted_count: int
    quarantined_count: int
    long_tail_preserved_count: int
    verdicts: tuple[FenceVerdict, ...] = field(default_factory=tuple)
    fully_missing_count: int = 0
    all_features_missing_count: int = 0
    signal_lost_count: int = 0
    critical_quarantine_count: int = 0
    suspected_long_tail_count: int = 0
    analyzer_fault_tail_blocked_count: int = 0

    def verdict_by_key(self) -> dict[CanonicalKey, FenceVerdict]:
        return {verdict.key: verdict for verdict in self.verdicts}
