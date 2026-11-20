#!/usr/bin/env python3
# Copyright (c) 2026 BreezeKitte
# SPDX-License-Identifier: MIT
# -*- coding: utf-8 -*-
"""DWARF 扩展能力（纯静态，只读 ELF/AXF，绝不碰硬件）。

本模块被 jlink_commander_mcp.py 的 t_* 包装函数调用，也可单独 import 做离线分析。
设计约束：
  · 依赖仅 vendored pyelftools + 标准库；bootstrap 失败不致命，由各函数返回结构化错误。
  · 任何异常都收敛成 dict：{"error": "...", "hint": "...", ...}，不向 MCP 层抛栈。
  · 不假设 DWARF 版本/属性必然存在，取不到就明确说取不到。

提供：
  addr2line / func_info / type_tree / var_location / stack_trace / macro_info
"""
import os
import sys
import io
import re
import struct
import difflib
from contextlib import contextmanager

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

try:
    from jlink_commander.bootstrap import ensure_deps as _ensure_deps
    _DEPS_REPORT = _ensure_deps()
except Exception:  # pragma: no cover - bootstrap 本身失败只影响依赖提示
    _DEPS_REPORT = {"ok": False, "error": "bootstrap 导入失败"}

from elftools.elf.elffile import ELFFile
from elftools.dwarf import constants as DW_C
from elftools.dwarf.descriptions import describe_DWARF_expr, describe_form_class
from elftools.dwarf.callframe import CallFrameInfo, FDE, CIE

try:
    from elftools.dwarf.constants import DW_CFA_opcode as _CFA_OP
except Exception:  # pragma: no cover
    _CFA_OP = {}

DEFAULT_AXF_HINT = "请提供存在的 .axf/.elf 路径"
TYPE_TAGS = ("DW_TAG_typedef", "DW_TAG_structure_type", "DW_TAG_union_type",
             "DW_TAG_class_type", "DW_TAG_enumeration_type", "DW_TAG_base_type",
             "DW_TAG_array_type", "DW_TAG_pointer_type", "DW_TAG_subroutine_type")


class DwarfExtError(Exception):
    """带结构化提示的内部异常，最终由 _guard 收敛成 dict。"""

    def __init__(self, message, hint="", **extra):
        super().__init__(message)
        self.message = message
        self.hint = hint
        self.extra = extra


def _err(message, hint="", **extra):
    d = {"error": message}
    if hint:
        d["hint"] = hint
    d.update(extra)
    return d


def _guard(fn):
    """装饰器：把任何异常收敛成结构化 dict，保证工具永不崩栈。"""
    import functools

    @functools.wraps(fn)
    def wrapper(*a, **kw):
        try:
            return fn(*a, **kw)
        except DwarfExtError as exc:
            return _err(exc.message, exc.hint, **exc.extra)
        except FileNotFoundError:
            return _err("文件不存在", DEFAULT_AXF_HINT)
        except Exception as exc:  # noqa: BLE001
            return _err("解析失败: %s: %s" % (type(exc).__name__, exc),
                        "该文件可能不是有效的 ELF/AXF，或 DWARF 损坏")
    return wrapper


# --------------------------------------------------------------------------
# 基础工具
# --------------------------------------------------------------------------
def _text(value):
    if value is None:
        return ""
    if isinstance(value, bytes):
        return value.decode("utf-8", "replace")
    return str(value)


def _parse_int(value, what="数值"):
    if isinstance(value, bool):
        raise DwarfExtError("%s 不能是布尔值" % what, "用 0x 前缀十六进制或十进制整数")
    if isinstance(value, int):
        return value
    s = str(value).strip()
    try:
        return int(s, 0)
    except Exception:
        # 允许纯十六进制（无 0x）
        try:
            return int(s, 16)
        except Exception:
            raise DwarfExtError("%s 格式非法: %r" % (what, value),
                                "用 0x 前缀十六进制，如 0x0000A758")


def _check_axf(axf):
    if not axf:
        raise DwarfExtError("未提供 axf 路径", DEFAULT_AXF_HINT)
    if not os.path.isfile(axf):
        raise DwarfExtError("文件不存在: %s" % axf, DEFAULT_AXF_HINT)
    return axf


@contextmanager
def _open_dwarf(axf):
    _check_axf(axf)
    with open(axf, "rb") as fp:
        elf = ELFFile(fp)
        if not elf.has_dwarf_info():
            raise DwarfExtError("该 ELF 不含 DWARF 调试信息",
                                "编译时需加 -g（GCC/ARMCC）或 -g3（含宏）")
        di = elf.get_dwarf_info()
        yield elf, di


