"""Pytest 引导：将 `src/` 加入导入路径，使裸 `pytest` 与 README 的
`PYTHONPATH=src python3 -m pytest` 两种方式都能导入 `bayer_mud_settle`。"""

import sys
from pathlib import Path

_SRC = Path(__file__).resolve().parent / "src"
if _SRC.is_dir() and str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))
