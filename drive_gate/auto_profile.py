# -*- coding: utf-8 -*-
"""自动适配任意车：从一手数据生成档案，不假设某台车有什么配置。

三个来源，逐个可查：
  1. opendbc（MIT，本地克隆）—— AST 解析每个品牌的 PlatformConfig/CarSpecs：
     轴距、转向比、质心前移比、最低转向车速、最低激活车速、胎刚系数、DBC 名，
     以及 CarDocs 里的**选装包名**（这就是"有没有 ACC"的机读依据，不靠猜）。
  2. 49 CFR 571.135 S7.7.4(a)（eCFR 原文）—— 法规保证的制动下界，
     适用美国境内任何合法轻型车，因此可以无先验地给任意车一个保守 a_max。
  3. NHTSA vPIC（政府接口）—— 按品牌/车型/年款取整备质量；取不到就写 null，
     由内核标 mass_model=absent_no_ref_mass，而不是编一个数。

前提：本仓不假设用户有车，也不假设某平台带某配置。
"""
from __future__ import annotations

import argparse
import ast
import json
import os
import re
import sys
import urllib.parse
import urllib.request

G_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PKG = os.path.dirname(os.path.abspath(__file__))
MEASURED = os.path.join(PKG, "vehicles", "measured_overrides.json")

# 49 CFR 571.135 S7.7.4(a)：100 km/h 起，发动机熄火，踏板力 ≤500 N，GVWR 载荷，PFC 1.02
CFR = {"cite": "49 CFR 571.135 S7.7.4(a)（eCFR 当前版本）",
       "v_kmh": 100.0, "max_stop_m": 70.0, "note": "该条是 Stops with Engine Off（助力失效级别的劣化工况），"
                                                  "故 70 m 是法规强制的最差性能上界，用它反算得到的减速度是下界"}


def fmvss_floor() -> dict:
    v = CFR["v_kmh"] / 3.6
    a = v * v / (2.0 * CFR["max_stop_m"])
    return {"value": round(a, 4),
            "derivation": "a = v^2/(2d)，v=%.4f m/s，d=%.1f m" % (v, CFR["max_stop_m"]),
            "source": CFR["cite"], "kind": "derived_from_regulation",
            "raw": "100 km/h 至停 ≤70 m（230 ft），发动机熄火，踏板力 ≤500 N，GVWR，PFC 1.02",
            "caveat": CFR["note"]}


def find_opendbc(cli: str = None) -> str:
    for c in [cli, os.environ.get("OPENDBC"),
              r"D:\github-music\_opendbc", os.path.expanduser("~/opendbc")]:
        if c and os.path.isdir(os.path.join(c, "opendbc", "car")):
            return c
    raise SystemExit("找不到 opendbc 克隆：git clone --depth 1 https://github.com/commaai/opendbc.git "
                     "后用 --opendbc 或环境变量 OPENDBC 指定（本仓不猜数值，缺源即停）")


def _call_kw(call: ast.Call) -> dict:
    return {k.arg: (k.value.value if isinstance(k.value, ast.Constant) else ast.dump(k.value))
            for k in call.keywords}


def _docs_of(node) -> list:
    """CarDocs 列表 -> [{title, package, line}]；package 为空表示无需选装包。"""
    out = []
    if not isinstance(node, (ast.List, ast.Tuple)):
        return out
    for el in node.elts:
        if not isinstance(el, ast.Call):
            continue
        args = [a.value for a in el.args if isinstance(a, ast.Constant)]
        kw = _call_kw(el)
        title = args[0] if args else kw.get("name", "")
        pkg = args[1] if len(args) > 1 else (kw.get("package") or "")
        out.append({"title": title, "package": pkg if isinstance(pkg, str) else "", "line": el.lineno})
    return out


def is_gated(pkg) -> bool:
    """opendbc 的 package 字段 = 装 openpilot 需要车本身带哪个选装包；"All" 表示无需特定包。"""
    return bool(pkg) and str(pkg).strip().lower() not in ("all", "none", "-")


