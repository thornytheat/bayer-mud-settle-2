from __future__ import annotations

import tempfile
import unittest
from decimal import Decimal
from pathlib import Path

from bayer_mud_settle.autoclave_agg import AutoclaveAggService
from bayer_mud_settle.bauxite_ckpt import (
    BatchNotFoundError,
    BauxiteCkptService,
    IdempotencyConflictError,
    OptimisticLockError,
)
from bayer_mud_settle.clarify_step import ClarifyStepService, StepHyperParams
from bayer_mud_settle.floc_calibrate import (
    CalibratedSlurryVector,
    FeatureScaleSpec,
    ScalerRuleProfile,
)


def _sample_snapshot(offset: int, ver: str = "floc-v1"):
    agg = AutoclaveAggService(precision=48)
    vecs = [
        CalibratedSlurryVector(
            key=(1_700_000_000_000 + (offset * 10 + i) * 100, "AC-HP1", "TH-01", offset * 10 + i),
            rule_version=ver,
            valid_mask=True,
            effective_weight=Decimal("1.0"),
            scaled_features=(
                Decimal(i) * Decimal("0.2") + Decimal(offset) * Decimal("0.1"),
                Decimal("-0.1") * Decimal(i),
                Decimal("0.05"),
                Decimal("0.12"),
                Decimal("-0.04"),
            ),
            missing_flags=(False, False, False, False, False),
            clamped_flags=(False, False, False, False, False),
            target_velocity=Decimal("1.8") + Decimal(i) * Decimal("0.08") + Decimal(offset) * Decimal("0.15"),
            target_valid=True,
            raw_si_al_ratio=0.085,
            ore_grade="STANDARD_BAUXITE",
        )
        for i in range(1, 5)
    ]
    return agg.reduce_shard(vecs, shard_id=f"shard-{offset}")


class TestBauxiteCkpt(unittest.TestCase):
    def test_file_backed_sqlite_enables_wal_mode(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            db_file = Path(tmpdir) / "ckpt.sqlite"
            svc = BauxiteCkptService(db_file)
            try:
                self.assertEqual(svc.journal_mode(), "wal")
            finally:
                svc.close()

    def test_idempotent_batch_commit_and_digest_conflict_detection(self) -> None:
        ckpt = BauxiteCkptService(":memory:")
        stepper = ClarifyStepService(StepHyperParams())
        try:
            init = stepper.create_initial_state("floc-v1")
            ckpt.ensure_slot("slot-A", init)
            snap = _sample_snapshot(1)
            out = stepper.apply_micro_batches(init, [snap], reference_snapshot=snap)

            first = ckpt.commit_batch("slot-A", "b-001", "digest-aaa", init, out.updated_state, snap)
            self.assertFalse(first.idempotent_replay)
            self.assertEqual(first.revision, 1)

            replay = ckpt.commit_batch("slot-A", "b-001", "digest-aaa", init, out.updated_state, snap)
            self.assertTrue(replay.idempotent_replay)
            self.assertEqual(replay.revision, 1)
            self.assertEqual(replay.model_state.weights, first.model_state.weights)

            with self.assertRaises(IdempotencyConflictError):
                ckpt.commit_batch("slot-A", "b-001", "digest-DIFFERENT", init, out.updated_state, snap)
        finally:
            ckpt.close()

    def test_optimistic_lock_rejects_stale_revision(self) -> None:
        ckpt = BauxiteCkptService(":memory:")
        stepper = ClarifyStepService(StepHyperParams())
        try:
            init = stepper.create_initial_state("floc-v1")
            ckpt.ensure_slot("slot-B", init)
            snap1 = _sample_snapshot(1)
            out1 = stepper.apply_micro_batches(init, [snap1], reference_snapshot=snap1)
            ckpt.commit_batch("slot-B", "b-1", "d1", init, out1.updated_state, snap1, expected_revision=0)

            snap2 = _sample_snapshot(2)
            out2 = stepper.apply_micro_batches(out1.updated_state, [snap2], reference_snapshot=snap2)
            with self.assertRaises(OptimisticLockError):
                ckpt.commit_batch(
                    "slot-B", "b-2", "d2", out1.updated_state, out2.updated_state, snap2, expected_revision=0
                )
            loaded = ckpt.load_checkpoint("slot-B")
            assert loaded is not None
            self.assertEqual(loaded.revision, 1)
        finally:
            ckpt.close()

    def test_retract_earlier_batch_replays_subsequent_batches_exactly(self) -> None:
        ckpt = BauxiteCkptService(":memory:")
        stepper = ClarifyStepService(StepHyperParams())
        try:
            init = stepper.create_initial_state("floc-v1")
            ckpt.ensure_slot("slot-C", init)

            snap1 = _sample_snapshot(1)
            snap2 = _sample_snapshot(2)
            out1 = stepper.apply_micro_batches(init, [snap1], reference_snapshot=snap1)
            r1 = ckpt.commit_batch("slot-C", "b-1", "d1", init, out1.updated_state, snap1)

            out2 = stepper.apply_micro_batches(r1.model_state, [snap2], reference_snapshot=snap2)
            ckpt.commit_batch("slot-C", "b-2", "d2", r1.model_state, out2.updated_state, snap2)

            retracted = ckpt.retract_batch("slot-C", "b-1", step_service=stepper)
            self.assertEqual(retracted.retracted_batch_id, "b-1")
            self.assertEqual(retracted.replayed_batch_ids, ("b-2",))

            # Compare with a clean run that only ever ingested snap2
            only_b2 = stepper.apply_micro_batches(init, [snap2], reference_snapshot=snap2)
            self.assertEqual(retracted.model_state.weights, only_b2.updated_state.weights)
            self.assertEqual(retracted.model_state.bias, only_b2.updated_state.bias)
            self.assertEqual(retracted.model_state.step_count, 1)
        finally:
            ckpt.close()

    def test_retract_missing_or_already_retracted_batch_raises(self) -> None:
        ckpt = BauxiteCkptService(":memory:")
        stepper = ClarifyStepService(StepHyperParams())
        try:
            init = stepper.create_initial_state("floc-v1")
            ckpt.ensure_slot("slot-D", init)
            with self.assertRaises(BatchNotFoundError):
                ckpt.retract_batch("slot-D", "non-existent", step_service=stepper)
        finally:
            ckpt.close()

    def test_rule_profile_persistence_and_activation(self) -> None:
        ckpt = BauxiteCkptService(":memory:")
        try:
            prof = ScalerRuleProfile(
                rule_version="floc-v3",
                scale_cap=Decimal("11.0"),
                sentinel_values=(Decimal("-999"),),
                features={
                    "floc_dosage_gpt": FeatureScaleSpec("floc_dosage_gpt", Decimal("50"), Decimal("10")),
                    "solids_pct": FeatureScaleSpec("solids_pct", Decimal("9.5"), Decimal("2")),
                    "caustic_ratio": FeatureScaleSpec("caustic_ratio", Decimal("1.5"), Decimal("0.15")),
                    "temp_c": FeatureScaleSpec("temp_c", Decimal("97"), Decimal("4")),
                    "si_al_ratio": FeatureScaleSpec("si_al_ratio", Decimal("0.09"), Decimal("0.03")),
                },
            )
            ckpt.save_rule_profile(prof, activate=True)
            profiles, active = ckpt.load_rule_profiles()
            self.assertEqual(active, "floc-v3")
            self.assertIn("floc-v3", profiles)
            self.assertEqual(profiles["floc-v3"].scale_cap, Decimal("11.0"))
        finally:
            ckpt.close()


if __name__ == "__main__":
    unittest.main()
