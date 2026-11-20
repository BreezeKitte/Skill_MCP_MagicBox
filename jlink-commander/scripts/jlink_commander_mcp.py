#!/usr/bin/env python3
# Copyright (c) 2026 BreezeKitte
# SPDX-License-Identifier: MIT

"""jlink-commander MCP —— 把 J-Link Commander 调试技巧暴露成一组 stdio 工具。

工具分两类：
  · 不碰真机（安全）：jlink_selftest / jlink_build_script / jlink_dwarf_resolve
  · 访问真机（按需调用）：jlink_exec / jlink_flash / jlink_nohalt_sample /
                        jlink_write_ram / jlink_read_memory / jlink_save_memory /
                        jlink_verify_flash / jlink_erase_flash / jlink_hw_status /
                        jlink_read_registers
  · 持久会话（一次 connect，反复读写不复位）：jlink_session_open / _exec /
                        _status / _close
  · 内存读写支持宽度：读 mem8/mem16/mem32（width 8/16/32）；写 w1/w2/w4/w8（width 1/2/4/8）。

铁律（违反会读出假数据甚至误判固件故障，见 references/jlink_reference.md）：
  B20  Commander 的 connect 默认 reset type=NORMAL，必发 AIRCR.SYSRESETREQ 整片复位
       → 写 RAM 与采样必须在同一会话；要跨工具调用连续观测请用 jlink_session_*
       （一次 connect 的常驻会话）。不要试图"跳过复位"——已实机证伪：跳过复位后
       halt 把固件打断在脏状态，恢复运行即 LOCKUP（RCM_SSRS=0x200）。
  B22  电机控制 ISR 活跃时 halt 会触发 PDB SEQERR 伪影 → 稳态采样默认 NoHalt，绝不 halt。
  全程只用 Commander，禁用 J-Link GDB。
"""
import os
import re
import sys
import json
import struct
import tempfile
import datetime

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

# 离线依赖自举：vendor/*.whl → <skill>/.deps → sys.path。
# 必须在 import session（会 import winpty）之前执行；失败不致命，
# 只是持久会话不可用，其余 jlink_* 工具照常工作。
from jlink_commander.bootstrap import ensure_deps as _ensure_deps
_DEPS_REPORT = _ensure_deps()

from jlink_commander import session as jl_session
from jlink_commander import (
    resolve_exe, run_script, build_connect_lines,
    build_nohalt_sample_script, build_write_ram_script, build_flash_script,
    parse_mem_output, parse_mem32_output, assemble_region, resolve_globals, member_offset,
    resolve_elf, selftest,
    build_read_memory_script, build_savebin_script, build_verifybin_script,
    build_erase_script, build_regs_script, build_read_fault_script,
    decode_fault_registers,
    parse_mem_lines, assemble_region_lines, parse_intel_hex,
    build_verify_hex_script, compare_hex, PARSE_WIDTH,
)

# --------------------------------------------------------------------------
# 工具实现
# --------------------------------------------------------------------------

def t_selftest(args):
    return selftest(args.get("jlink_exe"))


def t_build_script(args):
    """根据参数生成 Commander 脚本文本（不执行），便于人工审阅/审批后再跑。"""
    kind = args.get("kind", "nohalt_sample")
    device = args.get("device", "S32K144")
    iface = str(args.get("iface", "1"))
    speed = int(args.get("speed", 4000))
    if kind == "connect":
        script = "\n".join(build_connect_lines(device, iface, speed)) + "\nq\n"
    elif kind == "flash":
        script = build_flash_script(args["hex_path"], device, iface, speed,
                                    args.get("reset_after", True))
    elif kind == "write_ram":
        script = build_write_ram_script(int(args["addr"], 0), int(args["value"], 0),
                                        device, iface, speed)
    elif kind == "nohalt_sample":
        regions = _regions_from_args(args)
        writes = _writes_from_args(args)
        script = build_nohalt_sample_script(
            regions, device, iface, speed, args.get("samples", 40),
            args.get("period_ms", 200), args.get("init_ms", 5000),
            args.get("flash_hex"), args.get("reset", False), writes,
            no_halt=not args.get("halt", False))
    else:
        raise ValueError("unknown kind: %s" % kind)
    return {"script": script}


def t_exec(args):
    """执行一段 Commander 命令列表（直接碰真机）。commands 为字符串列表。"""
    cmds = args.get("commands") or []
    if isinstance(cmds, str):
        cmds = cmds.splitlines()
    script = "\n".join(cmds) + "\nq\n"
    out = run_script(args.get("jlink_exe"), script, timeout=int(args.get("timeout", 600)))
    return {"output": out}


def t_flash(args):
    script = build_flash_script(args["hex_path"], args.get("device", "S32K144"),
                                str(args.get("iface", "1")), int(args.get("speed", 4000)),
                                args.get("reset_after", True))
    out = run_script(args.get("jlink_exe"), script, timeout=int(args.get("timeout", 600)))
    return {"output": out}


def t_dwarf_resolve(args):
    axf = args["axf"]
    globals_dict = args.get("globals") or {}
    member_paths = args.get("member_paths") or {}
    if not globals_dict:
        # 只解析显式给定的全局名
        names = set(args.get("names") or [])
        if names:
            globals_dict = {n: None for n in names}
    if not globals_dict and not member_paths:
        raise ValueError("需提供 globals（全局名->类型）或 names 或 member_paths")
    r = resolve_elf(axf, globals_dict, member_paths)
    return r


def t_parse_struct(args):
    """按 DWARF 布局缓存把一段内存 bytes 解析成带字段名的表（不碰硬件）。

    hex_data 与 mem_file 二选一；三层自检（总长不足 / 逐字段越界 / 非法 float）
    在 parse_memory 内完成。结构名不存在给相似候选；传 axf 时强校验 sha256。
    """
    # 局部 import：即便 parse_memory 不可用也不拖垮其它 jlink_* 工具
    from parse_memory import (
        ParseError, StructNotFound, decode_hex_text, parse_struct_bytes,
        DEFAULT_STRUCT_CACHE,
    )

    struct_name = args.get("struct_name")
    if not struct_name:
        raise ValueError("需提供 struct_name（如 FOC_Controller）")
    hex_data = args.get("hex_data")
    mem_file = args.get("mem_file")
    if not hex_data and not mem_file:
        raise ValueError("hex_data 与 mem_file 至少提供一个")

    if mem_file:
        if not os.path.isfile(mem_file):
            raise ValueError("mem_file 不存在: %s" % mem_file)
        with open(mem_file, "r", encoding="utf-8", errors="replace") as fp:
            text = fp.read()
        data_source = "文件: " + mem_file
    else:
        text = str(hex_data)
        data_source = "hex_data"

    # 容错：纯连续 hex / 0x 前缀 / "0xADDR: aa bb cc" 的 J-Link mem 输出 / 空格换行制表符
    buf = decode_hex_text(text)
    if not buf:
        return {"error": "未能从输入中提取任何 hex 字节，请检查 hex_data/mem_file 格式",
                "struct": struct_name, "data_source": data_source}

    base = None
    if args.get("base") is not None:
        base = int(str(args["base"]), 0)
    layout_path = args.get("layout_path") or DEFAULT_STRUCT_CACHE

    try:
        result = parse_struct_bytes(struct_name, buf, layout_path, base, args.get("axf"))
    except StructNotFound as exc:
        return {"error": str(exc), "struct": struct_name,
                "available_structs": exc.available,
                "similar_candidates": exc.candidates}
    except ParseError as exc:
        return {"error": str(exc), "struct": struct_name,
                "data_source": data_source, "buffer_length": len(buf)}
    result["data_source"] = data_source
    return result


