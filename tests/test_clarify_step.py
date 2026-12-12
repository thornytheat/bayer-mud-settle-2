from __future__ import annotations

import unittest
from decimal import Decimal

from bayer_mud_settle.autoclave_agg import AutoclaveAggService, BASIS_DIM, ShardReductionSnapshot
from bayer_mud_settle.clarify_step import (
    ClarifyStepService,
    GradientAccumulator,
    StepHyperParams,
    VersionMismatchError,
)
from bayer_mud_settle.floc_calibrate import CalibratedSlurryVector


def _build_vectors(ver: str = "floc-v1", count: int = 12) -> list[CalibratedSlurryVector]:
    out: list[CalibratedSlurryVector] = []
    for i in range(count):
        z0 = Decimal(i - count // 2) * Decimal("0.25")
        z1 = Decimal((i % 5) - 2) * Decimal("0.3")
        z2 = Decimal((i % 3) - 1) * Decimal("0.2")
        z3 = Decimal((i % 4) - 1) * Decimal("0.15")
        z4 = Decimal((i % 6) - 2) * Decimal("0.1")
        y = Decimal("1.75") + Decimal("0.4") * z0 - Decimal("0.25") * z1 + Decimal("0.08") * (z0 * z0)
        out.append(
            CalibratedSlurryVector(
                key=(1_700_000_000_000 + i * 100, "AC-HP1", "TH-01", i + 1),
                rule_version=ver,
                valid_mask=True,
                effective_weight=Decimal("0.8") + Decimal(i % 3) * Decimal("0.35"),
                scaled_features=(z0, z1, z2, z3, z4),
                missing_flags=(False, False, False, False, False),
                clamped_flags=(False, False, False, False, False),
                target_velocity=y,
                target_valid=True,
                raw_si_al_ratio=0.085,
                ore_grade="STANDARD_BAUXITE",
            )
        )
    return out


class TestClarifyStep(unittest.TestCase):
    def test_uneven_micro_batch_gradient_accumulation_matches_full_batch(self) -> None:
        agg = AutoclaveAggService(precision=48)
        stepper = ClarifyStepService(StepHyperParams())
        vecs = _build_vectors("floc-v1", count=14)
        init = stepper.create_initial_state("floc-v1")

        full_snap = agg.reduce_shard(vecs, shard_id="full")
        full_out = stepper.apply_micro_batches(init, [full_snap], reference_snapshot=full_snap)

        micro_snaps = [
            agg.reduce_shard(vecs[:1], shard_id="m0"),
            agg.reduce_shard(vecs[1:6], shard_id="m1"),
            agg.reduce_shard(vecs[6:8], shard_id="m2"),
            agg.reduce_shard(vecs[8:], shard_id="m3"),
        ]
        micro_out = stepper.apply_micro_batches(init, micro_snaps, reference_snapshot=full_snap)

        self.assertLessEqual(abs(micro_out.updated_state.bias - full_out.updated_state.bias), Decimal("1e-30"))
        for j in range(BASIS_DIM):
            self.assertLessEqual(
                abs(micro_out.updated_state.weights[j] - full_out.updated_state.weights[j]),
                Decimal("1e-30"),
            )
        self.assertLess(full_out.post_step_rmse, full_out.pre_step_rmse)

    def test_gradient_norm_clipping_bounds_step_and_preserves_direction(self) -> None:
        agg = AutoclaveAggService(precision=48)
        vecs = [
            CalibratedSlurryVector(
                key=(1_700_000_000_100, "AC-HP1", "TH-01", 1),
                rule_version="floc-v1",
                valid_mask=True,
                effective_weight=Decimal("1.0"),
                scaled_features=(Decimal("3.0"), Decimal("2.0"), Decimal("1.5"), Decimal("1.0"), Decimal("0.5")),
                missing_flags=(False, False, False, False, False),
                clamped_flags=(False, False, False, False, False),
                target_velocity=Decimal("10.0"),
                target_valid=True,
                raw_si_al_ratio=0.08,
                ore_grade="STANDARD_BAUXITE",
            )
        ]
        snap = agg.reduce_shard(vecs)
        strict_clip = ClarifyStepService(StepHyperParams(learning_rate=Decimal("0.05"), max_grad_norm=Decimal("0.5")))
        loose_clip = ClarifyStepService(StepHyperParams(learning_rate=Decimal("0.05"), max_grad_norm=Decimal("500.0")))
        init = strict_clip.create_initial_state("floc-v1")

        out_clipped = strict_clip.apply_micro_batches(init, [snap], reference_snapshot=snap)
        out_free = loose_clip.apply_micro_batches(init, [snap], reference_snapshot=snap)

        self.assertTrue(out_clipped.was_clipped)
        self.assertFalse(out_free.was_clipped)
        self.assertEqual(out_clipped.applied_grad_norm, Decimal("0.5"))
        ratio = out_clipped.applied_grad_norm / out_clipped.raw_grad_norm
        delta_clipped = out_clipped.updated_state.weights[0] - init.weights[0]
        delta_free = out_free.updated_state.weights[0] - init.weights[0]
        self.assertLessEqual(abs(delta_clipped - delta_free * ratio), Decimal("1e-24"))

    def test_rule_version_mismatch_raises_when_upgrade_disallowed(self) -> None:
        agg = AutoclaveAggService(precision=48)
        stepper = ClarifyStepService(StepHyperParams())
        init = stepper.create_initial_state("floc-v1")
        snap_v2 = agg.reduce_shard(_build_vectors("floc-v2", count=4))
        with self.assertRaises(VersionMismatchError):
            stepper.apply_micro_batches(init, [snap_v2], allow_version_upgrade=False)

    def test_rule_version_upgrade_resets_accumulator_and_isolates_state(self) -> None:
        agg = AutoclaveAggService(precision=48)
        stepper = ClarifyStepService(StepHyperParams())
        init = stepper.create_initial_state("floc-v1")
        snap_v1 = agg.reduce_shard(_build_vectors("floc-v1", count=6))
        snap_v2 = agg.reduce_shard(_build_vectors("floc-v2", count=6))

        acc = GradientAccumulator.empty("floc-v1")
        state1, acc1, reset1 = stepper.accumulate_snapshot(init, acc, snap_v1, allow_version_upgrade=False)
        self.assertFalse(reset1)
        self.assertGreater(acc1.weight_sum, Decimal("0"))

        state2, acc2, reset2 = stepper.accumulate_snapshot(state1, acc1, snap_v2, allow_version_upgrade=True)
        self.assertTrue(reset2)
        self.assertEqual(state2.rule_version, "floc-v2")
        self.assertEqual(acc2.micro_batches_accumulated, 1)
        self.assertEqual(acc2.weight_sum, snap_v2.weight_sum)

        # Fresh start on v2 must equal transitioned outcome
        fresh_v2 = stepper.create_initial_state("floc-v2")
        out_trans = stepper.commit_step(state2, acc2, reference_snapshot=snap_v2, version_reset=True)
        out_fresh = stepper.apply_micro_batches(fresh_v2, [snap_v2], reference_snapshot=snap_v2)
        self.assertEqual(out_trans.updated_state.weights, out_fresh.updated_state.weights)
        self.assertEqual(out_trans.updated_state.bias, out_fresh.updated_state.bias)

    def test_empty_accumulator_commit_is_noop(self) -> None:
        stepper = ClarifyStepService(StepHyperParams())
        init = stepper.create_initial_state("floc-v1")
        empty_snap: ShardReductionSnapshot = AutoclaveAggService().reduce_shard([], rule_version="floc-v1")
        outcome = stepper.apply_micro_batches(init, [empty_snap])
        self.assertEqual(outcome.updated_state, init)
        self.assertEqual(outcome.applied_weight, Decimal("0"))

    def test_snapshot_weighted_loss_matches_explicit_sample_mse(self) -> None:
        agg = AutoclaveAggService(precision=48)
        stepper = ClarifyStepService(StepHyperParams())
        vecs = _build_vectors("floc-v1", count=8)
        snap = agg.reduce_shard(vecs)
        state = stepper.apply_micro_batches(stepper.create_initial_state("floc-v1"), [snap]).updated_state

        sq_err_snap, rmse_snap = stepper.snapshot_weighted_loss(state, snap)
        explicit_sq = Decimal("0")
        w_tot = Decimal("0")
        from decimal import localcontext
        from bayer_mud_settle.autoclave_agg import build_basis_vector

        with localcontext() as ctx:
            ctx.prec = 48
            for vec in vecs:
                pred = stepper.predict_velocity(state, build_basis_vector(vec.scaled_features))
                diff = pred - vec.target_velocity
                explicit_sq += vec.effective_weight * diff * diff
                w_tot += vec.effective_weight
            explicit_rmse = (explicit_sq / w_tot).sqrt()
        self.assertLessEqual(abs(sq_err_snap - explicit_sq), Decimal("1e-36"))
        self.assertLessEqual(abs(rmse_snap - explicit_rmse), Decimal("1e-36"))


if __name__ == "__main__":
    unittest.main()
