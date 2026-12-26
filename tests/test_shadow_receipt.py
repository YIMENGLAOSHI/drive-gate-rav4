# -*- coding: utf-8 -*-
"""影子回执：来源头强制、链式防篡改、演示数据不得伪装成车端数据。"""
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import pytest  # noqa: E402
from drive_gate import profile as _pf  # noqa: E402
from drive_gate import shadow  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PROF = os.path.join(_pf.VEHICLES_DIR, "rav4_2026.json")

FRAMES = [
    {"speed_kmh": 100, "distance_m": 90},
    {"speed_kmh": 100, "distance_m": 55},
    {"speed_kmh": 100, "distance_m": 40},
    {"speed_kmh": 60, "distance_m": 20, "grade_deg": -8},
]


def write(tmp_path, name, lines):
    p = os.path.join(str(tmp_path), name)
    with open(p, "w", encoding="utf-8") as fh:
        fh.write("\n".join(json.dumps(x, ensure_ascii=False) for x in lines) + "\n")
    return p


def fixture_header(source="test-fixture"):
    return {"header": True, "source": source, "note": "格式夹具，非车辆数据"}


def test_missing_header_rejected(tmp_path):
    p = write(tmp_path, "f.jsonl", [FRAMES[0]])
    with pytest.raises(shadow.InputError):
        shadow.run(PROF, p)


def test_header_without_source_rejected(tmp_path):
    p = write(tmp_path, "f.jsonl", [{"header": True}, FRAMES[0]])
    with pytest.raises(shadow.InputError):
        shadow.run(PROF, p)


def test_fixture_labeled_as_fixture(tmp_path):
    out = shadow.run(PROF, write(tmp_path, "f.jsonl", [fixture_header()] + FRAMES))
    assert out["data_class"] == "fixture"
    assert all(fr["data_class"] == "fixture" for fr in out["frames"])
    assert out["frames"][0]["unknown_model_fields"]


def test_can_source_is_vehicle(tmp_path):
    h = fixture_header("can")
    h.update({"interface": "slcan", "channel": "COM7"})
    out = shadow.run(PROF, write(tmp_path, "c.jsonl", [h] + FRAMES[:2]))
    assert out["data_class"] == "vehicle"


def test_chain_and_physics(tmp_path):
    out = shadow.run(PROF, write(tmp_path, "f.jsonl", [fixture_header()] + FRAMES))
    assert out["n_frames"] == len(FRAMES)
    assert out["frames"][0]["prev_fp"] == "GENESIS"
    for a, b in zip(out["frames"], out["frames"][1:]):
        assert b["prev_fp"] == a["fp"]
    # 100 km/h 干燥沥青实测减速度下，约需 52.7 m 停车：余量应由负转正的反向
    v = out["frames"]
    assert v[0]["verdict"]["margin_m"] > 0 > v[2]["verdict"]["margin_m"]
    assert abs(v[0]["verdict"]["a_max_mps2"] - 8.973) < 0.01
    assert v[2]["action_kernel"] == "stop"


def test_receipt_written_and_self_consistent(tmp_path):
    op = os.path.join(str(tmp_path), "r.json")
    out = shadow.run(PROF, write(tmp_path, "f.jsonl", [fixture_header()] + FRAMES), op)
    back = json.load(open(op, encoding="utf-8"))
    assert back["chain_head"] == out["chain_head"]
    assert back["profile_id"] == out["profile_id"]


def _h(f):
    import hashlib
    body = {k: v for k, v in f.items() if k != "fp"}
    return hashlib.sha256(json.dumps(body, sort_keys=True, ensure_ascii=False).encode()).hexdigest()[:16]


def test_fingerprint_recomputable(tmp_path):
    """正向对照：未篡改时逐帧指纹相符——否则"断链"毫无信息量。"""
    op = os.path.join(str(tmp_path), "r.json")
    shadow.run(PROF, write(tmp_path, "f.jsonl", [fixture_header()] + FRAMES), op)
    d = json.load(open(op, encoding="utf-8"))
    assert all(_h(f) == f["fp"] for f in d["frames"])


def test_tamper_breaks_chain(tmp_path):
    op = os.path.join(str(tmp_path), "r.json")
    shadow.run(PROF, write(tmp_path, "f.jsonl", [fixture_header()] + FRAMES), op)
    d = json.load(open(op, encoding="utf-8"))
    d["frames"][1]["verdict"]["margin_m"] = 999.0
    assert _h(d["frames"][1]) != d["frames"][1]["fp"], "篡改后指纹仍匹配 → 防篡改是假门"
    assert d["frames"][2]["prev_fp"] != _h(d["frames"][1])   # 链接因此断裂
    assert _h(d["frames"][3]) == d["frames"][3]["fp"]        # 未改动的帧不受影响