def _iter_dies(di):
    for cu in di.iter_CUs():
        for die in cu.iter_DIEs():
            yield cu, die


def _attr(die, name):
    return die.attributes.get(name)


def _attr_val(die, name, default=None):
    a = _attr(die, name)
    return a.value if a is not None else default


def _die_ref(die, attr_name):
    """取 DW_AT_type 等引用属性指向的 DIE，失败返回 None。"""
    if die is None or attr_name not in die.attributes:
        return None
    try:
        return die.get_DIE_from_attribute(attr_name)
    except Exception:
        return None


def _byte_size(die):
    v = _attr_val(die, "DW_AT_byte_size")
    return int(v) if isinstance(v, int) else None


def _low_high(die):
    """返回 (low, high, high_is_offset)。high_pc 常量形式表示相对偏移。"""
    la = _attr(die, "DW_AT_low_pc")
    ha = _attr(die, "DW_AT_high_pc")
    if la is None or ha is None:
        return None, None, False
    low = int(la.value)
    is_addr = describe_form_class(ha.form) == "address"
    return low, (int(ha.value) if is_addr else low + int(ha.value)), (not is_addr)


def _describe_expr(expr, structs=None):
    if not expr:
        return "<空表达式>"
    try:
        return _text(describe_DWARF_expr(bytes(expr), structs))
    except Exception:
        return "0x" + bytes(expr).hex()


def _uleb(buf, pos):
    val = 0
    shift = 0
    while pos < len(buf):
        b = buf[pos]
        pos += 1
        val |= (b & 0x7F) << shift
        if not (b & 0x80):
            break
        shift += 7
    return val, pos


def _sleb(buf, pos):
    val = 0
    shift = 0
    while pos < len(buf):
        b = buf[pos]
        pos += 1
        val |= (b & 0x7F) << shift
        shift += 7
        if not (b & 0x80):
            if b & 0x40:
                val -= 1 << shift
            break
    return val, pos


def _section_for_addr(elf, addr):
    if addr is None:
        return None
    for sec in elf.iter_sections():
        if sec["sh_type"] == "SHT_NOBITS" or sec["sh_size"] == 0:
            pass
        start = sec["sh_addr"]
        if start and start <= addr < start + sec["sh_size"]:
            return sec.name
    return None


# --------------------------------------------------------------------------
# 1. addr2line
# --------------------------------------------------------------------------
def _find_func_at(di, addr):
    """在 subprogram DIE 中找覆盖 addr 的函数，返回最内层（范围最小）者。"""
    best = None
    for cu, die in _iter_dies(di):
        if die.tag not in ("DW_TAG_subprogram", "DW_TAG_inlined_subroutine"):
            continue
        low, high, _ = _low_high(die)
        if low is None or not (low <= addr < high):
            continue
        nm = _text(_attr_val(die, "DW_AT_name") or _attr_val(die, "DW_AT_linkage_name"))
        # 内联函数用 abstract_origin 取名
        if not nm and die.tag == "DW_TAG_inlined_subroutine":
            origin = _die_ref(die, "DW_AT_abstract_origin")
            if origin is not None:
                nm = _text(_attr_val(origin, "DW_AT_name"))
        span = high - low
        if best is None or span < best[0]:
            best = (span, nm or "<anonymous>", die.tag, low, high,
                    _attr_val(die, "DW_AT_decl_line"))
    if best is None:
        return None
    return {"name": best[1], "tag": best[2], "entry": hex(best[3]),
            "end": hex(best[4]), "decl_line": best[5]}


