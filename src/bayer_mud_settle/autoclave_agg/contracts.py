from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Mapping

from bayer_mud_settle.slurry_window.contracts import CanonicalKey

BASIS_LABELS: tuple[str, ...] = (
    "floc_dosage_z", "solids_pct_z", "caustic_ratio_z", "temp_c_z",
    "si_al_ratio_z", "floc_dosage_sq", "solids_x_caustic", "temp_c_sq",
)
BASIS_DIM: int = len(BASIS_LABELS)


@dataclass(frozen=True)
class ScalarMomentSnapshot:
    valid_count: int
    weight_sum: Decimal
    mean: Decimal
    m2: Decimal

    @property
    def variance(self) -> Decimal:
        return Decimal("0") if self.weight_sum <= Decimal("0") else self.m2 / self.weight_sum

    def to_dict(self) -> dict[str, Any]:
        return {
            "valid_count": self.valid_count, "weight_sum": str(self.weight_sum),
            "mean": str(self.mean), "m2": str(self.m2), "variance": str(self.variance),
        }


@dataclass(frozen=True)
class ShardReductionSnapshot:
    shard_id: str
    rule_version: str
    valid_count: int
    masked_count: int
    weight_sum: Decimal
    mean_basis: tuple[Decimal, ...]
    m2_basis: tuple[Decimal, ...]
    mean_target: Decimal
    m2_target: Decimal
    cov_basis_target: tuple[Decimal, ...]
    gram_centered: tuple[tuple[Decimal, ...], ...]
    canonical_keys: tuple[CanonicalKey, ...]
    canonical_digest: str

    def feature_variances(self) -> tuple[Decimal, ...]:
        if self.weight_sum <= Decimal("0"):
            return tuple(Decimal("0") for _ in range(BASIS_DIM))
        return tuple(m2 / self.weight_sum for m2 in self.m2_basis)

    @property
    def target_variance(self) -> Decimal:
        return Decimal("0") if self.weight_sum <= Decimal("0") else self.m2_target / self.weight_sum

    def to_dict(self) -> dict[str, Any]:
        return {
            "shard_id": self.shard_id, "rule_version": self.rule_version,
            "valid_count": self.valid_count, "masked_count": self.masked_count,
            "weight_sum": str(self.weight_sum), "mean_basis": [str(v) for v in self.mean_basis],
            "m2_basis": [str(v) for v in self.m2_basis], "mean_target": str(self.mean_target),
            "m2_target": str(self.m2_target), "cov_basis_target": [str(v) for v in self.cov_basis_target],
            "gram_centered": [[str(c) for c in row] for row in self.gram_centered],
            "canonical_keys": [list(k) for k in self.canonical_keys],
            "canonical_digest": self.canonical_digest,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> ShardReductionSnapshot:
        return cls(
            shard_id=str(raw["shard_id"]), rule_version=str(raw["rule_version"]),
            valid_count=int(raw["valid_count"]), masked_count=int(raw["masked_count"]),
            weight_sum=Decimal(str(raw["weight_sum"])),
            mean_basis=tuple(Decimal(str(v)) for v in raw["mean_basis"]),
            m2_basis=tuple(Decimal(str(v)) for v in raw["m2_basis"]),
            mean_target=Decimal(str(raw["mean_target"])), m2_target=Decimal(str(raw["m2_target"])),
            cov_basis_target=tuple(Decimal(str(v)) for v in raw["cov_basis_target"]),
            gram_centered=tuple(tuple(Decimal(str(c)) for c in row) for row in raw["gram_centered"]),
            canonical_keys=tuple((int(k[0]), str(k[1]), str(k[2]), int(k[3])) for k in raw["canonical_keys"]),
            canonical_digest=str(raw["canonical_digest"]),
        )
