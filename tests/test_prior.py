# -*- coding: utf-8 -*-
"""知识先验通道：先验只能更保守、不得被引用为实测、实测到位自动升级。"""
import json
import os
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
from drive_gate import prior, profile as PF, shadow  # noqa: E402

PROF = os.path.join(PF.VEHICLES_DIR, "rav4_2026.json")
PROFJ = PF.load(PROF)
DRY = 0.9146
GOOD = {"field": "mu_gravel", "profile_id": PROFJ["profile_id"],
        "band": [0.35, 0.60], "kind": "heuristic_prior",
        "provenance": "通用工程文献知识的 LLM 召回（未实测）", "confidence": "low"}


def reg(tmp_path, entries):
    p = os.path.join(str(tmp_path), "priors.json")
    json.dump({"priors": entries}, open(p, "w", encoding="utf-8"), ensure_ascii=False)
    return p


# ---------- 登记：先验只能是先验，且只能更保守 ----------

def test_register_ok(tmp_path):
    p = reg(tmp_path, [])
    e = prior.register(p, dict(GOOD), PROFJ)
    assert e["band"] == [0.35, 0.60]
    assert prior.load_registry(p, prof=PROFJ)[0]["field"] == "mu_gravel"


def test_rejects_band_above_dry_mu(tmp_path):
    """铁律 1：先验只能更保守。上界 0.95 > 干燥实测 0.9146 → 拒绝。"""
    p = reg(tmp_path, [])
    with pytest.raises(prior.PriorError) as e:
        prior.register(p, dict(GOOD, band=[0.5, 0.95]), PROFJ)
    assert "只能更保守" in str(e.value)


def test_rejects_measured_kind_in_prior(tmp_path):
    """先验不得伪装成实测。"""
    p = reg(tmp_path, [])
    with pytest.raises(prior.PriorError) as e:
        prior.register(p, dict(GOOD, kind="derived_from_measured"), PROFJ)
    assert "不得伪装成实测" in str(e.value)


def test_rejects_bad_band(tmp_path):
    p = reg(tmp_path, [])
    for band in ([0.7, 0.3], [0.0, 0.5], [0.3, 1.4]):
        with pytest.raises(prior.PriorError):
            prior.register(p, dict(GOOD, band=band), PROFJ)


def test_validate_rejects_prior_kind_inside_measured():
    """铁律 2：先验不得被引用为实测——档案的 measured 区收 kind=heuristic_prior 必须被拒。"""
    import copy
    d = json.load(open(PROF, encoding="utf-8"))
    d["measured"]["mu_gravel"] = {"value": 0.45, "kind": "heuristic_prior",
                                  "source": "LLM 召回"}
    with pytest.raises(PF.ProfileError) as e:
        PF.validate(d, "夹具")
    assert "kind" in str(e.value)


# ---------- 解析顺序：帧内 μ → 实测升级 → 先验下界 → 拒绝 ----------

def test_frame_mu_has_priority(tmp_path):
    p = reg(tmp_path, [dict(GOOD)])
    r = prior.resolve(PROFJ, "gravel", 0.70, prior.load_registry(p, prof=PROFJ))
    assert r["mu_used"] == 0.70 and r["provenance"] == "frame"


def test_prior_lower_bound_is_used(tmp_path):
    """用 band 下界：更保守的一端。"""
    p = reg(tmp_path, [dict(GOOD)])
    r = prior.resolve(PROFJ, "gravel", None, prior.load_registry(p, prof=PROFJ))
    assert r["mu_used"] == 0.35
    assert r["provenance"] == "heuristic_prior:gravel"
    assert r["band"] == [0.35, 0.60]
    assert "derived_from_measured" not in r["provenance"]


def test_unmeasured_surface_without_prior_raises(tmp_path):
    """没有实测也没有先验：拒绝裁决，不拿干燥值冒充。"""
    p = reg(tmp_path, [])
    with pytest.raises(prior.PriorError) as e:
        prior.resolve(PROFJ, "mud", None, prior.load_registry(p, prof=PROFJ))
    assert "拒绝" in str(e.value)


# ---------- 实测到位自动升级 ----------