@_guard
def addr2line(axf, addr):
    """十六进制地址 → 源文件:行号 + 函数名。用 .debug_line line program。"""
    a = _parse_int(addr, "地址")
    thumb = bool(a & 1)
    norm = a & ~1  # Cortex-M Thumb 位：查表用偶地址

    with _open_dwarf(axf) as (elf, di):
        best = None  # (address, file_idx, line, column, is_stmt, lp, cu)
        for cu in di.iter_CUs():
            try:
                lp = di.line_program_for_CU(cu)
            except Exception:
                continue
            if not lp:
                continue
            for entry in lp.get_entries():
                st = entry.state
                if st is None or st.end_sequence or st.address is None:
                    continue
                if st.address <= norm and (best is None or st.address >= best[0]):
                    best = (st.address, st.file, st.line, st.column,
                            st.is_stmt, lp, cu)

        if best is None:
            return _err("未在任何编译单元的行号表中找到地址 0x%X" % a,
                        "确认地址在固件代码范围内；Thumb 地址传奇/偶均可",
                        address=hex(a), normalized=hex(norm))

        lp = best[5]
        file_idx = best[1]
        fname, directory = "", ""
        try:
            fe = lp.header.file_entry[file_idx - 1]
            fname = _text(fe.name)
            dirs = lp.header.include_directory
            if fe.dir_index and 0 < fe.dir_index <= len(dirs):
                directory = _text(dirs[fe.dir_index - 1])
        except Exception:
            pass
        full = fname
        if fname and directory and not fname.startswith(("/", "\\")) and not (
                len(fname) > 1 and fname[1] == ":"):
            full = directory + "/" + fname

        cu_name = ""
        try:
            cu_name = _text(_attr_val(best[6].get_top_DIE(), "DW_AT_name"))
        except Exception:
            pass

        func = _find_func_at(di, norm)
        return {
            "address": hex(a),
            "normalized_address": hex(norm),
            "thumb_bit": thumb,
            "file": full or None,
            "file_base": fname or None,
            "directory": directory or None,
            "line": best[2],
            "column": best[3],
            "is_stmt": bool(best[4]),
            "line_table_entry_address": hex(best[0]),
            "function": func["name"] if func else None,
            "function_detail": func,
            "compile_unit": cu_name or None,
        }


# --------------------------------------------------------------------------
# 2. func_info
# --------------------------------------------------------------------------
def _read_symtab_functions(elf):
    out = {}
    for sec in elf.iter_sections():
        if sec["sh_type"] not in ("SHT_SYMTAB", "SHT_DYNSYM"):
            continue
        for sym in sec.iter_symbols():
            if sym["st_info"]["type"] == "STT_FUNC" and sym.name:
                out.setdefault(sym.name, []).append(
                    {"addr": sym["st_value"], "size": sym["st_size"]})
    return out


@_guard
def func_info(axf, name, limit=10):
    """函数名（支持子串模糊）→ 入口/结束地址/size/参数/返回类型。"""
    if not name or not str(name).strip():
        raise DwarfExtError("未提供函数名", "例如 'Thread_5ms_LED' 或子串 'Foc'")
    q = str(name).strip()
    ql = q.lower()
    limit = max(1, min(int(limit or 10), 50))

    with _open_dwarf(axf) as (elf, di):
        exact, partial = [], []
        for cu, die in _iter_dies(di):
            if die.tag != "DW_TAG_subprogram":
                continue
            nm = _text(_attr_val(die, "DW_AT_name") or
                       _attr_val(die, "DW_AT_linkage_name"))
            if not nm:
                continue
            if nm == q:
                exact.append((cu, die, nm))
            elif ql in nm.lower():
                partial.append((cu, die, nm))

        chosen = exact or partial
        if not chosen:
            all_names = set()
            for cu, die in _iter_dies(di):
                if die.tag == "DW_TAG_subprogram":
                    v = _text(_attr_val(die, "DW_AT_name"))
                    if v:
                        all_names.add(v)
            similar = difflib.get_close_matches(q, sorted(all_names), n=8, cutoff=0.3)
            return _err("未找到函数: %s" % q, "可传子串；相近函数见 similar_functions",
                        query=q, similar_functions=similar,
                        total_functions=len(all_names))

        symtab = _read_symtab_functions(elf)
        results = []
        for cu, die, nm in chosen[:limit]:
            low, high, high_is_offset = _low_high(die)
            params = []
            for child in die.iter_children():
                if child.tag == "DW_TAG_formal_parameter":
                    t = _die_ref(child, "DW_AT_type")
                    params.append({
                        "name": _text(_attr_val(child, "DW_AT_name")) or None,
                        "type": _text(_attr_val(t, "DW_AT_name")) if t is not None else None,
                        "artificial": bool(_attr_val(child, "DW_AT_artificial", False)),
                    })
            rtype = _die_ref(die, "DW_AT_type")
            decl_file = _attr_val(die, "DW_AT_decl_file")
            entry = low
            cross = None
            if entry is not None:
                for s in symtab.get(nm, []):
                    # Thumb 位：符号表常带 bit0，DWARF low_pc 通常不带，比较时归一化
                    if (s["addr"] & ~1) == (entry & ~1):
                        cross = {"symbol_addr": hex(s["addr"]),
                                 "symbol_size": s["size"],
                                 "dw_low_pc": hex(entry),
                                 "size_consistent": (high - low) == s["size"]}
                        break
            results.append({
                "name": nm,
                "linkage_name": _text(_attr_val(die, "DW_AT_linkage_name")) or None,
                "entry": hex(low) if low is not None else None,
                "end": hex(high) if high is not None else None,
                "size": (high - low) if (low is not None and high is not None) else None,
                "high_pc_is_offset": high_is_offset,
                "return_type": _text(_attr_val(rtype, "DW_AT_name")) if rtype is not None else None,
                "params": params,
                "decl_file_index": decl_file,
                "decl_line": _attr_val(die, "DW_AT_decl_line"),
                "compile_unit": _text(_attr_val(cu.get_top_DIE(), "DW_AT_name")) or None,
                "symbol_crosscheck": cross,
            })
        return {
            "query": q,
            "match_mode": "exact" if exact else "substring",
            "matched_count": len(chosen),
            "returned": len(results),
            "results": results,
        }


