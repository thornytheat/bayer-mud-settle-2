from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, Mapping

from bayer_mud_settle.slurry_window.contracts import CanonicalKey


@dataclass(frozen=True)
class OreBoundsConfig:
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

    def __post_init__(self) -> None:
        if self.velocity_hard_min <= 0 or self.velocity_hard_max <= self.velocity_hard_min:
            raise ValueError("Invalid settling velocity hard bounds")
        if self.rake_turnover_pct <= self.rake_warn_pct:
            raise ValueError("rake_turnover_pct must exceed rake_warn_pct")
        if not (Decimal("0") <= self.quarantine_weight <= self.fault_downweight_floor <= Decimal("1")):
            raise ValueError("Invalid downweight weight ordering")

    @classmethod
    def from_mapping(cls, raw: Mapping[str, Any]) -> OreBoundsConfig:
        vel, rake = raw.get("settling_velocity_m_h", {}), raw.get("rake_torque_pct", {})
        pipe, dens = raw.get("feed_pipe_kpa", {}), raw.get("underflow_density_kg_l", {})
        tail = raw.get("long_tail_high_si_al", {})
        tags = frozenset(str(t).upper() for t in tail.get("ore_tags", ("HIGH_SI_AL", "DIASPORE_HARD", "REFRACTORY_TAIL")))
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
        )


@dataclass(frozen=True)
class FenceVerdict:
    key: CanonicalKey
    action: str
    weight_multiplier: Decimal
    reasons: tuple[str, ...]
    long_tail_preserved: bool = False
    quarantined: bool = False


@dataclass(frozen=True)
class FenceBatchReport:
    total_evaluated: int
    passed_count: int
    downweighted_count: int
    quarantined_count: int
    long_tail_preserved_count: int
    verdicts: tuple[FenceVerdict, ...] = field(default_factory=tuple)

    def verdict_by_key(self) -> dict[CanonicalKey, FenceVerdict]:
        return {verdict.key: verdict for verdict in self.verdicts}
