#!/usr/bin/env python3
# Copyright (c) 2026 BreezeKitte
# SPDX-License-Identifier: MIT

"""采样 / 长时间记录 / 在线 A-B 的纯逻辑（依赖注入，便于无真机单测）。

本模块不直接 import jlink-commander，也不打开任何进程：
  · layout_get(struct_name, layout_path, axf) -> {"byte_size": int, ...}
  · parse_fn(struct_name, buf, layout_path, base, axf) -> parse_struct_bytes 风格的 dict
  · assemble_fn(mem_text, addr, length) -> bytes
由 MCP 入口注入真实实现（复用 jlink-commander 的 parse_memory / core），
由 selftest 注入 mock 实现。这样"防错逻辑"与"硬件访问"彻底解耦。
"""

import csv
import datetime
import json
import math
import os
import struct
import time

from .state import StateError


class LengthError(ValueError):
    """读回长度不足 / 手工给了小于 byte_size 的长度。"""


# --------------------------------------------------------------------------
# 地区构建：长度一律来自 DWARF byte_size，禁止手算
# --------------------------------------------------------------------------
def build_regions(args, layout_get, resolve_global=None):
    """从 regions_spec 构建采样地区列表。

    regions_spec 每项：
        {"struct": "FOC_Controller",       # 必填，DWARF 结构名
         "global": "s_foc",                # 可选，全局变量名（配合 axf 解析地址）
         "addr": "0x20000364",             # 可选，显式地址（与 global 二选一）
         "name": "s_foc",                  # 可选，字段前缀/列名
         "length": 388}                    # 可选，读回长度；默认 = byte_size

    铁律：length 若小于 byte_size 直接拒绝——"只读一半再解析"是反复踩的坑。
    """
    specs = args.get("regions_spec") or []
    if not specs:
        raise ValueError("regions_spec 不能为空：至少指定一个要采样的结构/全局变量")
    axf = args.get("axf")
    layout_path = args.get("layout_path")
    regions = []
    for i, spec in enumerate(specs):
        sname = spec.get("struct")
        if not sname:
            raise ValueError("regions_spec[%d] 缺少 struct 名" % i)
        layout = layout_get(sname, layout_path, axf)
        byte_size = int(layout["byte_size"])
        read_len = int(spec["length"]) if spec.get("length") is not None else byte_size
        if read_len < byte_size:
            raise LengthError(
                "结构 %s 的 byte_size=%d，但 regions_spec[%d].length=%d —— "
                "长度不足会读到半截结构、解析出假数据（R12 铁律禁止手算/读一半）。"
                "请省略 length 让它自动取 byte_size，或给 >= byte_size 的值。"
                % (sname, byte_size, i, read_len))

        addr = spec.get("addr")
        if addr is None:
            g = spec.get("global") or sname
            if resolve_global is None:
                raise ValueError("regions_spec[%d] 未给 addr，且未配置 axf/global 解析" % i)
            addr = resolve_global(g)
        if addr is None:
            raise ValueError("regions_spec[%d] 的全局变量地址未解析到" % i)

        regions.append({
            "name": spec.get("name") or spec.get("global") or sname,
            "struct": sname,
            "addr": int(addr) if isinstance(addr, int) else int(str(addr), 0),
            "byte_size": byte_size,
            "read_len": read_len,
            "layout_path": layout_path,
            "axf": axf,
        })
    return regions


def _field_key(region, field_path, use_prefix):
    return ("%s.%s" % (region["name"], field_path)) if use_prefix else field_path


def capture_series(session, regions, parse_fn, assemble_fn,
                   duration_s=1.0, interval_ms=200,
                   prefix_fields=None, now_fn=None, sleep_fn=None):
    """在已 RUNNING 的会话上采集带字段名的时间序列。

    每帧：Sleep(interval_ms) -> mem <addr>,<read_len> NoHalt -> 解析。
    通过 session.send() 发命令，因此 g 后禁 connect/halt 守卫全程生效。
    """
    session.require_running()
    now_fn = now_fn or time.time
    duration_s = float(duration_s)
    interval_ms = int(interval_ms)
    if duration_s <= 0:
        raise ValueError("duration_s 必须 > 0")
    if interval_ms <= 0:
        raise ValueError("interval_ms 必须 > 0")
    n_frames = max(1, int(math.ceil(duration_s * 1000.0 / interval_ms)))

    use_prefix = (prefix_fields if prefix_fields is not None else len(regions) > 1)
    series = []
    field_meta = []
    # 元数据：一次解析即可拿到全部字段名/类型/Offset（长度来自 byte_size）
    for r in regions:
        field_meta.append({
            "region": r["name"], "struct": r["struct"],
            "addr": "0x%08X" % r["addr"],
            "byte_size": r["byte_size"], "read_len": r["read_len"],
            "fields": [],
        })

    for i in range(n_frames):
        if sleep_fn is not None:
            sleep_fn(interval_ms)
        t_ms = round(i * interval_ms, 3)
        now = now_fn()
        timestamp = datetime.datetime.fromtimestamp(now).isoformat(timespec="milliseconds")
        values = {}
        raw_hex = {}
        warnings = []
        for r, meta in zip(regions, field_meta):
            cmd = "mem 0x%08X,%d NoHalt" % (r["addr"], r["read_len"])
            out = session.send(cmd, timeout=30.0)
            buf = assemble_fn(out, r["addr"], r["read_len"])
            if len(buf) < r["byte_size"]:
                raise LengthError(
                    "读回长度不足：地区 %s 需要 %d 字节（DWARF byte_size），"
                    "实际只读到 %d 字节。请检查地址/接线/目标是否仍在运行。"
                    % (r["name"], r["byte_size"], len(buf)))
            parsed = parse_fn(r["struct"], buf, r["layout_path"], r["addr"], r["axf"])
            raw_hex[r["name"]] = buf.hex()
            for f in parsed.get("fields", []):
                key = _field_key(r, f.get("path") or f.get("name"), use_prefix)
                values[key] = f.get("value")
                if i == 0:
                    meta["fields"].append({
                        "key": key, "name": f.get("name"), "path": f.get("path"),
                        "type": f.get("type"), "offset": f.get("offset"),
                        "offset_hex": f.get("offset_hex"),
                    })
            for w in (parsed.get("warnings") or []):
                warnings.append({"region": r["name"], **w})
        series.append({
            "frame": i,
            "t_ms": t_ms,
            "timestamp": timestamp,
            "values": values,
            "raw_hex": raw_hex,
        })
    return {
        "session_id": session.session_id,
        "state": session.state,
        "duration_s": duration_s,
        "interval_ms": interval_ms,
        "frame_count": len(series),
        "regions": field_meta,
        "warnings": warnings,
        "series": series,
    }


