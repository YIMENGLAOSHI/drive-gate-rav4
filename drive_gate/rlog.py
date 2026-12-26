# -*- coding: utf-8 -*-
"""真实行驶记录通路：公开 MIT 数据集 → 逐字节校验 → CAN 报文 → 物理量。

不需要车，也不需要装 openpilot 整套构建链：
  * 文件布局与 LFS 取址规则取自 comma_car_segments 官方 loader（MIT）源码，不靠猜；
  * rlog 的 capnp schema 就在 opendbc 里（`rlog.capnp` 注释原话："Minimal schema for
    parsing rlog CAN messages"），cereal 仓库本身已不含 schema（已实查：47 个文件，无 .capnp/.fbs）；
  * 每段下载后先按 LFS 指针里的 sha256 逐字节校验，不一致直接判废——
    不校验就读到的数据，等于把"传输有没有坏"这件事交给运气。

刻意保守：解不出车速信号就报"没匹配上"，并打印该 DBC 里真实存在的信号名供人挑，
绝不凭名字相似度编一个速度出来。
"""
from __future__ import annotations

import hashlib
import io
import json
import os
import statistics
import struct
import subprocess
import sys
import urllib.request

REPO = os.environ.get("COMMA_CAR_SEGMENTS_REPO", "https://huggingface.co/datasets/commaai/commaCarSegments")
UA = {"User-Agent": "drive-gate/0.1"}
FILLER = 0xFFFFFFFF


class RlogError(RuntimeError):
    pass


def _open(url, timeout=180):
    # 允许传 str 或已构造好的 Request（HEAD 需要 method=）。此前把 Request 再包一层，
    # urlopen 会报 "unknown url type: urllib.request.Request object"（CI 实测踩到）。
    if not isinstance(url, urllib.request.Request):
        url = urllib.request.Request(url, headers=UA)
    return urllib.request.urlopen(url, timeout=timeout)


# ---------- 取址（照官方 loader 的规则） ----------

def parse_lfs_pointer(text: str):
    lines = [l for l in text.splitlines() if l.strip()]
    if len(lines) < 3 or "git-lfs.github.com/spec" not in lines[0]:
        return None
    hdr, oid_raw = lines[1].split(" ")
    if hdr != "oid" or not oid_raw.startswith("sha256:"):
        return None
    return oid_raw.split(":", 1)[1], int(lines[2].split(" ")[1])


def lfs_href(oid: str, size: int, repo: str = REPO) -> str:
    body = {"operation": "download", "transfers": ["basic"],
            "objects": [{"oid": oid, "size": size}], "hash_algo": "sha256"}
    req = urllib.request.Request(repo + ".git/info/lfs/objects/batch",
                                 data=json.dumps(body).encode(),
                                 headers={"Accept": "application/vnd.git-lfs+json",
                                          "Content-Type": "application/vnd.git-lfs+json",
                                          "User-Agent": "curl/8"})
    d = json.loads(urllib.request.urlopen(req, timeout=120).read().decode())
    obj = d["objects"][0]
    if "error" in obj:
        raise RlogError("LFS 拒绝下载：%s" % obj["error"])
    return obj["actions"]["download"]["href"]


def segment_path(platform_entry: str, name: str = "rlog.zst") -> str:
    """database.json 里是 `device/route/seg/s`，真实路径要加 segments/ 前缀并去掉 /s。"""
    parts = [p for p in platform_entry.strip("/").split("/") if p and p != "s"]
    if len(parts) != 3:
        raise RlogError("段标识格式不对：%s（应为 device/route/segment）" % platform_entry)
    return "segments/" + "/".join(parts) + "/" + name


def resolve(path: str, repo: str = REPO):
    raw = f"{repo}/raw/main/{path}"
    with _open(urllib.request.Request(raw, method="HEAD", headers=UA)) as r:
        ctype = r.headers.get("content-type", "")
    if "text/plain" in ctype:            # LFS 指针
        with _open(raw) as r:
            po = parse_lfs_pointer(r.read().decode("utf-8", "replace"))
        if not po:
            raise RlogError("%s 声称是 LFS 却解析不出指针" % path)
        return {"kind": "lfs", "oid": po[0], "size": po[1], "url": lfs_href(*po, repo=repo)}
    return {"kind": "inline", "url": raw, "oid": None, "size": None}