# --- DWARF 扩展工具（纯静态，只读 ELF/AXF，不碰硬件）--------------------
def t_addr2line(args):
    """地址(十六进制) → 源文件:行号 + 所在函数名。HardFault PC 定位。"""
    from dwarf_extended import addr2line
    axf, addr = args.get("axf"), args.get("addr")
    if not axf or addr is None:
        return {"error": "需提供 axf 与 addr",
                "hint": "addr 用 0x 前缀十六进制，如 0x0000A758；Thumb 地址传奇/偶均可"}
    return addr2line(axf, addr)


def t_func_info(args):
    """函数名(子串模糊) → 入口/结束地址/size/参数/返回类型。"""
    from dwarf_extended import func_info
    axf, name = args.get("axf"), args.get("name")
    if not axf or not name:
        return {"error": "需提供 axf 与 name", "hint": "name 支持子串，如 'Foc'"}
    return func_info(axf, name, args.get("limit", 10))


def t_type_tree(args):
    """类型名 → 展开 typedef/struct/union/enum/数组/位域，树形 JSON。"""
    from dwarf_extended import type_tree
    axf, type_name = args.get("axf"), args.get("type_name")
    if not axf or not type_name:
        return {"error": "需提供 axf 与 type_name", "hint": "如 'OSEK_TCB'"}
    return type_tree(axf, type_name, args.get("max_depth", 8))


def t_var_location(args):
    """全局变量名 → DWARF location 表达式可读描述。"""
    from dwarf_extended import var_location
    axf, var_name = args.get("axf"), args.get("var_name")
    if not axf or not var_name:
        return {"error": "需提供 axf 与 var_name", "hint": "如 'OSEK_NumTasks'"}
    return var_location(axf, var_name, args.get("limit", 8))


def t_stack_trace(args):
    """CFI 帧布局描述（静态）；逐帧展开需实时寄存器+栈内存快照。"""
    from dwarf_extended import stack_trace
    axf, pc = args.get("axf"), args.get("pc")
    if not axf or pc is None:
        return {"error": "需提供 axf 与 pc", "hint": "pc 用 0x 前缀十六进制，如 0x0000A758"}
    return stack_trace(axf, pc, args.get("regs"), args.get("mem_dump"),
                       args.get("mem_base"), args.get("max_frames", 8))


def t_macro_info(args):
    """探测 .debug_macro/.debug_macinfo；不存在明确提示需 -g3 重编。"""
    from dwarf_extended import macro_info
    axf = args.get("axf")
    if not axf:
        return {"error": "需提供 axf", "hint": "宏信息需 -g3 编译"}
    return macro_info(axf)


def _regions_from_args(args):
    """从 axf+DWARF 自动建地区，或从显式 addr_map 建地区。返回 [(name,addr,len)]。"""
    axf = args.get("axf")
    if axf and (args.get("regions_spec") or args.get("globals")):
        r = resolve_elf(axf, args.get("globals") or {},
                        args.get("member_paths") or {})
        out = []
        for spec in (args.get("regions_spec") or []):
            g = spec["global"]
            base = r["globals"].get(g, {}).get("addr")
            if base is None:
                raise KeyError("global %s 未在 .axf 找到" % g)
            if "member" in spec:
                m = r["members"].get("%s.%s" % (g, spec["member"]))
                if m is None or "abs" not in m:
                    raise KeyError("member %s.%s 未解析" % (g, spec["member"]))
                addr = m["abs"]
            else:
                addr = base
            out.append((spec.get("name", g), addr, int(spec["length"])))
        return out
    # 显式地址表模式（不依赖 DWARF）
    amap = args.get("addr_map") or args.get("regions")
    if amap:
        return [(a.get("name", "r%d" % i), int(a["addr"], 0), int(a["length"]))
                for i, a in enumerate(amap)]
    raise ValueError("需提供 axf+regions_spec 或 addr_map")


def _writes_from_args(args):
    out = []
    for w in (args.get("writes") or []):
        addr = int(w["addr"], 0)
        v = w["value"]
        if isinstance(v, str) and v.lower().startswith("0x"):
            word = int(v, 16) & 0xFFFFFFFF
        elif isinstance(v, float) or (isinstance(v, str) and "." in v):
            word = struct.unpack("<I", struct.pack("<f", float(v)))[0]
        else:
            word = int(v) & 0xFFFFFFFF
        out.append((addr, word))
    return out


def _group_samples(rows, anchor_addr):
    cycles, cur = [], None
    for a, b in rows:
        if a == anchor_addr:
            if cur is not None:
                cycles.append(cur)
            cur = []
        if cur is not None:
            cur.append((a, b))
    if cur is not None:
        cycles.append(cur)
    return cycles


def _decode_fields(block_bytes, decode):
    out = {}
    for d in (decode or []):
        off = int(d["offset"])
        region = d.get("region")
        base = block_bytes.get(region, b"") if region else b""
        if len(base) < off + 4:
            continue
        t = d["type"]
        raw = base[off:off + 4]
        if t == "f32":
            val = struct.unpack_from("<f", raw)[0]
        elif t == "i32":
            val = struct.unpack_from("<i", raw)[0]
        elif t == "u32":
            val = struct.unpack_from("<I", raw)[0]
        elif t == "i16":
            val = struct.unpack_from("<h", base, off)[0]
        elif t == "u16":
            val = struct.unpack_from("<H", base, off)[0]
        elif t == "i8":
            val = struct.unpack_from("<b", base, off)[0]
        elif t == "u8":
            val = struct.unpack_from("<B", base, off)[0]
        else:
            continue
        if "scale" in d:
            val = val * d["scale"]
        out[d["name"]] = val
    return out


