from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Mapping

from bayer_mud_settle.autoclave_agg.contracts import BASIS_DIM


class VersionMismatchError(ValueError):
    """Raised when a snapshot rule version conflicts with the locked model state."""


@dataclass(frozen=True)
class StepHyperParams:
    learning_rate: Decimal = Decimal("0.045")
    l2_penalty: Decimal = Decimal("0.002")
    max_grad_norm: Decimal = Decimal("2.5")
    bias_init: Decimal = Decimal("1.65")

    def __post_init__(self) -> None:
        if self.learning_rate <= Decimal("0") or self.l2_penalty < Decimal("0") or self.max_grad_norm <= Decimal("0"):
            raise ValueError("Invalid StepHyperParams values")

    @classmethod
    def from_mapping(cls, raw: Mapping[str, Any]) -> StepHyperParams:
        return cls(
            learning_rate=Decimal(str(raw.get("learning_rate", "0.045"))),
            l2_penalty=Decimal(str(raw.get("l2_penalty", "0.002"))),
            max_grad_norm=Decimal(str(raw.get("max_grad_norm", "2.5"))),
            bias_init=Decimal(str(raw.get("bias_init", "1.65"))),
        )

    def to_dict(self) -> dict[str, str]:
        return {
            "learning_rate": str(self.learning_rate), "l2_penalty": str(self.l2_penalty),
            "max_grad_norm": str(self.max_grad_norm), "bias_init": str(self.bias_init),
        }


@dataclass(frozen=True)
class ClarifyModelState:
    rule_version: str
    weights: tuple[Decimal, ...]
    bias: Decimal
    step_count: int = 0
    revision: int = 0
    total_effective_weight: Decimal = Decimal("0")

    def __post_init__(self) -> None:
        if len(self.weights) != BASIS_DIM:
            raise ValueError(f"weights length must equal {BASIS_DIM}, got {len(self.weights)}")

    @classmethod
    def initial(cls, rule_version: str, bias_init: Decimal = Decimal("1.65")) -> ClarifyModelState:
        return cls(rule_version, tuple(Decimal("0") for _ in range(BASIS_DIM)), bias_init)

    def to_dict(self) -> dict[str, Any]:
        return {
            "rule_version": self.rule_version, "weights": [str(w) for w in self.weights],
            "bias": str(self.bias), "step_count": self.step_count,
            "revision": self.revision, "total_effective_weight": str(self.total_effective_weight),
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> ClarifyModelState:
        return cls(
            rule_version=str(raw["rule_version"]), weights=tuple(Decimal(str(w)) for w in raw["weights"]),
            bias=Decimal(str(raw["bias"])), step_count=int(raw.get("step_count", 0)),
            revision=int(raw.get("revision", 0)),
            total_effective_weight=Decimal(str(raw.get("total_effective_weight", "0"))),
        )


@dataclass(frozen=True)
class GradientAccumulator:
    rule_version: str
    grad_weights_sum: tuple[Decimal, ...]
    grad_bias_sum: Decimal
    weight_sum: Decimal
    squared_error_sum: Decimal
    micro_batches_accumulated: int
    valid_samples_accumulated: int

    @classmethod
    def empty(cls, rule_version: str) -> GradientAccumulator:
        return cls(rule_version, tuple(Decimal("0") for _ in range(BASIS_DIM)), Decimal("0"), Decimal("0"), Decimal("0"), 0, 0)


@dataclass(frozen=True)
class StepCommitOutcome:
    previous_state: ClarifyModelState
    updated_state: ClarifyModelState
    pre_step_rmse: Decimal
    post_step_rmse: Decimal
    raw_grad_norm: Decimal
    applied_grad_norm: Decimal
    was_clipped: bool
    version_reset: bool
    applied_weight: Decimal
    valid_samples: int
