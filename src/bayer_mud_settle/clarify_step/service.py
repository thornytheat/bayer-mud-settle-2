from __future__ import annotations

from decimal import Decimal, localcontext
from typing import Any, Mapping, Sequence

from bayer_mud_settle.autoclave_agg.contracts import BASIS_DIM, ShardReductionSnapshot
from bayer_mud_settle.clarify_step.contracts import (
    ClarifyModelState,
    GradientAccumulator,
    StepCommitOutcome,
    StepHyperParams,
    VersionMismatchError,
)

STEP_PRECISION = 48
ZERO = Decimal("0")


def load_step_params_from_dict(cfg: Mapping[str, Any]) -> StepHyperParams:
    return StepHyperParams.from_mapping(cfg.get("step_defaults", {}))


class ClarifyStepService:
    def __init__(self, params: StepHyperParams | None = None, precision: int = STEP_PRECISION) -> None:
        self._params = params or StepHyperParams()
        self._prec = precision

    @property
    def params(self) -> StepHyperParams:
        return self._params

    def create_initial_state(self, rule_version: str) -> ClarifyModelState:
        return ClarifyModelState.initial(rule_version=rule_version, bias_init=self._params.bias_init)

    def predict_velocity(self, state: ClarifyModelState, basis: tuple[Decimal, ...]) -> Decimal:
        if len(basis) != BASIS_DIM:
            raise ValueError(f"Expected basis vector of dim {BASIS_DIM}, got {len(basis)}")
        with localcontext() as ctx:
            ctx.prec = self._prec
            return sum((w * x for w, x in zip(state.weights, basis)), ZERO) + state.bias

    def snapshot_weighted_loss(self, state: ClarifyModelState, snapshot: ShardReductionSnapshot) -> tuple[Decimal, Decimal]:
        if snapshot.weight_sum <= ZERO:
            return ZERO, ZERO
        with localcontext() as ctx:
            ctx.prec = self._prec
            w, mu = state.weights, snapshot.mean_basis
            mean_res = sum((w[i] * mu[i] for i in range(BASIS_DIM)), ZERO) + state.bias - snapshot.mean_target
            quad_term = sum(
                (w[i] * sum((snapshot.gram_centered[i][j] * w[j] for j in range(BASIS_DIM)), ZERO) for i in range(BASIS_DIM)),
                ZERO,
            )
            cov_term = sum((w[i] * snapshot.cov_basis_target[i] for i in range(BASIS_DIM)), ZERO)
            sq_err = max(ZERO, quad_term - Decimal("2") * cov_term + snapshot.m2_target + snapshot.weight_sum * mean_res * mean_res)
            return sq_err, (sq_err / snapshot.weight_sum).sqrt()

    def compute_weighted_gradients(
        self, state: ClarifyModelState, snapshot: ShardReductionSnapshot
    ) -> tuple[tuple[Decimal, ...], Decimal, Decimal]:
        if snapshot.weight_sum <= ZERO:
            return tuple(ZERO for _ in range(BASIS_DIM)), ZERO, ZERO
        with localcontext() as ctx:
            ctx.prec = self._prec
            w, mu, w_sum = state.weights, snapshot.mean_basis, snapshot.weight_sum
            mean_res = sum((w[i] * mu[i] for i in range(BASIS_DIM)), ZERO) + state.bias - snapshot.mean_target
            grad_w_sum = tuple(
                sum((snapshot.gram_centered[i][j] * w[j] for j in range(BASIS_DIM)), ZERO)
                - snapshot.cov_basis_target[i]
                + w_sum * mean_res * mu[i]
                for i in range(BASIS_DIM)
            )
            sq_err, _ = self.snapshot_weighted_loss(state, snapshot)
            return grad_w_sum, w_sum * mean_res, sq_err

    def transition_version(
        self, state: ClarifyModelState, new_rule_version: str, reset_weights: bool = True
    ) -> tuple[ClarifyModelState, GradientAccumulator]:
        if not new_rule_version.strip():
            raise ValueError("new_rule_version must be non-empty")
        updated = ClarifyModelState(
            rule_version=new_rule_version,
            weights=tuple(ZERO for _ in range(BASIS_DIM)) if reset_weights else state.weights,
            bias=self._params.bias_init if reset_weights else state.bias,
            step_count=0 if reset_weights else state.step_count,
            revision=state.revision + 1,
            total_effective_weight=ZERO if reset_weights else state.total_effective_weight,
        )
        return updated, GradientAccumulator.empty(new_rule_version)

    def accumulate_snapshot(
        self,
        state: ClarifyModelState,
        accumulator: GradientAccumulator,
        snapshot: ShardReductionSnapshot,
        allow_version_upgrade: bool = False,
    ) -> tuple[ClarifyModelState, GradientAccumulator, bool]:
        version_reset = False
        cur_state, cur_acc = state, accumulator
        if snapshot.rule_version != cur_state.rule_version:
            if not allow_version_upgrade:
                raise VersionMismatchError(
                    f"Snapshot version '{snapshot.rule_version}' does not match locked model version '{cur_state.rule_version}'"
                )
            cur_state, cur_acc = self.transition_version(cur_state, snapshot.rule_version, reset_weights=True)
            version_reset = True

        if cur_acc.rule_version != cur_state.rule_version:
            cur_acc = GradientAccumulator.empty(cur_state.rule_version)
            version_reset = True
        if snapshot.weight_sum <= ZERO or snapshot.valid_count <= 0:
            return cur_state, cur_acc, version_reset

        gw_sum, gb_sum, sq_err = self.compute_weighted_gradients(cur_state, snapshot)
        with localcontext() as ctx:
            ctx.prec = self._prec
            next_acc = GradientAccumulator(
                rule_version=cur_state.rule_version,
                grad_weights_sum=tuple(cur_acc.grad_weights_sum[i] + gw_sum[i] for i in range(BASIS_DIM)),
                grad_bias_sum=cur_acc.grad_bias_sum + gb_sum,
                weight_sum=cur_acc.weight_sum + snapshot.weight_sum,
                squared_error_sum=cur_acc.squared_error_sum + sq_err,
                micro_batches_accumulated=cur_acc.micro_batches_accumulated + 1,
                valid_samples_accumulated=cur_acc.valid_samples_accumulated + snapshot.valid_count,
            )
        return cur_state, next_acc, version_reset

    def commit_step(
        self,
        state: ClarifyModelState,
        accumulator: GradientAccumulator,
        reference_snapshot: ShardReductionSnapshot | None = None,
        version_reset: bool = False,
    ) -> StepCommitOutcome:
        if accumulator.rule_version != state.rule_version:
            raise VersionMismatchError(f"Accumulator version '{accumulator.rule_version}' != model '{state.rule_version}'")
        if accumulator.weight_sum <= ZERO:
            return StepCommitOutcome(state, state, ZERO, ZERO, ZERO, ZERO, False, version_reset, ZERO, 0)

        with localcontext() as ctx:
            ctx.prec = self._prec
            w_tot = accumulator.weight_sum
            pre_rmse = (accumulator.squared_error_sum / w_tot).sqrt()
            mean_gw = [accumulator.grad_weights_sum[i] / w_tot + self._params.l2_penalty * state.weights[i] for i in range(BASIS_DIM)]
            mean_gb = accumulator.grad_bias_sum / w_tot
            raw_norm = (sum((g * g for g in mean_gw), ZERO) + mean_gb * mean_gb).sqrt()
            was_clipped = raw_norm > self._params.max_grad_norm
            if was_clipped and raw_norm > ZERO:
                scale = self._params.max_grad_norm / raw_norm
                clipped_gw, clipped_gb, applied_norm = [g * scale for g in mean_gw], mean_gb * scale, self._params.max_grad_norm
            else:
                clipped_gw, clipped_gb, applied_norm = mean_gw, mean_gb, raw_norm

            lr = self._params.learning_rate
            updated = ClarifyModelState(
                rule_version=state.rule_version,
                weights=tuple(state.weights[i] - lr * clipped_gw[i] for i in range(BASIS_DIM)),
                bias=state.bias - lr * clipped_gb,
                step_count=state.step_count + 1,
                revision=state.revision + 1,
                total_effective_weight=state.total_effective_weight + w_tot,
            )
            post_rmse = self.snapshot_weighted_loss(updated, reference_snapshot)[1] if (reference_snapshot and reference_snapshot.weight_sum > ZERO) else pre_rmse

        return StepCommitOutcome(
            state, updated, pre_rmse, post_rmse, raw_norm, applied_norm,
            was_clipped, version_reset, w_tot, accumulator.valid_samples_accumulated,
        )

    def apply_micro_batches(
        self,
        state: ClarifyModelState,
        snapshots: Sequence[ShardReductionSnapshot],
        allow_version_upgrade: bool = False,
        reference_snapshot: ShardReductionSnapshot | None = None,
    ) -> StepCommitOutcome:
        cur_state, acc, any_reset = state, GradientAccumulator.empty(state.rule_version), False
        for snap in snapshots:
            cur_state, acc, did_reset = self.accumulate_snapshot(cur_state, acc, snap, allow_version_upgrade=allow_version_upgrade)
            any_reset = any_reset or did_reset
        return self.commit_step(cur_state, acc, reference_snapshot=reference_snapshot, version_reset=any_reset)
