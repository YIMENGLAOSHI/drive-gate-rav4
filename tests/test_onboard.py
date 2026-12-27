# -*- coding: utf-8 -*-
"""F1 车型适配 agent：编排、消歧、缺项、步骤链。全部离线可跑。"""
import json
import os
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
from drive_gate import onboard  # noqa: E402

# 语法夹具：只驱动编排逻辑，不是车辆数据
VALUES = """
class BasePlatformConfig:
    pass
class GatedPlatformConfig(BasePlatformConfig):
    pass
class Holder:
    BRAND_A = BasePlatformConfig([CarDocs('Honda Testcar 2020-22')],
                                 CarSpecs(wheelbase=2.7, steerRatio=15.0, minSteerSpeed=0.0),
                                 dbc_dict('brand_a_pt_generated', 'brand_adas'))
    BRAND_B = GatedPlatformConfig([CarDocs('Honda Testvan 2020-22', package='Comfort Plus')],
                                  CarSpecs(wheelbase=3.0, steerRatio=17.0, minSteerSpeed=4.5),
                                  dbc_dict('brand_b_pt_generated'))
    BRAND_DUP1 = BasePlatformConfig([CarDocs('Honda Dup 2021')], CarSpecs(wheelbase=2.6, steerRatio=14))
    BRAND_DUP2 = BasePlatformConfig([CarDocs('Honda Dup 2021')], CarSpecs(wheelbase=2.61, steerRatio=14))
"""

VIN = {"vin": "1HGCM82633A004352", "make": "HONDA", "model": "Testcar", "year": 2021,
       "curb_kg": 1400.0, "gvwr_hi_kg": 2000, "gvwr_class": "Class 1C", "source": "夹具"}


@pytest.fixture
def tree(tmp_path):
    d = tmp_path / "opendbc" / "car" / "brand"
    d.mkdir(parents=True)
    (d / "values.py").write_text(VALUES, encoding="utf-8")
    return str(tmp_path)


@pytest.fixture
def netoff(monkeypatch, tmp_path):
    monkeypatch.setattr(onboard.AP, "decode_vin", lambda v, timeout=25: dict(VIN))
    monkeypatch.setattr(onboard.PF, "MEASURED_OVERRIDES", os.path.join(str(tmp_path), "none.json"))
    monkeypatch.setattr(onboard.rlog, "dbc_files", lambda root, names: [])


def test_vin_path_produces_profile_and_gaps(tree, netoff):
    rep = onboard.run(vin="1HGCM82633A004352", opendbc=tree)
    assert rep["verdict"] == "NEEDS_INPUT"
    assert rep["platform"] == "BRAND_A"
    assert rep["profile"]["profile_for_kernel"]["mass_kg"] == 1400.0
    fields = {g["field"] for g in rep["gaps"]}
    assert {"mu_wet", "on_vehicle_record"} <= fields
    # 每条卡交付的缺项必须写清"谁给、怎么给"，否则清单没有行动价值
    for g in rep["gaps"]:
        if g.get("blocks_release"):
            assert g.get("who_provides") and g.get("how"), g


def test_platform_path_marks_mass_as_blocking(tree, netoff, monkeypatch):
    monkeypatch.setattr(onboard.rlog, "dbc_files",
                        lambda root, names: [os.path.join(root, "brand_a_pt_generated.dbc")] if names else [])
    rep = onboard.run(platform="BRAND_B", opendbc=tree)
    assert rep["platform"] == "BRAND_B"
    assert rep["profile"]["profile_for_kernel"]["mass_kg"] is None
    g = {x["field"]: x for x in rep["gaps"]}
    assert g["curb_mass_kg"]["blocks_release"] is True
    assert g["requires_package"]["blocks_release"] is True   # 需要选装包的车必须确认配置


def test_unmatched_year_blocks_without_fabricating(tree, netoff, monkeypatch):
    bad = dict(VIN, model="Testcar", year=2003)
    monkeypatch.setattr(onboard.AP, "decode_vin", lambda v, timeout=25: bad)
    rep = onboard.run(vin="1HGCM82633A004352", opendbc=tree)
    assert rep["verdict"] == "BLOCKED"
    assert "profile" not in rep
    assert "未覆盖" in rep["blocked_reason"] or "无此平台" in rep["blocked_reason"]


def test_ambiguous_vin_asks_instead_of_guessing(tree, netoff, monkeypatch):
    monkeypatch.setattr(onboard.AP, "decode_vin",
                        lambda v, timeout=25: dict(VIN, model="Dup", year=2021))
    rep = onboard.run(vin="1HGCM82633A004352", opendbc=tree)
    assert rep["verdict"] == "NEEDS_CHOICE"
    assert {c["platform"] for c in rep["candidates"]} == {"BRAND_DUP1", "BRAND_DUP2"}


def test_invalid_vin_is_blocked_not_raised(tree, netoff, monkeypatch):
    def boom(v, timeout=25):
        raise SystemExit("VIN 必须是 17 位")
    monkeypatch.setattr(onboard.AP, "decode_vin", boom)
    rep = onboard.run(vin="SHORT", opendbc=tree)
    assert rep["verdict"] == "BLOCKED" and rep["blocked_reason"] == "VIN 无效"


def test_offline_without_platform_blocks(tree, netoff):
    rep = onboard.run(vin="1HGCM82633A004352", opendbc=tree, net=False)
    assert rep["verdict"] == "BLOCKED" and "离线" in rep["blocked_reason"]


def test_missing_opendbc_is_an_error(tree, netoff):
    with pytest.raises(RuntimeError):
        onboard.run(platform="BRAND_A", opendbc=None)


def test_chain_positive_control_and_tamper_detection(tree, netoff):
    rep = onboard.run(platform="BRAND_A", opendbc=tree)
    assert rep["chain"]["intact"] is True
    assert rep["chain"]["n"] == len(rep["trace"])
    # 正向对照：每步指纹都能用同一规则复算出来
    for r in rep["trace"]:
        body = {k: v for k, v in r.items() if k != "fp"}
        assert onboard._fp(body) == r["fp"]
    # 改动某步输出 → 必须被发现
    rep["trace"][2]["output_digest"] = "0" * 16
    tr = onboard.Trace()
    tr.steps = rep["trace"]
    bad = None
    prev = "GENESIS"
    for r in tr.steps:
        body = {k: v for k, v in r.items() if k != "fp"}
        if onboard._fp(body) != r["fp"]:
            bad = r["seq"]
            break
        prev = r["fp"]
    assert bad == 2, "篡改步骤输出没被发现 → 链是假门"


def test_no_none_values_inside_measured_entries(tree, netoff):
    rep = onboard.run(vin="1HGCM82633A004352", opendbc=tree)
    for f, v in rep["profile"]["measured"].items():
        assert isinstance(v, dict) and v.get("value") is not None, f


def test_render_is_human_usable(tree, netoff):
    rep = onboard.run(platform="BRAND_B", opendbc=tree)
    txt = onboard.render(rep)
    assert "判定 NEEDS_INPUT" in txt
    assert "卡交付" in txt and "on_vehicle_record" in txt
    assert "步骤链" in txt


def test_report_written_to_disk(tree, netoff, tmp_path):
    out = os.path.join(str(tmp_path), "reports")
    rep = onboard.run(platform="BRAND_A", opendbc=tree, out_dir=out)
    assert os.path.exists(rep["report_path"])
    back = json.load(open(rep["report_path"], encoding="utf-8"))
    assert back["chain_head"] == rep["chain_head"]