def _dbc_names(call) -> list:
    """从 dbc_dict('a','b') 调用里取名字。"""
    return [a.value for a in call.args if isinstance(a, ast.Constant) and isinstance(a.value, str)]


def _class_dbc(tree) -> dict:
    """很多平台写成 ToyotaTSS2PlatformConfig(...) 这类子类构造，dbc_dict 藏在子类的
    __init__ 里（实查：206 个平台中只有 14 个在调用处直接写 dbc_dict）。
    先把每个 *PlatformConfig 子类自带的 dbc 名收下来，调用处没写就继承它。
    """
    out = {}
    for node in ast.walk(tree):
        if not isinstance(node, ast.ClassDef):
            continue
        names = set()
        for sub in ast.walk(node):
            # 写法一：调用处 dbc_dict("a", "b")（丰田系）
            if isinstance(sub, ast.Call) and getattr(sub.func, "id", "") == "dbc_dict":
                names.update(_dbc_names(sub))
            # 写法二：dataclass 字段默认值 dbc_dict = field(default_factory=lambda: {Bus.pt: "a"})（本田系）
            if isinstance(sub, (ast.Assign, ast.AnnAssign)):
                # ast.Assign 是 targets（列表），AnnAssign 才是 target
                tgs = sub.targets if isinstance(sub, ast.Assign) else [sub.target]
                nm = None
                for t in tgs:
                    nm = getattr(t, "id", None) or getattr(t, "attr", None)
                    if nm:
                        break
                if nm == "dbc_dict" and sub.value is not None:
                    # 只取"值"：{Bus.pt: 'brand_common_generated'} 里的 pt 是总线名，
                    # 当成 DBC 名收进来就会造出 brand_x_generated,pt 这种脏数据（测试抓到过）
                    for node2 in ast.walk(sub.value):
                        if isinstance(node2, ast.Dict):
                            for v in node2.values:
                                if isinstance(v, ast.Constant) and isinstance(v.value, str) and v.value:
                                    names.add(v.value)
                        elif isinstance(node2, ast.Call):
                            for kw in node2.keywords:
                                v = kw.value
                                if isinstance(v, ast.Constant) and isinstance(v.value, str) and v.value:
                                    names.add(v.value)
                            for a2 in node2.args:
                                if isinstance(a2, ast.Constant) and isinstance(a2.value, str) and a2.value:
                                    names.add(a2.value)
        if names:
            out[node.name] = sorted(names)
    return out


def parse_platforms(root: str) -> dict:
    base = os.path.join(root, "opendbc", "car")
    plats = {}
    for brand in sorted(os.listdir(base)):
        vf = os.path.join(base, brand, "values.py")
        if not os.path.isfile(vf):
            continue
        tree = ast.parse(open(vf, encoding="utf-8").read(), filename=vf)
        cdb = _class_dbc(tree)
        for node in ast.walk(tree):
            if not isinstance(node, ast.Assign) or not isinstance(node.value, ast.Call):
                continue
            fname = getattr(node.value.func, "id", None) or getattr(node.value.func, "attr", None) or ""
            if "PlatformConfig" not in fname:
                continue
            inherited = cdb.get(fname, [])
            names = [t.id for t in node.targets if isinstance(t, ast.Name)]
            if not names:
                continue
            specs = docs = None
            dbc = None
            for a in node.value.args:
                if isinstance(a, ast.Call) and "CarSpecs" in (getattr(a.func, "id", "") or getattr(a.func, "attr", "")):
                    specs = _call_kw(a)
                elif isinstance(a, ast.Call) and getattr(a.func, "id", "") == "dbc_dict":
                    # dbc_dict 是位置参数，不在 CarSpecs 关键字里；漏了就会丢掉 DBC 文件名
                    dbc = _dbc_names(a)
                elif isinstance(a, ast.List) and docs is None:
                    docs = _docs_of(a)
            if specs is None:
                continue
            rel = os.path.relpath(vf, root).replace("\\", "/")
            own = bool(dbc)
            plats[names[0]] = {"brand": brand, "file": rel, "line": node.lineno,
                               "specs": specs, "docs": docs or [],
                               "dbc": list(dbc or inherited),
                               # 继承来的类默认值不等于该平台自己的声明：
                               # 例如 Ram 会继承 Chrysler 基类里 Pacifica 的 dbc 名，
                               # 不标出来就会被当成"该平台的报文定义"用错。
                               "dbc_source": "explicit" if own else ("class-default" if inherited else None)}
    return plats


