from __future__ import annotations

import contextlib
import io
import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from bayer_mud_settle.cli import main as cli_main
from bayer_mud_settle.http_api import create_http_server
from bayer_mud_settle.overflow_probe import generate_synthetic_slurries


class TestApiAndCli(unittest.TestCase):
    def _request_json(
        self,
        base_url: str,
        method: str,
        path: str,
        payload: dict | None = None,
    ) -> tuple[int, dict]:
        data = json.dumps(payload).encode("utf-8") if payload is not None else None
        headers = {"Content-Type": "application/json"} if data is not None else {}
        req = urllib.request.Request(f"{base_url}{path}", data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as err:
            return err.code, json.loads(err.read().decode("utf-8"))

    def test_http_healthz_routes_and_state_lifecycle(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = str(Path(tmpdir) / "api_test.sqlite")
            server = create_http_server(host="127.0.0.1", port=0, db_path=db_path)
            port = server.server_address[1]
            thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
            thread.start()
            base_url = f"http://127.0.0.1:{port}"
            try:
                status, health = self._request_json(base_url, "GET", "/healthz")
                self.assertEqual(status, 200)
                self.assertEqual(health["status"], "ok")
                self.assertEqual(health["journal_mode"], "wal")

                status, routes = self._request_json(base_url, "GET", "/routes")
                self.assertEqual(status, 200)
                paths = {item["path"] for item in routes["routes"]}
                self.assertIn("/bayer/settle/align", paths)
                self.assertIn("/bayer/settle/retract", paths)

                w_start = 1_700_000_000_000
                recs = [r.to_dict() for r in generate_synthetic_slurries(16, window_start_ms=w_start, seed=42)]
                status, align_resp = self._request_json(
                    base_url,
                    "POST",
                    "/bayer/settle/align",
                    {
                        "batch_id": "http-b1",
                        "slot_id": "th-line-1",
                        "window_start_ms": w_start,
                        "records": recs,
                        "expected_revision": 0,
                    },
                )
                self.assertEqual(status, 200)
                self.assertEqual(align_resp["receipt"]["revision"], 1)

                # Idempotent replay returns same revision
                status, replay = self._request_json(
                    base_url,
                    "POST",
                    "/bayer/settle/align",
                    {
                        "batch_id": "http-b1",
                        "slot_id": "th-line-1",
                        "window_start_ms": w_start,
                        "records": recs,
                    },
                )
                self.assertEqual(status, 200)
                self.assertTrue(replay["receipt"]["idempotent_replay"])

                # Query state
                status, state = self._request_json(base_url, "GET", "/bayer/settle/state?slot_id=th-line-1")
                self.assertEqual(status, 200)
                self.assertEqual(state["checkpoint"]["revision"], 1)

                # Retract batch
                status, ret = self._request_json(
                    base_url,
                    "POST",
                    "/bayer/settle/retract",
                    {"batch_id": "http-b1", "slot_id": "th-line-1", "expected_revision": 1},
                )
                self.assertEqual(status, 200)
                self.assertEqual(ret["retracted_batch_id"], "http-b1")
                self.assertEqual(ret["model_state"]["step_count"], 0)
            finally:
                server.shutdown()
                server.server_close()
                server.pipeline.close()
                thread.join(timeout=2)

    def test_http_rules_upsert_and_optimistic_lock_conflict(self) -> None:
        server = create_http_server(host="127.0.0.1", port=0, db_path=":memory:")
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        thread.start()
        base_url = f"http://127.0.0.1:{port}"
        try:
            rule_payload = {
                "rule_version": "floc-v9",
                "activate": True,
                "profile": {
                    "scale_cap": 10.0,
                    "sentinel_values": [-999.0],
                    "features": {
                        "floc_dosage_gpt": {"center": 52.0, "spread": 11.0},
                        "solids_pct": {"center": 9.8, "spread": 2.1},
                        "caustic_ratio": {"center": 1.5, "spread": 0.15},
                        "temp_c": {"center": 97.0, "spread": 4.0},
                        "si_al_ratio": {"center": 0.09, "spread": 0.03},
                    },
                },
            }
            status, rule_resp = self._request_json(base_url, "POST", "/bayer/settle/rules", rule_payload)
            self.assertEqual(status, 200)
            self.assertEqual(rule_resp["active_rule_version"], "floc-v9")

            # Stale expected_revision triggers 409 Conflict
            w_start = 1_700_000_000_000
            recs = [r.to_dict() for r in generate_synthetic_slurries(6, window_start_ms=w_start, rule_version="floc-v9")]
            status, err_resp = self._request_json(
                base_url,
                "POST",
                "/bayer/settle/align",
                {
                    "batch_id": "conflict-b1",
                    "slot_id": "th-line-2",
                    "window_start_ms": w_start,
                    "records": recs,
                    "expected_revision": 99,
                },
            )
            self.assertEqual(status, 409)
            self.assertIn("revision mismatch", err_resp["error"])
        finally:
            server.shutdown()
            server.server_close()
            server.pipeline.close()
            thread.join(timeout=2)

    def test_http_404_and_400_error_handling(self) -> None:
        server = create_http_server(host="127.0.0.1", port=0, db_path=":memory:")
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        thread.start()
        base_url = f"http://127.0.0.1:{port}"
        try:
            status, _ = self._request_json(base_url, "GET", "/unknown/path")
            self.assertEqual(status, 404)

            status, _ = self._request_json(base_url, "POST", "/bayer/settle/align", {"records": []})
            self.assertEqual(status, 400)
        finally:
            server.shutdown()
            server.server_close()
            server.pipeline.close()
            thread.join(timeout=2)

    def test_cli_demo_exits_zero_and_passes_five_mode_parity(self) -> None:
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = cli_main(["demo"])
        self.assertEqual(rc, 0)
        parsed = json.loads(buf.getvalue())
        self.assertTrue(parsed["five_mode_parity"]["passed"])
        self.assertTrue(parsed["five_mode_parity"]["all_digests_identical"])

    def test_cli_bench_outputs_throughput_p95_and_peak_kb(self) -> None:
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = cli_main(["bench", "--slurries", "90", "--window-size", "30"])
        self.assertEqual(rc, 0)
        parsed = json.loads(buf.getvalue())
        self.assertEqual(parsed["slurries_processed"], 90)
        self.assertIn("throughput_slurries_per_sec", parsed)
        self.assertIn("p95_ms", parsed)
        self.assertIn("peak_kb", parsed)

    def test_cli_fault_replay_verifies_idempotency_retract_and_offset(self) -> None:
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = cli_main(["fault-replay"])
        self.assertEqual(rc, 0)
        parsed = json.loads(buf.getvalue())
        self.assertTrue(parsed["idempotent_replay_detected"])
        self.assertTrue(parsed["high_offset_stable"])
        self.assertEqual(parsed["retract_outcome"]["retracted_batch_id"], "fault-b1")


if __name__ == "__main__":
    unittest.main()
