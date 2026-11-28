"""pytest 入口：等价于 `python run.py --self-test`，方便接 CI。"""
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_parsers_self_test() -> None:
    proc = subprocess.run([sys.executable, str(ROOT / "run.py"), "--self-test"],
                          capture_output=True, text=True)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "全部自检通过" in proc.stdout
