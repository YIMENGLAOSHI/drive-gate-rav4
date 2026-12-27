# -*- coding: utf-8 -*-
"""知识先验通道：把 LLM/文献的路面知识变成**带标签的保守区间**，而不是一个自信的假数。

三条铁律（都有测试锁住）：
  1. **先验只能更保守**：band 上界不得超过档案干燥实测 μ——想更激进，去实测，别调先验。
  2. **先验不得被引用为实测**：kind 恒为 heuristic_prior，档案的 measured 区拒绝收编；
     回执里 mu_provenance 永远写明"召回、未实测"。
  3. **实测到位自动升级**：档案一旦有了该表面的实测值，先验立即失效，
     解析返回实测值并把先验标记 upgraded（登记簿保留，供审计追溯）。

解析顺序（shadow 逐帧调用 resolve）：
  帧内 μ → 档案该表面实测值 → 先验 band 下界 → **PriorError 拒绝裁决**。
  最后一步是纪律：没实测也没先验的路面，宁可拒也不拿干燥值冒充。
"""
from __future__ import annotations

import json
import os

from . import profile as PF

KIND = "heuristic_prior"
SURFACE_FIELD = {"wet": "mu_wet", "gravel": "mu_gravel", "snow": "mu_snow",
                 "mud": "mu_mud", "ice": "mu_ice", "gravel_loose": "mu_gravel_loose"}


class PriorError(RuntimeError):
    pass


def default_path() -> str:
    return os.path.join(PF.VEHICLES_DIR, "priors.json")


def _dry_mu(prof) -> float:
    m = (prof.get("measured") or {}).get("mu_long_dry") or {}
    v = m.get("value")
    if v is None:
        raise PriorError("档案缺少干燥 μ 实测值，先验的保守性无法校验")
    return float(v)


def validate_entry(e: dict, dry_mu: float = None) -> list:
    """校验一条先验。返回错误列表（空 = 通过）。"""
    errs = []
    if e.get("kind") != KIND:
        errs.append("先验的 kind 必须是 %s，收到 %r——先验不得伪装成实测"
                    % (KIND, e.get("kind")))
    f = e.get("field")
    if f not in SURFACE_FIELD.values():
        errs.append("field 必须是路面附着字段之一：%s" % sorted(SURFACE_FIELD.values()))
    band = e.get("band")
    if not (isinstance(band, (list, tuple)) and len(band) == 2):
        errs.append("band 必须是 [下界, 上界] 两个数")
        return errs
    lo, hi = float(band[0]), float(band[1])
    if not (0.0 < lo <= hi <= 1.0):
        errs.append("band 必须满足 0 < 下界 ≤ 上界 ≤ 1，收到 %s" % (band,))
    if not isinstance(e.get("provenance"), str) or len(e["provenance"]) < 8:
        errs.append("provenance 必须写清知识来源（如：通用工程文献的 LLM 召回，未实测）")
    if not isinstance(e.get("profile_id"), str) or not e.get("profile_id"):
        errs.append("profile_id 缺失（先验绑定档案）")
    # 铁律 1：先验只能更保守——上界不得超过干燥实测 μ
    if dry_mu is not None and hi > dry_mu + 1e-9:
        errs.append("先验只能更保守：band 上界 %.3f > 档案干燥实测 μ %.3f。想更激进请去实测，别调先验"
                    % (hi, dry_mu))
    return errs


def load_registry(path: str = None, prof: dict = None) -> list:
    """读先验登记簿。坏条目直接抛错——静默跳过会让坏先验溜进裁决。"""
    path = path or default_path()
    if not os.path.exists(path):
        return []
    reg = json.load(open(path, encoding="utf-8"))
    pid = prof.get("profile_id") if prof else None
    dry = _dry_mu(prof) if prof else None
    out = []
    for e in reg.get("priors") or []:
        # 保守性校验只对绑定本档案（或 any）的条目做——别的档案干燥值不同
        if pid and e.get("profile_id") in (pid, "any"):
            errs = validate_entry(e, dry)
        else:
            errs = validate_entry(e)
        if errs:
            raise PriorError("先验登记簿有条目不合法（field=%s）：%s" % (e.get("field"), "; ".join(errs)))
        if e.get("status") == "upgraded":
            continue                                   # 已被实测升级的先验不再生效
        out.append(e)
    return out


