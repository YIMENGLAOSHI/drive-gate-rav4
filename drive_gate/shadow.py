# -*- coding: utf-8 -*-
"""影子模式：读入真实记录，逐帧裁决并留可复算回执。**永不下发指令**。

输入必须是带来源头的记录文件（第一行 JSON：{"header":true,"source":"can|device",...}）。
没有来源头的文件一律拒绝——这是"不留实验通道"在本仓的具体落点：
不允许随手编一份 drive.jsonl 就跑出好看的数字。
"""
from __future__ import annotations

import hashlib
import json
import os
import time

try:
    import vehicleir
except ImportError:  # pragma: no cover - 环境缺包时给出可操作提示，不静默降级
    vehicleir = None

from . import profile as profile_mod
from . import prior as prior_mod

CONSERVATIVENESS = {"stop": 3, "evade": 2, "yield": 2, "slow": 2, "maintain": 1}


class InputError(RuntimeError):
    pass


def _fp(obj) -> str:
    return hashlib.sha256(json.dumps(obj, sort_keys=True, ensure_ascii=False).encode()).hexdigest()[:16]


def read_feed(path: str) -> tuple[dict, list[dict]]:
    rows = []
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if line:
                rows.append(json.loads(line))
    if not rows or not rows[0].get("header"):
        raise InputError(f"{path}: 缺少来源头（第一行须为 {{\"header\":true,\"source\":...}}）——本仓拒绝无来源的行驶记录")
    if not rows[0].get("source"):
        raise InputError(f"{path}: 来源头未写明 source")
    return rows[0], rows[1:]


