# -*- coding: utf-8 -*-
"""自动档案生成器：解析一手数据、法规下界、VIN 质量。CI 不依赖 opendbc 克隆。"""
import json
import os
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
from drive_gate import auto_profile as A  # noqa: E402
from drive_gate import profile as P  # noqa: E402

# 语法夹具：只验解析与装配逻辑，不是车辆数据
FIXTURE_VALUES = '''
from opendbc.car import CarSpecs, PlatformConfig, dbc_dict
from opendbc.car.docs_definitions import CarDocs


class Toy:
    TOYOTA_X = PlatformConfig(
        [CarDocs("Toyota Testcar 2019-22"), CarDocs("Toyota Testcar Hybrid 2020-22")],
        CarSpecs(mass=1600, wheelbase=2.69, steerRatio=14.3, minSteerSpeed=0.0,
                 tireStiffnessFactor=0.64),
        dbc_dict("toyota_testcar_generated", "toyota_adas"),
    )
    TOYOTA_Y = PlatformConfig(
        [CarDocs("Toyota Testvan 2021-24", package="Comfort Plus")],
        CarSpecs(mass=2100, wheelbase=3.0, steerRatio=17.0, minSteerSpeed=4.5),
        dbc_dict("toyota_testvan_generated", "toyota_adas"),
    )
'''


@pytest.fixture
def fake_opendbc(tmp_path):
    d = tmp_path / "opendbc" / "car" / "toyota"
    d.mkdir(parents=True)
    (d / "values.py").write_text(FIXTURE_VALUES, encoding="utf-8")
    return str(tmp_path)


def test_parses_specs_and_package_gating(fake_opendbc):
    plats = A.parse_platforms(fake_opendbc)
    assert set(plats) == {"TOYOTA_X", "TOYOTA_Y"}
    assert float(plats["TOYOTA_X"]["specs"]["wheelbase"]) == 2.69
    assert plats["TOYOTA_X"]["specs"]["steerRatio"] == "14.3" or float(plats["TOYOTA_X"]["specs"]["steerRatio"]) == 14.3
    assert A.is_gated(plats["TOYOTA_Y"]["docs"][0]["package"]) is True
    assert A.is_gated(plats["TOYOTA_X"]["docs"][0]["package"]) is False


def test_all_means_no_package_required():
    assert A.is_gated("All") is False
    assert A.is_gated("") is False
    assert A.is_gated(None) is False
    assert A.is_gated("Co-Pilot360 Assist 2.0") is True


def test_regulatory_floor_is_recomputable():
    f = A.fmvss_floor()
    v = 100.0 / 3.6
    assert abs(f["value"] - v * v / (2 * 70.0)) < 1e-4
    assert "571.135" in f["source"]
    assert f["kind"] == "derived_from_regulation"
    assert "v^2" in f["derivation"]


def test_title_splitter():
    assert A.split_title("Toyota RAV4 2017-18") == {"make": "Toyota", "model": "RAV4",
                                                    "year_from": 2017, "year_to": 2018}
    assert A.split_title("Honda Accord 2021")["year_to"] == 2021
    assert A.split_title("Hyundai IONIQ 5 2022-Now")["year_to"] == 2100   # 仍在售 = 开区间
    assert A.split_title("Kia EV6 2023-2025")["year_to"] == 2025          # 四位尾年也要能吃下
    assert A.split_title("comma body") == {}


def test_match_returns_candidates_never_auto_picks(fake_opendbc):
    """匹配函数只列候选，由调用方消歧：返回 [] 表示没匹配上，绝不返回"最像的"。"""
    plats = A.parse_platforms(fake_opendbc)
    assert A.match_platform(plats, "TOYOTA", "Testcar", 2003) == []       # 年款不在区间
    hits = A.match_platform(plats, "TOYOTA", "Testcar", 2020)
    assert [h[0] for h in hits] == ["TOYOTA_X"]
    assert A.match_platform(plats, "HONDA", "Accord", 2020) == []         # 品牌不匹配也不硬塞


def test_mass_prefers_curb_then_gvwr_upper_bound():
    kg, src, basis = A.mass_from_vin({"curb_kg": 1757.7, "gvwr_hi_kg": 2268, "vin": "X"})
    assert (kg, basis) == (1757.7, "curb")
    kg, src, basis = A.mass_from_vin({"curb_kg": None, "gvwr_hi_kg": 2268,
                                      "gvwr_class": "Class 1C: 4,001 - 5,000 lb (1,814 - 2,268 kg)", "vin": "Y"})
    assert (kg, basis) == (2268.0, "gvwr_upper_bound")
    assert "GVWR" in src
    assert A.mass_from_vin({"curb_kg": None, "gvwr_hi_kg": None, "vin": "Z"}) == (None, None, None)


