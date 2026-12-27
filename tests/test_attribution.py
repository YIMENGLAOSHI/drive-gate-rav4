# -*- coding: utf-8 -*-
"""F7 归因 agent：分桶、回归夹具生成与去重、被拒帧入链、步骤链。全离线。"""
import json
import os
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
from drive_gate import attribution as AT  # noqa: E402
from drive_gate import profile as PF  # noqa: E402
from drive_gate import shadow  # noqa: E402

PROF = os.path.join(PF.VEHICLES_DIR, "rav4_2026.json")

FRAMES = [
    {"speed_kmh": 100, "distance_m": 40},                    # 报警：余量 -12.7（未命中已知模式）
    {"speed_kmh": 50, "distance_m": 15},                     # 报警：时距 1.08s < 1.2（跟车过近）
    {"speed_kmh": 100, "distance_m": 60, "friction_mu": 0.5},  # 报警：μ 显著偏低（60m 停不住）
    {"speed_kmh": 100, "distance_m": 45, "grade_deg": -8},   # 报警：显著下坡
]


def _receipt(tmp_path, frames, clock="live", ts=None):
    feed = os.path.join(str(tmp_path), "feed.jsonl")
    rows = [{"header": True, "source": "test-fixture"}]
    for f in frames:
        f = dict(f)
        if ts:
            f["ts_ms"] = ts
        rows.append(f)
    with open(feed, "w", encoding="utf-8") as fh:
        fh.write("\n".join(json.dumps(r) for r in rows) + "\n")
    out = os.path.join(str(tmp_path), "receipt.json")
    return shadow.run(PROF, feed, out, clock=clock)


def test_clusters_and_report(tmp_path):
    _receipt(tmp_path, FRAMES)
    path = os.path.join(str(tmp_path), "receipt.json")
    rep = AT.attribute(path, PROF)
    names = {c["hypothesis"]: c["count"] for c in rep["clusters"]}
    assert names.get("跟车时距过近") == 1
    assert names.get("附着显著偏低") == 1
    assert names.get("显著坡道") == 1
    assert names.get("其他：余量为负但未命中已知模式") == 1
    assert rep["totals"]["alarms"] == 4
    assert rep["chain"]["intact"] is True
    for c in rep["clusters"]:
        assert c["kind"] == "heuristic"
    assert "heuristic" in rep["heuristic_note"]


def test_rejected_frames_are_attributed(tmp_path, monkeypatch):
    import time as _t
    _receipt(tmp_path, [{"speed_kmh": 100, "distance_m": 40}],
             clock="recorded", ts=int(_t.time() * 1000) + 3_600_000)   # 未来时间 → AGE2 拒绝
    path = os.path.join(str(tmp_path), "receipt.json")
    rep = AT.attribute(path, PROF)
    assert rep["totals"]["rejected"] == 1
    assert any(c["hypothesis"] == "数据被校验门拒绝" for c in rep["clusters"])
    age_c = [c for c in rep["clusters"] if c["hypothesis"] == "数据被校验门拒绝"][0]
    assert "AGE" in age_c["threshold"]
    # 被拒帧不生成回归夹具（没有可断言的物理结论）
    assert rep["regression_cases"] == []


def test_regression_cases_reproduce(tmp_path):
    _receipt(tmp_path, FRAMES)
    path = os.path.join(str(tmp_path), "receipt.json")
    rep = AT.attribute(path, PROF)
    assert rep["regression_cases"]
    import vehicleir
    K = PF.kernel_profile(PF.load(PROF))
    for case in rep["regression_cases"]:
        raw = dict(case["input"])
        res = vehicleir.decide("car", raw, profile_override=K)
        assert res["verdict"]["required_action_class"] == case["expect"]["required_action_class"]
        assert res["verdict"]["margin_m"] == pytest.approx(case["expect"]["margin_m"], abs=1e-6)


def test_emit_is_deduped(tmp_path):
    _receipt(tmp_path, FRAMES)
    path = os.path.join(str(tmp_path), "receipt.json")
    emit = os.path.join(str(tmp_path), "reg")
    AT.attribute(path, PROF, emit_tests=emit)
    AT.attribute(path, PROF, emit_tests=emit)                 # 同一批报警再跑一次
    f = [x for x in os.listdir(emit) if x.endswith(".jsonl")][0]
    names = [json.loads(l)["name"] for l in open(os.path.join(emit, f), encoding="utf-8")]
    assert len(names) == len(set(names)), "回归用例重复入册"


def test_narration_offline_is_none_and_llm_optional(tmp_path, monkeypatch):
    _receipt(tmp_path, FRAMES)
    path = os.path.join(str(tmp_path), "receipt.json")
    rep = AT.attribute(path, PROF)                             # 默认不调 LLM，也没有离线模板冒充叙述
    assert rep["narration"] is None
    monkeypatch.setattr(AT.advisor, "_llm", lambda prompt, backend=None, timeout=20: "叙述文本。")
    rep2 = AT.attribute(path, PROF, llm=True)
    assert rep2["narration"] == "叙述文本。"
    assert rep2["trace"][-1]["step"] == "叙述（可选 LLM）"


def test_llm_backend_called_once(tmp_path, monkeypatch):
    _receipt(tmp_path, FRAMES)
    path = os.path.join(str(tmp_path), "receipt.json")
    calls = []
    monkeypatch.setattr(AT.advisor, "_llm", lambda prompt, backend=None, timeout=20: calls.append(prompt) or "主要根因：跟车过近。")
    AT.attribute(path, PROF, llm=True)
    assert len(calls) == 1 and "报警分桶" in calls[0]
