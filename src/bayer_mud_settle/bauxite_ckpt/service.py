from __future__ import annotations

import json
import sqlite3
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from bayer_mud_settle.autoclave_agg.contracts import ShardReductionSnapshot
from bayer_mud_settle.bauxite_ckpt.contracts import (
    BatchNotFoundError,
    CheckpointRecord,
    CommitReceipt,
    IdempotencyConflictError,
    OptimisticLockError,
    RetractOutcome,
)
from bayer_mud_settle.clarify_step.contracts import ClarifyModelState
from bayer_mud_settle.clarify_step.service import ClarifyStepService
from bayer_mud_settle.floc_calibrate.contracts import ScalerRuleProfile

SCHEMA_SQL = (
    "CREATE TABLE IF NOT EXISTS rule_versions ("
    "rule_version TEXT PRIMARY KEY, profile_json TEXT NOT NULL, is_active INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL);"
    "CREATE TABLE IF NOT EXISTS checkpoint_state ("
    "slot_id TEXT PRIMARY KEY, rule_version TEXT NOT NULL, revision INTEGER NOT NULL, model_json TEXT NOT NULL, updated_at TEXT NOT NULL);"
    "CREATE TABLE IF NOT EXISTS applied_batches ("
    "batch_id TEXT PRIMARY KEY, slot_id TEXT NOT NULL, rule_version TEXT NOT NULL, payload_digest TEXT NOT NULL, "
    "revision_before INTEGER NOT NULL, revision_after INTEGER NOT NULL, pre_state_json TEXT NOT NULL, "
    "post_state_json TEXT NOT NULL, shard_json TEXT NOT NULL, status TEXT NOT NULL, created_at TEXT NOT NULL);"
    "CREATE INDEX IF NOT EXISTS idx_applied_slot_rev ON applied_batches(slot_id, revision_after);"
    "CREATE TABLE IF NOT EXISTS audit_journal ("
    "id INTEGER PRIMARY KEY AUTOINCREMENT, slot_id TEXT NOT NULL, batch_id TEXT, "
    "event_type TEXT NOT NULL, detail_json TEXT NOT NULL, created_at TEXT NOT NULL);"
)


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