def t_nohalt_sample(args):
    """稳态 NoHalt 采样（核心技巧，默认不 halt 内核）。返回 CSV/JSON 路径与摘要。"""
    regions = _regions_from_args(args)
    writes = _writes_from_args(args)
    script = build_nohalt_sample_script(
        regions, args.get("device", "S32K144"), str(args.get("iface", "1")),
        int(args.get("speed", 4000)), args.get("samples", 40),
        args.get("period_ms", 200), args.get("init_ms", 5000),
        args.get("flash_hex"), args.get("reset", False), writes,
        no_halt=not args.get("halt", False))
    if args.get("dry"):
        return {"script": script}
    out = run_script(args.get("jlink_exe"), script, timeout=int(args.get("timeout", 600)))
    rows = parse_mem_output(out)
    anchor = regions[0][1]
    cycles = _group_samples(rows, anchor)

    # 默认输出到系统临时目录下的固定子目录，避免依赖运行 CWD（MCP 的 CWD 不可预期）
    outdir = args.get("outdir") or os.path.join(
        tempfile.gettempdir(), "jlink_commander_captures")
    os.makedirs(outdir, exist_ok=True)
    ts = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
    csv_path = os.path.join(outdir, "jlink_sample_%s.csv" % ts)
    json_path = os.path.join(outdir, "jlink_sample_%s.json" % ts)

    region_names = [n for n, _a, _l in regions]
    decode = args.get("decode")
    headers = region_names + ([d["name"] for d in decode] if decode else [])
    decoded = []
    with open(csv_path, "w") as f:
        f.write(",".join(headers) + "\n")
        for rows_i in cycles:
            block = {}
            for name, a, l in regions:
                block[name] = assemble_region(rows_i, a, l)
            rec = {n: block[n].hex() for n in region_names}
            if decode:
                rec.update(_decode_fields(block, decode))
            decoded.append(rec)
            f.write(",".join(str(rec.get(h, "")) for h in headers) + "\n")
    with open(json_path, "w") as f:
        json.dump({"regions": regions, "samples": decoded}, f, indent=2)

    return {
        "csv": csv_path,
        "json": json_path,
        "samples": len(decoded),
        "mem_blocks_parsed": len(rows),
        "script": script,
    }


def t_write_ram(args):
    """B20：同会话写 RAM + 读回。width 取 1/2/4/8（默认 4=w4）。返回写入值与读回。"""
    addr = int(args["addr"], 0)
    width = int(args.get("width", 4))
    if width not in (1, 2, 4, 8):
        raise ValueError("width 必须是 1/2/4/8")
    v = args["value"]
    if isinstance(v, str) and v.lower().startswith("0x"):
        word = int(v, 16) & ((1 << (width * 8)) - 1)
    elif isinstance(v, float) or (isinstance(v, str) and "." in v):
        word = struct.unpack("<I", struct.pack("<f", float(v)))[0]
    else:
        word = int(v) & ((1 << (width * 8)) - 1)
    script = build_write_ram_script(addr, word, args.get("device", "S32K144"),
                                     str(args.get("iface", "1")),
                                     int(args.get("speed", 4000)),
                                     readback_len=int(args.get("readback_len", width)),
                                     width=width, no_halt=not args.get("halt", False))
    out = run_script(args.get("jlink_exe"), script, timeout=int(args.get("timeout", 120)))
    rows = parse_mem_lines(out)
    block = assemble_region_lines(rows, addr, width, PARSE_WIDTH[width])
    if len(block) >= width:
        readback = int.from_bytes(block[:width], "little")
    else:
        readback = None
    return {"addr": "0x%08X" % addr, "width": width, "written": "0x%0*X" % (width * 2, word),
            "readback": ("0x%0*X" % (width * 2, readback)) if readback is not None else None,
            "match": readback == word, "output": out}


def t_read_memory(args):
    """单次读内存。width 取 8/16/32（默认 8=字节）。no_halt 默认 True（核运行时不冻结）。"""
    addr = int(args["addr"], 0)
    length = int(args.get("length", 4))
    width = int(args.get("width", 8))
    if width not in (8, 16, 32):
        raise ValueError("width 必须是 8/16/32")
    script = build_read_memory_script(addr, length, width,
                                      no_halt=not args.get("halt", False),
                                      device=args.get("device", "S32K144"),
                                      iface=str(args.get("iface", "1")),
                                      speed=int(args.get("speed", 4000)))
    if args.get("dry"):
        return {"script": script}
    out = run_script(args.get("jlink_exe"), script, timeout=int(args.get("timeout", 120)))
    rows = parse_mem_lines(out)
    block = assemble_region_lines(rows, addr, length, width)
    return {"addr": "0x%08X" % addr, "length": length, "width": width,
            "bytes_hex": block.hex(), "output": out}


def t_save_memory(args):
    """savebin：把目标内存区间存成 .bin 文件（离线分析 / Flash 备份）。"""
    addr = int(args["addr"], 0)
    length = int(args["length"])
    out_path = args["out_path"]
    script = build_savebin_script(addr, length, out_path,
                                  args.get("device", "S32K144"),
                                  str(args.get("iface", "1")),
                                  int(args.get("speed", 4000)))
    out = run_script(args.get("jlink_exe"), script, timeout=int(args.get("timeout", 120)))
    return {"addr": "0x%08X" % addr, "length": length, "out_path": out_path,
            "file_exists": os.path.isfile(out_path), "output": out}


def t_verify_flash(args):
    """R6 读回校验。.bin → verifybin；.hex → 解析后逐记录回读比对。"""
    fpath = args["file"]
    device = args.get("device", "S32K144")
    iface = str(args.get("iface", "1"))
    speed = int(args.get("speed", 4000))
    if fpath.lower().endswith(".bin"):
        addr = int(args.get("addr", "0"), 0)
        script = build_verifybin_script(fpath, addr, device, iface, speed)
        out = run_script(args.get("jlink_exe"), script, timeout=int(args.get("timeout", 120)))
        ok = "Verify OK" in out or "O.K." in out
        return {"file": fpath, "addr": "0x%08X" % addr, "verify_ok": ok, "output": out}
    elif fpath.lower().endswith((".hex", ".ihx")):
        records = parse_intel_hex(fpath)
        script = build_verify_hex_script(records, device, iface, speed)
        out = run_script(args.get("jlink_exe"), script, timeout=int(args.get("timeout", 600)))
        results = compare_hex(out, records)
        bad = [r for r in results if not r["match"]]
        all_ok = not bad
        # ⚠ 默认只回摘要。2436 条逐记录 + 原始脚本输出会把响应撑到 61.9 万字符，
        # 直接超过调用方 token 上限（2026-11-16 实测）。需要全量明细请传 verbose=true。
        resp = {"file": fpath, "records": len(results), "all_match": all_ok,
                "mismatch_count": len(bad),
                "first_mismatches": bad[:10]}
        if args.get("verbose"):
            resp["results"] = results
            resp["output"] = out
        else:
            resp["output_tail"] = out[-800:]
        return resp
    else:
        raise ValueError("仅支持 .bin 或 .hex 校验")