def run(prof_path: str, feed_path: str, out_path: str = None, clock: str = "live",
        priors_path: str = None) -> dict:
    """逐帧裁决并产出链式回执。

    clock="live"（默认）：不传 now_ms，由内核自己取当前时间，时龄≈0——这是回放
      历史记录时的正确语义（否则一条昨天的记录会因为"太旧"被整批拒绝）。
    clock="recorded"：用记录里的 ts_ms 作为时间基准，时龄真实参与判定；只有在
      边采边算（实时影子）时才该用它，否则陈旧帧会被 AGE1/AGE2 拒绝——那是
      我们想要的行为，不是 bug。
    """
    if vehicleir is None:
        raise RuntimeError("需要 pip install vehicle-ir>=0.3.0")
    prof = profile_mod.load(prof_path)
    kern = profile_mod.kernel_profile(prof)
    header, frames = read_feed(feed_path)

    # 防止把演示回执当成车上跑出来的东西
    data_class = "vehicle" if header["source"] in ("can", "device") else "fixture"

    registry = prior_mod.load_registry(priors_path, prof=prof)
    priors_applied, priors_upgraded = [], []

    prev = "GENESIS"
    receipts = []
    for i, fr in enumerate(frames):
        # μ 解析顺序：帧内 → 档案该表面实测（先验自动升级）→ 先验 band 下界 → 拒绝裁决。
        # 拒绝也是审计事件：PriorError 会被下面的门拒分支记进链。
        try:
            mu = prior_mod.resolve(prof, fr.get("surface"), fr.get("friction_mu"), registry)
        except Exception as e:
            rec = {
                "seq": i,
                "source": header["source"],
                "data_class": data_class,
                "clock": clock,
                "ts_ms": fr.get("ts_ms"),
                "input": {k: fr.get(k) for k in ("speed_kmh", "distance_m", "surface") if k in fr},
                "verdict": None,
                "action_kernel": "rejected",
                "action_advisory": "rejected",
                "command_payload_keys": [],
                "guards": {},
                "explain": str(e),
                "reject_reason": type(e).__name__ + ": " + str(e)[:200],
                "unknown_model_fields": profile_mod.unknown_fields(prof),
                "prev_fp": prev,
            }
            rec["fp"] = _fp({k: rec[k] for k in rec if k != "fp"})
            prev = rec["fp"]
            receipts.append(rec)
            continue
        raw = {
            "speed_kmh": fr["speed_kmh"],
            "distance_m": fr["distance_m"],
            "friction_mu": mu["mu_used"],
            "mass_kg": fr.get("mass_kg", kern["mass_kg"]),
        }
        if fr.get("grade_deg") is not None:
            raw["grade_deg"] = fr["grade_deg"]
        # 之前这里无条件传 now_ms=time.time()，比内核内部取的时刻更早，年龄算成 -1ms
        # 会被时钟门（AGE2）拒绝 —— 表现为偶发失败。现在把时钟语义显式化。
        kw = {}
        if clock == "recorded":
            if fr.get("ts_ms") is None:
                raise InputError("clock=recorded 需要每帧带 ts_ms")
            kw["now_ms"] = int(fr["ts_ms"])
        elif fr.get("ts_ms") is not None:
            kw["now_ms"] = None
        try:
            res = vehicleir.decide("car", raw, profile_override=kern, **kw)
        except Exception as e:
            # 被校验门拒掉的帧（时钟门、数据门…）本身就是审计事件：
            # 归因层需要知道"有多少帧、因为什么被拒"，所以记进链里而不是崩掉整条记录。
            rec = {
                "seq": i,
                "source": header["source"],
                "data_class": data_class,
                "clock": clock,
                "ts_ms": fr.get("ts_ms"),
                "input": raw,
                "verdict": None,
                "action_kernel": "rejected",
                "action_advisory": "rejected",
                "command_payload_keys": [],
                "guards": {},
                "explain": str(e),
                "reject_reason": type(e).__name__ + ": " + str(e)[:200],
                "unknown_model_fields": profile_mod.unknown_fields(prof),
                "prev_fp": prev,
            }
            rec["fp"] = _fp({k: rec[k] for k in rec if k != "fp"})
            prev = rec["fp"]
            receipts.append(rec)
            continue
        v, c = res["verdict"], res["command"]
        rec = {
            "seq": i,
            "source": header["source"],
            "data_class": data_class,
        "clock": clock,
            "ts_ms": fr.get("ts_ms"),
            "surface": fr.get("surface"),
            "input": raw,
            "mu_provenance": mu["provenance"],
            "mu_band": mu.get("band"),
            "mu_prior_status": mu.get("status"),
            "verdict": {k: v.get(k) for k in ("stopping_distance_m", "margin_m", "mu_effective",
                                              "a_max_mps2", "reaction_distance_m", "severity",
                                              "snapshot_age_ms", "required_action_class")},
            "action_kernel": res["action_taken"],
            "action_advisory": res["action_taken"],
            "command_payload_keys": sorted(c.get("payload") or []),
            "guards": res["guards"],
            "explain": res["explain"],
            "unknown_model_fields": profile_mod.unknown_fields(prof),
            "prev_fp": prev,
        }
        rec["fp"] = _fp({k: rec[k] for k in rec if k != "fp"})
        prev = rec["fp"]
        receipts.append(rec)

    out = {
        "receipt_set": os.path.basename(feed_path),
        "data_class": data_class,
        "clock": clock,
        "priors_applied": sorted({r["mu_provenance"] for r in receipts if r.get("mu_prior_status") == "applied"}),
        "priors_upgraded": sorted({r["mu_provenance"] for r in receipts if r.get("mu_prior_status") == "upgraded"}),
        "n_rejected": sum(1 for r in receipts if r["action_kernel"] == "rejected"),
        "profile_id": prof["profile_id"],
        "provenance": prof.get("provenance"),
        "kernel_version": vehicleir.__version__,
        "sim_only": prof.get("sim_only"),
        "unknowns": profile_mod.unknown_fields(prof),
        "chain_head": prev,
        "n_frames": len(receipts),
        "frames": receipts,
    }
    if out_path:
        with open(out_path, "w", encoding="utf-8") as fh:
            json.dump(out, fh, ensure_ascii=False, indent=1)
    return out
