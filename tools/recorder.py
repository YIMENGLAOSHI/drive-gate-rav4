# -*- coding: utf-8 -*-
"""上车采集：从 CAN 总线读真实报文，写成带来源头的行驶记录。

只读总线，不写总线。**没有硬件就报错退出，绝不退化成假数据**——
本仓不留实验通道，宁可不跑也不能拿编的帧出数字。

依赖：pip install python-can cantools
DBC：用 opendbc（MIT）里对应车型的 .dbc 文件，通过 --dbc 传入；信号名以该文件为准，
     不在本仓凭记忆硬编码报文 ID。
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--interface", default="slcan", help="python-can 接口名（slcan/cantune/socketcan/pcan…）")
    ap.add_argument("--channel", required=True, help="端口或通道，例如 COM7 / vcan0")
    ap.add_argument("--dbc", help="opendbc 里该车型的 .dbc 路径；缺省则只存原始帧")
    ap.add_argument("--map", help="JSON：{'speed_kmh':'信号名','distance_m':'信号名','friction_mu':null}")
    ap.add_argument("--out", required=True)
    ap.add_argument("--seconds", type=float, default=10.0)
    a = ap.parse_args(argv)

    try:
        import can
    except ImportError:
        print("缺 python-can：pip install python-can cantools\n（拒绝在没总线时伪造记录）", file=sys.stderr)
        return 3

    dbmsg = None
    if a.dbc:
        if not os.path.exists(a.dbc):
            print(f"DBC 不存在：{a.dbc}", file=sys.stderr)
            return 3
        try:
            import cantools
            dbmsg = cantools.database.load_file(a.dbc)
        except ImportError:
            print("指定了 --dbc 但缺 cantools：pip install cantools", file=sys.stderr)
            return 3

    sig = {}
    if a.map:
        sig = json.load(open(a.map, encoding="utf-8"))

    frames, decoded = [], 0
    bus = can.Bus(interface=a.interface, channel=a.channel)
    t0 = time.time()
    try:
        for m in bus:
            row = {"ts_ms": int(m.timestamp * 1000), "can_id": m.arbitration_id,
                   "dlc": len(m.data), "data_hex": m.data.hex()}
            if dbmsg is not None:
                try:
                    d = dbmsg.decode_message(m.arbitration_id, m.data)
                    row["signals"] = {k: (float(v) if isinstance(v, (int, float)) else str(v)) for k, v in d.items()}
                    if sig.get("speed_kmh") and sig["speed_kmh"] in d:
                        row["speed_kmh"] = float(d[sig["speed_kmh"]])
                        decoded += 1
                except Exception:
                    pass
            frames.append(row)
            if time.time() - t0 >= a.seconds:
                break
    finally:
        bus.shutdown()

    if not frames:
        print("总线无报文：检查接线/通道/点火状态", file=sys.stderr)
        return 4

    header = {"header": True, "source": "can", "interface": a.interface, "channel": a.channel,
              "dbc": os.path.basename(a.dbc) if a.dbc else None,
              "captured": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "n_frames": len(frames),
              "n_speed_decoded": decoded}
    with open(a.out, "w", encoding="utf-8") as fh:
        fh.write(json.dumps(header, ensure_ascii=False) + "\n")
        for f in frames:
            fh.write(json.dumps(f, ensure_ascii=False) + "\n")

    print(f"写入 {a.out}：{len(frames)} 帧，其中 {decoded} 帧解出车速")
    if decoded == 0:
        print("尚无可裁决字段。下一步：用 opendbc 的 DBC 确认信号名，在 --map 里给出 "
              "speed_kmh 对应的信号名；距离量需由视觉/雷达提供，本仓不代造。", file=sys.stderr)
        return 5
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