def t_erase_flash(args):
    """erase：擦除 Flash。不传 addr/length=整片擦除；否则区间擦除。"""
    addr = int(args["addr"], 0) if args.get("addr") is not None else None
    length = int(args["length"]) if args.get("length") is not None else None
    if (addr is None) != (length is None):
        raise ValueError("addr 与 length 必须同时提供或同时省略")
    script = build_erase_script(addr, length, args.get("device", "S32K144"),
                                str(args.get("iface", "1")),
                                int(args.get("speed", 4000)))
    out = run_script(args.get("jlink_exe"), script, timeout=int(args.get("timeout", 300)))
    return {"addr": ("0x%08X" % addr) if addr is not None else None,
            "length": length, "output": out}


def t_hw_status(args):
    """ShowHWStatus：读 J-Link 硬件状态，重点是 VTref（目标供电电压）与 ITarget。
    只连 probe、**不发 connect**——目标断电时 VTref 读到 0.000V 正是"上电前预检"
    想要的答案。2026-11-16 验证发现：原来复用了 build_connect_lines()（含 connect），
    电源关着就报 `Target voltage too low / Could not connect`，与该工具的用途直接矛盾。"""
    lines = [
        "device %s" % args.get("device", "S32K144"),
        "si %s" % str(args.get("iface", "1")),
        "speed %d" % int(args.get("speed", 4000)),
        "ShowHWStatus",
        "q",
    ]
    out = run_script(args.get("jlink_exe"), "\n".join(lines) + "\n",
                     timeout=int(args.get("timeout", 60)))
    # 顺手把 VTref 抠出来，方便调用方直接判"目标是否已供电"
    m = re.search(r"VTref\s*=\s*([0-9.]+)\s*V", out)
    vtref = float(m.group(1)) if m else None
    return {"vtref_v": vtref,
            "target_powered": (vtref is not None and vtref > 1.0),
            "output": out}


def t_read_registers(args):
    """regs：显示 CPU 寄存器。注意 regs 会隐式 halt 内核，仅用于固件已停（故障/断点后）
    或可接受短暂冻结的场景，勿在 ISR 活跃时用于稳态观测（见 B22）。"""
    script = build_regs_script(args.get("device", "S32K144"),
                               str(args.get("iface", "1")),
                               int(args.get("speed", 4000)))
    out = run_script(args.get("jlink_exe"), script, timeout=int(args.get("timeout", 60)))
    return {"output": out}


# --------------------------------------------------------------------------
# 工具清单（MCP tools/list）
# --------------------------------------------------------------------------
def _conn_tail_script(args, extra):
    device = args.get("device", "S32K144")
    iface = str(args.get("iface", "1"))
    speed = int(args.get("speed", 4000))
    lines = build_connect_lines(device, iface, speed)
    lines += extra
    lines.append("q")
    return "\n".join(lines) + "\n"


def t_reset(args):
    """复位：connect → r → [g]。reset_after=True(默认) 末位 g 让固件跑起来；
    False 则停在复位向量（halt 态）。碰真机。"""
    extra = ["r"]
    if args.get("reset_after", True):
        extra.append("g")
    script = _conn_tail_script(args, extra)
    if args.get("dry"):
        return {"script": script}
    out = run_script(args.get("jlink_exe"), script, timeout=int(args.get("timeout", 60)))
    return {"reset_after": bool(args.get("reset_after", True)), "output": out}


def t_halt(args):
    """halt：connect → h（冻结内核，停电机）。仅用于已停/故障后可接受短暂冻结的观测。
    注意：会停电机，勿在需要电机运行的稳态用。碰真机。"""
    script = _conn_tail_script(args, ["h"])
    if args.get("dry"):
        return {"script": script}
    out = run_script(args.get("jlink_exe"), script, timeout=int(args.get("timeout", 60)))
    return {"output": out}


def t_resume(args):
    """resume：connect → g（释放内核，电机恢复运行）。碰真机。"""
    script = _conn_tail_script(args, ["g"])
    if args.get("dry"):
        return {"script": script}
    out = run_script(args.get("jlink_exe"), script, timeout=int(args.get("timeout", 60)))
    return {"output": out}


def t_read_fault_registers(args):
    """读并解码 Cortex-M fault 寄存器（CFSR/HFSR/DFSR/MMFAR/BFAR）。默认 NoHalt。"""
    no_halt = not args.get("halt", False)
    script = build_read_fault_script(device=args.get("device", "S32K144"),
                                     iface=str(args.get("iface", "1")),
                                     speed=int(args.get("speed", 4000)),
                                     no_halt=no_halt)
    if args.get("dry"):
        return {"script": script}
    out = run_script(args.get("jlink_exe"), script, timeout=int(args.get("timeout", 60)))
    rows = parse_mem32_output(out)  # [(addr_int, word_int), ...] —— mem32 是 8 位十六进制字
    rows_sorted = sorted(rows)  # 按地址升序：CFSR/HFSR/DFSR/MMFAR/BFAR
    vals = [w for _a, w in rows_sorted]
    if len(vals) < 5:
        return {"error": "未读全 5 个 fault 寄存器(读到 %d)" % len(vals), "output": out,
                "rows": ["0x%08X" % a for a, _ in rows_sorted]}
    cfsr, hfsr, dfsr, mmfar, bfar = vals
    decoded = decode_fault_registers(cfsr, hfsr, dfsr, mmfar, bfar)
    decoded["output"] = out
    return decoded