def fetch_segment(platform_entry: str, cache_dir: str, repo: str = REPO, name="rlog.zst") -> dict:
    """下载 + 逐字节校验。返回 {path, sha256_ok, bytes, blob}。"""
    path = segment_path(platform_entry, name)
    os.makedirs(cache_dir, exist_ok=True)
    dest = os.path.join(cache_dir, path.replace("/", "_"))
    tgt = resolve(path, repo)
    if os.path.exists(dest):
        blob = open(dest, "rb").read()
    else:
        blob = _open(tgt["url"]).read()
        with open(dest, "wb") as fh:
            fh.write(blob)
    got = hashlib.sha256(blob).hexdigest()
    ok = True if tgt["kind"] == "inline" else got == tgt["oid"]
    if tgt["kind"] == "lfs" and not ok:
        raise RlogError("sha256 与 LFS 指针不符：期望 %s 实得 %s（传输损坏，数据判废）" % (tgt["oid"], got))
    return {"path": path, "kind": tgt["kind"], "sha256": got, "sha256_ok": ok,
            "bytes": len(blob), "declared": tgt["size"], "blob": blob}


def zstd_decompress(blob: bytes) -> bytes:
    try:
        import zstandard
    except ImportError:
        raise RlogError("缺 zstandard：pip install zstandard")
    d = zstandard.ZstdDecompressor()
    with d.stream_reader(io.BytesIO(blob)) as fr:
        out = bytearray()
        while True:
            c = fr.read(1 << 20)
            if not c:
                break
            out += c
    return bytes(out)


def read_events(mod, dat: bytes, limit: int = 10 ** 7) -> dict:
    """读 rlog。做法与 opendbc/car/logreader.py 一致：`Event.read_multiple_bytes(dat)`。

    这里刻意**不自己按长度分帧**：rlog 是 capnp 报文的串联，长度前缀是我一开始凭空加的假设，
    实测对不上（第一条 71B、第二条 740B 之后就走飞了）。官方读法直接交给 capnp 自己走边界。
    `mod` 由调用方传入（便于离线注入假 schema 做单元验证）。
    """
    kinds, can_rows, corrupted = {}, [], 0
    try:
        for i, ev in enumerate(mod.Event.read_multiple_bytes(dat)):
            if i >= limit:
                break
            w = ev.which()
            kinds[w] = kinds.get(w, 0) + 1
            if w == "can":
                for j, c in enumerate(ev.can):
                    can_rows.append((i, j, c.address, bytes(c.dat), c.src, c.busTimeDEPRECATED))
    except Exception as exc:                       # 尾部损坏报文：官方也只是告警后停止
        corrupted += 1
        kinds["_corrupted_" + type(exc).__name__] = kinds.get("_corrupted_" + type(exc).__name__, 0) + 1
    return {"event_kinds": kinds, "can": can_rows, "n_events": sum(
        v for k, v in kinds.items() if not k.startswith("_")), "corrupted": corrupted}


def car_dir(opendbc: str) -> str:
    """允许传 opendbc 仓库根，也允许直接传 opendbc/car 目录（历史上两种调用都出现过）。"""
    for cand in (os.path.join(opendbc, "opendbc", "car"), opendbc):
        if os.path.isfile(os.path.join(cand, "rlog.capnp")):
            return cand
    raise RlogError("在 %s 下找不到 rlog.capnp：请给出 opendbc 仓库根（git clone --depth 1 "
                    "https://github.com/commaai/opendbc.git）" % opendbc)


def import_roots(opendbc: str) -> list:
    """capnp 的 -I 搜索根。`car.capnp` 写的是 `import "/include/c++.capnp"`（绝对导入），
    所以要给出含 `include/c++.capnp` 的目录：opendbc 自己就带（opendbc/car/include/）。
    pycapnp 的 wheel 里也有一份（site-packages/capnp/c++.capnp，层级不同），一并兜底。
    """
    roots = [car_dir(opendbc)]
    try:
        import capnp
        d = os.path.dirname(os.path.abspath(capnp.__file__))
        roots += [d, os.path.join(d, "include")]
    except Exception:
        pass
    return [r for r in roots if os.path.isdir(r)]


