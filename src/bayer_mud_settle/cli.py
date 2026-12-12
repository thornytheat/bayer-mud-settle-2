from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Sequence

from bayer_mud_settle.http_api import create_http_server
from bayer_mud_settle.pipeline import BayerMudSettlePipeline


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="bayer_mud_settle",
        description="Bayer high-pressure digestion red-mud flocculation settling aggregation CLI",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_demo = sub.add_parser("demo", help="Run end-to-end settling alignment and five-mode parity check")
    p_demo.add_argument("--db", default=":memory:", help="SQLite database path (default: :memory:)")

    p_bench = sub.add_parser("bench", help="Run O(N) throughput, P95 latency, and memory benchmark")
    p_bench.add_argument("--slurries", type=int, default=600, help="Number of slurry telemetry records")
    p_bench.add_argument("--window-size", type=int, default=60, help="Records per settling window")

    p_fault = sub.add_parser("fault-replay", help="Run fault injection, idempotency, retraction, and offset replay")
    p_fault.add_argument("--db", default=":memory:", help="SQLite database path (default: :memory:)")

    p_guard = sub.add_parser(
        "guard-check",
        help="Run adjudicated guardrail checks (fault extremes, fully-missing, severe turnover, "
        "torque disconnect, out-of-order/version rollback parity, 600-slurry budget)",
    )
    p_guard.add_argument("--db", default=":memory:", help="SQLite database path (default: :memory:)")
    p_guard.add_argument(
        "--report",
        default=None,
        help="Optional path to write the full JSON verification report (e.g. reports/guardrail_verification.json)",
    )

    p_serve = sub.add_parser("serve", help="Start the Bayer mud settling HTTP JSON service")
    p_serve.add_argument("--host", default="0.0.0.0", help="Bind address (default: 0.0.0.0)")
    p_serve.add_argument("--port", type=int, default=8080, help="Bind port (default: 8080)")
    p_serve.add_argument(
        "--db",
        default=os.environ.get("BAYER_MUD_DB", ":memory:"),
        help="SQLite WAL file path or :memory:",
    )

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.command == "demo":
        pipeline = BayerMudSettlePipeline(db_path=args.db)
        try:
            payload = pipeline.run_demo()
            print(json.dumps(payload, ensure_ascii=False, indent=2))
            return 0 if payload["five_mode_parity"]["passed"] else 1
        finally:
            pipeline.close()

    if args.command == "bench":
        pipeline = BayerMudSettlePipeline(db_path=":memory:")
        try:
            metrics = pipeline.run_benchmark(slurries=args.slurries, window_size=args.window_size)
            print(json.dumps(metrics.to_dict(), ensure_ascii=False, indent=2))
            return 0
        finally:
            pipeline.close()

    if args.command == "fault-replay":
        pipeline = BayerMudSettlePipeline(db_path=args.db)
        try:
            payload = pipeline.run_fault_replay()
            print(json.dumps(payload, ensure_ascii=False, indent=2))
            ok = bool(payload["idempotent_replay_detected"] and payload["high_offset_stable"])
            return 0 if ok else 1
        finally:
            pipeline.close()

    if args.command == "guard-check":
        pipeline = BayerMudSettlePipeline(db_path=args.db)
        try:
            payload = pipeline.run_guardrail_check()
            if args.report:
                report_path = Path(args.report)
                report_path.parent.mkdir(parents=True, exist_ok=True)
                report_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
            print(json.dumps(payload, ensure_ascii=False, indent=2))
            return 0 if payload["overall_passed"] else 1
        finally:
            pipeline.close()

    if args.command == "serve":
        server = create_http_server(host=args.host, port=args.port, db_path=args.db)
        try:
            print(
                json.dumps(
                    {
                        "event": "server_started",
                        "host": args.host,
                        "port": args.port,
                        "db": args.db,
                    },
                    ensure_ascii=False,
                ),
                flush=True,
            )
            server.serve_forever()
        except KeyboardInterrupt:
            return 0
        finally:
            server.server_close()
            server.pipeline.close()
        return 0

    parser.print_help()
    return 2


if __name__ == "__main__":
    sys.exit(main())
