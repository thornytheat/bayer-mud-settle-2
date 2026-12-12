from __future__ import annotations

from dataclasses import asdict, dataclass, field
from decimal import Decimal
from typing import Any, Mapping

CanonicalKey = tuple[int, str, str, int]
INACTIVE_SLOT_KINDS = frozenset({"PADDING", "SHUTDOWN", "IDLE", "FLUSH", "MAINTENANCE"})


@dataclass(frozen=True)
class WindowSpec:
    window_start_ms: int
    window_end_ms: int
    watermark_ms: int | None = None
    allowed_lateness_ms: int = 60_000
    default_micro_batch_size: int = 16

    def __post_init__(self) -> None:
        if self.window_end_ms <= self.window_start_ms:
            raise ValueError(f"Invalid half-open window [{self.window_start_ms}, {self.window_end_ms})")
        if self.allowed_lateness_ms < 0:
            raise ValueError("allowed_lateness_ms must be non-negative")
        if self.default_micro_batch_size < 1:
            raise ValueError("default_micro_batch_size must be >= 1")

    @property
    def lateness_floor_ms(self) -> int | None:
        return None if self.watermark_ms is None else self.watermark_ms - self.allowed_lateness_ms

    def contains_timestamp(self, event_ts_ms: int) -> bool:
        return self.window_start_ms <= event_ts_ms < self.window_end_ms


@dataclass(frozen=True)
class SlurryTelemetryRecord:
    event_ts_ms: int
    autoclave_id: str
    thickener_id: str
    sample_seq: int
    floc_dosage_gpt: float
    solids_pct: float
    caustic_ratio: float
    temp_c: float
    si_al_ratio: float
    settling_velocity_m_h: float
    feed_flow_m3h: float = 120.0
    rake_torque_pct: float = 42.0
    feed_pipe_kpa: float = 210.0
    underflow_density_kg_l: float = 1.38
    ore_grade: str = "STANDARD_BAUXITE"
    slot_kind: str = "ACTIVE"
    slot_weight: float = 1.0
    is_idle_slot: bool = False
    bed_turnover_flag: bool = False
    rule_version: str = "floc-v1"

    def canonical_key(self) -> CanonicalKey:
        return (int(self.event_ts_ms), str(self.autoclave_id), str(self.thickener_id), int(self.sample_seq))

    @classmethod
    def from_mapping(cls, raw: Mapping[str, Any]) -> SlurryTelemetryRecord:
        def as_float(value: Any) -> float:
            # JSON null / None 表示通道缺失，归一为 NaN 缺失态，由校准与围栏完整性闸门处置；
            # 非法字符串等仍由 float() 抛出 ValueError，由 HTTP 层返回 400。
            return float("nan") if value is None else float(value)

        return cls(
            event_ts_ms=int(raw["event_ts_ms"]), autoclave_id=str(raw["autoclave_id"]),
            thickener_id=str(raw["thickener_id"]), sample_seq=int(raw["sample_seq"]),
            floc_dosage_gpt=as_float(raw["floc_dosage_gpt"]),
            solids_pct=as_float(raw["solids_pct"]),
            caustic_ratio=as_float(raw["caustic_ratio"]),
            temp_c=as_float(raw["temp_c"]),
            si_al_ratio=as_float(raw["si_al_ratio"]),
            settling_velocity_m_h=as_float(raw["settling_velocity_m_h"]),
            feed_flow_m3h=as_float(raw.get("feed_flow_m3h", 120.0)),
            rake_torque_pct=as_float(raw.get("rake_torque_pct", 42.0)),
            feed_pipe_kpa=as_float(raw.get("feed_pipe_kpa", 210.0)),
            underflow_density_kg_l=as_float(raw.get("underflow_density_kg_l", 1.38)),
            ore_grade=str(raw.get("ore_grade", "STANDARD_BAUXITE")), slot_kind=str(raw.get("slot_kind", "ACTIVE")),
            slot_weight=as_float(raw.get("slot_weight", 1.0)), is_idle_slot=bool(raw.get("is_idle_slot", False)),
            bed_turnover_flag=bool(raw.get("bed_turnover_flag", False)), rule_version=str(raw.get("rule_version", "floc-v1")),
        )

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class MaskedSlurrySlot:
    key: CanonicalKey
    record: SlurryTelemetryRecord
    valid_mask: bool
    effective_weight: Decimal
    mask_reason: str
    window_index: int = 0


@dataclass(frozen=True)
class SlurryMicroBatch:
    batch_index: int
    slots: tuple[MaskedSlurrySlot, ...]
    valid_count: int
    masked_count: int
    active_weight_sum: Decimal
    canonical_digest: str


@dataclass(frozen=True)
class WindowPartitionReport:
    spec: WindowSpec
    total_ingested: int
    valid_count: int
    padding_masked_count: int
    out_of_window_count: int
    late_expired_count: int
    duplicate_key_count: int
    active_weight_sum: Decimal
    micro_batches: tuple[SlurryMicroBatch, ...] = field(default_factory=tuple)

    def all_slots(self) -> list[MaskedSlurrySlot]:
        return [slot for batch in self.micro_batches for slot in batch.slots]
