# -*- coding: utf-8 -*-
"""F1 车型适配 agent：给 VIN 或平台代码，自动跑完适配流程，产档案 + 缺项清单。

为什么这个环节适合 agent 而不是人：它**不在实时链路上**（分钟级、离线、一次性），
但需要串联多个来源（vPIC → opendbc 平台 → DBC 文件 → 法规参数 → 实测覆盖），
并且每一步都要留下"我用什么输入、调了什么工具、得出什么、还缺什么"的证据。

三条设计约束：
  1. **不许猜**。平台歧义就停下来要求消歧；字段拿不到就写进 gaps，不填经验值。
  2. **每一步可复核**。步骤链带指纹，改动某步记录会被发现（与影子回执同一套纪律）。
  3. **输出必须过既有的门**。生成的档案仍要走 profile.validate——来路门在这里不放行，
     agent 就不能绕过它产出"看起来能用"的档案。
"""
from __future__ import annotations

import hashlib
import json
import os
import time
from datetime import datetime, timezone

from . import auto_profile as AP
from . import profile as PF
from . import rlog

SCHEMA_VERSION = "urn:drive-gate:onboard-report:1"

# 缺项 → 该由谁提供、怎么提供（写成结构化条目，方便直接进采购/集成邮件）
GAP_PLAYBOOK = {
    "curb_mass_kg": ("主机厂 / 车辆铭牌", "提供整备质量与 GVWR；或允许在线调用 NHTSA vPIC 解码 VIN"),
    "mu_wet": ("试验场 / 湿地测试", "湿滑路面仪器实测减速度或附着系数（含轮胎与温度条件）"),
    "mu_snow": ("试验场 / 冰雪测试", "压实雪面与冰面实测；无实测前不得给出这些路面的绝对结论"),
    "mu_gravel": ("试验场 / 砂石测试", "砂石路面实测；或明确声明该工况不支持"),
    "brake_thermal_fade": ("制动系统供应商 / 热试验", "连续制动后的热衰退曲线或温升-制动力关系"),
    "reaction_time_s_measured": ("人因测试 / 实车数据", "本车型驾驶员反应时间实测；当前档案取的是假设值"),
    "dbc_files": ("opendbc（MIT）", "拉取仓库并在目标环境运行 opendbc/dbc/generator/generator.py 生成 *_generated.dbc"),
    "requires_package": ("车辆配置单 / OEM 接口", "确认这台车实际带哪个智驾选装包，不能按车型默认假设"),
    "on_vehicle_record": ("集成方实车测试", "在环闭环记录（帧数与链头），这是摘除 sim_only 的唯一途径"),
    "tire_condition": ("轮胎规格 + 磨损/气压实测", "附着系数依赖轮胎状态，需记录规格、气压与磨损"),
}


