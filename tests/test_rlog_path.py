# -*- coding: utf-8 -*-
"""真实记录通路的可测部分：取址、分帧、逐字节校验、不猜采样间隔。

这里出现的字节流都是**格式夹具**（用来验解析器），不是车辆数据；
`shadow.data_class` 会把这类东西标成 fixture，本文件的断言也不产出任何物理结论。
"""
import hashlib
import io
import os
import struct
import sys
import urllib.request

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from drive_gate import rlog  # noqa: E402

POINTER = ('version https://git-lfs.github.com/spec/v1\n'
           'oid sha256:' + "ab" * 32 + '\nsize 1208791\n')


def test_pointer_parsed():
    oid, size = rlog.parse_lfs_pointer(POINTER)
    assert oid == "ab" * 32 and size == 1208791


def test_non_pointer_returns_none():
    assert rlog.parse_lfs_pointer("plain json body") is None
    assert rlog.parse_lfs_pointer("version https://git-lfs.github.com/spec/v1\nfoo bar\nsize 1\n") is None


def test_segment_path_layout():
    # 官方 loader 的规则：加 segments/ 前缀、去掉末尾的 /s 选择器
    assert rlog.segment_path("d0e756c10c7adf7a/00000004--a4e9cb8af7/36/s") == \
        "segments/d0e756c10c7adf7a/00000004--a4e9cb8af7/36/rlog.zst"
    assert rlog.segment_path("a/b/7", name="qlog.zst") == "segments/a/b/7/qlog.zst"


def test_segment_path_rejects_malformed():
    for bad in ["a/b", "a/b/c/d", "only-one"]:
        with pytest.raises(rlog.RlogError):
            rlog.segment_path(bad)


def test_framing_handles_filler_and_trailing():
    msgs = [b"\x01\x02\x03", b"\x0f" * 20, b"tail"]
    buf = b"".join(struct.pack("<I", len(m)) + m for m in msgs)
    buf = struct.pack("<I", rlog.FILLER) + buf + b"\x00\x00"      # 前置填充 + 尾部残字节
    fr = rlog.frame_messages(buf)
    assert fr["n"] == 3 and fr["filler"] == 1
    assert fr["messages"] == msgs
    assert fr["bytes_left"] == 2


def test_framing_stops_on_overrun():
    buf = struct.pack("<I", 99) + b"short"          # 声明长度超出实际 → 必须停，不能截一半当报文
    fr = rlog.frame_messages(buf)
    assert fr["n"] == 0 and fr["messages"] == []


def test_zero_length_not_emitted():
    buf = struct.pack("<I", 0) + b"junk"
    assert rlog.frame_messages(buf)["n"] == 0


def test_zstd_roundtrip():
    import zstandard
    raw = (b"drive-gate" * 4096)
    blob = zstandard.ZstdCompressor().compress(raw)
    assert rlog.zstd_decompress(blob) == raw


def test_corrupt_download_is_rejected(monkeypatch, tmp_path):
    """不校验就读 = 把传输有没有坏交给运气。这里必须判废。"""
    body = b"\x28\xb5\x2f\xfd" + b"junk" * 10
    oid = hashlib.sha256(b"something else").hexdigest()
    monkeypatch.setattr(rlog, "resolve", lambda path, repo=rlog.REPO:
                        {"kind": "lfs", "url": "x", "oid": oid, "size": len(body)})
    monkeypatch.setattr(rlog, "_open", lambda url, timeout=180: io.BytesIO(body))
    with pytest.raises(rlog.RlogError) as e:
        rlog.fetch_segment("dev/route/36", str(tmp_path))
    assert "sha256" in str(e.value)


def test_matching_sha256_passes(monkeypatch, tmp_path):
    body = b"\x28\xb5\x2f\xfd" + b"ok" * 32
    oid = hashlib.sha256(body).hexdigest()
    monkeypatch.setattr(rlog, "resolve", lambda path, repo=rlog.REPO:
                        {"kind": "lfs", "url": "x", "oid": oid, "size": len(body)})
    monkeypatch.setattr(rlog, "_open", lambda url, timeout=180: io.BytesIO(body))
    got = rlog.fetch_segment("dev/route/36", str(tmp_path))
    assert got["sha256_ok"] is True and got["bytes"] == len(body)
    # 缓存命中后再取，仍应校验通过（不是重新下载）
    assert rlog.fetch_segment("dev/route/36", str(tmp_path))["sha256"] == oid