# --------------------------------------------------------------------------
# 3. type_tree
# --------------------------------------------------------------------------
def _member_offset(m):
    a = _attr(m, "DW_AT_data_member_location")
    if a is None:
        return None, "无 DW_AT_data_member_location"
    if isinstance(a.value, int):
        return a.value, hex(a.value)
    expr = bytes(a.value) if isinstance(a.value, (bytes, list)) else b""
    if expr and expr[0] == 0x23:  # DW_OP_plus_uconst
        off, _ = _uleb(expr, 1)
        return off, _describe_expr(expr)
    return None, _describe_expr(expr)


def _type_node(die, depth, max_depth, seen):
    tag = die.tag
    name = _text(_attr_val(die, "DW_AT_name"))
    bs = _byte_size(die)
    base = {"kind": tag.replace("DW_TAG_", "").lower(), "name": name or None}
    if bs is not None:
        base["byte_size"] = bs
    if die.offset in seen:
        base["kind"] = "<recursive>"
        base["note"] = "自引用类型，已在此截断"
        return base
    seen = seen | {die.offset}

    if depth >= max_depth:
        base["note"] = "达到 max_depth，未继续展开"
        return base

    if tag == "DW_TAG_typedef":
        t = _die_ref(die, "DW_AT_type")
        base["underlying"] = _type_node(t, depth + 1, max_depth, seen) if t else None
        return base

    if tag in ("DW_TAG_structure_type", "DW_TAG_union_type", "DW_TAG_class_type"):
        if not base["name"]:
            base["name"] = "<anonymous>"
        members = []
        for child in die.iter_children():
            if child.tag != "DW_TAG_member":
                continue
            off, off_desc = _member_offset(child)
            t = _die_ref(child, "DW_AT_type")
            bit_size = _attr_val(child, "DW_AT_bit_size")
            bit_off = _attr_val(child, "DW_AT_data_bit_offset")
            if bit_off is None:
                legacy = _attr_val(child, "DW_AT_bit_offset")
                if legacy is not None and bs:
                    bit_off = bs * 8 - int(legacy) - int(bit_size or 0)
            node = {
                "name": _text(_attr_val(child, "DW_AT_name")) or None,
                "offset": off,
                "offset_hex": hex(off) if off is not None else None,
                "offset_expression": off_desc,
                "type": _type_node(t, depth + 1, max_depth, seen) if t else None,
            }
            if bit_size is not None:
                node["bitfield"] = {"bit_size": int(bit_size),
                                    "bit_offset": int(bit_off) if bit_off is not None else None}
            members.append(node)
        base["members"] = members
        return base

    if tag == "DW_TAG_enumeration_type":
        values = []
        for child in die.iter_children():
            if child.tag == "DW_TAG_enumerator":
                values.append({"name": _text(_attr_val(child, "DW_AT_name")),
                               "value": _attr_val(child, "DW_AT_const_value")})
        base["enumerators"] = values
        return base

    if tag == "DW_TAG_array_type":
        dims = []
        for child in die.iter_children():
            if child.tag == "DW_TAG_subrange_type":
                upper = _attr_val(child, "DW_AT_upper_bound")
                count = _attr_val(child, "DW_AT_count")
                lower = _attr_val(child, "DW_AT_lower_bound", 0)
                dims.append({"lower": lower, "upper": upper, "count": count})
        base["dimensions"] = dims
        t = _die_ref(die, "DW_AT_type")
        base["element_type"] = _type_node(t, depth + 1, max_depth, seen) if t else None
        return base

    if tag == "DW_TAG_pointer_type":
        t = _die_ref(die, "DW_AT_type")
        base["to"] = _type_node(t, depth + 1, max_depth, seen) if t else None
        return base

    if tag in ("DW_TAG_const_type", "DW_TAG_volatile_type", "DW_TAG_restrict_type",
               "DW_TAG_atomic_type", "DW_TAG_immutable_type"):
        t = _die_ref(die, "DW_AT_type")
        base["qualified"] = _type_node(t, depth + 1, max_depth, seen) if t else None
        return base

    if tag == "DW_TAG_subroutine_type":
        t = _die_ref(die, "DW_AT_type")
        base["return_type"] = _type_node(t, depth + 1, max_depth, seen) if t else None
        params = []
        for child in die.iter_children():
            if child.tag == "DW_TAG_formal_parameter":
                pt = _die_ref(child, "DW_AT_type")
                params.append(_type_node(pt, depth + 1, max_depth, seen) if pt else None)
        base["params"] = params
        return base

    return base


