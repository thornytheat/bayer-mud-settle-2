from __future__ import annotations

import json
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, urlparse

from bayer_mud_settle.bauxite_ckpt import (
    BatchNotFoundError,
    IdempotencyConflictError,
    OptimisticLockError,
)
from bayer_mud_settle.clarify_step import VersionMismatchError
from bayer_mud_settle.pipeline import BayerMudSettlePipeline, DEFAULT_SLOT_ID

ROUTES_MANIFEST: list[dict[str, str]] = [
    {"method": "GET", "path": "/healthz", "summary": "Service liveness and SQLite WAL status"},
    {"method": "GET", "path": "/routes", "summary": "List available Bayer mud settling HTTP endpoints"},
    {"method": "POST", "path": "/bayer/settle/align", "summary": "Align and aggregate a slurry micro-batch"},
    {"method": "GET", "path": "/bayer/settle/state", "summary": "Inspect checkpoint state and batch ledger"},
    {"method": "POST", "path": "/bayer/settle/retract", "summary": "Retract a late/erroneous committed batch"},
    {"method": "POST", "path": "/bayer/settle/rules", "summary": "Register or activate a versioned scaler rule"},
]


def _json_bytes(payload: Any) -> bytes:
    return json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")


class BayerMudHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True

    def __init__(self, server_address: tuple[str, int], pipeline: BayerMudSettlePipeline) -> None:
        self.pipeline = pipeline
        super().__init__(server_address, BayerMudRequestHandler)


class BayerMudRequestHandler(BaseHTTPRequestHandler):
    server: BayerMudHTTPServer

    def log_message(self, format: str, *args: Any) -> None:
        return

    def _send_json(self, status: int, payload: Any) -> None:
        body = _json_bytes(payload)
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _read_json_body(self) -> dict[str, Any]:
        raw_len = self.headers.get("Content-Length", "0").strip()
        length = int(raw_len) if raw_len.isdigit() else 0
        if length <= 0:
            return {}
        data = self.rfile.read(length)
        parsed = json.loads(data.decode("utf-8"))
        if not isinstance(parsed, dict):
            raise ValueError("JSON request body must be an object")
        return parsed

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path.rstrip("/") or "/"
        query = parse_qs(parsed.query)

        if path == "/healthz":
            self._send_json(
                HTTPStatus.OK,
                {
                    "status": "ok",
                    "service": "bayer_mud_settle",
                    "active_rule_version": self.server.pipeline.calibrator.active_version,
                    "journal_mode": self.server.pipeline.ckpt.journal_mode(),
                },
            )
            return

        if path == "/routes":
            self._send_json(HTTPStatus.OK, {"routes": ROUTES_MANIFEST})
            return

        if path == "/bayer/settle/state":
            slot_id = query.get("slot_id", [DEFAULT_SLOT_ID])[0]
            self._send_json(HTTPStatus.OK, self.server.pipeline.get_state(slot_id=slot_id))
            return

        self._send_json(HTTPStatus.NOT_FOUND, {"error": f"Unknown route: {path}"})

    def do_POST(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path.rstrip("/") or "/"
        try:
            body = self._read_json_body()
        except (ValueError, json.JSONDecodeError) as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": f"Invalid JSON payload: {exc}"})
            return

        try:
            if path == "/bayer/settle/align":
                batch_id = str(body.get("batch_id", "")).strip()
                if not batch_id:
                    raise ValueError("batch_id is required")
                records = body.get("records")
                if not isinstance(records, list):
                    raise ValueError("records must be a JSON array")
                result = self.server.pipeline.align_batch(
                    batch_id=batch_id,
                    records=records,
                    slot_id=str(body.get("slot_id", DEFAULT_SLOT_ID)),
                    window_start_ms=body.get("window_start_ms"),
                    window_end_ms=body.get("window_end_ms"),
                    watermark_ms=body.get("watermark_ms"),
                    micro_batch_size=body.get("micro_batch_size"),
                    size_schedule=body.get("size_schedule"),
                    rule_version=body.get("rule_version"),
                    expected_revision=body.get("expected_revision"),
                    allow_version_upgrade=bool(body.get("allow_version_upgrade", True)),
                )
                self._send_json(HTTPStatus.OK, result)
                return

            if path == "/bayer/settle/retract":
                batch_id = str(body.get("batch_id", "")).strip()
                if not batch_id:
                    raise ValueError("batch_id is required")
                result = self.server.pipeline.retract_batch(
                    batch_id=batch_id,
                    slot_id=str(body.get("slot_id", DEFAULT_SLOT_ID)),
                    expected_revision=body.get("expected_revision"),
                )
                self._send_json(HTTPStatus.OK, result)
                return

            if path == "/bayer/settle/rules":
                rule_version = str(body.get("rule_version", "")).strip()
                if not rule_version:
                    raise ValueError("rule_version is required")
                profile = body.get("profile")
                if not isinstance(profile, dict):
                    raise ValueError("profile must be a JSON object")
                result = self.server.pipeline.upsert_rule_profile(
                    rule_version=rule_version,
                    profile_mapping=profile,
                    activate=bool(body.get("activate", True)),
                )
                self._send_json(HTTPStatus.OK, result)
                return

            self._send_json(HTTPStatus.NOT_FOUND, {"error": f"Unknown route: {path}"})
        except (OptimisticLockError, IdempotencyConflictError, VersionMismatchError) as exc:
            self._send_json(HTTPStatus.CONFLICT, {"error": str(exc)})
        except BatchNotFoundError as exc:
            self._send_json(HTTPStatus.NOT_FOUND, {"error": str(exc)})
        except (KeyError, ValueError, TypeError) as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})


def create_http_server(
    host: str = "127.0.0.1",
    port: int = 8080,
    db_path: str = ":memory:",
) -> BayerMudHTTPServer:
    pipeline = BayerMudSettlePipeline(db_path=db_path)
    return BayerMudHTTPServer((host, port), pipeline)
