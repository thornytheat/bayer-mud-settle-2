from __future__ import annotations

import random
import unittest
from decimal import Decimal

from bayer_mud_settle.autoclave_agg import AutoclaveAggService, BASIS_DIM
from bayer_mud_settle.floc_calibrate import CalibratedSlurryVector
from bayer_mud_settle.thickener_fence import FenceVerdict


def _vec(
    seq: int,
    feats: tuple[str, ...],
    target: str,
    weight: str = "1.0",
    valid: bool = True,
    ver: str = "floc-v1",
    th: str = "TH-01",
) -> CalibratedSlurryVector:
    return CalibratedSlurryVector(
        key=(1_700_000_000_000 + seq * 100, "AC-HP1", th, seq),
        rule_version=ver,
        valid_mask=valid,
        effective_weight=Decimal(weight) if valid else Decimal("0"),
        scaled_features=tuple(Decimal(x) for x in feats),
        missing_flags=(False, False, False, False, False),
        clamped_flags=(False, False, False, False, False),
        target_velocity=Decimal(target),
        target_valid=valid,
        raw_si_al_ratio=0.085,
        ore_grade="STANDARD_BAUXITE",
    )


class TestAutoclaveAgg(unittest.TestCase):
    def test_high_offset_1e9_plus_delta_scalar_variance_no_cancellation(self) -> None:
        agg = AutoclaveAggService(precision=48)
        deltas = [Decimal(i) * Decimal("0.00125") for i in range(1, 25)]
        shifted = [Decimal("1000000000") + d for d in deltas]

        snap_delta = agg.reduce_scalar_series(deltas)
        snap_shifted = agg.reduce_scalar_series(shifted)
        self.assertLessEqual(abs(snap_shifted.variance - snap_delta.variance), Decimal("1e-24"))

        left = agg.reduce_scalar_series(shifted[:7])
        right = agg.reduce_scalar_series(shifted[7:])
        merged = agg.merge_scalar_snapshots(left, right)
        self.assertLessEqual(abs(merged.variance - snap_delta.variance), Decimal("1e-24"))
        self.assertLessEqual(abs((merged.mean - Decimal("1000000000")) - snap_delta.mean), Decimal("1e-24"))

    def test_five_way_shard_reduction_equivalence(self) -> None:
        agg = AutoclaveAggService(precision=48)
        vectors = [
            _vec(
                seq=i + 1,
                feats=(
                    str(Decimal("0.15") * i - Decimal("1.1")),
                    str(Decimal("-0.08") * i + Decimal("0.5")),
                    str(Decimal("0.04") * (i % 5) - Decimal("0.1")),
                    str(Decimal("0.09") * (i % 7) - Decimal("0.3")),
                    str(Decimal("0.05") * (i % 4)),
                ),
                target=str(Decimal("1.55") + Decimal("0.07") * (i % 9)),
                weight=str(Decimal("0.75") + Decimal("0.1") * (i % 4)),
                th=f"TH-0{(i % 3) + 1}",
            )
            for i in range(18)
        ]

        full = agg.reduce_shard(vectors, shard_id="full")
        single = agg.merge_tree([agg.reduce_shard([v], shard_id=f"s-{idx}") for idx, v in enumerate(vectors)])
        micro = agg.merge_tree(
            [
                agg.reduce_shard(vectors[:2], shard_id="m0"),
                agg.reduce_shard(vectors[2:9], shard_id="m1"),
                agg.reduce_shard(vectors[9:12], shard_id="m2"),
                agg.reduce_shard(vectors[12:], shard_id="m3"),
            ]
        )
        shuffled = list(vectors)
        random.Random(77).shuffle(shuffled)
        shuf_snap = agg.reduce_shard(shuffled, shard_id="shuf")

        by_th: dict[str, list[CalibratedSlurryVector]] = {}
        for v in vectors:
            by_th.setdefault(v.key[2], []).append(v)
        sharded = agg.merge_tree(
            [agg.reduce_shard(group, shard_id=tid) for tid, group in by_th.items()]
        )

        for candidate in (single, micro, shuf_snap, sharded):
            self.assertEqual(candidate.canonical_digest, full.canonical_digest)
            self.assertEqual(candidate.valid_count, full.valid_count)
            self.assertLessEqual(abs(candidate.weight_sum - full.weight_sum), Decimal("1e-30"))
            self.assertLessEqual(abs(candidate.mean_target - full.mean_target), Decimal("1e-30"))
            self.assertLessEqual(abs(candidate.m2_target - full.m2_target), Decimal("1e-30"))
            for j in range(BASIS_DIM):
                self.assertLessEqual(abs(candidate.mean_basis[j] - full.mean_basis[j]), Decimal("1e-30"))
                self.assertLessEqual(abs(candidate.m2_basis[j] - full.m2_basis[j]), Decimal("1e-30"))
                self.assertLessEqual(
                    abs(candidate.cov_basis_target[j] - full.cov_basis_target[j]), Decimal("1e-30")
                )

    def test_padding_masked_slots_have_zero_effect_on_moments(self) -> None:
        agg = AutoclaveAggService(precision=48)
        active = [
            _vec(1, ("0.5", "-0.2", "0.1", "0.3", "0.0"), "2.1", "1.2"),
            _vec(2, ("-0.4", "0.6", "-0.3", "0.1", "0.2"), "1.4", "0.8"),
        ]
        padded = active + [
            _vec(3, ("9.0", "9.0", "9.0", "9.0", "9.0"), "99.0", "5.0", valid=False),
            _vec(4, ("-8.0", "-8.0", "-8.0", "-8.0", "-8.0"), "0.0", "3.0", valid=False),
        ]
        clean_snap = agg.reduce_shard(active)
        padded_snap = agg.reduce_shard(padded)
        self.assertEqual(clean_snap.canonical_digest, padded_snap.canonical_digest)
        self.assertEqual(clean_snap.weight_sum, padded_snap.weight_sum)
        self.assertEqual(clean_snap.mean_target, padded_snap.mean_target)
        self.assertEqual(clean_snap.m2_target, padded_snap.m2_target)
        self.assertEqual(padded_snap.masked_count, 2)

    def test_fence_quarantine_and_downweight_applied_in_reduction(self) -> None:
        agg = AutoclaveAggService(precision=48)
        v1 = _vec(1, ("0.2", "0.1", "0.0", "0.0", "0.0"), "2.0", "1.0")
        v2 = _vec(2, ("0.4", "0.2", "0.0", "0.0", "0.0"), "8.0", "1.0")
        verdicts = {
            v1.key: FenceVerdict(v1.key, "PASSED", Decimal("1"), ("NOMINAL",)),
            v2.key: FenceVerdict(v2.key, "QUARANTINED", Decimal("0"), ("PIPE_PLUG_FAULT",), quarantined=True),
        }
        snap = agg.reduce_shard([v1, v2], fence_verdicts=verdicts)
        self.assertEqual(snap.valid_count, 1)
        self.assertEqual(snap.mean_target, Decimal("2.0"))

    def test_mixed_rule_version_merge_rejected(self) -> None:
        agg = AutoclaveAggService(precision=48)
        s1 = agg.reduce_shard([_vec(1, ("0", "0", "0", "0", "0"), "1.5", ver="floc-v1")])
        s2 = agg.reduce_shard([_vec(2, ("0", "0", "0", "0", "0"), "1.7", ver="floc-v2")])
        with self.assertRaises(ValueError):
            agg.merge_two(s1, s2)

    def test_empty_shard_merge_identity(self) -> None:
        agg = AutoclaveAggService(precision=48)
        non_empty = agg.reduce_shard([_vec(1, ("0.1", "0.2", "0.3", "0.4", "0.5"), "2.2")])
        empty = agg.reduce_shard([], rule_version="floc-v1")
        merged_lr = agg.merge_two(empty, non_empty)
        merged_rl = agg.merge_two(non_empty, empty)
        self.assertEqual(merged_lr.mean_target, non_empty.mean_target)
        self.assertEqual(merged_rl.canonical_digest, non_empty.canonical_digest)


if __name__ == "__main__":
    unittest.main()