def register(path: str, entry: dict, prof: dict, replace_field_surface: bool = True) -> dict:
    """登记一条新先验（LLM/人工均可）。同档案同 field 只保留最新。"""
    dry = _dry_mu(prof)
    entry = dict(entry)
    entry["_profile_context"] = prof.get("profile_id")
    errs = validate_entry(entry, dry)
    if errs:
        raise PriorError("; ".join(errs))
    reg = {"priors": []}
    if os.path.exists(path):
        reg = json.load(open(path, encoding="utf-8"))
    kept = []
    for e in reg.get("priors") or []:
        same = (e.get("field") == entry["field"] and
                e.get("profile_id") in (entry["profile_id"], "any"))
        if same and not e.get("status") == "upgraded":
            continue                                   # 同字段旧先验被新先验取代（旧的留在历史里？——登记簿只存最新，升级历史在回执链）
        kept.append(e)
    kept.append(entry)
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    json.dump({"priors": kept}, open(path, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    return entry


def resolve(prof: dict, surface: str = None, frame_mu=None, registry: list = None) -> dict:
    """决定这一帧用哪个 μ，并给出出处标注。"""
    pid = prof.get("profile_id")
    if frame_mu is not None:
        return {"mu_used": float(frame_mu), "provenance": "frame", "status": None, "field": None}
    if surface is None:
        dry = _dry_mu(prof)
        return {"mu_used": dry, "provenance": "derived_from_measured", "status": None, "field": None}
    field = SURFACE_FIELD.get(surface)
    if field is None:
        raise PriorError("未知路面类型 %r（可用：%s）" % (surface, sorted(SURFACE_FIELD)))

    # 1) 档案已有该表面实测 → 先验自动升级失效，用实测
    m = (prof.get("measured") or {}).get(field)
    if m and m.get("value") is not None:
        return {"mu_used": float(m["value"]), "provenance": str(m.get("kind")),
                "status": "upgraded", "field": field,
                "upgraded_by": {"source": m.get("source"), "raw": m.get("raw")}}

    # 2) 先验：用 band 下界（更保守的一端）
    for e in registry or []:
        if e.get("field") == field and e.get("profile_id") in (pid, "any"):
            return {"mu_used": float(e["band"][0]), "provenance": "%s:%s" % (KIND, surface),
                    "status": "applied", "field": field, "band": list(e["band"]),
                    "prior_provenance": e.get("provenance")}

    # 3) 拒绝：未实测且无先验，不拿干燥值冒充
    raise PriorError("路面 %r 未实测且无知识先验——拒绝在该路面出裁决；"
                     "请仪器实测，或用 drive-gate prior add 登记带标签的先验区间" % surface)


def sync_upgrades(path: str, prof: dict) -> list:
    """把"已被实测升级"的先验持久化标记（登记簿保留条目，供审计追溯）。"""
    path = path or default_path()
    if not os.path.exists(path):
        return []
    reg = json.load(open(path, encoding="utf-8"))
    changed = []
    for e in reg.get("priors") or []:
        if e.get("status") == "upgraded" or e.get("profile_id") not in (prof.get("profile_id"), "any"):
            continue
        m = (prof.get("measured") or {}).get(e.get("field"))
        if m and m.get("value") is not None:
            e["status"] = "upgraded"
            e["upgraded_by"] = {"kind": m.get("kind"), "source": m.get("source"), "value": m.get("value")}
            changed.append({"field": e["field"], "upgraded_by": m.get("kind")})
    if changed:
        json.dump(reg, open(path, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    return changed