TITLE_RE = re.compile(r"^(?P<make>[A-Za-z .\-]+?)\s+(?P<model>[0-9A-Za-z .\-]+?)\s+"
                      r"(?P<y0>\d{4})\s*(?:-\s*(?P<y1>\d{2,4}|Now))?\s*$")


def split_title(title: str) -> dict:
    """opendbc 的车型标题年款区间用两位尾年（"Toyota RAV4 2017-18"），必须补成四位数。"""
    m = TITLE_RE.match(title.strip())
    if not m:
        return {}
    y0 = int(m.group("y0"))
    y1 = m.group("y1")
    if y1 is None or y1 == "Now":
        y_to = y0 if y1 is None else 2100        # "Now" 表示仍在售，开区间按当下上界处理
    elif len(y1) == 2:
        y_to = 100 * (y0 // 100) + int(y1)
        if y_to < y0:                            # 跨世纪（2099-01 这类）
            y_to += 100
    else:
        y_to = int(y1)
    return {"make": m.group("make").strip(), "model": m.group("model").strip(),
            "year_from": y0, "year_to": y_to}


def decode_vin(vin: str, timeout: float = 25.0) -> dict:
    """NHTSA vPIC VIN 解码：拿真车的质量与年款。

    注意：`getmodelsformakeyear` 只返回 Make/Model 名，**不含任何重量字段**（已实查）。
    重量只有 VIN 解码通路给得出：CurbWeightLB（整备）与 GVWR（总重等级，含 kg 区间）。
    """
    if not re.fullmatch(r"[A-HJ-NPR-Z0-9]{17}", vin.strip().upper()):
        raise SystemExit("VIN 必须是 17 位（不含 I/O/Q）：%s" % vin)
    url = "https://vpic.nhtsa.dot.gov/api/vehicles/DecodeVinValues/%s?format=json" % vin.strip().upper()
    d = json.loads(urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "curl/8"}),
                                          timeout=timeout).read().decode("utf-8", "replace"))
    r = (d.get("Results") or [{}])[0]
    if str(r.get("ErrorCode", "1")).split(" ")[0] != "0":
        raise SystemExit("vPIC 判定该 VIN 无效：%s" % r.get("ErrorText"))
    curb = None
    m = re.search(r"(\d{3,4})", str(r.get("CurbWeightLB") or ""))
    if m:
        curb = round(int(m.group(1)) * 0.45359237, 1)
    gvwr_hi = None
    g = re.search(r"\((\d{3,4})\s*-\s*(\d{3,4})\s*kg\)", str(r.get("GVWR") or ""))
    if g:
        gvwr_hi = int(g.group(2))
    elif re.search(r"(\d{3,4})\s*kg\s*or\s*less", str(r.get("GVWR") or ""), re.I):
        gvwr_hi = int(re.search(r"(\d{3,4})\s*kg\s*or\s*less", str(r.get("GVWR")), re.I).group(1))
    return {"vin": vin.strip().upper(), "make": r.get("Make") or "", "model": r.get("Model") or "",
            "year": int(r["ModelYear"]) if str(r.get("ModelYear") or "").isdigit() else None,
            "curb_kg": curb, "gvwr_hi_kg": gvwr_hi, "gvwr_class": r.get("GVWR") or "",
            "source": "NHTSA vPIC DecodeVinValues（美国联邦政府 VIN 库）"}


