# -*- coding: utf-8 -*-
"""drive-gate 命令行：一条命令完成"生成档案 → 跑影子 → 出回执"。

    drive-gate check                       自检三道门是否真的活着
    drive-gate auto TOYOTA_RAV4_TSS2       由 opendbc 生成档案
    drive-gate auto --vin 5TD...           由 VIN 生成档案
    drive-gate segments --top 10           哪些车有真实行驶数据
    drive-gate shadow runs/day1.jsonl      逐帧裁决 + 哈希链回执
    drive-gate rlog TOYOTA_RAV4_TSS2       取一段公开真实记录，校验并解析
    drive-gate onboard <VIN|平台代码>     F1 车型适配：身份→平台→报文→法规→缺项清单
    drive-gate record --channel COM7 ...   上车只读采集
"""
from __future__ import annotations

import argparse
import json
import os
import sys

from . import __version__, profile, rlog, shadow

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
VEH = profile.VEHICLES_DIR


def _c(ok, label, extra="", kind="gate"):
    tag = "OK " if ok else ("拒绝" if kind == "gate" else "不可用")
    print("  [%s] %s%s" % (tag, label, ("  " + extra) if extra else ""))
    return bool(ok)


def cmd_check(argv) -> int:
    print("drive-gate %s —— 三道门自检（每道都必须证明它会拦东西）\n" % __version__)
    bad = 0

    print("1) 来路门：无出处的数字必须被拒")
    files = [os.path.basename(f) for f in profile.profile_files(VEH)]
    n = 0
    for f in files:
        prof = profile.load(os.path.join(VEH, f))
        n += len(profile.validate(prof, f))
    _c(n > 0, "%d 份档案共 %d 条带出处参数通过" % (len(files), n))
    fake = {"measured": {"curb_mass_kg": {"value": 1500, "kind": "measured_vehicle_spec"}},
            "profile_for_kernel": {"mass_kg": 1500, "max_decel_mps2": 8.0}, "sim_only": True}
    try:
        profile.validate(fake, "无出处夹具")
        bad += _c(False, "无 source 的数字居然通过了 → 假门")
    except profile.ProfileError as e:
        _c(True, "无 source 被拒", str(e).split(": ", 1)[-1][:60])

    print("\n2) 来源头门：不带来源头的记录必须跑不起来")
    tmp = os.path.join(os.environ.get("TMP", "/tmp"), "dg_nohdr.jsonl")
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.write('{"speed_kmh": 100, "distance_m": 30}\n')
    try:
        shadow.run(os.path.join(VEH, "rav4_2026.json"), tmp)
        bad += _c(False, "无来源头居然跑通了 → 假门")
    except shadow.InputError as e:
        _c(True, "无来源头被拒", str(e).split(": ", 1)[-1][:60])
    os.remove(tmp)

    print("\n3) 非执行门：LLM 不得携带执行字段、不得放松动作")
    from . import advisor
    leak = advisor.sanitize({"advisory_text": "刹车 80%", "requested_action": "stop",
                             "payload": {"brake_pct": 80}}, "stop")
    _c(leak["accepted"] is False and leak["leaked_execution_fields"], "执行字段被丢弃并记账",
       str(leak["leaked_execution_fields"]))
    relax = advisor.sanitize({"advisory_text": "加速通过", "requested_action": "maintain"}, "stop")
    _c(relax["accepted"] is False and relax["requested_action"] == "stop", "放松动作被拒")
    try:
        import vehicleir
        prof = profile.load(os.path.join(VEH, "rav4_2026.json"))
        v = advisor.verify_non_executive(profile.kernel_profile(prof),
                                         {"speed_kmh": 100, "distance_m": 40, "friction_mu": 0.9146,
                                          "mass_kg": prof["profile_for_kernel"]["mass_kg"]},
                                         "前方施工，建议减速", vehicleir.decide)
        _c(v["command_identical"] and v["advice_lane_payload"] == {} and v["guard_no_llm_in_fast_lane"],
           "带/不带建议的执行语义逐字相同，建议车道 payload 为空")
    except ImportError:
        _c(False, "未装 vehicle-ir，跳过证明", "pip install vehicle-ir>=0.3.0")

    print("\n4) 数据通路能力探测（不静默降级）")
    cap = rlog.probe_capnp(os.environ.get("OPENDBC", "")) \
        if os.environ.get("OPENDBC") else {"usable": False, "why": "OPENDBC 未设置"}
    _c(cap["usable"], "pycapnp 可载入 rlog schema", "" if cap["usable"] else
       "本机不可用：%s（分帧/校验通路已验证，可用 Linux runner 或换 wheel）" % (cap.get("why") or "退出码 %s" % cap.get("exit")),
       kind="probe")

    print("\n自检结束：%s" % ("全部通过" if not bad else "%d 道门失效" % bad))
    return 1 if bad else 0