@_guard
def type_tree(axf, type_name, max_depth=8):
    """类型名 → 展开 typedef/struct/union/enum/数组/位域，树形 JSON。"""
    if not type_name or not str(type_name).strip():
        raise DwarfExtError("未提供类型名", "例如 'OSEK_TCB' 或 'uint32_t'")
    q = str(type_name).strip()
    max_depth = max(1, min(int(max_depth or 8), 24))

    with _open_dwarf(axf) as (elf, di):
        exact, partial = [], []
        all_names = set()
        for cu, die in _iter_dies(di):
            if die.tag not in TYPE_TAGS:
                continue
            nm = _text(_attr_val(die, "DW_AT_name"))
            if not nm:
                continue
            all_names.add(nm)
            if nm == q:
                exact.append(die)
            elif q.lower() in nm.lower():
                partial.append(die)
        chosen = exact or partial
        if not chosen:
            similar = difflib.get_close_matches(q, sorted(all_names), n=10, cutoff=0.3)
            return _err("未找到类型: %s" % q, "可传子串；相近类型见 similar_types",
                        query=q, similar_types=similar)

        # 优先 typedef（结构常为匿名，靠 typedef 命名）
        chosen.sort(key=lambda d: (d.tag != "DW_TAG_typedef", _text(_attr_val(d, "DW_AT_name"))))
        die = chosen[0]
        return {
            "query": q,
            "match_mode": "exact" if exact else "substring",
            "candidates": [_text(_attr_val(d, "DW_AT_name")) for d in chosen[:10]],
            "tree": _type_node(die, 0, max_depth, set()),
        }


# --------------------------------------------------------------------------
# 4. var_location
# --------------------------------------------------------------------------
def _decode_location(expr, elf, structs=None):
    expr = bytes(expr or b"")
    if not expr:
        return {"kind": "empty", "description": "<空位置表达式>"}
    desc = _describe_expr(expr, structs)
    op = expr[0]
    if op == 0x03:  # DW_OP_addr
        sz = elf.elfclass // 8
        addr = int.from_bytes(expr[1:1 + sz], "little")
        return {"kind": "absolute_address", "address": addr,
                "address_hex": hex(addr), "section": _section_for_addr(elf, addr),
                "description": desc, "raw": expr.hex()}
    if 0x50 <= op <= 0x6F:  # DW_OP_reg0..reg31
        return {"kind": "register", "register": "R%d" % (op - 0x50),
                "description": desc, "raw": expr.hex()}
    if op == 0x91:  # DW_OP_fbreg
        off, _ = _sleb(expr, 1)
        return {"kind": "frame_base_relative", "frame_base_offset": off,
                "note": "相对 DW_AT_frame_base，需结合函数帧基址；静态无法确定绝对地址",
                "description": desc, "raw": expr.hex()}
    if op == 0x23:  # DW_OP_plus_uconst
        off, _ = _uleb(expr, 1)
        return {"kind": "plus_uconst", "offset": off,
                "description": desc, "raw": expr.hex()}
    return {"kind": "expression", "description": desc, "raw": expr.hex()}


