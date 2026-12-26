# -*- coding: utf-8 -*-
"""实时上下文：天气（免密钥可用）、事件/新闻 RSS（用户配置源）、路况（需服务商密钥）。

设计约束：上下文**只能让建议更保守**，且任何一路拿不到都不影响安全路径。
本模块不做任何"假装拿到"的默认值——拿不到就写 unavailable。
"""
from __future__ import annotations

import json
import os
import re
import urllib.parse
import urllib.request

UA = {"User-Agent": "drive-gate/0.1 (shadow-mode advisory)"}

# Open-Meteo 免密钥、无需注册，返回当前气象与逐小时降水/能见度。
OPEN_METEO = "https://api.open-meteo.com/v1/forecast"


def _get(url: str, timeout: float = 4.0):
    req = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read().decode("utf-8", "replace")


def weather(lat: float, lon: float, timeout: float = 4.0) -> dict:
    """湿滑是附着系数的真实前兆，这一路免密钥即可用。"""
    q = urllib.parse.urlencode({
        "latitude": lat, "longitude": lon,
        "current": "temperature_2m,precipitation,wind_speed_10m,weather_code",
        "hourly": "precipitation_probability",
        "forecast_days": 1, "timezone": "auto",
    })
    try:
        d = json.loads(_get(f"{OPEN_METEO}?{q}", timeout))
        cur = d.get("current") or {}
        hp = (d.get("hourly") or {}).get("precipitation_probability") or []
        return {
            "status": "ok", "source": "open-meteo",
            "temp_c": cur.get("temperature_2m"),
            "precip_mm": cur.get("precipitation"),
            "wind_kmh": cur.get("wind_speed_10m"),
            "weather_code": cur.get("weather_code"),
            "precip_prob_max_pct": max(hp) if hp else None,
        }
    except Exception as exc:  # 网络不可达属正常，降级而非造数
        return {"status": "unavailable", "source": "open-meteo", "error": type(exc).__name__}


def _rss_items(xml: str, limit: int = 5) -> list[dict]:
    out = []
    for blk in re.findall(r"<(?:item|entry)>(.*?)</(?:item|entry)>", xml, re.S)[:limit]:
        def pick(tag):
            m = re.search(rf"<{tag}[^>]*>(.*?)</{tag}>", blk, re.S)
            return re.sub(r"<!\[CDATA\[|\]\]>", "", m.group(1)).strip() if m else None
        out.append({"title": pick("title"), "link": pick("link"), "published": pick("pubDate") or pick("updated")})
    return out


def feeds(path: str = None, timeout: float = 4.0) -> dict:
    """读用户配置的 RSS/Atom 源（封路、事故、大型活动、召回通告等）。

    源由用户自己填，本仓不预置任何第三方地址——避免写入未核实的 URL。
    """
    path = path or os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "config", "feeds.json")
    if not os.path.exists(path):
        return {"status": "not_configured", "items": [], "hint": f"在 {path} 的 rss 数组里填入源地址"}
    cfg = json.load(open(path, encoding="utf-8"))
    urls = (cfg or {}).get("rss") or []
    if not urls:
        return {"status": "not_configured", "items": [], "hint": "rss 列表为空"}
    items, failed = [], 0
    for u in urls:
        try:
            items += [{"feed": u, **it} for it in _rss_items(_get(u, timeout))]
        except Exception:
            failed += 1
    return {"status": "ok" if items else "empty", "n_feeds": len(urls), "n_failed": failed, "items": items[:20]}


def traffic(lat: float, lon: float, keys: dict = None) -> dict:
    """路况需要商业服务商密钥（TomTom/HERE/Google）。没有密钥就明确报 no_key。"""
    keys = keys or {}
    for provider, param in (("tomtom", "TOMTOM_API_KEY"), ("here", "HERE_API_KEY"), ("google", "GOOGLE_MAPS_KEY")):
        if keys.get(param):
            return {"status": "configured_not_wired", "provider": provider,
                    "note": "接口已选定，具体调用需按该服务商当前 API 文档接线（不凭记忆拼 URL）"}
    return {"status": "no_key", "providers": ["tomtom", "here", "google"],
            "note": "免密钥路况源不可用；天气与 RSS 事件不依赖此项"}


def collect(lat: float = None, lon: float = None, keys: dict = None, feeds_path: str = None) -> dict:
    ctx = {"lat": lat, "lon": lon}
    if lat is not None and lon is not None:
        ctx["weather"] = weather(lat, lon)
        ctx["traffic"] = traffic(lat, lon, keys)
    else:
        ctx["weather"] = {"status": "no_location"}
        ctx["traffic"] = {"status": "no_location"}
    ctx["feeds"] = feeds(feeds_path)
    ctx["degraded"] = [k for k in ("weather", "traffic", "feeds") if ctx[k]["status"] not in ("ok",)]
    return ctx
