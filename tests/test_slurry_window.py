from __future__ import annotations

import unittest
from decimal import Decimal

from bayer_mud_settle.slurry_window import (
    SlurryTelemetryRecord,
    SlurryWindowService,
    WindowSpec,
    compute_slot_digest,
)


def _make_record(
    ts: int,
    seq: int = 1,
    ac: str = "AC-HP1",
    th: str = "TH-01",
    slot_kind: str = "ACTIVE",
    is_idle: bool = False,
    feed_flow: float = 115.0,
    slot_weight: float = 1.0,
) -> SlurryTelemetryRecord:
    return SlurryTelemetryRecord(
        event_ts_ms=ts,
        autoclave_id=ac,
        thickener_id=th,
        sample_seq=seq,
        floc_dosage_gpt=50.0,
        solids_pct=9.8,
        caustic_ratio=1.50,
        temp_c=96.5,
        si_al_ratio=0.082,
        settling_velocity_m_h=1.95,
        feed_flow_m3h=feed_flow,
        slot_kind=slot_kind,
        slot_weight=slot_weight,
        is_idle_slot=is_idle,
    )


class TestSlurryWindow(unittest.TestCase):
    def test_half_open_window_boundaries_prevent_double_counting(self) -> None:
        base = 1_700_000_000_000
        spec = WindowSpec(window_start_ms=base, window_end_ms=base + 10_000)
        svc = SlurryWindowService(spec)
        records = [
            _make_record(base - 1, seq=1),
            _make_record(base, seq=2),
            _make_record(base + 9_999, seq=3),
            _make_record(base + 10_000, seq=4),
            _make_record(base + 15_000, seq=5),
        ]
        windows = svc.split_adjacent_windows(records, window_count=2)
        w0_seqs = [s.record.sample_seq for s in windows[0].all_slots()]
        w1_seqs = [s.record.sample_seq for s in windows[1].all_slots()]
        self.assertEqual(w0_seqs, [2, 3])
        self.assertEqual(w1_seqs, [4, 5])
        self.assertEqual(set(w0_seqs) & set(w1_seqs), set())

    def test_padding_and_idle_slots_masked_out(self) -> None:
        base = 1_700_000_000_000
        spec = WindowSpec(window_start_ms=base, window_end_ms=base + 60_000)
        svc = SlurryWindowService(spec)
        records = [
            _make_record(base + 100, seq=1, slot_weight=1.25),
            _make_record(base + 200, seq=2, slot_kind="PADDING", slot_weight=2.0),
            _make_record(base + 300, seq=3, is_idle=True, slot_weight=1.5),
            _make_record(base + 400, seq=4, slot_kind="SHUTDOWN"),
            _make_record(base + 500, seq=5, feed_flow=0.0),
            _make_record(base + 600, seq=6, slot_weight=0.75),
        ]
        rep = svc.partition_window(records, micro_batch_size=3)
        self.assertEqual(rep.valid_count, 2)
        self.assertEqual(rep.padding_masked_count, 4)
        self.assertEqual(rep.active_weight_sum, Decimal("2.0"))
        for slot in rep.all_slots():
            if slot.record.sample_seq in {2, 3, 4, 5}:
                self.assertFalse(slot.valid_mask)
                self.assertEqual(slot.effective_weight, Decimal("0"))

    def test_late_arrival_watermark_expiration(self) -> None:
        base = 1_700_000_000_000
        spec = WindowSpec(
            window_start_ms=base,
            window_end_ms=base + 100_000,
            watermark_ms=base + 80_000,
            allowed_lateness_ms=20_000,
        )
        svc = SlurryWindowService(spec)
        records = [
            _make_record(base + 59_999, seq=1),
            _make_record(base + 60_000, seq=2),
            _make_record(base + 85_000, seq=3),
        ]
        rep = svc.partition_window(records)
        self.assertEqual(rep.late_expired_count, 1)
        self.assertEqual(rep.valid_count, 2)
        expired = [s for s in rep.all_slots() if s.record.sample_seq == 1][0]
        self.assertEqual(expired.mask_reason, "LATE_WATERMARK_EXPIRED")

    def test_canonical_order_invariance_across_permutations(self) -> None:
        base = 1_700_000_000_000
        spec = WindowSpec(window_start_ms=base, window_end_ms=base + 60_000)
        svc = SlurryWindowService(spec)
        records = [
            _make_record(base + 500, seq=2, ac="AC-HP2", th="TH-02"),
            _make_record(base + 100, seq=1, ac="AC-HP1", th="TH-01"),
            _make_record(base + 500, seq=1, ac="AC-HP1", th="TH-02"),
            _make_record(base + 500, seq=1, ac="AC-HP2", th="TH-01"),
        ]
        rep_a = svc.partition_window(records)
        rep_b = svc.partition_window(list(reversed(records)))
        keys_a = [s.key for s in rep_a.all_slots()]
        keys_b = [s.key for s in rep_b.all_slots()]
        self.assertEqual(keys_a, keys_b)
        self.assertEqual(compute_slot_digest(rep_a.all_slots()), compute_slot_digest(rep_b.all_slots()))

    def test_uneven_micro_batch_slicing_preserves_total_weight(self) -> None:
        base = 1_700_000_000_000
        spec = WindowSpec(window_start_ms=base, window_end_ms=base + 60_000)
        svc = SlurryWindowService(spec)
        records = [_make_record(base + i * 100, seq=i + 1, slot_weight=1.1) for i in range(11)]
        rep = svc.partition_window(records, size_schedule=(2, 5, 3))
        sizes = [len(mb.slots) for mb in rep.micro_batches]
        self.assertEqual(sizes, [2, 5, 3, 1])
        summed = sum((mb.active_weight_sum for mb in rep.micro_batches), Decimal("0"))
        self.assertEqual(summed, rep.active_weight_sum)

    def test_duplicate_canonical_key_masked_cleanly(self) -> None:
        base = 1_700_000_000_000
        spec = WindowSpec(window_start_ms=base, window_end_ms=base + 60_000)
        svc = SlurryWindowService(spec)
        dup_a = _make_record(base + 200, seq=7, ac="AC-HP1", th="TH-01", slot_weight=1.0)
        dup_b = _make_record(base + 200, seq=7, ac="AC-HP1", th="TH-01", slot_weight=1.0)
        rep = svc.partition_window([dup_a, dup_b])
        self.assertEqual(rep.valid_count, 1)
        self.assertEqual(rep.duplicate_key_count, 1)

    def test_invalid_window_spec_rejected(self) -> None:
        with self.assertRaises(ValueError):
            WindowSpec(window_start_ms=1000, window_end_ms=1000)
        with self.assertRaises(ValueError):
            WindowSpec(window_start_ms=1000, window_end_ms=2000, allowed_lateness_ms=-1)


if __name__ == "__main__":
    unittest.main()
