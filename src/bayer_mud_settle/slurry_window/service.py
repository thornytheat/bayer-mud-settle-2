from __future__ import annotations

import hashlib
import math
from dataclasses import replace
from decimal import Decimal
from typing import Any, Iterable, Mapping, Sequence

from bayer_mud_settle.slurry_window.contracts import (
    INACTIVE_SLOT_KINDS,
    CanonicalKey,
    MaskedSlurrySlot,
    SlurryMicroBatch,
    SlurryTelemetryRecord,
    WindowPartitionReport,
    WindowSpec,
)


def canonical_sort_key(record: SlurryTelemetryRecord) -> CanonicalKey:
    return record.canonical_key()


def load_window_spec_from_dict(
    cfg: Mapping[str, Any], window_start_ms: int, watermark_ms: int | None = None
) -> WindowSpec:
    duration_ms = int(cfg.get("window_duration_ms", 300_000))
    return WindowSpec(
        window_start_ms=window_start_ms,
        window_end_ms=window_start_ms + duration_ms,
        watermark_ms=watermark_ms,
        allowed_lateness_ms=int(cfg.get("allowed_lateness_ms", 60_000)),
        default_micro_batch_size=int(cfg.get("default_micro_batch_size", 16)),
    )


def compute_slot_digest(slots: Sequence[MaskedSlurrySlot]) -> str:
    hasher = hashlib.sha256()
    for slot in sorted((s for s in slots if s.valid_mask), key=lambda item: item.key):
        token = f"{slot.key[0]}|{slot.key[1]}|{slot.key[2]}|{slot.key[3]}|{slot.effective_weight}\n"
        hasher.update(token.encode("utf-8"))
    return hasher.hexdigest()[:16]


class SlurryWindowService:
    def __init__(self, spec: WindowSpec) -> None:
        self._spec = spec

    @property
    def spec(self) -> WindowSpec:
        return self._spec

    def evaluate_slot(self, record: SlurryTelemetryRecord, window_index: int = 0) -> MaskedSlurrySlot:
        key = canonical_sort_key(record)
        kind_upper = record.slot_kind.strip().upper()

        if record.is_idle_slot or kind_upper in INACTIVE_SLOT_KINDS:
            return MaskedSlurrySlot(key, record, False, Decimal("0"), "IDLE_OR_PADDING_SLOT", window_index)
        if not math.isfinite(record.feed_flow_m3h) or record.feed_flow_m3h <= 0.0:
            return MaskedSlurrySlot(key, record, False, Decimal("0"), "ZERO_FEED_FLOW", window_index)
        if not math.isfinite(record.slot_weight) or record.slot_weight <= 0.0:
            return MaskedSlurrySlot(key, record, False, Decimal("0"), "NON_POSITIVE_WEIGHT", window_index)
        if not self._spec.contains_timestamp(record.event_ts_ms):
            reason = "BEFORE_WINDOW_START" if record.event_ts_ms < self._spec.window_start_ms else "AT_OR_AFTER_WINDOW_END"
            return MaskedSlurrySlot(key, record, False, Decimal("0"), reason, window_index)
        lateness_floor = self._spec.lateness_floor_ms
        if lateness_floor is not None and record.event_ts_ms < lateness_floor:
            return MaskedSlurrySlot(key, record, False, Decimal("0"), "LATE_WATERMARK_EXPIRED", window_index)

        return MaskedSlurrySlot(key, record, True, Decimal(repr(record.slot_weight)), "ACTIVE", window_index)

    def partition_window(
        self,
        records: Iterable[SlurryTelemetryRecord],
        micro_batch_size: int | None = None,
        size_schedule: Sequence[int] | None = None,
        keep_masked_slots: bool = True,
    ) -> WindowPartitionReport:
        raw_list = list(records)
        deduped_slots: list[MaskedSlurrySlot] = []
        seen_active_keys: set[CanonicalKey] = set()
        valid_count = padding_masked = out_of_window = late_expired = duplicate_keys = 0
        active_weight = Decimal("0")

        for rec in sorted(raw_list, key=canonical_sort_key):
            evaluated = self.evaluate_slot(rec)
            if evaluated.valid_mask:
                if evaluated.key in seen_active_keys:
                    duplicate_keys += 1
                    evaluated = replace(evaluated, valid_mask=False, effective_weight=Decimal("0"), mask_reason="DUPLICATE_CANONICAL_KEY")
                else:
                    seen_active_keys.add(evaluated.key)
                    valid_count += 1
                    active_weight += evaluated.effective_weight
            elif evaluated.mask_reason in {"IDLE_OR_PADDING_SLOT", "ZERO_FEED_FLOW", "NON_POSITIVE_WEIGHT"}:
                padding_masked += 1
            elif evaluated.mask_reason in {"BEFORE_WINDOW_START", "AT_OR_AFTER_WINDOW_END"}:
                out_of_window += 1
            elif evaluated.mask_reason == "LATE_WATERMARK_EXPIRED":
                late_expired += 1

            if keep_masked_slots or evaluated.valid_mask:
                deduped_slots.append(evaluated)

        batches = self.slice_micro_batches(deduped_slots, micro_batch_size=micro_batch_size, size_schedule=size_schedule)
        return WindowPartitionReport(
            spec=self._spec, total_ingested=len(raw_list), valid_count=valid_count,
            padding_masked_count=padding_masked, out_of_window_count=out_of_window,
            late_expired_count=late_expired, duplicate_key_count=duplicate_keys,
            active_weight_sum=active_weight, micro_batches=tuple(batches),
        )

    def slice_micro_batches(
        self,
        slots: Sequence[MaskedSlurrySlot],
        micro_batch_size: int | None = None,
        size_schedule: Sequence[int] | None = None,
    ) -> list[SlurryMicroBatch]:
        if not slots:
            return []
        fallback_size = micro_batch_size or self._spec.default_micro_batch_size
        if fallback_size < 1:
            raise ValueError("micro_batch_size must be >= 1")
        batches: list[SlurryMicroBatch] = []
        cursor = batch_idx = 0
        while cursor < len(slots):
            step = int(size_schedule[batch_idx % len(size_schedule)]) if size_schedule else fallback_size
            if step < 1:
                raise ValueError("Every entry in size_schedule must be >= 1")
            chunk = tuple(slots[cursor : cursor + step])
            valid_n = sum(1 for item in chunk if item.valid_mask)
            w_sum = sum((item.effective_weight for item in chunk if item.valid_mask), Decimal("0"))
            batches.append(
                SlurryMicroBatch(batch_idx, chunk, valid_n, len(chunk) - valid_n, w_sum, compute_slot_digest(chunk))
            )
            cursor += step
            batch_idx += 1
        return batches

    def split_adjacent_windows(
        self, records: Iterable[SlurryTelemetryRecord], window_count: int
    ) -> list[WindowPartitionReport]:
        if window_count < 1:
            raise ValueError("window_count must be >= 1")
        raw_list = list(records)
        duration = self._spec.window_end_ms - self._spec.window_start_ms
        reports: list[WindowPartitionReport] = []
        for idx in range(window_count):
            w_start = self._spec.window_start_ms + idx * duration
            w_spec = replace(self._spec, window_start_ms=w_start, window_end_ms=w_start + duration)
            reports.append(SlurryWindowService(w_spec).partition_window(raw_list, keep_masked_slots=False))
        return reports