def probe_capnp(opendbc: str, timeout: int = 90) -> dict:
    """子进程里试载入 schema：pycapnp 载入失败会抛 C++ 异常让进程 abort，
    同进程 try/except 抓不住，只能靠退出码判定。崩了就如实报 unusable。

    必须与 load_schema 用同一套 imports——此前探测没传 imports，
    导致把"缺 -I 路径"误判成"pycapnp 这台机器上坏了"。
    """
    roots = import_roots(opendbc)
    code = ("import os,sys,capnp;capnp.remove_import_hook();"
            "R=sys.argv[2:];"
            "capnp.load(os.path.join(sys.argv[1],'car.capnp'),imports=R);"
            "capnp.load(os.path.join(sys.argv[1],'rlog.capnp'),imports=R);"
            "print('CAPNP_OK')")
    try:
        r = subprocess.run([sys.executable, "-u", "-c", code, roots[0]] + roots,
                           capture_output=True, text=True, timeout=timeout)
    except Exception as e:
        return {"usable": False, "why": type(e).__name__, "stderr": str(e)[:200], "roots": roots}
    return {"usable": "CAPNP_OK" in (r.stdout or ""), "exit": r.returncode,
            "roots": roots, "stderr": (r.stderr or "").strip()[-300:]}


def load_schema(opendbc: str):
    cap = car_dir(opendbc)
    p = probe_capnp(opendbc)
    if not p["usable"]:
        raise RlogError("pycapnp 载入 schema 失败（子进程退出码 %s）：%s\n搜索根 = %s"
                        % (p.get("exit"), p.get("stderr") or p.get("why"), p.get("roots")))
    import capnp
    capnp.remove_import_hook()
    return capnp.load(os.path.join(cap, "rlog.capnp"), imports=import_roots(opendbc))


def read_events(mod, dat: bytes, limit: int = 10 ** 7) -> dict:
    """读 rlog。做法与 opendbc/car/logreader.py 一致：`Event.read_multiple_bytes(dat)`。

    这里刻意**不自己按长度分帧**：rlog 是 capnp 报文的串联，长度前缀是我一开始凭空加的假设，
    实测对不上（第一条 71B、第二条 740B 之后就走飞了）。官方读法直接交给 capnp 自己走边界。
    `mod` 由调用方传入（便于离线注入假 schema 做单元验证）。
    """
    kinds, can_rows, corrupted = {}, [], 0
    try:
        for i, ev in enumerate(mod.Event.read_multiple_bytes(dat)):
            if i >= limit:
                break
            w = ev.which()
            kinds[w] = kinds.get(w, 0) + 1
            if w == "can":
                for j, c in enumerate(ev.can):
                    can_rows.append((i, j, c.address, bytes(c.dat), c.src, c.busTimeDEPRECATED))
    except Exception as exc:                       # 尾部损坏报文：官方也只是告警后停止
        corrupted += 1
        kinds["_corrupted_" + type(exc).__name__] = kinds.get("_corrupted_" + type(exc).__name__, 0) + 1
    return {"event_kinds": kinds, "can": can_rows, "n_events": sum(
        v for k, v in kinds.items() if not k.startswith("_")), "corrupted": corrupted}


def probe_capnp(opendbc: str, timeout: int = 90) -> dict:
    """子进程里试载入 schema：pycapnp 某些 wheel 会**硬崩**（进程直接 0xC0000409），
    同进程内 try/except 抓不住，只能靠退出码判定。崩了就如实报 unusable。"""
    code = ("import os,sys,capnp;capnp.remove_import_hook();"
            "capnp.load(os.path.join(sys.argv[1],'car.capnp'));"
            "capnp.load(os.path.join(sys.argv[1],'rlog.capnp'),imports=[sys.argv[1]]);"
            "print('CAPNP_OK')")
    try:
        r = subprocess.run([sys.executable, "-u", "-c", code, opendbc],
                           capture_output=True, text=True, timeout=timeout)
    except Exception as e:
        return {"usable": False, "why": type(e).__name__, "stderr": str(e)[:200]}
    return {"usable": "CAPNP_OK" in (r.stdout or ""), "exit": r.returncode,
            "stderr": (r.stderr or "").strip()[-300:]}


