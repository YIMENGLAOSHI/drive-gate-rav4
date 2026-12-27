# -*- coding: utf-8 -*-
"""档案装载与**来路强制**：没有出处的数字不允许进内核。

这个模块存在的理由不是解析 JSON，而是挡回上次踩过的坑：
把经验值、猜测值写进参数表，然后让下游误以为"物理量已核实"。
"""
from __future__ import annotations

import json
import os
from typing import Any

ACCEPTED_KINDS = {"measured_vehicle_spec", "derived_from_measured", "measured_on_bench",
                  # 自动生成档案用：一手数据库（opendbc/vPIC）与法规强制下界（49 CFR 571.135）
                  "measured_vehicle_database", "derived_from_regulation"}
# 看起来像占位符的数字：整数关口值，最常被拿来冒充实测。
_SUSPECT = {0.30, 0.50, 0.80, 1.00, 8.00, 10.00, 5.00, 3.50, 0.0}


class ProfileError(RuntimeError):
    pass


def load(path: str) -> dict:
    with open(path, encoding="utf-8") as fh:
        prof = json.load(fh)
    validate(prof, source=path)
    return prof


def validate(prof: dict, source: str = "<dict>") -> list[str]:
    """返回已核实的度量条数；任何缺出处的数字直接抛错。"""
    measured = prof.get("measured") or {}
    if not measured:
        raise ProfileError(f"{source}: measured 为空——本仓不接受无实测档案（无实验通道）")

    checked = []
    for key, entry in measured.items():
        if not isinstance(entry, dict) or "value" not in entry:
            raise ProfileError(f"{source}: measured.{key} 必须是带 value 的对象，不得为裸数字")
        if entry.get("kind") not in ACCEPTED_KINDS:
            raise ProfileError(f"{source}: measured.{key}.kind={entry.get('kind')!r} 不在允许集 {sorted(ACCEPTED_KINDS)}")
        has_trace = bool(entry.get("source")) or bool(entry.get("derivation"))
        if not has_trace:
            raise ProfileError(f"{source}: measured.{key} 既无 source 也无 derivation，属未经核实数字")
        if entry.get("kind") in ("derived_from_measured", "derived_from_regulation") and not entry.get("derivation"):
            raise ProfileError(f"{source}: measured.{key} 声称派生但未给公式")

        if entry.get("kind") == "measured_vehicle_database" and entry.get("value") is None:
            raise ProfileError(f"{source}: measured.{key} 来自数据库但值为 None——缺字段应进 unknowns，不留空条目")
        v = entry["value"]
        if isinstance(v, (int, float)) and float(v) in _SUSPECT and not entry.get("source"):
            raise ProfileError(f"{source}: measured.{key}={v} 像占位整数且无出处")
        checked.append(key)

    kern = prof.get("profile_for_kernel") or {}
    if kern.get("max_decel_mps2") is None:
        raise ProfileError(f"{source}: profile_for_kernel.max_decel_mps2 缺失——内核会静默退化，禁止")
    if kern.get("mass_kg") is None and prof.get("unknowns", {}).get("curb_mass_kg", "missing") is not None:
        raise ProfileError(f"{source}: 质量为 None 必须在 unknowns 里显式声明 curb_mass_kg: null")
    dec = prof.get("measured", {}).get("max_decel_mps2", {})
    if dec.get("kind") == "derived_from_regulation" and not prof.get("sim_only"):
        raise ProfileError(f"{source}: 制动能力只取自法规下界，不得自称已上真车（sim_only 必须为 true）")

    # 上真车资格不由调用侧声称：vehicleir.decide 对 profile_override 会强制 sim_only=True
    # （"不许用覆盖来假装上过真车"）。本仓只在有在环记录链时才允许 false，否则必须为 true。
    if not prof.get("sim_only"):
        rec = prof.get("on_vehicle_record") or {}
        if not rec.get("receipt_chain") or not rec.get("n_frames"):
            raise ProfileError(
                f"{source}: sim_only=false 需要 on_vehicle_record（在环记录链 + 帧数）；"
                "仅有仪器实测参数不足以摘除该标记——内核侧也会把它钉回 true")
        for req in ("curb_mass_kg", "a_max_dry_mps2"):
            if req not in checked:
                raise ProfileError(f"{source}: 有在环记录但 measured.{req} 未核实")
        if not prof.get("unknowns", {}).get("note"):
            raise ProfileError(f"{source}: 摘 sim_only 必须同时声明 unknowns.note（未覆盖范围）")
    if kern.get("sim_only") is False and prof.get("sim_only") is not False:
        raise ProfileError(f"{source}: profile_for_kernel.sim_only 与顶层不一致，不得偷渡")
    return checked


def kernel_profile(prof: dict) -> dict:
    return dict(prof["profile_for_kernel"])


def unknown_fields(prof: dict) -> list[str]:
    """unknowns 里为 null 的项——这些是模型**没有**考虑的，报告必须显式列出。"""
    return sorted(k for k, v in (prof.get("unknowns") or {}).items() if v is None)


# 档案目录随包安装：pip install 之后 drive-gate profiles 仍能找到车辆档案
VEHICLES_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "vehicles")
MEASURED_OVERRIDES = os.path.join(VEHICLES_DIR, "measured_overrides.json")


def default_dir() -> str:
    return VEHICLES_DIR


# vehicles/ 目录里除档案外还住着登记簿类文件（先验登记簿、实测覆盖表）。
# 它们不是车辆档案——被当档案解析会让来路门误报"measured 为空"（CI 实际踩到）。
NON_PROFILE_FILES = {"measured_overrides.json", "priors.json"}


def profile_files(directory: str = None) -> list:
    d = directory or VEHICLES_DIR
    return sorted(
        os.path.join(d, f) for f in os.listdir(d)
        if f.endswith(".json") and f not in NON_PROFILE_FILES
    )