TOOLS = [
    {"name": "jlink_selftest",
     "description": "环境自检：检查 JLink.exe 是否存在、版本探针（不连真机）、pyelftools 是否可用。安全，无硬件访问。",
     "inputSchema": {"type": "object", "properties": {
         "jlink_exe": {"type": "string", "description": "可选覆盖 JLink 可执行文件路径（默认 JLINK_EXE，否则自动探测最新 SEGGER 安装，最后回退默认路径）"}}}},
    {"name": "jlink_build_script",
     "description": "根据参数生成 Commander 脚本文本（不执行），便于人工审阅后再跑。kind: connect/flash/write_ram/nohalt_sample。",
     "inputSchema": {"type": "object", "properties": {
         "kind": {"type": "string", "enum": ["connect", "flash", "write_ram", "nohalt_sample"]},
         "device": {"type": "string"}, "iface": {"type": "string", "description": "1=SWD 0=JTAG"},
         "speed": {"type": "integer", "description": "kHz"},
         "hex_path": {"type": "string"}, "addr": {"type": "string"}, "value": {"type": "string"},
         "samples": {"type": "integer"}, "period_ms": {"type": "integer"}, "init_ms": {"type": "integer"},
         "axf": {"type": "string"}, "addr_map": {"type": "array"},
         "writes": {"type": "array"}, "flash_hex": {"type": "string"}, "halt": {"type": "boolean"}}}},
    {"name": "jlink_exec",
     "description": "执行一段 Commander 命令列表（直接碰真机）。commands 为字符串或字符串列表。慎用。",
     "inputSchema": {"type": "object", "properties": {
         "commands": {"type": "array", "items": {"type": "string"},
                      "description": "Commander 命令，如 ['device S32K144','si 1','speed 4000','connect','r','q']"},
         "jlink_exe": {"type": "string"}, "timeout": {"type": "integer"}}}},
    {"name": "jlink_flash",
     "description": "烧录固件：connect → r → loadfile → r → (g)。会复位并覆盖 Flash。碰真机。",
     "inputSchema": {"type": "object", "properties": {
         "hex_path": {"type": "string", "description": ".hex 烧录文件路径"},
         "device": {"type": "string"}, "iface": {"type": "string"}, "speed": {"type": "integer"},
         "reset_after": {"type": "boolean"}, "jlink_exe": {"type": "string"}, "timeout": {"type": "integer"}}}},
    {"name": "jlink_dwarf_resolve",
     "description": "解析 ELF/AXF：从 DWARF 取全局变量基址与结构体成员绝对地址（R6 地址重算依据）。只读文件，不碰硬件。",
     "inputSchema": {"type": "object", "properties": {
         "axf": {"type": "string", "description": ".axf/.elf 路径"},
         "globals": {"type": "object", "description": "{全局名: 静态类型名或 null}"},
         "member_paths": {"type": "object", "description": "{全局名: [[label,[path...]],...]}"},
         "names": {"type": "array", "items": {"type": "string"}, "description": "仅解析这些全局的基址"}}}},
    {"name": "jlink_parse_struct",
     "description": "按 DWARF 布局缓存把一段内存解析成带字段名的表（不碰硬件）：hex_data 或 mem_file 二选一。"
                    "三层自检：buffer 总长不足 / 逐字段越界 / 非法 float(NaN/Inf/|v|>1e6) 均明确报错或警告，"
                    "不再手算 offset。结构名输错会给出相似候选；传 axf 时校验布局缓存里的 sha256，不一致坚决拒绝。"
                    "返回每个字段的 name/type/value/display/offset/offset_hex/address 及顶层 warnings。",
     "inputSchema": {"type": "object", "properties": {
         "struct_name": {"type": "string", "description": "结构体名，如 FOC_Controller（必填）"},
         "hex_data": {"type": "string", "description": "hex 字符串，容错：纯连续 hex、0x 前缀、J-Link mem 输出 '0xADDR: aa bb cc'、空格/换行/制表符"},
         "mem_file": {"type": "string", "description": "含 J-Link mem 读回文本的文件路径（与 hex_data 二选一）"},
         "layout_path": {"type": "string", "description": "结构布局缓存 JSON（默认 scripts/foc_layout_breeze_gd3000.json）"},
         "base": {"type": "string", "description": "读回起始地址如 0x20000364，仅用于显示字段地址"},
         "axf": {"type": "string", "description": "可选：提供时校验布局缓存里的 axf sha256，不一致明确拒绝"}},
         "required": ["struct_name"]}},
    {"name": "jlink_addr2line",
     "description": "地址→源文件:行号+所在函数名（.debug_line line program，纯静态不碰硬件）。"
                    "Cortex-M Thumb 地址传奇/偶均可；返回 file/line/column/function/decl_line/compile_unit。"
                    "HardFault PC 定位最实用。",
     "inputSchema": {"type": "object", "properties": {
         "axf": {"type": "string", "description": ".axf/.elf 路径"},
         "addr": {"type": "string", "description": "十六进制地址，如 0x0000A758"}},
         "required": ["axf", "addr"]}},
    {"name": "jlink_func_info",
     "description": "函数名（支持子串模糊）→ 入口/结束地址/size/参数名与类型/返回类型。"
                    "从 DWARF subprogram DIE 提取，并与 .symtab 交叉核对（Thumb 位归一化）。纯静态。",
     "inputSchema": {"type": "object", "properties": {
         "axf": {"type": "string"},
         "name": {"type": "string", "description": "函数名或子串"},
         "limit": {"type": "integer", "description": "最多返回条数（默认 10）"}},
         "required": ["axf", "name"]}},
    {"name": "jlink_type_tree",
     "description": "类型名 → 完整展开 typedef/struct/union/enum/数组/位域，输出树形 JSON"
                    "（含成员 offset/size/位宽）。匿名结构通过 typedef 定位；自引用有深度截断。纯静态。",
     "inputSchema": {"type": "object", "properties": {
         "axf": {"type": "string"},
         "type_name": {"type": "string", "description": "类型名或子串，如 OSEK_TCB"},
         "max_depth": {"type": "integer", "description": "最大展开深度（默认 8）"}},
         "required": ["axf", "type_name"]}},
    {"name": "jlink_var_location",
     "description": "全局变量名 → DWARF location 表达式可读描述：.data/.bss 绝对地址+section，"
                    "或寄存器/帧基址偏移/位置列表。优化后位置随 PC 变化会明确说明，不伪造。纯静态。",
     "inputSchema": {"type": "object", "properties": {
         "axf": {"type": "string"},
         "var_name": {"type": "string", "description": "变量名或子串"},
         "limit": {"type": "integer", "description": "最多返回条数（默认 8）"}},
         "required": ["axf", "var_name"]}},
    {"name": "jlink_stack_trace",
     "description": "给定 PC 的 CFI 帧布局描述（基于 .debug_frame，纯静态）："
                    "FDE 范围、CIE 对齐因子/返回地址寄存器、CFA 规则与已保存寄存器。"
                    "注意：逐帧回溯必须实时寄存器+栈内存，本工具接收 regs/mem_dump 作为可选输入，"
                    "不假装能脱离硬件完成完整回溯。",
     "inputSchema": {"type": "object", "properties": {
         "axf": {"type": "string"},
         "pc": {"type": "string", "description": "故障 PC，0x 前缀十六进制"},
         "regs": {"type": "object", "description": "可选寄存器快照，如 {\"13\":\"0x20001000\",\"14\":\"0x0000A75B\"}"},
         "mem_dump": {"type": "string", "description": "可选栈内存 hex 文本"},
         "mem_base": {"type": "string", "description": "mem_dump 对应起始地址"},
         "max_frames": {"type": "integer", "description": "最多描述帧数（默认 8）"}},
         "required": ["axf", "pc"]}},
    {"name": "jlink_macro_info",
     "description": "探测 .debug_macro/.debug_macinfo 是否存在；不存在明确返回需用 -g3 重新编译，不伪造宏。纯静态。",
     "inputSchema": {"type": "object", "properties": {
         "axf": {"type": "string"}},
         "required": ["axf"]}},
    {"name": "jlink_nohalt_sample",
     "description": "稳态 NoHalt 采样（核心技巧）：connect→g→Sleep(init_ms)→[w4 在线单变量]→循环(Sleep+mem NoHalt)→q。默认不 halt 内核（B22）。支持 axf+regions_spec 自动建地区，或显式 addr_map。可选 decode 字段表把原始字节解成数值。碰真机。",
     "inputSchema": {"type": "object", "properties": {
         "device": {"type": "string"}, "iface": {"type": "string"}, "speed": {"type": "integer"},
         "samples": {"type": "integer", "description": "采样帧数"},
         "period_ms": {"type": "integer", "description": "帧间隔 ms"},
         "init_ms": {"type": "integer", "description": "启动后首帧前等待 ms（默认 5000，避免打断 ISR）"},
         "flash_hex": {"type": "string", "description": "采样前先烧录"},
         "axf": {"type": "string", "description": "用于 DWARF 自动解析地区"},
         "globals": {"type": "object"}, "member_paths": {"type": "object"},
         "regions_spec": {"type": "array", "description": "[{global, member?, length, name?}]"},
         "addr_map": {"type": "array", "description": "[{name, addr, length}] 显式地址表"},
         "writes": {"type": "array", "description": "在线单变量 A/B [{addr, value(0x..或float)}]"},
         "decode": {"type": "array", "description": "[{region, type, offset, name, scale?}] 数值解码"},
         "outdir": {"type": "string"}, "halt": {"type": "boolean", "description": "true=改用 halt 模式（危险，电机 ISR 活跃时勿用）"},
         "dry": {"type": "boolean", "description": "只返回脚本不执行"}, "timeout": {"type": "integer"}}}},
    {"name": "jlink_write_ram",
     "description": "B20：同一会话内写 RAM 字并读回校验（connect→g→wN→mem→q）。width 取 1/2/4/8（默认 4=w4），解决 connect 复位冲掉独立写入的问题。碰真机。",
     "inputSchema": {"type": "object", "properties": {
         "addr": {"type": "string", "description": "32 位地址，0x..."},
         "value": {"type": "string", "description": "0x 十六进制或浮点（按 IEEE754 打包成字）"},
         "width": {"type": "integer", "enum": [1, 2, 4, 8], "description": "写位宽：1/2/4/8 对应 w1/w2/w4/w8"},
         "readback_len": {"type": "integer", "description": "读回字节数（默认=width）"},
         "halt": {"type": "boolean", "description": "true=halt 后写读（危险）"},
         "device": {"type": "string"}, "iface": {"type": "string"}, "speed": {"type": "integer"},
         "jlink_exe": {"type": "string"}, "timeout": {"type": "integer"}}}},
    {"name": "jlink_read_memory",
     "description": "单次读内存，默认 NoHalt（核运行时不冻结）。width 取 8/16/32（默认 8=字节；16=mem16 半字；32=mem32 字）。碰真机。",
     "inputSchema": {"type": "object", "properties": {
         "addr": {"type": "string"}, "length": {"type": "integer", "description": "字节数"},
         "width": {"type": "integer", "enum": [8, 16, 32], "description": "读位宽：8/16/32"},
         "halt": {"type": "boolean", "description": "true=halt 后读（危险）"},
         "dry": {"type": "boolean", "description": "只返回脚本不执行"},
         "device": {"type": "string"}, "iface": {"type": "string"}, "speed": {"type": "integer"},
         "jlink_exe": {"type": "string"}, "timeout": {"type": "integer"}}}},
    {"name": "jlink_save_memory",
     "description": "savebin：把目标内存区间存成 .bin 文件（离线分析 / Flash 备份）。语法 SaveBin <file>,<addr>,<NumBytes>。碰真机。",
     "inputSchema": {"type": "object", "properties": {
         "addr": {"type": "string"}, "length": {"type": "integer", "description": "字节数"},
         "out_path": {"type": "string", "description": "输出 .bin 路径"},
         "device": {"type": "string"}, "iface": {"type": "string"}, "speed": {"type": "integer"},
         "jlink_exe": {"type": "string"}, "timeout": {"type": "integer"}}}},
    {"name": "jlink_verify_flash",
     "description": "R6 读回校验：.bin 用 verifybin 校验；.hex 解析后逐记录回读比对（all_match）。烧录后必做。"
                    "默认只返回摘要（records/all_match/mismatch_count/first_mismatches），"
                    "因为全量明细可达数十万字符；要完整 results 与原始输出请传 verbose=true。碰真机。",
     "inputSchema": {"type": "object", "properties": {
         "file": {"type": "string", "description": ".bin 或 .hex 文件路径"},
         "addr": {"type": "string", "description": ".bin 校验起始地址（默认 0）"},
         "verbose": {"type": "boolean", "description": "true=返回全部逐记录结果与原始输出（体积大）"},
         "device": {"type": "string"}, "iface": {"type": "string"}, "speed": {"type": "integer"},
         "jlink_exe": {"type": "string"}, "timeout": {"type": "integer"}}}},
    {"name": "jlink_erase_flash",
     "description": "erase：擦除 Flash。addr 与 length 同时省略=整片擦除；同时提供=区间擦除（Erase <SAddr>,<EAddr>）。碰真机。",
     "inputSchema": {"type": "object", "properties": {
         "addr": {"type": "string", "description": "起始地址（与 length 配对）"},
         "length": {"type": "integer", "description": "字节数（与 addr 配对）"},
         "device": {"type": "string"}, "iface": {"type": "string"}, "speed": {"type": "integer"},
         "jlink_exe": {"type": "string"}, "timeout": {"type": "integer"}}}},
    {"name": "jlink_hw_status",
     "description": "ShowHWStatus：读 J-Link 硬件状态，重点是 VTref（目标供电电压）与 ITarget。无需目标板供电（probe 在 USB 即可），适合台架动作前电源预检。碰真机（仅 probe）。",
     "inputSchema": {"type": "object", "properties": {
         "device": {"type": "string"}, "iface": {"type": "string"},
         "jlink_exe": {"type": "string"}, "timeout": {"type": "integer"}}}},
    {"name": "jlink_read_registers",
     "description": "regs：显示 CPU 寄存器（R0-R15/xPSR/MSP/PSP/LR/PC）。注意会隐式 halt 内核，仅用于固件已停（故障/断点后）或可接受短暂冻结时，勿在 ISR 活跃稳态观测用（见 B22）。碰真机。",
     "inputSchema": {"type": "object", "properties": {
         "device": {"type": "string"}, "iface": {"type": "string"}, "speed": {"type": "integer"},
         "jlink_exe": {"type": "string"}, "timeout": {"type": "integer"}}}},
    {"name": "jlink_reset",
     "description": "复位：connect → r → [g]。reset_after=True(默认) 末位 g 让固件跑起来；False 则停在复位向量(halt 态)。碰真机。",
     "inputSchema": {"type": "object", "properties": {
         "reset_after": {"type": "boolean", "description": "末位 g 释放内核(默认 true)"},
         "device": {"type": "string"}, "iface": {"type": "string"}, "speed": {"type": "integer"},
         "jlink_exe": {"type": "string"}, "timeout": {"type": "integer"}, "dry": {"type": "boolean"}}}},
    {"name": "jlink_halt",
     "description": "halt：connect → h（冻结内核，停电机）。仅用于已停/故障后可接受短暂冻结的观测。会停电机。碰真机。",
     "inputSchema": {"type": "object", "properties": {
         "device": {"type": "string"}, "iface": {"type": "string"}, "speed": {"type": "integer"},
         "jlink_exe": {"type": "string"}, "timeout": {"type": "integer"}, "dry": {"type": "boolean"}}}},
    {"name": "jlink_resume",
     "description": "resume：connect → g（释放内核，电机恢复运行）。碰真机。",
     "inputSchema": {"type": "object", "properties": {
         "device": {"type": "string"}, "iface": {"type": "string"}, "speed": {"type": "integer"},
         "jlink_exe": {"type": "string"}, "timeout": {"type": "integer"}, "dry": {"type": "boolean"}}}},
    {"name": "jlink_read_fault_registers",
     "description": "读并解码 Cortex-M fault 寄存器（CFSR/HFSR/DFSR/MMFAR/BFAR），定位 HardFault/总线/MemManage 根因。默认 NoHalt(核运行时不冻结)。halt=True 则先 h 再读。碰真机。",
     "inputSchema": {"type": "object", "properties": {
         "halt": {"type": "boolean", "description": "true=先 halt 再读(精确快照)"},
         "device": {"type": "string"}, "iface": {"type": "string"}, "speed": {"type": "integer"},
         "jlink_exe": {"type": "string"}, "timeout": {"type": "integer"}, "dry": {"type": "boolean"}}}},
    {"name": "jlink_session_open",
     "description": "【持久会话·开】启动常驻 JLink.exe（ConPTY 后端）→ device/si/speed → connect →（go 时）g。"
                    "整个调试过程只 connect 这一次，之后用 jlink_session_exec 反复读写都不会再复位——这是观察运行中固件的唯一正确姿势。"
                    "注意：connect 自身按 J-Link 默认 reset type NORMAL 会复位目标一次，这是必要且正确的起点（VC_CORERESET 停在复位向量第一条指令前）；"
                    "试图跳过复位会因 halt 把固件打断在脏状态、恢复后 LOCKUP（已实机证伪，见 attach_noreset_DISPROVED.JLinkScript）。"
                    "会话占用探针期间，其它 jlink_* 一次性工具会抢不到探针（它们各自 spawn 新进程），不要混用。碰真机。",
     "inputSchema": {"type": "object", "properties": {
         "session_id": {"type": "string", "description": "会话名（默认 default）"},
         "device": {"type": "string"}, "iface": {"type": "string"}, "speed": {"type": "integer"},
         "go": {"type": "boolean", "description": "connect 后发 g 释放内核（默认 true）"},
         "connect_timeout": {"type": "number", "description": "connect 超时秒（默认 40）"},
         "cwd": {"type": "string", "description": "JLink.exe 工作目录（默认系统临时目录）"},
         "jlink_exe": {"type": "string"}}}},
    {"name": "jlink_session_exec",
     "description": "【持久会话·执行】在同一条已建立的连接里按序执行命令，返回每条输出；不触发 connect，故不复位。"
                    "常用：`mem 0x20000064,20 NoHalt`（不 halt 读内存，B22）、`w4 addr,val`、`Sleep 500`、`g`、`h`、`Regs`、`RSetType 0`。碰真机。",
     "inputSchema": {"type": "object", "properties": {
         "commands": {"type": "array", "items": {"type": "string"},
                      "description": "Commander 命令列表，按序执行"},
         "session_id": {"type": "string"},
         "timeout": {"type": "number", "description": "单条命令超时秒（默认 25）"}}}},
    {"name": "jlink_session_status",
     "description": "【持久会话·状态】报告会话是否存活、存活秒数、已执行命令数、最后一条命令。不传 session_id 则列出全部会话。不碰真机。",
     "inputSchema": {"type": "object", "properties": {
         "session_id": {"type": "string"}}}},
    {"name": "jlink_session_close",
     "description": "【持久会话·关】（可选）g 释放内核 → q → 终止进程。resume=True(默认) 会让固件继续跑（电机可能转动）；"
                    "要安全停机应传 resume=false，或先断电源再关会话。碰真机。",
     "inputSchema": {"type": "object", "properties": {
         "session_id": {"type": "string"},
         "resume": {"type": "boolean", "description": "关闭前发 g 释放内核（默认 true）"}}}},
]