def cmd_profiles(argv) -> int:
    files = [os.path.basename(f) for f in profile.profile_files(VEH)]
    print("%-26s %-8s %-9s %-8s %-7s %s" % ("档案", "sim_only", "制动m/s²", "来源", "包门控", "质量"))
    for f in files:
        p = json.load(open(os.path.join(VEH, f), encoding="utf-8"))
        k = p.get("profile_for_kernel", {})
        mm = p.get("measured", {})
        # 手工档案里制动量叫 a_max_dry_mps2，自动档案叫 max_decel_mps2 —— 两种都得认，
        # 否则实测档案会被标成"法规下界"（这个显示错误在上一版真实出现过）
        m = mm.get("max_decel_mps2") or mm.get("a_max_dry_mps2") or {}
        kind = {"derived_from_measured": "实测反算", "derived_from_regulation": "法规下界"}.get(m.get("kind"), "-")
        cap = p.get("capability", {})
        print("%-26s %-8s %-9s %-8s %-7s %s" % (
            f[:-5], p.get("sim_only"), k.get("max_decel_mps2"), kind,
            "需包" if cap.get("package_gated") else "无",
            ("%.0f kg" % k["mass_kg"]) if k.get("mass_kg") else "null"))
    return 0


def main(argv=None) -> int:
    # 0.3.1：Windows 顾客控制台默认 GBK，中文表头/√ 符会 UnicodeEncodeError 崩首碰。
    # 入口统一钉 utf-8（errors=replace 只影响不可映射的输出侧，数值与判定不动）。
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    ap = argparse.ArgumentParser(prog="drive-gate", description="有出处的物理量 + 只能说话的 LLM")
    ap.add_argument("--version", action="version", version="drive-gate " + __version__)
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("check", help="三道门自检")
    sub.add_parser("profiles", help="列出档案")
    a = sub.add_parser("auto", help="由 opendbc/VIN 生成档案")
    a.add_argument("platform", nargs="?")
    a.add_argument("--vin")
    a.add_argument("--opendbc")
    a.add_argument("--list", action="store_true")
    a.add_argument("--top", type=int, default=20)
    s = sub.add_parser("segments", help="哪些车有真实行驶数据")
    s.add_argument("--top", type=int, default=12)
    s.add_argument("--refresh", action="store_true")
    h = sub.add_parser("shadow", help="影子模式回执")
    h.add_argument("feed")
    h.add_argument("--profile", default=os.path.join(VEH, "rav4_2026.json"))
    h.add_argument("--out")
    r = sub.add_parser("rlog", help="取一段公开真实记录并解析")
    r.add_argument("entry", nargs="?", help="database.json 里的段标识，或 平台名（自动取第一段）")
    r.add_argument("--opendbc")
    pr = sub.add_parser("prior", help="知识先验通道：未实测路面的保守区间登记与升级")
    pr.add_argument("action", choices=["list", "add", "sync"])
    pr.add_argument("--surface", help="路面类型：wet/gravel/snow/mud/ice/gravel_loose")
    pr.add_argument("--band", nargs=2, type=float, metavar=("下界", "上界"))
    pr.add_argument("--source", help="知识来源说明（必填，写明是召回还是实测）")
    pr.add_argument("--profile", help="车辆档案路径（默认随包 rav4_2026）")
    pr.add_argument("--priors", help="先验登记簿路径（默认随包 vehicles/priors.json）")
    at = sub.add_parser("attribute", help="F7 归因 agent：回执 → 报警分桶 → 自动回归用例")
    at.add_argument("target", help="shadow 产物（receipt.json）或逐帧 JSONL")
    at.add_argument("--profile", help="车辆档案路径（默认随包的 rav4_2026）")
    at.add_argument("--emit-tests", metavar="DIR", help="把回归用例追加到该目录（CI 常驻执行）")
    at.add_argument("--llm", action="store_true", help="允许模型写一段叙述（环境变量 DRIVE_GATE_LLM 配置端点）")
    at.add_argument("--out", help="归因报告输出目录")
    o = sub.add_parser("onboard", help="车型适配 agent：VIN/平台 → 档案 + 缺项清单 + 步骤链")
    o.add_argument("target", help="17 位 VIN 或 opendbc 平台代码")
    o.add_argument("--opendbc", help="opendbc 仓库路径（或环境变量 OPENDBC）")
    o.add_argument("--out", help="报告输出目录")
    o.add_argument("--offline", action="store_true", help="不访问 vPIC（仅平台代码可用）")
    g = sub.add_parser("record", help="上车只读采集（需 python-can）")
    g.add_argument("args", nargs=argparse.REMAINDER)

    a = ap.parse_args(argv)
    if a.cmd == "check":
        return cmd_check([])
    if a.cmd == "profiles":
        return cmd_profiles([])
    if a.cmd == "auto":
        from . import auto_profile
        return auto_profile.main([x for x in ([a.platform] if a.platform else [])
                                  + (["--vin", a.vin] if a.vin else [])
                                  + (["--opendbc", a.opendbc] if a.opendbc else [])
                                  + (["--list"] if a.list else []) + ["--top", str(a.top)]])
    if a.cmd == "segments":
        from . import segments
        return segments.main(["--top", str(a.top)] + (["--refresh"] if a.refresh else []))
    if a.cmd == "shadow":
        out = shadow.run(a.profile, a.feed, a.out)
        print("影子模式 %s：%d 帧，链头 %s，数据类别 %s" % (
            os.path.basename(a.feed), out["n_frames"], out["chain_head"][:12], out["data_class"]))
        return 0
    if a.cmd == "rlog":
        od = a.opendbc or os.environ.get("OPENDBC")
        if not od:
            print("需要 opendbc 克隆：--opendbc 路径 或 环境变量 OPENDBC", file=sys.stderr)
            return 2
        entry = a.entry
        if entry and not entry.count("/"):
            db = json.load(open(os.path.join(ROOT, "cache", "database.json"), encoding="utf-8"))
            if entry not in db:
                print("cache/database.json 里没有平台 %s（先跑 drive-gate segments）" % entry, file=sys.stderr)
                return 2
            entry = db[entry][0]
        rep = rlog.analyze(od, entry, os.path.join(ROOT, "cache"))
        print(json.dumps(rep, ensure_ascii=False, indent=1))
        return 0
    if a.cmd == "prior":
        from . import prior
        prof = profile.load(a.profile or os.path.join(profile.VEHICLES_DIR, "rav4_2026.json"))
        pth = a.priors or prior.default_path()
        if a.action == "list":
            for e in prior.load_registry(pth, prof=prof):
                print("%-12s band=%s status=%s\n             来源：%s"
                      % (e["field"], e.get("band"), e.get("status", "applied"), e.get("provenance")))
            return 0
        if a.action == "add":
            if not (a.surface and a.band and a.source):
                print("需要 --surface --band 下界 上界 --source（来源必须写明是召回还是实测）", file=sys.stderr)
                return 2
            e = prior.register(pth, {"field": prior.SURFACE_FIELD[a.surface],
                                     "profile_id": prof["profile_id"],
                                     "band": a.band, "kind": "heuristic_prior",
                                     "provenance": a.source, "confidence": "low"}, prof)
            print("已登记先验：%s band=%s（下界将用于裁决，来源：%s）" % (e["field"], e["band"], e["provenance"]))
            return 0
        if a.action == "sync":
            up = prior.sync_upgrades(pth, prof)
            print("升级 %d 条：%s" % (len(up), up or "（无实测到位的先验）"))
            return 0

    if a.cmd == "attribute":
        from . import attribution
        prof = a.profile or os.path.join(profile.VEHICLES_DIR, "rav4_2026.json")
        rep = attribution.attribute(a.target, prof, emit_tests=a.emit_tests, llm=a.llm)
        print(attribution.render(rep))
        if a.out:
            os.makedirs(a.out, exist_ok=True)
            out = os.path.join(a.out, "attribution-%s.json" % rep["chain_head"][:10])
            json.dump(rep, open(out, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
            print("报告已写", out)
        return 0

    if a.cmd == "onboard":
        from . import onboard
        od = a.opendbc or os.environ.get("OPENDBC")
        if not od:
            print("需要 opendbc 路径：--opendbc 或环境变量 OPENDBC（参数不能凭空生成）", file=sys.stderr)
            return 2
        tgt = a.target.strip()
        import re as _re
        # VIN：17 位且不含 I/O/Q；其余一律按 opendbc 平台代码处理
        is_vin = bool(_re.fullmatch(r"[A-HJ-NPR-Z0-9]{17}", tgt.upper()))
        rep = onboard.run(vin=tgt.upper() if is_vin else None,
                          platform=None if is_vin else tgt.upper(),
                          opendbc=od, net=not a.offline, out_dir=a.out)
        print(onboard.render(rep))
        if rep.get("next_actions"):
            print("\n下一步：")
            for x in rep["next_actions"]:
                print("  - " + x)
        return 0 if rep.get("verdict") in ("READY_WITH_LIMITS", "NEEDS_INPUT") else 1

    if a.cmd == "record":
        from . import recorder
        return recorder.main(a.args)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
