# -*- coding: utf-8 -*-
"""F7 归因 agent：读影子回执 → 聚类报警根因 → 自动生成回归测试用例。

它是"77 项测试越用越多"的引擎：
  输入：shadow.run 的回执（JSON 或 JSONL 均可）
  输出：① 按根因假设分组的报警簇（每簇带阈值与其"启发式"标注）
        ② 回归测试夹具（JSONL）：把报警边界帧固化成"内核必须给出同样结论"的用例，
           由 tests/test_generated_regression.py 在 CI 里永久执行
        ③ 人能读的归因报告（离线模板；配置了 LLM 端点时可加一段叙述，非执行）

两条纪律：
  - 阈值全部标注 heuristic（可调，非实测结论），谁也不许把它当测量数据引用；
  - 生成的用例只断言"内核行为与记录一致"，不引入任何新物理假设。
"""
from __future__ import annotations

import hashlib
import json
import os
import time
from datetime import datetime, timezone

from . import advisor
from . import profile as PF

SCHEMA = "urn:drive-gate:attribution:1"

# —— 可调启发式阈值（heuristic：非实测结论，仅用于归因分桶） ——
TAILGAP_S = 1.2          # 时距低于此值记"跟车过近"
LOW_MU_RATIO = 0.75      # μ 低于档案干燥值的 75% 记"附着显著偏低"
GRADE_DEG = 3.0          # 坡度绝对值阈值
STALE_WARN_MS = 100      # 时龄超过此值（仍在 150ms 预算内）记"数据偏旧"

ALARM_ACTIONS = {"stop", "evade"}


