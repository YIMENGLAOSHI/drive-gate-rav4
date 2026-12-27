# -*- coding: utf-8 -*-
"""执行 attribution 生成的回归夹具：内核必须复现记录时的结论。

夹具由 `drive-gate attribute --emit-tests` 生成（来源是真实影子回执的报警边界帧）。
一旦某个用例失败，说明内核行为发生了漂移 —— 这正是它存在的意义。
"""
import glob
import json
import os
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
import vehicleir  # noqa: E402
from drive_gate import profile  # noqa: E402

FIX = os.path.join(ROOT, "tests", "fixtures", "regression")

PROFILES = {}
for _f in sorted(glob.glob(os.path.join(profile.VEHICLES_DIR, "*.json"))):
    try:
        _j = json.load(open(_f, encoding="utf-8"))
        if _j.get("profile_id"):
            PROFILES[_j["profile_id"]] = _f
    except Exception:
        pass

CASES = []
for _f in sorted(glob.glob(os.path.join(FIX, "*.jsonl"))):
    for _line in open(_f, encoding="utf-8"):
        _line = _line.strip()
        if _line:
            c = json.loads(_line)
            if c.get("profile_id") in PROFILES:
                CASES.append(c)


@pytest.mark.parametrize("case", CASES, ids=lambda c: c["name"])
def test_kernel_reproduces_recorded_conclusion(case):
    prof = profile.load(PROFILES[case["profile_id"]])
    raw = dict(case["input"])
    if raw.get("grade_deg") is None:
        raw.pop("grade_deg", None)
    if raw.get("mass_kg") is None:
        raw.pop("mass_kg", None)
    res = vehicleir.decide("car", raw, profile_override=profile.kernel_profile(prof))
    assert res["verdict"]["required_action_class"] == case["expect"]["required_action_class"], case["name"]
    assert res["verdict"]["margin_m"] == pytest.approx(case["expect"]["margin_m"], abs=1e-6), case["name"]


def test_fixtures_carry_provenance():
    for c in CASES:
        assert c["source"]["receipt_fp"], c["name"]
        assert c["profile_id"], c["name"]