# --------------------------------------------------------------------------
# 文件记录
# --------------------------------------------------------------------------
def _join_path(path):
    return os.path.abspath(os.path.expanduser(str(path)))


def write_record_files(result, path, fmt="csv"):
    """把 capture_series 的结果写成 CSV / JSON 文件，返回绝对路径列表。"""
    path = _join_path(path)
    parent = os.path.dirname(path)
    if parent and not os.path.isdir(parent):
        os.makedirs(parent, exist_ok=True)
    written = []
    fmt = (fmt or "csv").lower()

    if fmt in ("csv", "both"):
        csv_path = path if path.lower().endswith(".csv") or fmt == "csv" else path + ".csv"
        keys = []
        for m in result["regions"]:
            for f in m["fields"]:
                if f["key"] not in keys:
                    keys.append(f["key"])
        header = ["frame", "t_ms", "timestamp"] + keys + \
                 ["hex:" + r["region"] for r in result["regions"]]
        with open(csv_path, "w", newline="", encoding="utf-8-sig") as fp:
            w = csv.writer(fp)
            w.writerow(header)
            for s in result["series"]:
                row = [s["frame"], s["t_ms"], s["timestamp"]]
                row += [_jsonable(s["values"].get(k)) for k in keys]
                row += [s["raw_hex"].get(r["region"], "") for r in result["regions"]]
                w.writerow(row)
        written.append(csv_path)

    if fmt in ("json", "both"):
        json_path = path if path.lower().endswith(".json") or fmt == "json" else path + ".json"
        with open(json_path, "w", encoding="utf-8") as fp:
            json.dump(result, fp, ensure_ascii=False, indent=2, default=str)
        written.append(json_path)

    return written


def _jsonable(v):
    if isinstance(v, float) and (math.isnan(v) or math.isinf(v)):
        return "NaN" if math.isnan(v) else ("+Inf" if v > 0 else "-Inf")
    return v


# --------------------------------------------------------------------------
# 在线 A/B：写值打包（复用 jlink_write_ram 语义）
# --------------------------------------------------------------------------
def pack_value(value, width=4):
    """把 0x 十六进制 / 十进制整数 / 浮点打包成 width 字节整数（小端 IEEE754）。"""
    width = int(width)
    if width not in (1, 2, 4, 8):
        raise ValueError("width 必须是 1/2/4/8")
    if isinstance(value, str) and value.strip().lower().startswith("0x"):
        word = int(value.strip(), 16)
    elif isinstance(value, float) or (isinstance(value, str) and "." in str(value)):
        # 浮点按 IEEE754 float32 打包（与 jlink_write_ram 完全一致）
        word = struct.unpack("<I", struct.pack("<f", float(value)))[0]
    else:
        word = int(value)
    return word & ((1 << (width * 8)) - 1)


def make_ab_write(session, addr, value, width=4, parse_fn=None,
                  struct_name=None, layout_path=None, base=None, axf=None,
                  assemble_fn=None):
    """在同一会话里写 RAM 并读回验证（R6）：w<width> -> mem NoHalt -> 比对。

    写命令是 w1/w2/w4/w8，不含 connect/halt，守卫允许；读回用 mem NoHalt。
    """
    session.require_running()
    width = int(width)
    if width not in (1, 2, 4, 8):
        raise ValueError("width 必须是 1/2/4/8")
    addr = int(addr) if isinstance(addr, int) else int(str(addr), 0)
    word = pack_value(value, width)

    wcmd = "w%d 0x%08X,0x%0*X" % (width, addr, width * 2, word)
    wout = session.send(wcmd, timeout=15.0)
    rcmd = "mem 0x%08X,%d NoHalt" % (addr, width)
    rout = session.send(rcmd, timeout=15.0)
    if assemble_fn is None:
        # 简单解析：注入方通常会给真实 assemble_fn；此处仅兜底提取 hex
        raw = rout
        import re as _re
        toks = _re.findall(r"\b([0-9A-Fa-f]{2})\b", raw)
        readback = bytes(int(t, 16) for t in toks[:width])
    else:
        readback = assemble_fn(rout, addr, width)
    rb = int.from_bytes(readback[:width], "little") if len(readback) >= width else None
    result = {
        "session_id": session.session_id,
        "addr": "0x%08X" % addr,
        "width": width,
        "written": "0x%0*X" % (width * 2, word),
        "readback": ("0x%0*X" % (width * 2, rb)) if rb is not None else None,
        "match": rb == word,
        "write_out": wout,
        "readback_out": rout,
    }
    if not result["match"]:
        result["warning"] = ("写后读回不一致（R6）：可能目标仍在写该变量、"
                             "地址错误或宽度不匹配，请勿据此下结论。")
    return result