@_guard
def var_location(axf, var_name, limit=8):
    """全局变量名 → DWARF location 表达式可读描述。"""
    if not var_name or not str(var_name).strip():
        raise DwarfExtError("未提供变量名", "例如 'OSEK_NumTasks'")
    q = str(var_name).strip()
    ql = q.lower()
    limit = max(1, min(int(limit or 8), 40))

    with _open_dwarf(axf) as (elf, di):
        exact, partial = [], []
        all_names = set()
        for cu, die in _iter_dies(di):
            if die.tag not in ("DW_TAG_variable", "DW_TAG_formal_parameter"):
                continue
            nm = _text(_attr_val(die, "DW_AT_name"))
            if not nm:
                continue
            all_names.add(nm)
            if nm == q:
                exact.append(die)
            elif ql in nm.lower():
                partial.append(die)
        chosen = exact or partial
        if not chosen:
            similar = difflib.get_close_matches(q, sorted(all_names), n=10, cutoff=0.3)
            return _err("未找到变量: %s" % q, "可传子串；相近变量见 similar_variables",
                        query=q, similar_variables=similar)

        results = []
        for die in chosen[:limit]:
            loc = _attr(die, "DW_AT_location")
            loc_info = None
            if loc is None:
                loc_info = {"kind": "missing",
                            "note": "无 DW_AT_location：可能是纯编译期常量或已优化掉"}
            else:
                form_class = describe_form_class(loc.form)
                if isinstance(loc.value, int) and form_class in ("address", "constant", "flag"):
                    # location list 的 sec_offset
                    try:
                        ll = di.location_lists().get_location_list_at_offset(loc.value)
                        ranges = []
                        for entry in ll:
                            ranges.append({
                                "begin": hex(entry.begin_offset),
                                "end": hex(entry.end_offset),
                                "location": _decode_location(bytes(entry.loc or b""), elf, di.structs),
                            })
                        loc_info = {"kind": "location_list", "offset": hex(loc.value),
                                    "ranges": ranges,
                                    "note": "位置随 PC 变化（优化代码常见）；静态无法唯一确定，"
                                            "需给定 PC 才能选中某一范围"}
                    except Exception:
                        loc_info = {"kind": "loclist_offset", "offset": hex(loc.value),
                                    "note": "DW_AT_location 指向位置列表，解析失败"}
                else:
                    loc_info = _decode_location(loc.value, elf, di.structs)

            t = _die_ref(die, "DW_AT_type")
            results.append({
                "name": _text(_attr_val(die, "DW_AT_name")),
                "tag": die.tag.replace("DW_TAG_", ""),
                "linkage_name": _text(_attr_val(die, "DW_AT_linkage_name")) or None,
                "type": _text(_attr_val(t, "DW_AT_name")) if t is not None else None,
                "decl_file_index": _attr_val(die, "DW_AT_decl_file"),
                "decl_line": _attr_val(die, "DW_AT_decl_line"),
                "external": bool(_attr_val(die, "DW_AT_external", False)),
                "location_form": loc.form if loc is not None else None,
                "location": loc_info,
            })
        return {"query": q, "match_mode": "exact" if exact else "substring",
                "matched_count": len(chosen), "returned": len(results),
                "results": results}