class BauxiteCkptService:
    def __init__(self, db_path: str | Path = ":memory:") -> None:
        self._db_path = str(db_path)
        if self._db_path != ":memory:":
            Path(self._db_path).parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(self._db_path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        if self._db_path != ":memory:":
            self._conn.execute("PRAGMA journal_mode=WAL;")
        for pragma in ("PRAGMA synchronous=NORMAL;", "PRAGMA busy_timeout=5000;", "PRAGMA foreign_keys=ON;"):
            self._conn.execute(pragma)
        self._conn.executescript(SCHEMA_SQL)
        self._conn.commit()

    def close(self) -> None:
        self._conn.close()

    def journal_mode(self) -> str:
        row = self._conn.execute("PRAGMA journal_mode;").fetchone()
        return str(row[0]).lower() if row else "unknown"

    def _tx_commit(self, fn):
        cur = self._conn.cursor()
        cur.execute("BEGIN IMMEDIATE")
        try:
            res = fn(cur)
            self._conn.commit()
            return res
        except Exception:
            self._conn.rollback()
            raise

    def save_rule_profile(self, profile: ScalerRuleProfile, activate: bool = True) -> None:
        now = _utc_now()
        def _op(cur: sqlite3.Cursor) -> None:
            if activate:
                cur.execute("UPDATE rule_versions SET is_active = 0")
            cur.execute(
                "INSERT INTO rule_versions (rule_version, profile_json, is_active, created_at) VALUES (?, ?, ?, ?) "
                "ON CONFLICT(rule_version) DO UPDATE SET profile_json = excluded.profile_json, "
                "is_active = CASE WHEN excluded.is_active = 1 THEN 1 ELSE rule_versions.is_active END",
                (profile.rule_version, json.dumps(profile.to_dict()), int(activate), now),
            )
            cur.execute(
                "INSERT INTO audit_journal (slot_id, batch_id, event_type, detail_json, created_at) VALUES ('_global', NULL, 'RULE_UPSERT', ?, ?)",
                (json.dumps({"rule_version": profile.rule_version, "activate": activate}), now),
            )
        self._tx_commit(_op)

    def load_rule_profiles(self) -> tuple[dict[str, ScalerRuleProfile], str | None]:
        rows = self._conn.execute("SELECT rule_version, profile_json, is_active FROM rule_versions ORDER BY created_at ASC").fetchall()
        profiles = {str(r["rule_version"]): ScalerRuleProfile.from_mapping(str(r["rule_version"]), json.loads(r["profile_json"])) for r in rows}
        return profiles, next((str(r["rule_version"]) for r in rows if int(r["is_active"]) == 1), None)

    def ensure_slot(self, slot_id: str, initial_state: ClarifyModelState) -> CheckpointRecord:
        existing = self.load_checkpoint(slot_id)
        if existing is not None:
            return existing
        self._tx_commit(
            lambda cur: cur.execute(
                "INSERT OR IGNORE INTO checkpoint_state (slot_id, rule_version, revision, model_json, updated_at) VALUES (?, ?, ?, ?, ?)",
                (slot_id, initial_state.rule_version, initial_state.revision, json.dumps(initial_state.to_dict()), _utc_now()),
            )
        )
        loaded = self.load_checkpoint(slot_id)
        assert loaded is not None
        return loaded

    def load_checkpoint(self, slot_id: str) -> CheckpointRecord | None:
        row = self._conn.execute(
            "SELECT slot_id, rule_version, revision, model_json, updated_at FROM checkpoint_state WHERE slot_id = ?", (slot_id,)
        ).fetchone()
        if row is None:
            return None
        return CheckpointRecord(
            str(row["slot_id"]), str(row["rule_version"]), int(row["revision"]),
            ClarifyModelState.from_dict(json.loads(row["model_json"])), str(row["updated_at"]),
        )

    def commit_batch(
        self, slot_id: str, batch_id: str, payload_digest: str, pre_state: ClarifyModelState,
        post_state: ClarifyModelState, shard_snapshot: ShardReductionSnapshot, expected_revision: int | None = None,
    ) -> CommitReceipt:
        now = _utc_now()
        def _op(cur: sqlite3.Cursor) -> CommitReceipt:
            dup = cur.execute(
                "SELECT slot_id, payload_digest, revision_after, rule_version, post_state_json, status FROM applied_batches WHERE batch_id = ?",
                (batch_id,),
            ).fetchone()
            if dup is not None and str(dup["status"]) == "COMMITTED":
                if str(dup["payload_digest"]) != payload_digest:
                    raise IdempotencyConflictError(f"Batch '{batch_id}' already committed with different digest")
                return CommitReceipt(str(dup["slot_id"]), batch_id, payload_digest, int(dup["revision_after"]), str(dup["rule_version"]), True, ClarifyModelState.from_dict(json.loads(dup["post_state_json"])))

            slot_row = cur.execute("SELECT revision FROM checkpoint_state WHERE slot_id = ?", (slot_id,)).fetchone()
            cur_rev = int(slot_row["revision"]) if slot_row is not None else 0
            if expected_revision is not None and cur_rev != expected_revision:
                raise OptimisticLockError(f"Slot '{slot_id}' revision mismatch: expected {expected_revision}, actual {cur_rev}")

            next_rev = cur_rev + 1
            persisted_post = replace(post_state, revision=next_rev)
            post_json = json.dumps(persisted_post.to_dict())
            cur.execute(
                "INSERT INTO checkpoint_state (slot_id, rule_version, revision, model_json, updated_at) VALUES (?, ?, ?, ?, ?) "
                "ON CONFLICT(slot_id) DO UPDATE SET rule_version = excluded.rule_version, revision = excluded.revision, model_json = excluded.model_json, updated_at = excluded.updated_at",
                (slot_id, persisted_post.rule_version, next_rev, post_json, now),
            )
            cur.execute(
                "INSERT OR REPLACE INTO applied_batches (batch_id, slot_id, rule_version, payload_digest, revision_before, revision_after, pre_state_json, post_state_json, shard_json, status, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'COMMITTED', ?)",
                (batch_id, slot_id, persisted_post.rule_version, payload_digest, cur_rev, next_rev, json.dumps(pre_state.to_dict()), post_json, json.dumps(shard_snapshot.to_dict()), now),
            )
            cur.execute(
                "INSERT INTO audit_journal (slot_id, batch_id, event_type, detail_json, created_at) VALUES (?, ?, 'BATCH_COMMIT', ?, ?)",
                (slot_id, batch_id, json.dumps({"revision_before": cur_rev, "revision_after": next_rev, "valid_count": shard_snapshot.valid_count}), now),
            )
            return CommitReceipt(slot_id, batch_id, payload_digest, next_rev, persisted_post.rule_version, False, persisted_post)
        return self._tx_commit(_op)

    def retract_batch(
        self, slot_id: str, batch_id: str, step_service: ClarifyStepService, expected_revision: int | None = None
    ) -> RetractOutcome:
        now = _utc_now()
        def _op(cur: sqlite3.Cursor) -> RetractOutcome:
            slot_row = cur.execute("SELECT revision FROM checkpoint_state WHERE slot_id = ?", (slot_id,)).fetchone()
            if slot_row is None:
                raise BatchNotFoundError(f"Checkpoint slot '{slot_id}' does not exist")
            cur_rev = int(slot_row["revision"])
            if expected_revision is not None and cur_rev != expected_revision:
                raise OptimisticLockError(f"Slot '{slot_id}' revision mismatch: expected {expected_revision}, actual {cur_rev}")

            target = cur.execute("SELECT revision_after, pre_state_json, status FROM applied_batches WHERE slot_id = ? AND batch_id = ?", (slot_id, batch_id)).fetchone()
            if target is None or str(target["status"]) != "COMMITTED":
                raise BatchNotFoundError(f"Active committed batch '{batch_id}' not found in slot '{slot_id}'")

            working_state = ClarifyModelState.from_dict(json.loads(target["pre_state_json"]))
            cur.execute("UPDATE applied_batches SET status = 'RETRACTED' WHERE batch_id = ?", (batch_id,))
            subsequent = cur.execute("SELECT batch_id, shard_json FROM applied_batches WHERE slot_id = ? AND status = 'COMMITTED' AND revision_after > ? ORDER BY revision_after ASC", (slot_id, int(target["revision_after"]))).fetchall()

            replayed_ids: list[str] = []
            for row in subsequent:
                sub_id, snap = str(row["batch_id"]), ShardReductionSnapshot.from_dict(json.loads(row["shard_json"]))
                pre_replay = working_state
                working_state = step_service.apply_micro_batches(working_state, [snap], True, snap).updated_state
                replayed_ids.append(sub_id)
                cur.execute("UPDATE applied_batches SET pre_state_json = ?, post_state_json = ? WHERE batch_id = ?", (json.dumps(pre_replay.to_dict()), json.dumps(working_state.to_dict()), sub_id))

            next_rev = cur_rev + 1
            final_state = replace(working_state, revision=next_rev)
            cur.execute("UPDATE checkpoint_state SET rule_version = ?, revision = ?, model_json = ?, updated_at = ? WHERE slot_id = ?", (final_state.rule_version, next_rev, json.dumps(final_state.to_dict()), now, slot_id))
            cur.execute("INSERT INTO audit_journal (slot_id, batch_id, event_type, detail_json, created_at) VALUES (?, ?, 'BATCH_RETRACT', ?, ?)", (slot_id, batch_id, json.dumps({"replayed_batch_ids": replayed_ids, "new_revision": next_rev}), now))
            return RetractOutcome(slot_id, batch_id, tuple(replayed_ids), next_rev, final_state)
        return self._tx_commit(_op)

    def list_batches(self, slot_id: str) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            "SELECT batch_id, rule_version, payload_digest, revision_before, revision_after, status, created_at "
            "FROM applied_batches WHERE slot_id = ? ORDER BY revision_after ASC", (slot_id,),
        ).fetchall()
        return [dict(row) for row in rows]

    def list_audit_events(self, slot_id: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
        sql = "SELECT id, slot_id, batch_id, event_type, detail_json, created_at FROM audit_journal "
        params: tuple[Any, ...] = (limit,) if slot_id is None else (slot_id, limit)
        sql += "ORDER BY id DESC LIMIT ?" if slot_id is None else "WHERE slot_id = ? ORDER BY id DESC LIMIT ?"
        return [
            {"id": int(r["id"]), "slot_id": str(r["slot_id"]), "batch_id": r["batch_id"],
             "event_type": str(r["event_type"]), "detail": json.loads(r["detail_json"]), "created_at": str(r["created_at"])}
            for r in self._conn.execute(sql, params).fetchall()
        ]
