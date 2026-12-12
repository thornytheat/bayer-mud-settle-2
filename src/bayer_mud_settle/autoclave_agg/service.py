from __future__ import annotations

import hashlib
from dataclasses import replace
from decimal import Decimal, localcontext
from typing import Mapping, Sequence

from bayer_mud_settle.autoclave_agg.contracts import BASIS_DIM, ScalarMomentSnapshot, ShardReductionSnapshot
from bayer_mud_settle.floc_calibrate.contracts import CalibratedSlurryVector
from bayer_mud_settle.slurry_window.contracts import CanonicalKey
from bayer_mud_settle.thickener_fence.contracts import FenceVerdict

AGG_PRECISION = 48
ZERO = Decimal("0")


def build_basis_vector(scaled_features: tuple[Decimal, ...]) -> tuple[Decimal, ...]:
    if len(scaled_features) != 5:
        raise ValueError(f"Expected 5 calibrated features, got {len(scaled_features)}")
    z0, z1, z2, z3, z4 = scaled_features
    with localcontext() as ctx:
        ctx.prec = AGG_PRECISION
        return (z0, z1, z2, z3, z4, z0 * z0, z1 * z2, z3 * z3)


def compute_keys_digest(keys: Sequence[CanonicalKey], rule_version: str) -> str:
    hasher = hashlib.sha256()
    hasher.update(f"ver={rule_version}\n".encode("utf-8"))
    for key in sorted(keys):
        hasher.update(f"{key[0]}|{key[1]}|{key[2]}|{key[3]}\n".encode("utf-8"))
    return hasher.hexdigest()[:20]


def _empty_snapshot(shard_id: str, rule_version: str, masked_count: int = 0) -> ShardReductionSnapshot:
    zero_vec = tuple(ZERO for _ in range(BASIS_DIM))
    return ShardReductionSnapshot(
        shard_id, rule_version, 0, masked_count, ZERO, zero_vec, zero_vec,
        ZERO, ZERO, zero_vec, tuple(zero_vec for _ in range(BASIS_DIM)),
        (), compute_keys_digest((), rule_version),
    )