# --------------------------------------------------------------------------
# 5. stack_trace（CFI 静态帧布局 + 需要实时快照的明确说明）
# --------------------------------------------------------------------------
def _cfi_rules(instructions, cie):
    """把 CFI 指令序列折叠成规则表。返回 (cfa, saved_regs, unknown_ops)。"""
    hdr = cie.header
    code_align = int(hdr["code_alignment_factor"])
    data_align = int(hdr["data_alignment_factor"])
    ra_reg = int(hdr["return_address_register"])
    cfa = {"register": None, "offset": 0, "expression": "未定义", "defined": False}
    saved = {}
    unknown = []
    loc = 0
    stack = []

    def set_cfa(reg, off):
        cfa.update({"register": reg, "offset": off,
                    "expression": "R%d %+d" % (reg, off), "defined": True})

    def apply(opcode, args):
        nonlocal loc
        if opcode == 0x00:  # nop
            return
        if opcode == 0x01:  # set_loc
            loc = int(args[0])
            return
        if opcode == 0x02:  # advance_loc
            loc += int(args[0]) * code_align
            return
        if opcode in (0x0C, 0x12):  # def_cfa / def_cfa_sf
            reg = int(args[0])
            off = int(args[1]) * (data_align if opcode == 0x12 else 1)
            set_cfa(reg, off)
            return
        if opcode == 0x0D:  # def_cfa_register
            set_cfa(int(args[0]), cfa["offset"])
            return
        if opcode in (0x0E, 0x11):  # def_cfa_offset / _sf
            off = int(args[0]) * (data_align if opcode == 0x11 else 1)
            set_cfa(cfa["register"], off)
            return
        if opcode in (0x03, 0x13):  # offset / offset_extended
            reg = int(args[0])
            saved[reg] = {"rule": "offset", "offset_from_cfa": int(args[1]) * data_align}
            return
        if opcode in (0x04, 0x14):  # restore / extended
            saved.pop(int(args[0]), None)
            return
        if opcode == 0x05:  # remember_state
            stack.append((dict(cfa), dict(saved)))
            return
        if opcode == 0x06:  # restore_state
            if stack:
                c, s = stack.pop()
                cfa.update(c)
                saved.clear()
                saved.update(s)
            return
        if opcode == 0x07:  # undefined
            saved[int(args[0])] = {"rule": "undefined"}
            return
        if opcode == 0x08:  # same_value
            saved[int(args[0])] = {"rule": "same_value"}
            return
        if opcode in (0x09, 0x19):  # register / extended
            saved[int(args[0])] = {"rule": "register", "register": int(args[1])}
            return
        unknown.append({"opcode": opcode, "args": list(args)})

    # 先跑 CIE 初始指令，再跑到覆盖 pc 的 FDE 指令
    for ins in instructions:
        apply(int(ins.opcode), list(ins.args or []))
    return cfa, saved, unknown, {"code_align": code_align, "data_align": data_align,
                                 "return_address_register": ra_reg}