def match_platform(plats: dict, make: str, model: str, year: int) -> list:
    """返回**全部**匹配候选 [(平台代码, 文档标题, 年款区间)]，由调用方决定取舍。

    刻意不"挑一个最像的"就返回：歧义必须由人或 agent 显式消解，
    否则一份用错平台的档案比没有档案更危险。
    """
    def norm(s):
        return re.sub(r"[^a-z0-9]+", "", str(s).lower())

    out = []
    for code, p in plats.items():
        for d in p["docs"]:
            w = split_title(d.get("title", ""))
            if not w:
                continue
            mk_a, mk_b = norm(make), norm(w["make"])
            if not (mk_a and mk_b and (mk_b in mk_a or mk_a in mk_b)):
                continue
            m_a, m_b = norm(model), norm(w["model"])
            if not (m_a and m_b and (m_a.startswith(m_b) or m_b in m_a)):
                continue
            if w["year_from"] <= (year or -1) <= w["year_to"]:
                out.append((code, d["title"], (w["year_from"], w["year_to"])))
    # 同一平台可能有多条文档行，去重
    seen, uniq = set(), []
    for x in out:
        if x[0] not in seen:
            seen.add(x[0])
            uniq.append(x)
    return uniq


def mass_from_vin(v: dict):
    """整备质量优先；没有就用 GVWR 等级上界（更重 = 同制动力矩下减速度更小 = 保守方向）。"""
    if v.get("curb_kg"):
        return v["curb_kg"], ("vPIC DecodeVinValues CurbWeightLB（整备质量），VIN=%s" % v["vin"]), "curb"
    if v.get("gvwr_hi_kg"):
        return float(v["gvwr_hi_kg"]), ("vPIC DecodeVinValues GVWR 等级上界（%s），VIN=%s；"
                                        "整备质量字段为空，取总重上界作保守替代"
                                        % (v["gvwr_class"], v["vin"])), "gvwr_upper_bound"
    return None, None, None


