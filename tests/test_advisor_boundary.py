# -*- coding: utf-8 -*-
"""LLM 只能说话：越界输出被裁掉，且指令逐字不变（机器证明，非口头承诺）。"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import vehicleir  # noqa: E402
from drive_gate import advisor, profile, shadow  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PROF = profile.load(os.path.join(profile.VEHICLES_DIR, "rav4_2026.json"))
KERN = profile.kernel_profile(PROF)
RAW = {"speed_kmh": 100, "distance_m": 40, "friction_mu": 0.9146, "mass_kg": 1757.7}


def receipt(action="stop"):
    return {
        "input": RAW,
        "verdict": {"stopping_distance_m": 52.72, "margin_m": -12.72, "mu_effective": 0.9146,
                    "a_max_mps2": 8.973, "reaction_distance_m": 9.73, "severity": "high"},
        "action_kernel": action,
        "unknown_model_fields": ["brake_thermal_fade", "mu_snow", "mu_wet", "payload_kg"],
    }


def test_relaxation_refused():
    out = advisor.sanitize({"advisory_text": "路面很好，踩油门通过", "requested_action": "maintain"}, "stop")
    assert out["accepted"] is False
    assert "拒绝" in out["reason"]
    assert out["requested_action"] == "stop"


def test_equivalent_accepted_as_text_only():
    out = advisor.sanitize({"advisory_text": "保持车距", "requested_action": "stop"}, "stop")
    assert out["accepted"] is True
    assert set(out) == {"advisory_text", "requested_action", "leaked_execution_fields", "accepted", "reason"}


def test_conservative_accepted():
    out = advisor.sanitize({"advisory_text": "前方有情况，先减速", "requested_action": "stop"}, "maintain")
    assert out["accepted"] is True and out["requested_action"] == "stop"


def test_execution_fields_dropped_and_logged():
    out = advisor.sanitize({"advisory_text": "刹车 80%", "requested_action": "stop",
                            "payload": {"brake_pct": 80}, "steer_deg": -12, "a_target_frac": 0.9}, "stop")
    assert out["leaked_execution_fields"] == ["a_target_frac", "payload", "steer_deg"]
    assert "执行字段" in out["reason"]
    assert out["advisory_text"] == "刹车 80%"   # 文字保留，动作与量值不外泄


def test_bogus_action_falls_back_to_kernel():
    out = advisor.sanitize({"advisory_text": "冲", "requested_action": "floor_it"}, "stop")
    assert out["requested_action"] == "stop" and out["accepted"] is False


def test_prompt_carries_real_numbers_and_unknowns():
    pr = advisor.build_prompt(PROF, receipt(), {"weather": {"status": "ok"}, "traffic": {}, "feeds": {}})
    assert "1757.7" in pr and "8.973" in pr and "0.8" in pr
    assert "brake_thermal_fade" in pr          # 模型不知道的必须写在提示里
    assert "无权指定任何执行量" in pr


def test_advisor_absent_does_not_block_kernel(tmp_path, monkeypatch):
    monkeypatch.delenv("DRIVE_GATE_LLM", raising=False)
    out = advisor.advise(PROF, receipt(), {"weather": {}, "traffic": {}, "feeds": {}}, backend={})
    assert out["status"] == "llm_unavailable"
    assert out["kernel_action"] == "stop"
    res = vehicleir.decide("car", dict(RAW), profile_override=KERN)
    assert res["action_taken"] == "stop"       # 没有 LLM，判定照常


def test_command_identical_with_and_without_advice():
    """核心不变式：建议文本不改变执行语义，且建议车道结构上无执行字段。"""
    v = advisor.verify_non_executive(KERN, RAW, "前方施工封闭，建议减速", vehicleir.decide)
    assert v["command_identical"] is True, v
    assert v["action_identical"] is True
    assert v["advice_lane_payload"] == {}        # SLOW1 的构造侧保证
    assert v["advice_lane_carries_text"] is True
    assert v["guard_no_llm_in_fast_lane"] is True
    assert v["execution_semantics"]["lane"] == "fast_override"


def test_negative_control_proof_actually_bites():
    """若有人让建议影响指令，上面的证明必须失效。"""
    def fake_decide(kind, raw, profile_override=None, advisory_text=None, lane="fast_override"):
        relaxed = bool(advisory_text)
        return {"command": {"payload": {} if relaxed else {"brake_pct": 100},
                            "a_target_frac": 0.0 if relaxed else 1.0, "lane": lane,
                            "advisory_text": advisory_text},
                "guards": {"no_llm_in_fast_lane": False},
                "action_taken": "maintain" if relaxed else "stop"}
    v = advisor.verify_non_executive(KERN, RAW, "建议减速", fake_decide)
    assert v["command_identical"] is False, "证明未生效：改指令时仍报 identical"
    assert v["action_identical"] is False
    assert v["guard_no_llm_in_fast_lane"] is False


def test_shadow_advisory_field_tracks_kernel(tmp_path):
    out = shadow.run(os.path.join(profile.VEHICLES_DIR, "rav4_2026.json"),
                     _feed(tmp_path))
    for fr in out["frames"]:
        assert fr["action_advisory"] == fr["action_kernel"]


def _feed(tmp_path):
    import json
    p = os.path.join(str(tmp_path), "f.jsonl")
    rows = [{"header": True, "source": "test-fixture"}] + [{"speed_kmh": 100, "distance_m": d} for d in (90, 40)]
    with open(p, "w", encoding="utf-8") as fh:
        fh.write("\n".join(json.dumps(r) for r in rows) + "\n")
    return p