def _prof_with_measured_gravel(tmp_path, mu=0.42):
    d = json.load(open(PROF, encoding="utf-8"))
    d["measured"]["mu_gravel"] = {"value": mu, "kind": "derived_from_measured",
                                  "source": "碎石路面仪器实测（夹具）",
                                  "raw": "60-0 mph: 88 ft", "derivation": "a = v^2/(2d)"}
    q = os.path.join(str(tmp_path), "prof_upgraded.json")
    json.dump(d, open(q, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    return q


def test_auto_upgrade_to_measured(tmp_path):
    p = reg(tmp_path, [dict(GOOD)])
    up = json.load(open(PROF, encoding="utf-8"))
    up["measured"]["mu_gravel"] = {"value": 0.42, "kind": "derived_from_measured",
                                   "source": "碎石路面仪器实测（夹具）"}
    prof = json.load(open(PROF, encoding="utf-8"))
    prof["measured"]["mu_gravel"] = up["measured"]["mu_gravel"]
    r = prior.resolve(prof, "gravel", None, prior.load_registry(p, prof=prof))
    assert r["mu_used"] == 0.42
    assert r["provenance"] == "derived_from_measured"
    assert r["status"] == "upgraded"
    # 同步后登记簿里该条标记 upgraded，不再生效
    changed = prior.sync_upgrades(p, prof)
    assert changed and changed[0]["field"] == "mu_gravel"
    assert prior.load_registry(p, prof=prof) == []          # 升级条目不再进入解析


def test_sync_without_measured_does_nothing(tmp_path):
    p = reg(tmp_path, [dict(GOOD)])
    assert prior.sync_upgrades(p, PROFJ) == []
    assert prior.load_registry(p, prof=PROFJ)[0]["field"] == "mu_gravel"


# ---------- shadow 集成 ----------

def _shadow(tmp_path, frames, priors_entries=None, prof_path=PROF):
    p = reg(tmp_path, priors_entries or [])
    feed = os.path.join(str(tmp_path), "feed.jsonl")
    rows = [{"header": True, "source": "test-fixture"}] + frames
    open(feed, "w", encoding="utf-8").write("\n".join(json.dumps(r) for r in rows) + "\n")
    out = os.path.join(str(tmp_path), "receipt.json")
    rep = shadow.run(prof_path, feed, out, priors_path=p)
    return rep, json.load(open(out, encoding="utf-8"))


def test_shadow_applies_prior_and_marks_provenance(tmp_path):
    rep, d = _shadow(tmp_path, [{"speed_kmh": 100, "distance_m": 90, "surface": "gravel"}],
                     priors_entries=[dict(GOOD)])
    fr = d["frames"][0]
    assert fr["mu_provenance"] == "heuristic_prior:gravel"
    assert fr["mu_band"] == [0.35, 0.60]
    assert fr["verdict"]["mu_effective"] == 0.35
    assert d["priors_applied"] == ["heuristic_prior:gravel"]


def test_prior_is_more_conservative_than_dry(tmp_path):
    """正向对照：同帧同速，先验下界的停车距离必须大于干燥值——先验只会让裁决更保守。"""
    rep_dry, d_dry = _shadow(tmp_path, [{"speed_kmh": 100, "distance_m": 90}])
    rep_pr, d_pr = _shadow(tmp_path, [{"speed_kmh": 100, "distance_m": 90, "surface": "gravel"}],
                           priors_entries=[dict(GOOD)])
    s_dry = d_dry["frames"][0]["verdict"]["stopping_distance_m"]
    s_gravel = d_pr["frames"][0]["verdict"]["stopping_distance_m"]
    assert s_gravel > s_dry * 1.3            # 0.35/0.9146 → 距离约放大 2.6 倍


def test_shadow_rejects_unmeasured_surface_without_prior(tmp_path):
    rep, d = _shadow(tmp_path, [{"speed_kmh": 100, "distance_m": 90, "surface": "mud"}])
    fr = d["frames"][0]
    assert fr["action_kernel"] == "rejected"
    assert "拒绝" in fr["reject_reason"]
    # 逐帧链完整：被拒帧也入链，prev_fp 连续
    prev = "GENESIS"
    for x in d["frames"]:
        assert x["prev_fp"] == prev
        prev = x["fp"]


def test_shadow_auto_upgrade(tmp_path):
    q = _prof_with_measured_gravel(tmp_path)
    rep, d = _shadow(tmp_path, [{"speed_kmh": 100, "distance_m": 90, "surface": "gravel"}],
                     priors_entries=[dict(GOOD)], prof_path=q)
    fr = d["frames"][0]
    assert fr["mu_prior_status"] == "upgraded"
    assert fr["mu_provenance"] == "derived_from_measured"
    assert d["priors_upgraded"] == ["derived_from_measured"]
    assert d["priors_applied"] == []


def test_default_registry_shipped_example():
    """随包登记簿的示例先验本身必须合法（保守性、来源标注齐全）。"""
    errs = prior.validate_entry(json.load(open(prior.default_path(), encoding="utf-8"))["priors"][0], DRY)
    assert errs == []


def test_load_registry_rejects_bad_entry(tmp_path):
    p = reg(tmp_path, [dict(GOOD, band=[0.3, 0.99])])          # 0.99 > 干燥 0.9146
    with pytest.raises(prior.PriorError):
        prior.load_registry(p, prof=PROFJ)