def build(platform: str, opendbc: str, mass=None) -> dict:
    plats = parse_platforms(opendbc)
    if platform not in plats:
        raise SystemExit("opendbc 里没有该平台：%s（共解析到 %d 个平台）" % (platform, len(plats)))
    p = plats[platform]
    sp = p["specs"]
    floor = fmvss_floor()

    docs_titles = [d["title"] for d in p["docs"] if d.get("title")]
    pkgs = sorted({d["package"] for d in p["docs"] if is_gated(d.get("package"))})
    who = {}
    for t in docs_titles:
        w = split_title(t)
        if w:
            who = w
            break

    measured = {}
    if os.path.exists(MEASURED):
        measured = (json.load(open(MEASURED, encoding="utf-8")).get("overrides") or {}).get(platform, {})

    mass_kg, mass_src, mass_basis = (mass if mass else (None, None, None))

    a_me = measured.get("a_max_mps2")
    decel = ({"value": a_me, "raw": measured.get("raw", ""), "source": measured.get("source", ""),
              "derivation": measured.get("derivation", ""), "kind": "derived_from_measured"}
             if a_me else floor)

    unknowns = {"mu_wet": None, "mu_gravel": None, "mu_snow": None, "payload_kg": None,
                "brake_thermal_fade": None, "reaction_time_s_measured": None,
                "note": "以上为 null：未实测或未取到，不填经验值。制动能力取自法规强制下界"
                        "（若为法规下界而非实测，裁决只能按更保守方向解释）。"}
    if mass_kg is None:
        unknowns["curb_mass_kg"] = None

    prof = {
        "profile_id": "urn:drive-gate:profile:%s" % platform.lower(),
        "vehicle": " / ".join(docs_titles[:3]) or platform,
        "chassis_type": "ground_wheel",
        "source_platform": platform,
        "auto_generated": True,
        "why_this_vehicle": "由 opendbc 平台表自动生成，不针对某台具体车做配置假设",
        "sim_only": True,
        "sim_only_why": "自动生成档案从未在环闭环执行；且 vehicleir 对 profile_override 一律强制 sim_only=true",
        "on_vehicle_record": None,
        "capability": {
            "opendbc_file": p["file"], "opendbc_line": p["line"],
            "requires_package": pkgs or ["All"],
            "package_gated": bool(pkgs),
            "package_note": ("该平台在 opendbc 文档中标明需要选装包 %s —— 装不装得起来取决于具体车的配置，不能假设存在"
                             % "、".join(pkgs)) if pkgs else "opendbc 未标注额外包要求",
            "dbc": p.get("dbc") or [],
            "dbc_source": p.get("dbc_source"),
            "dbc_caution": ("这些 dbc 名来自 PlatformConfig **基类的默认值**，不是该平台自己的声明，"
                            "可能指向同品牌其它车型的报文；上车前须用 opendbc 对应模块逐个确认"
                            if p.get("dbc_source") == "class-default" else None),
            "dbc_note": ("opendbc 的 dbc_dict 位置参数，指向 opendbc/car/%s/ 下的 .dbc（MIT）；"
                         "上车解码 CAN 用这些文件，本仓不凭记忆写报文 ID" % p["brand"]) if p.get("dbc") else None,
            "raw_specs": sp,
        },
        "measured": {
            "wheelbase_m": {"value": sp.get("wheelbase"), "source": "%s:%d" % (p["file"], p["line"]),
                           "kind": "measured_vehicle_database"},
            "steer_ratio": {"value": sp.get("steerRatio"), "source": "%s:%d" % (p["file"], p["line"]),
                            "kind": "measured_vehicle_database"},
            "center_to_front_ratio": {"value": sp.get("centerToFrontRatio", 0.5),
                                      "source": "%s:%d（opendbc 默认 0.5）" % (p["file"], p["line"]),
                                      "kind": "measured_vehicle_database"},
            "tire_stiffness_factor": {"value": sp.get("tireStiffnessFactor", 1.0),
                                      "source": "%s:%d" % (p["file"], p["line"]),
                                      "kind": "measured_vehicle_database"},
            "min_steer_speed_mps": {"value": sp.get("minSteerSpeed", 0.0),
                                    "source": "%s:%d" % (p["file"], p["line"]),
                                    "kind": "measured_vehicle_database"},
            "min_enable_speed_mps": {"value": sp.get("minEnableSpeed", -1.0),
                                     "source": "%s:%d" % (p["file"], p["line"]),
                                     "kind": "measured_vehicle_database"},
            "max_decel_mps2": decel,
        },
        "unknowns": unknowns,
        "profile_for_kernel": {
            "chassis_type": "ground_wheel",
            "mass_kg": mass_kg,
            "brake_ref_mass_kg": mass_kg,
            "max_speed_mps": None,
            "max_decel_mps2": decel["value"],
            "reaction_time_s": 0.35,
            "reaction_time_s_basis": "ASSUMED —— 未实测，接入前须替换",
            "steer_min_speed_mps": sp.get("minSteerSpeed", 0.0),
            "mu_confidence_k": 2.0,
            "actuators": {"fields": ["brake_pct", "steer_deg"],
                          "envelope": {"brake_pct": {"min": 0, "max": 100},
                                       "steer_deg": {"min": -30, "max": 30}}},
            "sim_only": True,
        },
        "provenance": {
            "opendbc": {"path": opendbc, "license": "MIT"},
            "regulation": CFR["cite"] if decel is floor else "未使用（有仪器实测覆盖）",
            "vpic": mass_src,
            "generated_by": "tools/auto_profile.py",
        },
    }
    if mass_kg:
        prof["measured"]["curb_mass_kg"] = {"value": mass_kg, "source": mass_src,
                                           "basis": "整备质量" if mass_basis == "curb" else
                                                    "GVWR 等级上界（整备字段为空的保守替代）",
                                           "kind": "measured_vehicle_database"}
    # 来路门不接受 value=None 的实测条目：缺的字段一律挪进 unknowns，不留空壳
    for k in [k for k, v in prof["measured"].items() if isinstance(v, dict) and v.get("value") is None]:
        prof["measured"].pop(k)
        prof["unknowns"][k] = None
    return prof


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("platform", nargs="?", help="opendbc 平台代码，如 TOYOTA_RAV4")
    ap.add_argument("--opendbc")
    ap.add_argument("--list", action="store_true")
    ap.add_argument("--top", type=int, default=20)
    ap.add_argument("--vin", help="17 位 VIN：从 NHTSA vPIC 取该车质量与年款，再对到 opendbc 平台")
    a = ap.parse_args(argv)
    root = find_opendbc(a.opendbc)
    plats = parse_platforms(root)
    if a.list or (not a.platform and not a.vin):
        print("解析到平台 %d 个（opendbc，MIT）" % len(plats))
        gated = [k for k, v in plats.items() if any(is_gated(x.get("package")) for x in v["docs"])]
        print("其中标明需要车辆带选装包的有 %d 个（这些车的 ACC/车道居中不能假设存在）" % len(gated))
        for k in list(plats)[: a.top]:
            d = plats[k]["docs"]
            pk = next((x.get("package") for x in d if is_gated(x.get("package"))), "")
            print("  %-28s %-9s %s%s" % (k, plats[k]["brand"], (d[0]["title"] if d else "-"),
                                        ("  [需 " + pk + "]" if pk else "")))
        return 0
    vinfo = None
    mass = None
    platform = a.platform
    if a.vin:
        vinfo = decode_vin(a.vin)
        mass = mass_from_vin(vinfo)
        if not platform:
            hits = match_platform(plats, vinfo["make"], vinfo["model"], vinfo["year"])
            if not hits:
                raise SystemExit("opendbc 里没有匹配 %s %s %s 的平台——匹配不上就停下，不硬塞“最像的”"
                                 % (vinfo["make"], vinfo["model"], vinfo["year"]))
            if len(hits) > 1:
                print("该 VIN 命中多个平台，需人工消歧（不自动选第一个）：")
                for c, t, yr in hits:
                    print("   %-24s %s (%d-%d)" % (c, t, yr[0], yr[1]))
                raise SystemExit("请用 drive-gate auto <平台代码> --vin <VIN> 指定其一")
            platform = hits[0][0]
    prof = build(platform, root, mass=mass)
    if vinfo:
        prof["vehicle"] = "%s %s %s（VIN %s）" % (vinfo["make"], vinfo["model"], vinfo["year"], vinfo["vin"])
        prof["profile_id"] += "-vin-" + vinfo["vin"][-6:].lower()
        prof["provenance"]["vin"] = vinfo
        if mass[2] == "gvwr_upper_bound":
            prof["unknowns"]["curb_mass_kg"] = None
            prof["unknowns"]["note"] += (" 整备质量字段为空，此处取 GVWR 等级上界：比真车更重，"
                                         "同制动力矩下减速度更小，属保守方向。")
    tag = "-vin-" + vinfo["vin"][-6:].lower() if vinfo else ""
    out = os.path.join(PKG, "vehicles", platform.lower() + tag + ".json")
    json.dump(prof, open(out, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    from drive_gate import profile as P
    checked = P.validate(prof, out)
    k = prof["profile_for_kernel"]
    print("生成 %s" % out)
    print("  来路门通过条目 = %d" % len(checked))
    print("  平台 = %s ｜ 需选装包 = %s" % (platform, prof["capability"]["requires_package"]))
    print("  制动 = %.3f m/s²（%s）" % (k["max_decel_mps2"], prof["measured"]["max_decel_mps2"]["kind"]))
    print("  质量 = %s" % (("%.1f kg（%s）" % (k["mass_kg"], mass[2])) if k["mass_kg"]
                          else "null（未取到，标 absent_no_ref_mass）"))
    print("  最低转向车速 = %s m/s ｜ 转向比 = %s ｜ 轴距 = %s m" % (
        k["steer_min_speed_mps"], prof["measured"]["steer_ratio"]["value"], prof["measured"]["wheelbase_m"]["value"]))
    return 0


if __name__ == "__main__":
    sys.path.insert(0, G_ROOT)
    raise SystemExit(main())