def test_speed_signal_must_exist_in_dbc(monkeypatch):
    """没有匹配的速度信号就返回 None + 该 DBC 里真实存在的信号名，绝不按相似度编一个。"""
    cantools = pytest.importorskip("cantools")
    sig = cantools.database.can.Signal(name="SOME_OTHER", start=0, length=16)
    msg = cantools.database.can.Message(frame_id=100, name="MSG1", length=2, signals=[sig])
    db = cantools.database.can.Database([msg])
    monkeypatch.setattr(cantools.database, "load_file", lambda p: db)
    out = rlog.decode_speed("whatever.dbc", [(0, 0, 100, b"\x00\x64", 0, 0)])
    assert out["speed"] is None
    assert "SOME_OTHER" in out["signal_names"]


def test_matching_signal_is_actually_decoded(monkeypatch):
    """正向对照：信号存在时确实要解出数来，否则上一条的"拒绝"毫无意义。"""
    cantools = pytest.importorskip("cantools")
    sig = cantools.database.can.Signal(name="WHEEL_SPEED_FL", start=0, length=16)
    msg = cantools.database.can.Message(frame_id=100, name="MSG1", length=2, signals=[sig])
    db = cantools.database.can.Database([msg])
    monkeypatch.setattr(cantools.database, "load_file", lambda p: db)
    out = rlog.decode_speed("x.dbc", [(0, 0, 100, struct.pack("<H", 1234), 0, 0)])
    assert out["candidates"] == ["WHEEL_SPEED_FL"]
    # 未设换算系数时按原始值解出（cantools 46 的 Signal 用 conversion 承载 scale）
    assert out["speed"][0] == (0, 0, "WHEEL_SPEED_FL", 1234.0)


def test_accel_requires_declared_interval():
    with pytest.raises(rlog.RlogError):
        rlog.accel_from_speed([(0, 0, "WHEEL_SPEED_FL", 20.0), (0, 1, "WHEEL_SPEED_FL", 18.0)], None)


def test_accel_and_stats():
    pairs = [(0, i, "WHEEL_SPEED_FL", 20.0 - 0.5 * i) for i in range(5)]
    a = rlog.accel_from_speed(pairs, dt_s=0.1)
    assert a == [-5.0] * 4
    st = rlog.decel_stats(a)
    assert st["n"] == 4 and st["p50"] == 5.0 and st["max"] == 5.0


def test_stats_quantiles_ordered():
    st = rlog.decel_stats([-1.0, -3.0, -5.0, -7.0, -9.0, -2.0, -4.0, -6.0, -8.0, -0.5])
    assert st["p50"] <= st["p90"] <= st["p99"] <= st["max"]
    # 方向锁：90% 的分位必须是"较硬的那一档"，不能落到 0.5 这种轻刹车上
    assert st["p90"] >= 6.0 and st["max"] == 9.0


def test_stats_ignores_positive_and_zero():
    assert rlog.decel_stats([1.0, 0.0]) == {"n": 0}
    assert rlog.decel_stats([-2.0, 3.0])["n"] == 1


def test_open_accepts_request_without_double_wrapping(monkeypatch):
    """CI 真踩过：把 Request 再包一层 Request，urlopen 会报 unknown url type。"""
    seen = {}

    class Resp(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def fake_urlopen(obj, timeout=None):
        seen["obj"] = obj
        return Resp(b"")

    monkeypatch.setattr(rlog.urllib.request, "urlopen", fake_urlopen)
    req = urllib.request.Request("https://example.invalid/x", method="HEAD", headers=rlog.UA)
    with rlog._open(req) as r:
        r.read()
    assert isinstance(seen["obj"], urllib.request.Request)
    assert seen["obj"].get_method() == "HEAD"
    rlog._open("https://example.invalid/y")
    assert isinstance(seen["obj"], urllib.request.Request)


def test_probe_reports_unusable_path_without_crashing():
    p = rlog.probe_capnp(r"D:\definitely-not-opendbc-xyz")
    assert p["usable"] is False          # 这里必须是"报不可用"，不是把宿主进程带崩