# --------------------------------------------------------------------------
# 持久会话（完整因果链见 jlink_commander/session.py 顶部注释）
# 核心事实：Commander 的 connect 默认 reset type=NORMAL，必发 AIRCR.SYSRESETREQ。
# 复位本身是对的（给固件确定起点）；错的是"每次观测都 connect 一次"。
# 跳过复位反而让 halt 打断的脏状态恢复 → LOCKUP（已实机证伪）。
# 正解：一次 connect 的常驻会话。
# --------------------------------------------------------------------------
def t_session_open(args):
    """open：启常驻 JLink.exe（ConPTY）→ device/si/speed → connect → (go 时) g。"""
    sid = args.get("session_id") or "default"
    old = jl_session.get(sid)
    if old is not None:
        raise RuntimeError(
            "会话 %r 已存在（存活 %ss，已执行 %d 条命令）。"
            "先 jlink_session_close，或换一个 session_id。"
            % (sid, old.age_s(), old.cmd_count))
    exe = resolve_exe(args.get("jlink_exe"))
    device = args.get("device", "S32K144")
    iface = str(args.get("iface", "1"))
    speed = int(args.get("speed", 4000))
    go = args.get("go", True)
    steps = []
    sess = jl_session.JLinkSession(exe, cwd=args.get("cwd"))
    try:
        for cmd in ("device %s" % device, "si %s" % iface, "speed %d" % speed):
            steps.append({"cmd": cmd, "out": sess.send(cmd, timeout=15)})
        steps.append({"cmd": "connect",
                      "out": sess.send("connect",
                                       timeout=float(args.get("connect_timeout", 40)))})
        if go:
            steps.append({"cmd": "g", "out": sess.send("g", timeout=10)})
    except Exception:
        try:
            sess.close(resume_cpu=False)
        except Exception:
            pass
        raise
    jl_session.put(sid, sess)
    return {"session_id": sid, "exe": exe, "device": device,
            "iface": iface, "speed": speed, "go": bool(go),
            "steps": steps,
            "note": "connect 已执行一次（J-Link 默认 reset type NORMAL，会复位目标）。"
                    "此后同一会话内的读写不再触发 connect，故不再复位。"}