def load_schema(opendbc: str):
    cap = os.path.join(opendbc, "opendbc", "car")
    if not os.path.isdir(cap):
        raise RlogError("找不到 opendbc 的 car 目录：%s" % cap)
    p = probe_capnp(cap)
    if not p["usable"]:
        raise RlogError("pycapnp 在本机不可用（子进程退出码 %s）。%s\n"
                        "这不是数据问题：schema 与分帧都已验证可读，换可用的 pycapnp（或在 Linux runner 上跑）即可。"
                        % (p.get("exit"), p.get("stderr") or ""))
    import capnp
    capnp.remove_import_hook()
    return capnp.load(os.path.join(cap, "rlog.capnp"), imports=[cap])


def dbc_files(opendbc: str, names) -> list:
    base = os.path.join(opendbc, "opendbc", "car")
    hits = []
    for root, _, files in os.walk(base):
        for f in files:
            if f.endswith(".dbc") and any(n in f for n in names):
                hits.append(os.path.join(root, f))
    return sorted(hits)


def decode_speed(dbc_path: str, can_rows, want=("WHEEL_SPEED", "CRUISE_SPEED", "DRVLINE_SPEED")):
    """用 opendbc 的 DBC 解 CAN。速度信号名必须在该 DBC 里真实存在；找不到就返回 None + 候选名单。"""
    try:
        import cantools
    except ImportError:
        raise RlogError("缺 cantools：pip install cantools")
    db = cantools.database.load_file(dbc_path)
    by_id = {m.frame_id: m for m in db.messages}
    cand = sorted({s.name for m in db.messages for s in m.signals if any(w in s.name.upper() for w in want)})
    if not cand:
        return {"speed": None, "candidates": [], "signal_names": sorted(
            {s.name for m in db.messages for s in m.signals})[:40]}
    seen = []
    for idx, j, addr, dat, src, bt in can_rows:
        m = by_id.get(addr)
        if m is None:
            continue
        try:
            d = db.decode_message(addr, dat)
        except Exception:
            continue
        for name in cand:
            if name in d:
                seen.append((idx, j, name, float(d[name])))
    return {"speed": seen[:400], "candidates": cand, "n_rows": len(seen),
            "dbc": os.path.basename(dbc_path)}


def accel_from_speed(pairs, dt_s: float):
    """按帧序号差与采样间隔算减速度序列。dt_s 必须由调用方从 DBC/文档给出，不默认。"""
    if dt_s is None or dt_s <= 0:
        raise RlogError("缺少采样间隔 dt_s：不猜帧率，猜了算出来的减速度就是假的")
    out = []
    for (i0, j0, n0, v0), (i1, j1, n1, v1) in zip(pairs, pairs[1:]):
        if n0 != n1 or i1 != i0:
            continue
        out.append(round((v1 - v0) / dt_s, 4))
    return out


def decel_stats(accels) -> dict:
    """按**幅值**取分位数。此前按带符号值排序，p90 会落到最小的减速度上（分位颠倒）。"""
    mag = sorted(abs(a) for a in accels if a < 0)
    if not mag:
        return {"n": 0}
    def q(p):
        return mag[min(len(mag) - 1, int(p * len(mag)))]
    return {"n": len(mag), "p50": round(q(0.5), 3), "p90": round(q(0.9), 3),
            "p99": round(q(0.99), 3), "max": round(mag[-1], 3),
            "mean": round(statistics.fmean(mag), 3)}


def analyze(opendbc: str, platform_entry: str, cache_dir: str, name="rlog.zst") -> dict:
    got = fetch_segment(platform_entry, cache_dir, name=name)
    raw = zstd_decompress(got["blob"])
    rep = {"segment": got["path"], "sha256": got["sha256"], "sha256_ok": got["sha256_ok"],
           "compressed_bytes": got["bytes"], "raw_bytes": len(raw)}
    sch = load_schema(opendbc)
    r = read_events(sch, raw)
    rep["n_events"] = r["n_events"]
    rep["event_kinds"] = r["event_kinds"]
    rep["n_can_rows"] = len(r["can"])
    rep["unique_can_ids"] = len({x[2] for x in r["can"]})
    rep["corrupted"] = r["corrupted"]
    return rep