def _fp(obj) -> str:
    return hashlib.sha256(json.dumps(obj, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()[:16]


def _load_receipt(path):
    """接受三种输入：shadow.run 的整体报告（缩进 JSON）、单帧 JSONL、带来源头的 JSONL。

    踩过的坑：报告是 indent=1 多行写出的，按"第一行就是完整 JSON"解析会得到 `{`
    然后 JSONDecodeError —— 先整体解析，失败再按行。
    """
    txt = open(path, encoding="utf-8").read().strip()
    try:
        obj = json.loads(txt)
        if obj.get("frames") is not None:
            return obj
        return {"frames": [obj]}
    except json.JSONDecodeError:
        pass
    frames = []
    for line in txt.splitlines():
        if not line.strip():
            continue
        o = json.loads(line)
        if o.get("header"):
            continue                                  # JSONL 的来源头行不是帧
        frames.append(o)
    if not frames:
        raise ValueError("回执里没有可归因的帧：%s" % path)
    return {"frames": frames}


def _features(fr, prof):
    inp = fr.get("input") or {}
    v = fr.get("verdict") or {}
    speed_mps = float(inp.get("speed_kmh", 0)) / 3.6
    dist = float(inp.get("distance_m", 0))
    gap = dist / speed_mps if speed_mps > 0.5 else None
    mu = inp.get("friction_mu")
    dry = (prof.get("measured", {}).get("mu_long_dry") or {}).get("value")
    return {
        "speed_kmh": inp.get("speed_kmh"), "distance_m": dist, "time_gap_s": gap,
        "mu": mu, "grade_deg": inp.get("grade_deg"),
        "margin_m": v.get("margin_m"), "severity": v.get("severity"),
        "action": fr.get("action_kernel"), "rejected": fr.get("action_kernel") == "rejected",
        "reject_reason": fr.get("reject_reason"),
        "age_ms": v.get("snapshot_age_ms"),
        "unknowns": len(fr.get("unknown_model_fields") or []),
    }


def classify(fr, prof):
    """一帧报警的根因假设（可多命中）。全部标注 heuristic。"""
    f = _features(fr, prof)
    out = []
    if f["rejected"]:
        why = (f["reject_reason"] or "")
        kind = "AGE" if "AGE" in why else ("CLOCK" if "CLOCK" in why else "GATE")
        out.append(("数据被校验门拒绝", kind))
        return out, f
    if fr.get("action_kernel") not in ALARM_ACTIONS and not (f["margin_m"] is not None and f["margin_m"] < 0):
        return out, f
    dry = (prof.get("measured", {}).get("mu_long_dry") or {}).get("value")
    if f["time_gap_s"] is not None and f["time_gap_s"] < TAILGAP_S:
        out.append(("跟车时距过近", "%.1f s < %.1f s（heuristic）" % (f["time_gap_s"], TAILGAP_S)))
    if f["mu"] is not None and dry and f["mu"] < LOW_MU_RATIO * dry:
        out.append(("附着显著偏低", "μ=%.2f < %.2f×档案干燥值（heuristic）" % (f["mu"], LOW_MU_RATIO)))
    if f["grade_deg"] is not None and abs(f["grade_deg"]) >= GRADE_DEG:
        out.append(("显著坡道", "|%.1f°| ≥ %.1f°（heuristic）" % (abs(f["grade_deg"]), GRADE_DEG)))
    if f["age_ms"] is not None and f["age_ms"] > STALE_WARN_MS:
        out.append(("数据偏旧", "%d ms > %d ms（heuristic，仍在预算内）" % (f["age_ms"], STALE_WARN_MS)))
    if f["mu"] is None and "mu_wet" in (fr.get("unknown_model_fields") or []):
        out.append(("路面未知仍出结论", "μ 未实测，走的是干燥假设（heuristic 标记）"))
    if not out:
        out.append(("其他：余量为负但未命中已知模式", "建议人工看这一帧"))
    return out, f


def attribute(receipt_path: str, prof_path: str, emit_tests: str = None, llm: bool = False) -> dict:
    t0 = time.time()
    prof = PF.load(prof_path)
    rep = _load_receipt(receipt_path)
    frames = rep.get("frames") or []
    if not rep.get("profile_id"):
        # 直读 JSONL 时报告里没有档案身份，用调用方给的档案补上（回归夹具靠它定位内核参数）
        rep["profile_id"] = prof["profile_id"]
        rep["data_class"] = rep.get("data_class") or "unknown（JSONL 直读，未经来源头门）"
    tr = _Trace()

    tr.add("载入回执", "shadow.run 产物", {"path": os.path.basename(receipt_path)},
           {"frames": len(frames), "data_class": rep.get("data_class"), "clock": rep.get("clock")})

    clusters, reg = {}, []
    alarms = 0
    worst = None
    for fr in frames:
        hyps, f = classify(fr, prof)
        if f["action"] in ALARM_ACTIONS or (f["margin_m"] is not None and f["margin_m"] < 0) or f["rejected"]:
            alarms += 1
        for name, why in hyps:
            c = clusters.setdefault(name, {"hypothesis": name, "count": 0, "frames": [],
                                           "threshold": why, "kind": "heuristic"})
            c["count"] += 1
            c["frames"].append(fr.get("seq"))
        if (f["margin_m"] is not None and (worst is None or f["margin_m"] < worst[1]["margin_m"])):
            worst = (fr.get("seq"), f)
    tr.add("根因分桶", "attribution.classify",
           {"frames": len(frames)}, {"alarms": alarms, "clusters": sorted(clusters)})

    # 回归用例：每个簇取最差一帧 + 全局最差一帧，固化成"内核必须复现同一结论"的夹具
    picked = []
    for name, c in sorted(clusters.items()):
        if c["frames"]:
            picked.append(c["frames"][-1])
    if worst is not None and worst[0] is not None:
        picked.append(worst[0])
    seen = set()
    for seq in picked:
        fr = frames[seq]
        if fr.get("action_kernel") == "rejected" or fr.get("verdict") is None:
            continue                                   # 被拒帧没有可断言的物理结论
        key = _fp({"input": fr["input"], "profile_id": rep.get("profile_id")})
        if key in seen:
            continue
        seen.add(key)
        reg.append({
            "name": "reg-%s-%02d" % (rep.get("receipt_set", "set").replace(".", "-")[:18], seq),
            "profile_id": rep.get("profile_id"),
            "input": fr["input"],
            "expect": {"required_action_class": fr["verdict"].get("required_action_class"),
                       "margin_m": fr["verdict"].get("margin_m")},
            "source": {"receipt_fp": fr.get("fp"), "seq": seq,
                       "data_class": fr.get("data_class")},
        })
    tr.add("生成回归夹具", "attribution.emit", {"picked": picked}, {"cases": len(reg)})

    clusters_out = [clusters[k] for k in sorted(clusters, key=lambda k: -clusters[k]["count"])]
    report = {
        "schema": SCHEMA,
        "generated_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "receipt_set": rep.get("receipt_set"),
        "data_class": rep.get("data_class"),
        "profile_id": rep.get("profile_id"),
        "totals": {"frames": len(frames), "alarms": alarms,
                   "rejected": rep.get("n_rejected", sum(1 for f in frames if f.get("action_kernel") == "rejected"))},
        "clusters": clusters_out,
        "regression_cases": reg,
        "narration": None,
        "heuristic_note": "全部阈值为 heuristic（可调，非实测结论），不得作为测量数据引用",
    }

    if llm:
        prompt = ("你是车队数据归因助手。以下是某车型影子审查的报警分桶结果（JSON）。"
                  "用不超过 120 字写一段给车队运营负责人的中文说明：点出最主要根因、"
                  "其次是数据质量问题，最后一句说明这些结论均可由证据链重放复核。"
                  "不要提出任何执行指令，不要编造数字。\n" + json.dumps(
                      {"totals": report["totals"], "clusters": report["clusters"]},
                      ensure_ascii=False)[:3000])
        raw = advisor._llm(prompt, None)
        if raw:
            report["narration"] = raw[:400]
        tr.add("叙述（可选 LLM）", "advisor._llm", {"llm": bool(raw)}, {"len": len(raw or "")})
    else:
        tr.add("叙述（离线模板）", "template", {}, {"llm": False})

    report["trace"] = tr.steps
    report["chain"] = tr.verify()
    report["chain_head"] = tr.chain_head
    report["elapsed_s"] = round(time.time() - t0, 2)

    if emit_tests:
        os.makedirs(emit_tests, exist_ok=True)
        fp16 = _fp({"cases": reg})[:10]
        path = os.path.join(emit_tests, "regression-%s.jsonl" % fp16)
        existing = set()
        if os.path.exists(path):
            existing = {json.loads(l)["name"] for l in open(path, encoding="utf-8") if l.strip()}
        merged = []
        seen_names = set()
        with open(path, "a", encoding="utf-8") as fh:
            for case in reg:
                if case["name"] in existing or case["name"] in seen_names:
                    continue                                  # 重跑去重：同样的边界帧不重复入册
                fh.write(json.dumps(case, ensure_ascii=False) + "\n")
                seen_names.add(case["name"])
                merged.append(case["name"])
        report["regression_file"] = path
        report["regression_appended"] = merged
    return report


def render(rep: dict) -> str:
    L = []
    t = rep.get("totals", {})
    L.append("归因：%d 帧中报警 %d 次、被校验门拒绝 %d 帧（数据类 %s）"
             % (t.get("frames", 0), t.get("alarms", 0), t.get("rejected", 0), rep.get("data_class")))
    for c in rep.get("clusters", []):
        L.append("  [%2d 帧] %-14s %s" % (c["count"], c["hypothesis"], c["threshold"]))
    if rep.get("regression_cases"):
        L.append("  回归用例：%d 条%s" % (len(rep["regression_cases"]),
                 ("，已追加 %d 条至 %s" % (len(rep.get("regression_appended") or []),
                                          os.path.basename(rep.get("regression_file")))) if rep.get("regression_file") else "（未落盘）"))
    L.append("  步骤链：%d 步完整=%s ｜ 链头 %s"
             % (len(rep.get("trace", [])), rep.get("chain", {}).get("intact"), rep.get("chain_head", "-")[:12]))
    if rep.get("narration"):
        L.append("  模型叙述：" + rep["narration"][:160])
    return "\n".join(L)


class _Trace:
    """与 onboard.Trace 同构（复制以保持两模块互不依赖）。"""

    def __init__(self):
        self.steps = []
        self._prev = "GENESIS"

    def add(self, step, tool, inputs, outputs, ok=True, note=""):
        rec = {"seq": len(self.steps), "step": step, "tool": tool,
               "ts": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
               "input_digest": _fp(inputs), "output_digest": _fp(outputs),
               "ok": bool(ok), "note": note, "prev_fp": self._prev}
        rec["fp"] = _fp({k: v for k, v in rec.items() if k != "fp"})
        self._prev = rec["fp"]
        self.steps.append(rec)

    @property
    def chain_head(self):
        return self._prev

    def verify(self):
        prev = "GENESIS"
        for r in self.steps:
            body = {k: v for k, v in r.items() if k != "fp"}
            if body.get("prev_fp") != prev or _fp(body) != r["fp"]:
                return {"intact": False, "broken_at": r["seq"]}
            prev = r["fp"]
        return {"intact": True, "n": len(self.steps)}