def t_session_exec(args):
    """exec：在已建立的连接里按序执行命令，返回每条输出（不再复位）。"""
    sid = args.get("session_id") or "default"
    sess = jl_session.get(sid)
    if sess is None:
        raise RuntimeError("会话 %r 不存在或已结束。先 jlink_session_open。" % sid)
    cmds = args.get("commands") or []
    if isinstance(cmds, str):
        cmds = [c for c in cmds.splitlines() if c.strip()]
    timeout = float(args.get("timeout", 25))
    results = []
    for c in cmds:
        results.append({"cmd": c, "out": sess.send(c, timeout=timeout)})
    return {"session_id": sid, "age_s": sess.age_s(),
            "cmds_total": sess.cmd_count, "results": results}


def t_session_status(args):
    """status：报告会话存活情况（不碰真机）。"""
    sid = args.get("session_id")
    if sid:
        s = jl_session.get(sid)
        if s is None:
            return {"session_id": sid, "alive": False,
                    "note": "不存在或已结束（MCP 重启后需重新 open）"}
        return {"session_id": sid, "alive": True, "age_s": s.age_s(),
                "cmds": s.cmd_count, "exe": s.exe,
                "last": (s.history[-1] if s.history else None)}
    alls = jl_session.list_sessions()
    return {"sessions": alls, "count": len(alls)}