def test_built_profile_passes_provenance_gate(fake_opendbc):
    prof = A.build("TOYOTA_X", fake_opendbc, mass=(1600.0, "vPIC VIN 解码（夹具）", "curb"))
    checked = P.validate(prof, "toyota_x.json")
    assert "wheelbase_m" in checked and "max_decel_mps2" in checked
    assert prof["sim_only"] is True and prof["profile_for_kernel"]["sim_only"] is True
    assert prof["profile_for_kernel"]["max_decel_mps2"] == pytest.approx(5.5114, abs=1e-3)
    assert prof["capability"]["package_gated"] is False
    assert prof["capability"]["opendbc_line"] > 0


def test_dbc_source_is_labelled(fake_opendbc):
    """DBC 名必须带来源标注：继承来的类默认值不等于该平台自己的声明。"""
    prof = A.build("TOYOTA_X", fake_opendbc, mass=(1600.0, "s", "curb"))
    cap = prof["capability"]
    assert cap["dbc_source"] in ("explicit", "class-default", None)
    if cap["dbc_source"] == "class-default":
        assert cap["dbc_caution"] and "不是该平台自己的声明" in cap["dbc_caution"]


def test_dbc_parsing_handles_both_styles(tmp_path):
    """opendbc 里 DBC 有两种写法：调用处 `dbc_dict(...)`（丰田系）与
    dataclass 字段默认值（本田系）。解析器只认名字含 PlatformConfig 的构造器。"""
    src = "\n".join([
        "from dataclasses import field",
        "class BasePlatformConfig:",
        "    dbc_dict: dict = field(default_factory=lambda: {'pt': 'brand_common_generated'})",
        "class DirectPlatformConfig:",
        "    pass",
        "class Holder:",
        "    P_INHERIT = BasePlatformConfig([CarDocs('Brand A 2020-22')], CarSpecs(wheelbase=2.6, steerRatio=15))",
        "    P_DIRECT = DirectPlatformConfig([CarDocs('Brand B 2021')], CarSpecs(wheelbase=2.7, steerRatio=16),",
        "                                    dbc_dict('brand_x_pt_generated', 'brand_adas'))",
    ])
    d = tmp_path / "opendbc" / "car" / "brand"
    d.mkdir(parents=True)
    (d / "values.py").write_text(src, encoding="utf-8")
    plats = A.parse_platforms(str(tmp_path))
    assert plats["P_DIRECT"]["dbc"] == ["brand_x_pt_generated", "brand_adas"]
    assert plats["P_DIRECT"]["dbc_source"] == "explicit"
    assert plats["P_INHERIT"]["dbc"] == ["brand_common_generated"]
    assert plats["P_INHERIT"]["dbc_source"] == "class-default"
    # 继承来的必须被警示，不能当成本平台的报文定义
    prof = A.build("P_INHERIT", str(tmp_path), mass=(1600.0, "s", "curb"))
    assert prof["capability"]["dbc_caution"]


def test_missing_mass_is_declared_not_invented(fake_opendbc):
    prof = A.build("TOYOTA_X", fake_opendbc, mass=None)
    assert prof["profile_for_kernel"]["mass_kg"] is None
    assert prof["unknowns"]["curb_mass_kg"] is None
    # 空壳条目必须被挪走：measured 里不允许 value=None
    assert all(v.get("value") is not None for v in prof["measured"].values())
    P.validate(prof, "x")


def test_regulation_floor_forbids_sim_only_false(fake_opendbc):
    prof = A.build("TOYOTA_X", fake_opendbc, mass=(1600.0, "s", "curb"))
    prof["sim_only"] = False
    with pytest.raises(P.ProfileError) as e:
        P.validate(prof, "x")
    assert "法规下界" in str(e.value)


def test_bad_vin_rejected_locally():
    with pytest.raises(SystemExit):
        A.decode_vin("TOOSHORT")
    with pytest.raises(SystemExit):
        A.decode_vin("1HGCM82633A00435I")     # 含非法字符 I


def test_generated_files_in_repo_still_pass_gate():
    """已生成的真实档案（来自 opendbc 克隆）逐个过门，且不得含 value=None 的空壳。"""
    vdir = P.VEHICLES_DIR
    n = 0
    for f in sorted(os.listdir(vdir)):
        if not f.endswith(".json") or f == "measured_overrides.json":
            continue
        prof = json.load(open(os.path.join(vdir, f), encoding="utf-8"))
        if not prof.get("auto_generated"):
            continue
        P.validate(prof, f)
        assert all(v.get("value") is not None for v in prof["measured"].values())
        assert prof["sim_only"] is True
        n += 1
    assert n >= 6, "自动生成档案数量异常， vehicles/ 里应有多份平台档案"