@_guard
def stack_trace(axf, pc, regs=None, mem_dump=None, mem_base=None, max_frames=8):
    """给定 PC 的 CFI 帧布局描述（静态）；完整展开需实时寄存器+栈内存。

    pc         : 故障 PC（十六进制）。
    regs       : 可选寄存器快照 {"13":"0x20001000", "14":"0x0000A75B", ...}。
    mem_dump   : 可选栈内存 hex 文本（与 addr2line 风格一致）。
    mem_base   : mem_dump 对应起始地址。
    max_frames : 最多描述帧数。
    """
    p = _parse_int(pc, "PC")
    norm = p & ~1
    max_frames = max(1, min(int(max_frames or 8), 32))

    with _open_dwarf(axf) as (elf, di):
        sec = elf.get_section_by_name(".debug_frame")
        if sec is None:
            return _err("该 ELF 无 .debug_frame，无法做 CFI 帧布局分析",
                        "编译时需加 -fno-omit-frame-pointer -g（GCC）或对应 ARMCC 选项",
                        pc=hex(p))
        data = sec.data()
        try:
            entries = CallFrameInfo(io.BytesIO(data), len(data),
                                    elf.elfclass // 8, di.structs).get_entries()
        except Exception as exc:
            return _err("解析 .debug_frame 失败: %s" % exc,
                        "CFI 数据可能损坏", pc=hex(p))

        fdes = [e for e in entries if isinstance(e, FDE)]
        target = None
        for fde in fdes:
            lo = fde.header["initial_location"]
            hi = lo + fde.header["address_range"]
            if lo <= norm < hi:
                target = fde
                break
        if target is None:
            nearby = []
            for fde in fdes:
                lo = fde.header["initial_location"]
                if lo <= norm:
                    nearby.append(hex(lo))
            return _err("PC 0x%X 不在任何 FDE 覆盖范围内" % p,
                        "该地址可能在无 CFI 的汇编/启动代码中", pc=hex(p),
                        nearby_fde_entries=nearby[-5:])

        cie = target.cie
        cfa, saved, unknown, meta = _cfi_rules(
            list(cie.instructions or []) + list(target.instructions or []), cie)
        ra_rule = saved.get(meta["return_address_register"], {"rule": "unspecified"})
        ra_note = None
        if ra_rule.get("rule") == "unspecified":
            ra_note = ("该 CIE 未显式给出返回地址寄存器(R%d)的保存规则；"
                       "常见于叶子函数/Thumb ABI 默认约定（LR 保留在寄存器中）。"
                       "如需精确逐帧展开请读 LR 当前值并以 LR&~1 作下一帧 PC" %
                       meta["return_address_register"])
        lo = target.header["initial_location"]
        hi = lo + target.header["address_range"]

        # 可选：若提供了寄存器快照，计算第一帧 CFA（不假装读内存）
        cfa_value = None
        if regs and cfa["defined"] and cfa["register"] is not None:
            rv = regs.get(str(cfa["register"])) if isinstance(regs, dict) else None
            if rv is not None:
                try:
                    cfa_value = _parse_int(rv, "CFA 寄存器值") + cfa["offset"]
                except DwarfExtError:
                    cfa_value = None

        return {
            "pc": hex(p),
            "normalized_pc": hex(norm),
            "fde": {"low": hex(lo), "high": hex(hi), "size": hi - lo,
                    "cie_pointer": target.header.get("CIE_pointer")},
            "cie": {"version": cie.header.get("version"),
                    "augmentation": _text(cie.header.get("augmentation")),
                    "code_alignment_factor": meta["code_align"],
                    "data_alignment_factor": meta["data_align"],
                    "return_address_register": meta["return_address_register"]},
            "frame_layout": {
                "cfa": cfa,
                "cfa_value_from_regs": hex(cfa_value) if cfa_value is not None else None,
                "return_address": {"register": meta["return_address_register"],
                                   "rule": ra_rule, "note": ra_note},
                "saved_registers": {("R%d" % k): v for k, v in sorted(saved.items())},
                "unknown_cfi_ops": unknown,
            },
            "unwinding": {
                "status": "静态帧布局已生成；逐帧展开需要实时寄存器+栈内存快照",
                "reason": "CFA 依赖 SP 当前值，返回地址需从栈内存读取，二者只能由 J-Link 在运行/故障时采集",
                "provided_regs": bool(regs), "provided_mem_dump": bool(mem_dump),
                "max_frames": max_frames,
                "next_step": "用 jlink_read_registers + jlink_read_memory 取快照后，"
                             "按本帧 CFA 规则解出 LR，再以 LR-2 重复查 FDE",
            },
            "cfi_entries": {"cie": sum(1 for e in entries if isinstance(e, CIE)),
                            "fde": len(fdes)},
        }


# --------------------------------------------------------------------------
# 6. macro_info
# --------------------------------------------------------------------------
@_guard
def macro_info(axf):
    """探测 .debug_macro/.debug_macinfo；不存在明确提示需 -g3 重编。"""
    with _open_dwarf(axf) as (elf, di):
        names = [s.name for s in elf.iter_sections()]
        found = [n for n in (".debug_macro", ".debug_macinfo", ".zdebug_macro") if n in names]
        if not found:
            return {
                "available": False,
                "error": "未找到宏调试信息（.debug_macro / .debug_macinfo）",
                "hint": "DWARF 宏信息需显式开启：GCC/Clang 用 -g3；"
                        "ARMCC/IAR 用 -g3 / --debug_macros 重新编译，"
                        "当前工具不会伪造宏",
                "sections_present": [n for n in names if n.startswith(".debug")],
            }
        info = {}
        for n in found:
            sec = elf.get_section_by_name(n)
            info[n] = sec["sh_size"] if sec is not None else None
        # 若存在，尝试用 pyelftools 的 macro reader（若有）
        parsed = None
        try:
            from elftools.dwarf.macro import MacroInfo  # noqa: F401
            parsed = {"note": "检测到 .debug_macro，完整宏表解析见报告；"
                              "本工具仅报告可用性与 section 大小"}
        except Exception:
            parsed = {"note": "检测到宏 section，但当前 pyelftools 无可用宏解析接口"}
        return {"available": True, "sections": info, "details": parsed}


@_guard
def dwarf_overview(axf):
    """概览：section / 版本 / CU 数 / 类型计数。供验证与报告使用。"""
    with _open_dwarf(axf) as (elf, di):
        import collections
        sections = {}
        for s in elf.iter_sections():
            if s.name.startswith(".debug") or "frame" in s.name:
                sections[s.name] = s["sh_size"]
        cus = list(di.iter_CUs())
        versions = sorted({cu["version"] for cu in cus})
        tags = collections.Counter()
        for cu, die in _iter_dies(di):
            tags[die.tag] += 1
        return {
            "elf_class": elf.elfclass, "little_endian": elf.little_endian,
            "sections": sections, "cu_count": len(cus), "dwarf_versions": versions,
            "die_tag_counts": {k: v for k, v in tags.most_common()},
            "has_eh_frame": ".eh_frame" in sections,
            "has_debug_macro": any(".debug_macro" in s or ".debug_macinfo" in s
                                   for s in sections),
        }
