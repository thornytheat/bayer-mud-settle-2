from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from bayer_mud_settle.clarify_step.contracts import ClarifyModelState


class OptimisticLockError(RuntimeError):
    """Raised when expected checkpoint revision does not match persisted state."""


class IdempotencyConflictError(ValueError):
    """Raised when the same batch_id is resubmitted with a different payload digest."""


class BatchNotFoundError(KeyError):
    """Raised when attempting to retract a missing or already retracted batch."""


@dataclass(frozen=True)
class CheckpointRecord:
    slot_id: str
    rule_version: str
    revision: int
    model_state: ClarifyModelState
    updated_at: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "slot_id": self.slot_id,
            "rule_version": self.rule_version,
            "revision": self.revision,
            "model_state": self.model_state.to_dict(),
            "updated_at": self.updated_at,
        }


@dataclass(frozen=True)
class CommitReceipt:
    slot_id: str
    batch_id: str
    payload_digest: str
    revision: int
    rule_version: str
    idempotent_replay: bool
    model_state: ClarifyModelState

    def to_dict(self) -> dict[str, Any]:
        return {
            "slot_id": self.slot_id,
            "batch_id": self.batch_id,
            "payload_digest": self.payload_digest,
            "revision": self.revision,
            "rule_version": self.rule_version,
            "idempotent_replay": self.idempotent_replay,
            "model_state": self.model_state.to_dict(),
        }


@dataclass(frozen=True)
class RetractOutcome:
    slot_id: str
    retracted_batch_id: str
    replayed_batch_ids: tuple[str, ...]
    revision: int
    model_state: ClarifyModelState

    def to_dict(self) -> dict[str, Any]:
        return {
            "slot_id": self.slot_id,
            "retracted_batch_id": self.retracted_batch_id,
            "replayed_batch_ids": list(self.replayed_batch_ids),
            "revision": self.revision,
            "model_state": self.model_state.to_dict(),
        }
