# -*- coding: utf-8 -*-
"""档案来路门：没出处的数字必须被挡下（含反向对照）。"""
import copy
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from drive_gate import profile as P  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
GOOD = os.path.join(ROOT, "vehicles", "rav4_2026.json")


def base():
    return json.load(open(GOOD, encoding="utf-8"))


def test_real_profile_passes():
    checked = P.validate(base(), "rav4_2026.json")
    assert "a_max_dry_mps2" in checked and "curb_mass_kg" in checked


def test_two_independent_brake_tests_agree():
    """70-0 与 100-0 是两条独立实测，差 >2% 就说明有一条不可信。"""
    m = base()["measured"]
    a = m["a_max_dry_mps2"]["value"]
    b = m["a_max_dry_crosscheck_mps2"]["value"]
    assert abs(a - b) / a < 0.02, (a, b)


def test_bare_number_rejected():
    d = base()
    d["measured"]["curb_mass_kg"] = 1757.7           # 裸数字，无 kind/source
    try:
        P.validate(d)
        raise AssertionError("裸数字应被拒")
    except P.ProfileError as e:
        assert "裸数字" in str(e) or "value" in str(e)


def test_derived_without_formula_rejected():
    d = base()
    d["measured"]["mu_long_dry"].pop("derivation")
    try:
        P.validate(d)
        raise AssertionError("声称派生却无公式应被拒")
    except P.ProfileError:
        pass


def test_invented_kind_rejected():
    d = base()
    d["measured"]["mu_lat_dry"]["kind"] = "from_experience"
    try:
        P.validate(d)
        raise AssertionError("未允许 kind 应被拒")
    except P.ProfileError as e:
        assert "kind" in str(e)


def test_number_without_any_provenance_rejected():
    d = base()
    d["measured"]["mu_lat_dry"].pop("source")
    try:
        P.validate(d)
        raise AssertionError("无 source 也无 derivation 应被拒")
    except P.ProfileError as e:
        assert "source" in str(e)


def test_round_placeholder_with_formula_still_needs_source():
    """整关口值（如 0.80）只在有公式无出处时被专门点名，不得混成实测。"""
    d = base()
    d["measured"]["mu_lat_dry"] = {"value": 0.80, "kind": "measured_vehicle_spec",
                                   "derivation": "取整"}
    try:
        P.validate(d)
        raise AssertionError("占位整数无 source 应被拒")
    except P.ProfileError as e:
        assert "占位" in str(e)



def test_no_measured_rejected():
    d = copy.deepcopy(base())
    d["measured"] = {}
    try:
        P.validate(d)
        raise AssertionError("无实测档案（实验通道）应被拒")
    except P.ProfileError as e:
        assert "无实验通道" in str(e)


def test_sim_only_true_honestly_declared():
    """实测参数不等于上过真车：档案必须自称 sim_only=true，不许偷渡。"""
    d = base()
    assert d["sim_only"] is True
    assert d["profile_for_kernel"]["sim_only"] is True
    assert d["on_vehicle_record"] is None


def test_sim_only_false_without_record_rejected():
    d = copy.deepcopy(base())
    d["sim_only"] = False
    try:
        P.validate(d)
        raise AssertionError("无在环记录就摘 sim_only 必须被拒")
    except P.ProfileError as e:
        assert "on_vehicle_record" in str(e)


def test_sim_only_false_needs_record_with_chain_and_frames():
    d = copy.deepcopy(base())
    d["sim_only"] = False
    d["on_vehicle_record"] = {"receipt_chain": "abc123"}          # 有链但没帧数
    try:
        P.validate(d)
        raise AssertionError("记录不完整也必须被拒")
    except P.ProfileError as e:
        assert "on_vehicle_record" in str(e)
    d["on_vehicle_record"] = {"receipt_chain": "abc123", "n_frames": 0}
    try:
        P.validate(d)
        raise AssertionError("零帧记录不得算数")
    except P.ProfileError as e:
        assert "on_vehicle_record" in str(e)


def test_inconsistent_sim_only_rejected():
    """顶层说 true、喂内核的说 false —— 这是最典型的偷渡写法。"""
    d = copy.deepcopy(base())
    d["profile_for_kernel"]["sim_only"] = False
    try:
        P.validate(d)
        raise AssertionError("两处 sim_only 不一致应被拒")
    except P.ProfileError as e:
        assert "不一致" in str(e)


def test_unknowns_are_reported_not_hidden():
    u = P.unknown_fields(base())
    for k in ("mu_wet", "mu_snow", "payload_kg", "brake_thermal_fade"):
        assert k in u, u