def t_session_close(args):
    """close：(可选 g) → q → 终止进程。"""
    sid = args.get("session_id") or "default"
    s = jl_session.get(sid)
    if s is None:
        return {"session_id": sid, "closed": False, "note": "会话不存在或已结束"}
    resume = args.get("resume", True)
    note = s.close(resume_cpu=resume)
    jl_session.drop(sid)
    return {"session_id": sid, "closed": True, "resume_cpu": bool(resume), "note": note}


DISPATCH = {
    "jlink_selftest": t_selftest,
    "jlink_build_script": t_build_script,
    "jlink_exec": t_exec,
    "jlink_flash": t_flash,
    "jlink_dwarf_resolve": t_dwarf_resolve,
    "jlink_parse_struct": t_parse_struct,
    "jlink_addr2line": t_addr2line,
    "jlink_func_info": t_func_info,
    "jlink_type_tree": t_type_tree,
    "jlink_var_location": t_var_location,
    "jlink_stack_trace": t_stack_trace,
    "jlink_macro_info": t_macro_info,
    "jlink_nohalt_sample": t_nohalt_sample,
    "jlink_write_ram": t_write_ram,
    "jlink_read_memory": t_read_memory,
    "jlink_save_memory": t_save_memory,
    "jlink_verify_flash": t_verify_flash,
    "jlink_erase_flash": t_erase_flash,
    "jlink_hw_status": t_hw_status,
    "jlink_read_registers": t_read_registers,
    "jlink_reset": t_reset,
    "jlink_halt": t_halt,
    "jlink_resume": t_resume,
    "jlink_read_fault_registers": t_read_fault_registers,
    "jlink_session_open": t_session_open,
    "jlink_session_exec": t_session_exec,
    "jlink_session_status": t_session_status,
    "jlink_session_close": t_session_close,
}


# --------------------------------------------------------------------------
# 协议层：stdio + JSON-RPC 2.0（newline-delimited），与 it6721-control 同范式
# --------------------------------------------------------------------------
def _make_result(rid, result):
    return {"jsonrpc": "2.0", "id": rid, "result": result}


def _make_error(rid, code, message):
    return {"jsonrpc": "2.0", "id": rid, "error": {"code": code, "message": message}}


def _handle_tool_call(rid, params):
    name = params.get("name", "")
    args = params.get("arguments") or {}
    if name not in DISPATCH:
        return _make_error(rid, -32602, "Unknown tool: %s" % name)
    try:
        data = DISPATCH[name](args)
    except Exception as exc:  # noqa: BLE001
        return _make_result(rid, {"content": [{"type": "text", "text": json.dumps(
            {"error": str(exc), "type": type(exc).__name__}, ensure_ascii=False)}],
            "isError": True})
    return _make_result(rid, {"content": [{"type": "text", "text": json.dumps(
        data, ensure_ascii=False, default=str)}]})


def handle_message(msg):
    if not isinstance(msg, dict):
        return None
    method = msg.get("method")
    rid = msg.get("id")
    params = msg.get("params") or {}
    if method == "initialize":
        return _make_result(rid, {
            "protocolVersion": params.get("protocolVersion") or "2024-11-05",
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "Jlink-Commander", "version": "1.4.0"}})
    if method == "notifications/initialized":
        return None
    if method == "ping":
        return _make_result(rid, {})
    if method == "tools/list":
        return _make_result(rid, {"tools": TOOLS})
    if method == "tools/call":
        return _handle_tool_call(rid, params)
    if method in ("resources/list", "prompts/list"):
        return _make_result(rid, {"resources": []} if method == "resources/list"
                            else {"prompts": []})
    if rid is not None:
        return _make_error(rid, -32601, "Method not found: %s" % method)
    return None


def main():
    try:
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stdin.reconfigure(encoding="utf-8")
    except Exception:
        pass
    out = sys.stdout
    for raw in sys.stdin:
        line = raw.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except Exception:
            continue
        resp = handle_message(msg)
        if resp is not None:
            out.write(json.dumps(resp, ensure_ascii=False) + "\n")
            out.flush()


if __name__ == "__main__":
    main()
