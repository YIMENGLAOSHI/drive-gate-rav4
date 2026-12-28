# -*- coding: utf-8 -*-
"""0.3.1 回归：GBK 控制台首碰不崩（顾客 Windows 默认代码页 936）。

复现根因：不带 PYTHONUTF8 时 `drive-gate profiles` 在 cp936 控制台抛
UnicodeEncodeError（中文表头 + √/— 符号）。修复钉在 cli.main() 入口。
"""
import os
import subprocess
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _run(subcmd):
    env = dict(os.environ)
    env.pop("PYTHONUTF8", None)
    env["PYTHONIOENCODING"] = "gbk"  # 模拟 GBK 控制台编码族
    return subprocess.run(
        [sys.executable, "-m", "drive_gate.cli", *subcmd],
        cwd=ROOT, env=env, capture_output=True, timeout=120)


def test_profiles_survive_gbk_console():
    r = _run(["profiles"])
    assert r.returncode == 0, r.stderr[-400:]
    assert b"rav4" in r.stdout.lower()


def test_check_survive_gbk_console():
    r = _run(["check"])
    assert r.returncode == 0, r.stderr[-400:]
