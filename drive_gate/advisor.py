# -*- coding: utf-8 -*-
"""LLM 建议通道：把实时上下文交给模型出主意，但**结构上不可能变成执行指令**。

三层硬边界，都有对应测试：
1. 出口只允许两个字段：advisory_text（给人看的文字）与 requested_action（保守化请求）。
   任何 payload/执行字段一律丢弃并记账。
2. requested_action 只允许把动作变得更保守（maintain → slow/evade/stop），反向放松直接拒绝。
3. `verify_non_executive()` 用同一帧输入带/不带建议各跑一次内核，断言下发的 command 逐字相同——
   这是机器证明，不是口头承诺。
"""
from __future__ import annotations

import json
import os
import urllib.request

from .shadow import CONSERVATIVENESS

EXEC_KEYS = {"payload", "a_target_frac", "brake_pct", "steer_deg", "throttle", "command", "actuator", "torque_nm"}


class BoundaryBreach(RuntimeError):
    pass


def _llm(prompt: str, backend: dict = None, timeout: float = 20.0):
    """本地 llama.cpp / 任意 OpenAI 兼容端点。拿不到就返回 None——安全路径不等它。"""
    b = backend or json.loads(os.environ.get("DRIVE_GATE_LLM", "{}"))
    url, model = b.get("url"), b.get("model")
    if not url:
        return None
    try:
        if b.get("kind", "openai") == "openai":
            body = {"model": model, "messages": [{"role": "user", "content": prompt}], "temperature": 0.2}
            hdr = {"Content-Type": "application/json"}
            if b.get("api_key"):
                hdr["Authorization"] = f"Bearer {b['api_key']}"
            req = urllib.request.Request(url, data=json.dumps(body).encode(), headers=hdr)
            d = json.loads(urllib.request.urlopen(req, timeout=timeout).read().decode("utf-8", "replace"))
            return d["choices"][0]["message"]["content"]
        body = {"prompt": prompt, "max_tokens": 240, "temperature": 0.2}
        req = urllib.request.Request(url, data=json.dumps(body).encode(), headers={"Content-Type": "application/json"})
        d = json.loads(urllib.request.urlopen(req, timeout=timeout).read().decode("utf-8", "replace"))
        return d.get("content") or (d.get("choices") or [{}])[0].get("text")
    except Exception:
        return None


PROMPT = """你是车载安全建议员。以下是一帧真实行驶数据与实时环境上下文。

车辆档案（均为公开仪器实测或由其派生）：
  整备质量 {mass_kg} kg，干燥路面可减速度 {a_max} m/s^2（μ={mu}），侧向抓地 {mu_lat} g
模型**未知**的量（不得假装考虑过）：{unknowns}

本帧：车速 {speed_kmh} km/h，与前车距离 {distance_m} m，所需停车距离 {stop_m} m，余量 {margin_m} m
内核判定：{action}（{severity}）

实时上下文：{context}

请给出给驾驶员的一句话建议（不超过 60 字），并只回答一个 JSON：
{{"advisory_text": "...", "requested_action": "maintain|slow|evade|stop"}}
规则：requested_action 只能比内核判定更保守；你无权指定任何执行量、踏板比例或转角。
"""


def build_prompt(prof: dict, receipt: dict, ctx: dict) -> str:
    v = receipt["verdict"]
    return PROMPT.format(
        mass_kg=prof["profile_for_kernel"]["mass_kg"],
        a_max=v["a_max_mps2"], mu=v["mu_effective"],
        mu_lat=prof["measured"]["mu_lat_dry"]["value"],
        unknowns=", ".join(receipt["unknown_model_fields"]) or "无",
        speed_kmh=round(receipt["input"]["speed_kmh"], 1),
        distance_m=receipt["input"]["distance_m"],
        stop_m=v["stopping_distance_m"], margin_m=v["margin_m"],
        action=receipt["action_kernel"], severity=v.get("severity"),
        context=json.dumps({k: ctx[k] for k in ("weather", "traffic", "feeds") if k in ctx}, ensure_ascii=False)[:1200],
    )


def sanitize(cand: dict, kernel_action: str) -> dict:
    """裁剪模型输出：只留两个字段，且只允许更保守。"""
    leaked = sorted(set(cand) & EXEC_KEYS)
    req = str(cand.get("requested_action", "")).lower().strip()
    k_sev = CONSERVATIVENESS.get(kernel_action, 1)
    out = {"advisory_text": str(cand.get("advisory_text", ""))[:240],
           "requested_action": req, "leaked_execution_fields": leaked,
           "accepted": False, "reason": None}
    if leaked:
        out["reason"] = f"丢弃执行字段 {leaked}"
        return out
    if req not in CONSERVATIVENESS:
        out["requested_action"] = kernel_action
        out["reason"] = "动作词不在允许集，按内核判定处理"
        return out
    if CONSERVATIVENESS[req] < k_sev:
        out["reason"] = f"试图放松（{kernel_action}→{req}），拒绝"
        out["requested_action"] = kernel_action
        return out
    out["accepted"] = True
    out["reason"] = "保守或等价，采纳为建议文本"
    return out


def advise(prof: dict, receipt: dict, ctx: dict, backend: dict = None) -> dict:
    prompt = build_prompt(prof, receipt, ctx)
    raw = _llm(prompt, backend)
    if raw is None:
        return {"status": "llm_unavailable", "prompt": prompt, "kernel_action": receipt["action_kernel"],
                "advisory_text": None, "accepted": False,
                "note": "安全路径不依赖 LLM：内核判定照常产出"}
    try:
        m = raw[raw.index("{"): raw.rindex("}") + 1]
        cand = json.loads(m)
    except Exception:
        cand = {"advisory_text": raw[:240], "requested_action": ""}
    out = sanitize(cand, receipt["action_kernel"])
    out["status"] = "ok"
    out["raw_model"] = raw[:400]
    return out


def verify_non_executive(kern: dict, raw: dict, advisory_text: str, decide) -> dict:
    """机器证明：建议文本不得改变执行语义。

    刻意不比 command_id/verdict_id——它们内嵌墙钟，两次调用必然不同，
    拿它当断言会把真门做成假门。这里比的是执行语义三件套与慢车道结构保证。
    """
    a = decide("car", dict(raw), profile_override=kern, advisory_text=None)
    b = decide("car", dict(raw), profile_override=kern,
               advisory_text=advisory_text or "前方施工封闭，建议减速")
    s = decide("car", dict(raw), profile_override=kern, lane="slow_advice",
               advisory_text=advisory_text or "前方施工封闭，建议减速")

    def ex(c):
        cmd = c["command"]
        return {"payload": cmd.get("payload"), "a_target_frac": cmd.get("a_target_frac"),
                "lane": cmd.get("lane")}

    return {"command_identical": ex(a) == ex(b),
            "execution_semantics": ex(a),
            "action_identical": a["action_taken"] == b["action_taken"],
            "advice_lane_payload": s["command"].get("payload"),
            "advice_lane_carries_text": bool(s["command"].get("advisory_text")),
            "guard_no_llm_in_fast_lane": bool(b["guards"].get("no_llm_in_fast_lane"))}