def _fp(obj) -> str:
    return hashlib.sha256(json.dumps(obj, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()[:16]


class Trace:
    """步骤链：每步记录输入摘要、输出摘要，并串成指纹链。"""

    def __init__(self):
        self.steps = []
        self._prev = "GENESIS"

    def add(self, step, tool, inputs, outputs, ok=True, note=""):
        rec = {
            "seq": len(self.steps), "step": step, "tool": tool,
            "ts": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "input_digest": _fp(inputs), "output_digest": _fp(outputs),
            "ok": bool(ok), "note": note, "prev_fp": self._prev,
        }
        rec["fp"] = _fp({k: v for k, v in rec.items() if k != "fp"})
        self._prev = rec["fp"]
        self.steps.append(rec)
        return rec

    @property
    def chain_head(self):
        return self._prev

    def verify(self):
        """正向对照 + 断链检测：未改动时应逐条可复算，改动任意一条应被发现。"""
        prev = "GENESIS"
        for r in self.steps:
            body = {k: v for k, v in r.items() if k != "fp"}
            if body.get("prev_fp") != prev:
                return {"intact": False, "broken_at": r["seq"], "why": "链头不接续"}
            if _fp(body) != r["fp"]:
                return {"intact": False, "broken_at": r["seq"], "why": "该步内容被改动"}
            prev = r["fp"]
        return {"intact": True, "n": len(self.steps)}


def _gaps(prof: dict, dbc_found: list, dbc_missing: list, pkg: list) -> list:
    """把"缺什么"变成"谁该给什么"，并标注是否卡交付。"""
    out = []
    unk = prof.get("unknowns", {}) or {}
    k = prof.get("profile_for_kernel", {}) or {}
    dec_kind = (prof.get("measured", {}).get("max_decel_mps2") or {}).get("kind")

    checks = [
        ("curb_mass_kg", k.get("mass_kg") is None, True,
         "质量缺失时制动-质量耦合只能按缺省处理"),
        ("mu_wet", unk.get("mu_wet") is None, True, "湿滑路面结论不可给出"),
        ("mu_snow", unk.get("mu_snow") is None, False, "冰雪路面按不支持处理"),
        ("mu_gravel", unk.get("mu_gravel") is None, False, "砂石路面按不支持处理"),
        ("brake_thermal_fade", unk.get("brake_thermal_fade") is None, False, "连续制动工况不做声明"),
        ("reaction_time_s_measured", unk.get("reaction_time_s_measured") is None, True,
         "档案里的反应时间目前是假设值，影响停车距离绝对值"),
        ("tire_condition", True, False, "附着与轮胎状态相关，建议随车记录气压与磨损"),
    ]
    for field, missing, blocks, why in checks:
        if not missing:
            continue
        who, how = GAP_PLAYBOOK[field]
        out.append({"field": field, "blocks_release": blocks, "why": why,
                    "who_provides": who, "how": how})

    if dbc_missing:
        out.append({"field": "dbc_files", "blocks_release": not dbc_found,
                    "why": "缺报文定义则无法解码该车 CAN，只能停在参数层",
                    "who_provides": GAP_PLAYBOOK["dbc_files"][0],
                    "how": GAP_PLAYBOOK["dbc_files"][1], "detail": dbc_missing})
    if pkg:
        out.append({"field": "requires_package", "blocks_release": True,
                    "why": "该车需要选装包，装了才能谈辅助功能可用性",
                    "who_provides": GAP_PLAYBOOK["requires_package"][0],
                    "how": GAP_PLAYBOOK["requires_package"][1], "detail": pkg})
    if dec_kind == "derived_from_regulation":
        out.append({"field": "a_max_measured", "blocks_release": False,
                    "why": "制动能力当前用的是法规强制下界，比真车保守；有实测可替换",
                    "who_provides": "第三方仪器实测或场地测试",
                    "how": "提供 60-0 / 100-0 实测距离，由本工具反算并交叉验证"})
    # sim_only 的摘除条件永远列为待办——这是交付门槛，不是可选项
    out.append({"field": "on_vehicle_record", "blocks_release": True,
                "why": "闭环执行记录未建立，sim_only 不可摘除",
                "who_provides": GAP_PLAYBOOK["on_vehicle_record"][0],
                "how": GAP_PLAYBOOK["on_vehicle_record"][1]})
    return out


def run(vin: str = None, platform: str = None, opendbc: str = None, net: bool = True,
        out_dir: str = None) -> dict:
    """跑完整适配流程。返回结构化报告（含档案、缺项、步骤链）。"""
    tr = Trace()
    t0 = time.time()
    report = {"schema": SCHEMA_VERSION, "started_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
              "inputs": {"vin": bool(vin), "platform": platform}}

    if not opendbc:
        raise RuntimeError("需要 opendbc 仓库路径（--opendbc 或环境变量 OPENDBC）：参数不能凭空生成")
    plats = AP.parse_platforms(opendbc)
    tr.add("解析 opendbc 平台表", "auto_profile.parse_platforms", {"root": opendbc},
           {"platforms": len(plats)}, note="CarSpecs / CarDocs.package / dbc_dict 均来自源码")

    # S1 身份
    vinfo = None
    if vin:
        try:
            vinfo = AP.decode_vin(vin) if net else None
        except SystemExit as e:                      # 非法 VIN / vPIC 判定无效
            tr.add("VIN 解码", "NHTSA vPIC DecodeVinValues", {"vin_tail": vin[-6:]}, {"error": str(e)}, ok=False)
            report.update(verdict="BLOCKED", blocked_reason="VIN 无效", trace=tr.steps,
                          chain=tr.verify(), chain_head=tr.chain_head,
                          elapsed_s=round(time.time() - t0, 2))
            return report
        if vinfo is None:
            tr.add("VIN 解码", "NHTSA vPIC DecodeVinValues", {"vin_tail": vin[-6:]},
                   {"skipped": "离线模式"}, ok=False, note="离线：质量与车型需另行提供")
            report.update(verdict="BLOCKED", blocked_reason="离线且无平台代码，无法确定身份",
                          trace=tr.steps, chain=tr.verify(), chain_head=tr.chain_head,
                          elapsed_s=round(time.time() - t0, 2))
            return report
        tr.add("VIN 解码", "NHTSA vPIC DecodeVinValues", {"vin_tail": vin[-6:]},
               {"make": vinfo["make"], "model": vinfo["model"], "year": vinfo["year"],
                "curb_kg": vinfo["curb_kg"], "gvwr_hi_kg": vinfo["gvwr_hi_kg"]})

    # S2 平台定位
    if platform:
        if platform not in plats:
            tr.add("平台匹配", "auto_profile.match_platform", {"platform": platform},
                   {"error": "opendbc 无此平台"}, ok=False)
            report.update(verdict="BLOCKED", blocked_reason="平台代码不在 opendbc 中",
                          trace=tr.steps, chain=tr.verify(), chain_head=tr.chain_head,
                          elapsed_s=round(time.time() - t0, 2))
            return report
        chosen = platform
        tr.add("平台匹配", "显式指定", {"platform": platform}, {"candidates": 1}, note="调用方指定，未消歧")
    else:
        hits = AP.match_platform(plats, vinfo["make"], vinfo["model"], vinfo["year"])
        tr.add("平台匹配", "auto_profile.match_platform",
               {"make": vinfo["make"], "model": vinfo["model"], "year": vinfo["year"]},
               {"candidates": len(hits), "codes": [h[0] for h in hits]})
        if not hits:
            report.update(verdict="BLOCKED",
                          blocked_reason="opendbc 未覆盖该车（品牌/车型/年款），不硬塞最像的平台",
                          trace=tr.steps, chain=tr.verify(), chain_head=tr.chain_head,
                          elapsed_s=round(time.time() - t0, 2))
            return report
        if len(hits) > 1:
            report.update(verdict="NEEDS_CHOICE",
                          candidates=[{"platform": c, "docs": t, "years": list(y)} for c, t, y in hits],
                          blocked_reason="一个 VIN 命中多个平台，需人工消歧",
                          trace=tr.steps, chain=tr.verify(), chain_head=tr.chain_head,
                          elapsed_s=round(time.time() - t0, 2))
            return report
        chosen = hits[0][0]

    p = plats[chosen]
    tr.add("读取平台细节", "opendbc values.py", {"platform": chosen},
           {"file": p["file"], "line": p["line"], "docs": len(p["docs"]), "dbc": p.get("dbc") or []})

    # S3 报文定义可用性
    names = p.get("dbc") or []
    found = [os.path.basename(x) for x in rlog.dbc_files(opendbc, names)] if names else []
    missing = [n for n in names if not any(n in f for f in found)]
    tr.add("CAN 报文定义核对", "rlog.dbc_files", {"names": names},
           {"found": found, "missing": missing}, ok=bool(found),
           note="*_generated.dbc 不在 clone 内，需运行 opendbc 的 generator.py")

    # S4 法规下界 + 实测覆盖
    floor = AP.fmvss_floor()
    tr.add("法规制动下界", "49 CFR 571.135 S7.7.4(a)", {"formula": floor["derivation"]},
           {"a_max_mps2": floor["value"]})

    mass = AP.mass_from_vin(vinfo) if vinfo else (None, None, None)
    meas_note = "无"
    if PF.MEASURED_OVERRIDES and os.path.exists(PF.MEASURED_OVERRIDES):
        ov = json.load(open(PF.MEASURED_OVERRIDES, encoding="utf-8"))
        if chosen in (ov.get("overrides") or {}):
            meas_note = "已应用平台级实测覆盖"
        else:
            meas_note = "无该平台的实测覆盖（跨代际不搬用）"
    tr.add("实测覆盖检查", "vehicles/measured_overrides.json", {"platform": chosen},
           {"result": meas_note}, note="仅当代际重叠才允许套用实测值")

    # S5 组档案（复用既有生成器，确保走同一套来路规则）
    prof = AP.build(chosen, opendbc, mass=(mass[0], mass[1], mass[2]) if mass[0] else None)
    checked = PF.validate(prof, "onboard:%s" % chosen)
    tr.add("档案装载并过来路门", "profile.validate", {"platform": chosen},
           {"checked_entries": len(checked), "unknowns": PF.unknown_fields(prof)})

    # S6 缺项
    cap = prof["capability"]
    # 只有 package_gated 为真才算缺项：opendbc 里 "All" 表示无需特定选装包
    pkg = (cap.get("requires_package") or []) if cap.get("package_gated") else []
    gaps = _gaps(prof, found, missing, pkg)
    blocking = [g["field"] for g in gaps if g.get("blocks_release")]
    verdict = "NEEDS_INPUT" if blocking else "READY_WITH_LIMITS"
    tr.add("生成缺项清单", "onboard._gaps", {"platform": chosen},
           {"gaps": len(gaps), "blocking": blocking})

    report.update({
        "platform": chosen,
        "vehicle": prof.get("vehicle"),
        "identity": None if vinfo is None else {"make": vinfo["make"], "model": vinfo["model"],
                                                "year": vinfo["year"], "vin_tail": vinfo["vin"][-6:]},
        "capability": prof["capability"],
        "profile": prof,
        "provenance": prof.get("provenance"),
        "gaps": gaps,
        "blocking_fields": blocking,
        "verdict": verdict,
        "next_actions": ["向「%s」索取：%s" % (g["who_provides"], g["field"]) for g in gaps if g.get("blocks_release")],
        "sim_only": prof.get("sim_only"),
        "trace": tr.steps,
        "chain": tr.verify(),
        "chain_head": tr.chain_head,
        "elapsed_s": round(time.time() - t0, 2),
    })
    if out_dir:
        os.makedirs(out_dir, exist_ok=True)
        tag = (vin[-6:].lower() if vin else chosen.lower())
        path = os.path.join(out_dir, "onboard-%s.json" % tag)
        json.dump(report, open(path, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
        report["report_path"] = path
    return report


def render(rep: dict) -> str:
    """把报告打成人能直接转给客户的一段话。"""
    L = []
    L.append("车型适配结果：%s ｜ 判定 %s ｜ 用时 %s 秒"
             % (rep.get("platform") or "-", rep.get("verdict"), rep.get("elapsed_s")))
    if rep.get("blocked_reason"):
        L.append("  受阻原因：" + rep["blocked_reason"])
    if rep.get("vehicle"):
        L.append("  车型：" + rep["vehicle"])
    cap = rep.get("capability") or {}
    if cap:
        L.append("  需选装包：%s ｜ 报文定义：%s"
                 % ("、".join(cap.get("requires_package") or []),
                    "、".join(cap.get("dbc") or []) or "-"))
    k = (rep.get("profile") or {}).get("profile_for_kernel", {})
    if k:
        L.append("  制动：%s m/s² ｜ 质量：%s ｜ 最低转向车速：%s m/s"
                 % (k.get("max_decel_mps2"), k.get("mass_kg") or "null", k.get("steer_min_speed_mps")))
    for g in rep.get("gaps", []):
        mark = "卡交付" if g.get("blocks_release") else "可并行"
        L.append("  [%s] %-24s ← %s ｜ %s" % (mark, g["field"], g.get("who_provides", "-"), g.get("how", "-")))
    if rep.get("chain"):
        L.append("  步骤链：%d 步，完整=%s，链头 %s"
                 % (len(rep.get("trace", [])), rep["chain"].get("intact"), rep.get("chain_head", "-")[:12]))
    return "\n".join(L)
