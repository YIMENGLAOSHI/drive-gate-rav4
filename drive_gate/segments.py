# -*- coding: utf-8 -*-
"""哪个车有真实数据 —— 把这个判断做成可执行命令，而不是靠印象。

数据源：commaai/commaCarSegments（MIT，公开可匿名取），database.json 顶层键即平台，
值是该平台可用行驶段列表。段数直接决定"能不能用真实记录复算"。
"""
from __future__ import annotations

import json
import os
import sys
import urllib.request

REPO = "https://huggingface.co/datasets/commaai/commaCarSegments"
DB_URL = f"{REPO}/resolve/main/database.json"
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CACHE = os.path.join(ROOT, "cache", "database.json")


def load(force=False) -> dict:
    if os.path.exists(CACHE) and not force:
        return json.load(open(CACHE, encoding="utf-8"))
    os.makedirs(os.path.dirname(CACHE), exist_ok=True)
    req = urllib.request.Request(DB_URL, headers={"User-Agent": "curl/8"})
    blob = urllib.request.urlopen(req, timeout=120).read()
    with open(CACHE, "wb") as fh:
        fh.write(blob)
    return json.loads(blob.decode("utf-8"))


def rank(db: dict, top: int = 12) -> list:
    rows = [(p, len(v)) for p, v in db.items() if isinstance(v, list)]
    rows.sort(key=lambda x: -x[1])
    return rows[:top]


def main(argv=None) -> int:
    argv = argv or sys.argv[1:]
    top = int(argv[argv.index("--top") + 1]) if "--top" in argv else 12
    try:
        db = load(force="--refresh" in argv)
    except Exception as exc:
        print(f"取不到 database.json（{type(exc).__name__}）。有缓存则删掉 --refresh 之外的重试。")
        return 2
    if not db:
        print("database.json 为空")
        return 2
    rows = rank(db, top)
    total = sum(n for _, n in rows)
    print(f"平台总数 {len(db)}｜公开许可 MIT｜列出前 {len(rows)}（合计 {total} 段）\n")
    for i, (p, n) in enumerate(rows, 1):
        star = "  ← 本仓已有实测档案" if p.startswith("TOYOTA_RAV4") else ""
        print(f"  {i:2d}. {p:34s} {n:6d} 段{star}")
    print("\n用法：段数最多的热销车型优先（默认 TOYOTA_RAV4_*），其真实记录才能支撑复算。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