class AutoclaveAggService:
    def __init__(self, precision: int = AGG_PRECISION) -> None:
        if precision < 28:
            raise ValueError("precision must be >= 28 for high-offset stability")
        self._prec = precision

    @property
    def precision(self) -> int:
        return self._prec

    def reduce_scalar_series(
        self, values: Sequence[Decimal | float], weights: Sequence[Decimal | float] | None = None
    ) -> ScalarMomentSnapshot:
        if not values:
            return ScalarMomentSnapshot(0, ZERO, ZERO, ZERO)
        w_seq = weights if weights is not None else [Decimal("1")] * len(values)
        if len(w_seq) != len(values):
            raise ValueError("values and weights must have matching length")
        pairs = [
            (v if isinstance(v, Decimal) else Decimal(repr(float(v))), w if isinstance(w, Decimal) else Decimal(repr(float(w))))
            for v, w in zip(values, w_seq)
            if (w if isinstance(w, Decimal) else Decimal(repr(float(w)))) > ZERO
        ]
        if not pairs:
            return ScalarMomentSnapshot(0, ZERO, ZERO, ZERO)
        with localcontext() as ctx:
            ctx.prec = self._prec
            anchor, w_total = pairs[0][0], sum((w for _, w in pairs), ZERO)
            mean = anchor + sum((w * (v - anchor) for v, w in pairs), ZERO) / w_total
            m2 = sum((w * (v - mean) * (v - mean) for v, w in pairs), ZERO)
        return ScalarMomentSnapshot(len(pairs), w_total, mean, m2)

    def merge_scalar_snapshots(self, left: ScalarMomentSnapshot, right: ScalarMomentSnapshot) -> ScalarMomentSnapshot:
        if left.weight_sum <= ZERO:
            return right
        if right.weight_sum <= ZERO:
            return left
        with localcontext() as ctx:
            ctx.prec = self._prec
            w_total = left.weight_sum + right.weight_sum
            delta = right.mean - left.mean
            mean = left.mean + delta * (right.weight_sum / w_total)
            m2 = left.m2 + right.m2 + ((left.weight_sum * right.weight_sum) / w_total) * delta * delta
        return ScalarMomentSnapshot(left.valid_count + right.valid_count, w_total, mean, m2)

    def reduce_shard(
        self,
        vectors: Sequence[CalibratedSlurryVector],
        fence_verdicts: Mapping[CanonicalKey, FenceVerdict] | None = None,
        shard_id: str = "shard-0",
        rule_version: str | None = None,
    ) -> ShardReductionSnapshot:
        resolved_ver = rule_version or (vectors[0].rule_version if vectors else "floc-v1")
        active_items: list[tuple[CanonicalKey, Decimal, tuple[Decimal, ...], Decimal]] = []
        masked_count = 0

        for vec in sorted(vectors, key=lambda item: item.key):
            if vec.rule_version != resolved_ver:
                raise ValueError(f"Mixed rule versions inside shard {shard_id}: {vec.rule_version} != {resolved_ver}")
            verdict = fence_verdicts.get(vec.key) if fence_verdicts is not None else None
            multiplier = verdict.weight_multiplier if verdict is not None else Decimal("1")
            eff_w = vec.effective_weight * multiplier if (vec.valid_mask and (verdict is None or not verdict.quarantined)) else ZERO
            if eff_w <= ZERO:
                masked_count += 1
                continue
            active_items.append((vec.key, eff_w, build_basis_vector(vec.scaled_features), vec.target_velocity))

        if not active_items:
            return _empty_snapshot(shard_id, resolved_ver, masked_count=masked_count)

        with localcontext() as ctx:
            ctx.prec = self._prec
            w_total = sum((item[1] for item in active_items), ZERO)
            anchor_phi, anchor_y = active_items[0][2], active_items[0][3]
            mean_basis = tuple(
                anchor_phi[j] + sum((w * (phi[j] - anchor_phi[j]) for _, w, phi, _ in active_items), ZERO) / w_total
                for j in range(BASIS_DIM)
            )
            mean_target = anchor_y + sum((w * (y - anchor_y) for _, w, _, y in active_items), ZERO) / w_total

            m2_basis, cov_xy = [ZERO] * BASIS_DIM, [ZERO] * BASIS_DIM
            gram, m2_target = [[ZERO] * BASIS_DIM for _ in range(BASIS_DIM)], ZERO
            for _, w, phi, y in active_items:
                dy, dx = y - mean_target, [phi[j] - mean_basis[j] for j in range(BASIS_DIM)]
                m2_target += w * dy * dy
                for i in range(BASIS_DIM):
                    w_dxi = w * dx[i]
                    m2_basis[i] += w_dxi * dx[i]
                    cov_xy[i] += w_dxi * dy
                    gram[i][i] += w_dxi * dx[i]
                    for j in range(i + 1, BASIS_DIM):
                        gram[i][j] = gram[j][i] = gram[i][j] + w_dxi * dx[j]

        keys_tuple = tuple(item[0] for item in active_items)
        return ShardReductionSnapshot(
            shard_id, resolved_ver, len(active_items), masked_count, w_total,
            mean_basis, tuple(m2_basis), mean_target, m2_target, tuple(cov_xy),
            tuple(tuple(row) for row in gram), keys_tuple, compute_keys_digest(keys_tuple, resolved_ver),
        )

    def merge_two(
        self, left: ShardReductionSnapshot, right: ShardReductionSnapshot, merged_id: str = "merged"
    ) -> ShardReductionSnapshot:
        if left.rule_version != right.rule_version:
            raise ValueError(f"Cannot merge shards with different rule versions: {left.rule_version} vs {right.rule_version}")
        if left.weight_sum <= ZERO:
            return replace(right, shard_id=merged_id, masked_count=left.masked_count + right.masked_count)
        if right.weight_sum <= ZERO:
            return replace(left, shard_id=merged_id, masked_count=left.masked_count + right.masked_count)

        with localcontext() as ctx:
            ctx.prec = self._prec
            w_a, w_b = left.weight_sum, right.weight_sum
            w_total = w_a + w_b
            ratio_b, cross_w = w_b / w_total, (w_a * w_b) / w_total
            dx = [right.mean_basis[j] - left.mean_basis[j] for j in range(BASIS_DIM)]
            dy = right.mean_target - left.mean_target
            mean_basis = tuple(left.mean_basis[j] + dx[j] * ratio_b for j in range(BASIS_DIM))
            mean_target = left.mean_target + dy * ratio_b
            m2_basis = tuple(left.m2_basis[j] + right.m2_basis[j] + cross_w * dx[j] * dx[j] for j in range(BASIS_DIM))
            m2_target = left.m2_target + right.m2_target + cross_w * dy * dy
            cov_xy = tuple(left.cov_basis_target[j] + right.cov_basis_target[j] + cross_w * dx[j] * dy for j in range(BASIS_DIM))
            gram = tuple(
                tuple(left.gram_centered[i][j] + right.gram_centered[i][j] + cross_w * dx[i] * dx[j] for j in range(BASIS_DIM))
                for i in range(BASIS_DIM)
            )
        merged_keys = tuple(sorted(left.canonical_keys + right.canonical_keys))
        return ShardReductionSnapshot(
            merged_id, left.rule_version, left.valid_count + right.valid_count,
            left.masked_count + right.masked_count, w_total, mean_basis, m2_basis,
            mean_target, m2_target, cov_xy, gram, merged_keys, compute_keys_digest(merged_keys, left.rule_version),
        )

    def merge_tree(
        self, shards: Sequence[ShardReductionSnapshot], rule_version: str | None = None, merged_id: str = "tree-merged"
    ) -> ShardReductionSnapshot:
        if not shards:
            return _empty_snapshot(merged_id, rule_version or "floc-v1")
        layer = sorted(shards, key=lambda s: (s.canonical_keys[0] if s.canonical_keys else (0, "", "", 0), s.shard_id))
        round_idx = 0
        while len(layer) > 1:
            layer = [
                self.merge_two(layer[i], layer[i + 1], f"{merged_id}-r{round_idx}-{i // 2}")
                if i + 1 < len(layer) else layer[i]
                for i in range(0, len(layer), 2)
            ]
            round_idx += 1
        return replace(layer[0], shard_id=merged_id)
