#!/usr/bin/env python3
"""拜耳法硅铝比/沉降引擎 —— 管控底线核对交付脚本。

一站式执行：
  1. ``BayerMudSettlePipeline.run_guardrail_check``：故障极值不得抬尾、全缺失不得参算、
     严重单指标翻槽/扭矩断线判罚、乱序分批与换版回滚对账、600 矿浆耗时/内存预算；
  2. 全量 unittest 回归套件；
  3. 写出 ``reports/guardrail_verification.json`` 核对结果并打印中文核对表。

仅使用 Python 标准库，可直接： ``python3 scripts/guardrail_check.py``
"""
from __future__ import annotations

import json
import os
import platform
import re
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from bayer_mud_settle.pipeline import BayerMudSettlePipeline  # noqa: E402

REPORT_PATH = ROOT / "reports" / "guardrail_verification.json"


def run_unit_tests() -> dict[str, object]:
    env = dict(os.environ)
    env["PYTHONPATH"] = str(ROOT / "src")
    proc = subprocess.run(
        [sys.executable, "-m", "unittest", "discover", "-s", "tests", "-p", "test_*.py"],
        cwd=str(ROOT), env=env, capture_output=True, text=True, timeout=300,
    )
    output = proc.stdout + proc.stderr
    match = re.search(r"Ran\s+(\d+)\s+tests?", output)
    return {
        "command": "python3 -m unittest discover -s tests -p test_*.py",
        "returncode": proc.returncode,
        "ran": int(match.group(1)) if match else None,
        "result": "OK" if proc.returncode == 0 else "FAILED",
        "output_tail": output[-4000:],
    }


def _print_table(report: dict[str, object]) -> None:
    guard = report["guardrail"]  # type: ignore[assignment]
    tests = report["unit_tests"]  # type: ignore[assignment]
    print("=" * 78)
    print("拜耳法硅铝比分析仪 / 赤泥沉降引擎 —— 管控底线核对结果")
    print("=" * 78)
    for check in guard["checks"]:  # type: ignore[index]
        flag = "PASS" if check["passed"] else "FAIL"
        print(f"[{flag}] {check['id']:<42} {check['title']}")
    print("-" * 78)
    g6 = next(c for c in guard["checks"] if c["id"] == "G6_600_SLURRY_TIME_MEMORY_BUDGET")  # type: ignore[attr-defined]
    bench = g6["detail"]["benchmark"]
    print(
        f"性能(600 矿浆): elapsed={bench['elapsed_ms']}ms  "
        f"throughput={bench['throughput_slurries_per_sec']}/s  "
        f"p95={bench['p95_ms']}ms  tracemalloc_peak={bench['peak_kb']}KB  "
        f"rss={g6['detail']['process_max_rss_kb']}KB  "
        f"vs现网基线比={g6['detail']['elapsed_vs_baseline_ratio']}"
    )
    print(f"单元测试: {tests['result']} ({tests['ran']} tests, rc={tests['returncode']})")  # type: ignore[index]
    print("-" * 78)
    print(f"核对报告: {REPORT_PATH.relative_to(ROOT)}")
    print(f"总体结论: {'全部管控底线成立 (ACCEPT)' if report['overall_passed'] else '存在未通过底线 (REJECT)'}")  # type: ignore[index]
    print("=" * 78)


def main() -> int:
    pipeline = BayerMudSettlePipeline(db_path=":memory:")
    try:
        guard_report = pipeline.run_guardrail_check()
    finally:
        pipeline.close()

    unit_report = run_unit_tests()
    report = {
        "delivery": {
            "script": "scripts/guardrail_check.py",
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "python": sys.version.split()[0],
            "platform": platform.platform(),
            "cwd": str(ROOT),
        },
        "guardrail": guard_report,
        "unit_tests": unit_report,
        "overall_passed": bool(guard_report["overall_passed"] and unit_report["returncode"] == 0),
    }
    REPORT_PATH.parent.mkdir(parents=True, exist_ok=True)
    REPORT_PATH.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    _print_table(report)
    return 0 if report["overall_passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
