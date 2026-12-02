#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
parse_memory.py — 按 DWARF 布局把一段读回内存解析成带字段名的表格。

用法:
  # 用缓存 foc_layout.json 解析一段 hex（默认在同目录）
  python3 parse_memory.py 01000000... FOC_Controller
  # 指定 J-Link mem 读回的日志文件（自动提取其中的 hex 字节）
  python3 parse_memory.py mem_dump.txt FOC_Controller --base 0x20000123
  # 直接用 axf 现取布局（不依赖缓存）
  python3 parse_memory.py dump.txt FOC_Controller --axf ../build/.../Breeze_FOC_S32K144.axf
  # JSON 输出 / 自检
  python3 parse_memory.py dump.txt FOC_Controller --json
  python3 parse_memory.py --selftest --axf ../build/.../Breeze_FOC_S32K144.axf

自检机制:
  1) 读回长度必须 >= 结构 byte_size，否则明确报错并指出缺多少字节；
  2) 任一字段 offset+size 超出 buffer，逐个字段报错；
  3) float 解析出 NaN/Inf/|v|>1e6 时给出警告（offset 错/字节序错通常立刻暴露）。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import struct
import sys
from typing import Any, Dict, List, Optional, Tuple

HERE = os.path.dirname(os.path.abspath(__file__))
DEFAULT_LAYOUT = os.path.join(HERE, "foc_layout_breeze_gd3000.json")
sys.path.insert(0, HERE)

BYTE_TOKEN = re.compile(r"\b[0-9A-Fa-f]{2}\b")


class ParseError(Exception):
    """输入或布局不可用。"""


def _configure_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8")
        except Exception:
            pass


# ---------- 输入 / 布局加载 ----------

def decode_hex_text(text: str) -> bytes:
    """从纯 hex 串或含地址的 mem dump 文本中提取字节。"""
    compact = re.sub(r"\s+", "", text)
    # 纯连续 hex 串（如 01020304 或 0x01020304）
    without_prefix = re.sub(r"^0[xX]", "", compact)
    if (re.fullmatch(r"[0-9A-Fa-f]+", without_prefix)
            and len(without_prefix) % 2 == 0 and len(without_prefix) >= 2):
        return bytes.fromhex(without_prefix)

    out = bytearray()
    for raw_line in text.splitlines():
        line = raw_line.strip()
        line = re.sub(r"(#|//|;).*$", "", line)
        line = re.sub(r"0[xX][0-9A-Fa-f]+", " ", line)
        # 去掉行首裸地址：8/16 位 hex，可带冒号
        line = re.sub(r"^\s*[0-9A-Fa-f]{8}(?:[0-9A-Fa-f]{8})?\s*:?", " ", line)
        out.extend(int(tok, 16) for tok in BYTE_TOKEN.findall(line))
    return bytes(out)


def read_input(arg: str) -> Tuple[bytes, str]:
    if os.path.isfile(arg):
        with open(arg, "r", encoding="utf-8", errors="replace") as fp:
            return decode_hex_text(fp.read()), "文件: " + arg
    return decode_hex_text(arg), "命令行 hex 字符串"


def load_layout(args: argparse.Namespace) -> Tuple[Dict[str, Any], str]:
    if args.axf and not os.path.isfile(args.axf):
        raise ParseError("axf 不存在: %s" % args.axf)

    if args.axf and not args.layout:
        from dwarf_layout import DwarfLayout
        with DwarfLayout(args.axf) as extractor:
            layout = extractor.layout(args.struct)
        return layout, "直接从 axf 提取: %s" % args.axf

    path = args.layout or DEFAULT_LAYOUT
    if not os.path.isfile(path):
        raise ParseError(
            "找不到布局缓存 %s。请用 --layout 指定，或用 --axf 直接从 axf 提取。" % path
        )
    with open(path, "r", encoding="utf-8") as fp:
        data = json.load(fp)

    # axf 变了但布局没更新是隐蔽错误来源，这里强制校验
    expected = (data.get("axf") or {}).get("sha256")
    if args.axf and expected:
        with open(args.axf, "rb") as fp:
            actual = hashlib.sha256(fp.read()).hexdigest()
        if actual != expected:
            raise ParseError(
                "axf sha256 与布局缓存不一致！缓存基于 %s，当前 axf 为 %s。\n"
                "请重新生成缓存: python3 dwarf_layout.py <axf> --cache ... -o %s"
                % (expected[:16] + "...", actual[:16] + "...", path)
            )

    structs = data.get("structs") or {}
    if args.struct in structs:
        return structs[args.struct], "缓存: " + path
    if data.get("struct") == args.struct:
        return data, "缓存: " + path
    available = ", ".join(sorted(structs)) if structs else "(无)"
    raise ParseError("布局缓存中没有结构 '%s'。可用结构: %s" % (args.struct, available))


# ---------- 校验 ----------

def validate(layout: Dict[str, Any], buf: bytes, flat: List[Dict[str, Any]]) -> None:
    size = layout.get("byte_size")
    total = len(buf)
    if size is not None and total < size:
        raise ParseError(
            "内存长度不足：%s 的 DWARF byte_size = %d 字节，但只读回 %d 字节，缺少 %d 字节。\n"
            "请增大 J-Link 读取长度（例如 mem 读取长度设为 %d），否则后半段字段会被误读。"
            % (layout.get("struct", "?"), size, total, size - total, size)
        )
    problems = []
    for field in flat:
        field_size = field.get("size")
        if field_size is None:
            continue
        end = int(field["offset"]) + int(field_size)
        if end > total:
            problems.append(
                "字段 %s: offset=%d size=%d 需要到第 %d 字节，但 buffer 只有 %d 字节（缺 %d 字节）"
                % (field["path"], field["offset"], field_size, end, total, end - total)
            )
    if problems:
        raise ParseError("以下字段超出读回 buffer:\n  " + "\n  ".join(problems))


# ---------- 解码 ----------

def _scalar(field: Dict[str, Any], buf: bytes) -> Tuple[Any, str]:
    kind = field.get("kind", "unknown")
    size = int(field["size"]) if field.get("size") is not None else 0
    offset = int(field["offset"])
    raw = buf[offset:offset + size]

    if field.get("bit_size"):
        value = int.from_bytes(raw, "little", signed=False)
        bits, bit_off = int(field["bit_size"]), field.get("bit_offset")
        if bit_off is not None:
            value = (value >> (size * 8 - int(bit_off) - bits)) & ((1 << bits) - 1)
        else:
            value &= (1 << bits) - 1
        return value, "bits"

    if kind == "float":
        if size == 4:
            return struct.unpack_from("<f", buf, offset)[0], "float"
        if size == 8:
            return struct.unpack_from("<d", buf, offset)[0], "double"
        return raw.hex(), "bytes"

    if kind == "array":
        elem = field.get("elem") or {}
        count, elem_size = field.get("count"), elem.get("size")
        if count and elem_size:
            values = []
            for index in range(int(count)):
                sub = dict(field)
                sub.update({
                    "kind": elem.get("kind", "unknown"),
                    "size": elem_size,
                    "offset": offset + index * int(elem_size),
                    "type": elem.get("name", "?"),
                    "enumerators": elem.get("enumerators"),
                })
                values.append(_scalar(sub, buf)[0])
            return values, "array"

    if kind in ("struct", "union", "func_ptr", "recursive"):
        return raw.hex(), kind

    if kind == "unknown" and size == 0:
        return raw.hex(), "bytes"

    signed = kind in ("int", "enum")
    value = int.from_bytes(raw, "little", signed=signed)
    return value, kind


def format_value(value: Any, field: Dict[str, Any], kind: str) -> str:
    if kind == "array":
        elem_kind = (field.get("elem") or {}).get("kind", "unknown")
        return "[" + ", ".join(format_value(v, field, elem_kind) for v in value) + "]"
    if kind == "enum":
        for name, enum_value in (field.get("enumerators") or {}).items():
            if enum_value == value:
                return "%s(%d)" % (name, value)
        return "%d [未定义枚举值]" % value
    if kind == "pointer":
        return "0x%08X" % (value & 0xFFFFFFFF)
    if isinstance(value, float):
        return "%.7g" % value
    return str(value)


def value_warning(value: Any, kind: str) -> Optional[str]:
    if kind in ("float", "double") and isinstance(value, float):
        if math.isnan(value):
            return "非法 float: NaN（offset 错 / 未初始化 / 非 float 区）"
        if math.isinf(value):
            return "非法 float: Inf（offset 错 / 溢出）"
        if abs(value) > 1e6:
            return "可疑 float: |v| > 1e6（重点核对 offset 与字节序）"
    return None


def parse(layout: Dict[str, Any], buf: bytes, base: Optional[int]) -> List[Dict[str, Any]]:
    from dwarf_layout import flatten
    flat = flatten(layout)
    validate(layout, buf, flat)
    rows = []
    for field in flat:
        raw_value, kind = _scalar(field, buf)
        warning = value_warning(raw_value, kind)
        rows.append({
            "path": field["path"],
            "offset": field["offset"],
            "address": (base + int(field["offset"])) if base is not None else None,
            "size": field.get("size"),
            "type": field.get("type"),
            "kind": kind,
            "value": raw_value,
            "display": format_value(raw_value, field, kind),
            "warning": warning,
        })
    return rows


# --------------------------------------------------------------------------
# 可复用解析入口（供 MCP 工具直接 import 调用；不改变上面的 CLI 行为）
# --------------------------------------------------------------------------
DEFAULT_STRUCT_CACHE = os.path.join(HERE, "foc_layout_breeze_gd3000.json")


class StructNotFound(ParseError):
    """缓存里找不到指定结构；带可用列表与驼峰分词模糊匹配出的相似候选。"""

    def __init__(self, name: str, available: List[str], candidates: List[str]) -> None:
        self.name = name
        self.available = list(available)
        self.candidates = list(candidates)
        super().__init__(
            "布局缓存中没有结构 '%s'。可用结构: %s；相似候选: %s"
            % (name, ", ".join(available) if available else "(无)",
               ", ".join(candidates) if candidates else "(无)")
        )


def _name_tokens(text: str) -> List[str]:
    """按驼峰/下划线切分名字（与 dwarf_layout.DwarfLayout._name_tokens 同款）。"""
    spaced = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", text)
    return [t for t in re.findall(r"[a-z0-9]+", spaced.lower()) if len(t) >= 2]


def similar_structs(name: str, available: List[str]) -> List[str]:
    """相似候选：子串匹配 OR 驼峰 token 全包含（输错 FocCmd_t 能命中 FocApp_Cmd_t）。"""
    needle = name.lower().replace("_", "")
    needle_tokens = _name_tokens(name)
    out: List[str] = []
    for nm in available:
        compact = nm.lower().replace("_", "")
        candidate_tokens = set(_name_tokens(nm))
        token_match = bool(needle_tokens) and all(t in candidate_tokens for t in needle_tokens)
        if (needle and (needle in compact or compact in needle)) or token_match:
            out.append(nm)
    return sorted(out)[:12]


def load_layout_for_struct(struct_name: str, layout_path: str,
                           axf: Optional[str] = None) -> Tuple[Dict[str, Any], str]:
    """从缓存 JSON 加载结构布局；提供 axf 时按缓存 sha256 强校验。

    与 CLI 的 load_layout 不同：缓存是唯一布局来源，axf 只用来验签，
    不在 axf 存在时偷偷重新提取布局，避免结构名/固件版本错配被蒙混过去。
    """
    if not os.path.isfile(layout_path):
        raise ParseError("找不到布局缓存 %s。请用 layout_path 指定缓存路径。" % layout_path)
    with open(layout_path, "r", encoding="utf-8") as fp:
        data = json.load(fp)

    expected = (data.get("axf") or {}).get("sha256")
    source = "缓存: " + layout_path
    if axf:
        if not os.path.isfile(axf):
            raise ParseError("axf 不存在: %s" % axf)
        if expected:
            with open(axf, "rb") as fp:
                actual = hashlib.sha256(fp.read()).hexdigest()
            if actual != expected:
                raise ParseError(
                    "axf sha256 与布局缓存不一致！缓存基于 %s，当前 axf 为 %s。"
                    "布局与固件版本不匹配时字段 offset 全不可信，拒绝解析。"
                    % (expected[:16] + "...", actual[:16] + "...")
                )
        else:
            source += "（缓存无 axf sha256，未校验）"

    structs = data.get("structs") or {}
    if struct_name in structs:
        return structs[struct_name], source
    if data.get("struct") == struct_name:
        return data, source
    available = sorted(structs) if structs else ([data["struct"]] if data.get("struct") else [])
    raise StructNotFound(struct_name, available, similar_structs(struct_name, available))


def _safe_json_value(value: Any) -> Any:
    """float NaN/Inf 不是合法 JSON 数字，转成可读字符串（警告仍单独列出）。"""
    if isinstance(value, float):
        if math.isnan(value):
            return "NaN"
        if math.isinf(value):
            return "+Inf" if value > 0 else "-Inf"
    return value


def parse_struct_bytes(struct_name: str, buf: bytes, layout_path: str,
                       base: Optional[int] = None,
                       axf: Optional[str] = None) -> Dict[str, Any]:
    """把一段内存 bytes 按 DWARF 布局解析成 JSON-ready 字段表（含三层自检）。

    复用 parse()：①总长 < byte_size ②逐字段越界 由 validate() 抛 ParseError；
    ③float NaN/Inf/|v|>1e6 由 value_warning() 收进每行的 warning 与顶层 warnings。
    """
    layout, source = load_layout_for_struct(struct_name, layout_path, axf)
    rows = parse(layout, buf, base)
    fields: List[Dict[str, Any]] = []
    for row in rows:
        fields.append({
            "name": row["path"],
            "path": row["path"],
            "type": row["type"],
            "kind": row["kind"],
            "value": _safe_json_value(row["value"]),
            "display": row["display"],
            "offset": row["offset"],
            "offset_hex": "0x%X" % int(row["offset"]),
            "size": row["size"],
            "address": ("0x%08X" % int(row["address"])) if row.get("address") is not None else None,
            "warning": row.get("warning"),
        })
    warnings = [
        {"field": row["path"], "offset": row["offset"],
         "offset_hex": "0x%X" % int(row["offset"]), "message": row["warning"]}
        for row in rows if row.get("warning")
    ]
    return {
        "struct": layout.get("struct"),
        "byte_size": layout.get("byte_size"),
        "dwarf_version": layout.get("dwarf_version"),
        "buffer_length": len(buf),
        "base": ("0x%08X" % int(base)) if base is not None else None,
        "layout_source": source,
        "fields": fields,
        "warnings": warnings,
    }


def print_table(layout: Dict[str, Any], rows: List[Dict[str, Any]], source: str,
                data_source: str, buffer_len: int) -> None:
    print("结构: %s   byte_size=%s 字节   字段数=%d (DWARF v%s)"
          % (layout.get("struct"), layout.get("byte_size"), len(rows), layout.get("dwarf_version", "?")))
    print("布局来源: %s" % source)
    print("数据来源: %s   读回 %d 字节" % (data_source, buffer_len))
    print("-" * 100)
    print("%-38s %8s %6s %-18s %-26s %s"
          % ("字段路径", "offset", "size", "类型", "值", "标记"))
    print("-" * 100)
    for row in rows:
        print("%-38s %8d %6s %-18s %-26s %s"
              % (row["path"], row["offset"], row["size"] or "-", row["type"] or "-",
                 row["display"], row["warning"] or ""))
    warnings = [r for r in rows if r["warning"]]
    print("-" * 100)
    if warnings:
        print("警告 %d 项:" % len(warnings))
        for row in warnings:
            print("  ! %s = %s : %s" % (row["path"], row["display"], row["warning"]))
    else:
        print("自检通过：buffer 长度足够，所有字段均在范围内，未发现非法 float。")


def selftest(axf: Optional[str]) -> int:
    """构造合成 buffer 验证：正常解析 + 短 buffer 必须报错。全程 offset 取自 DWARF。"""
    if not axf:
        sys.stderr.write("--selftest 需要 --axf\n")
        return 2
    from dwarf_layout import DwarfLayout, flatten
    with DwarfLayout(axf) as extractor:
        layout = extractor.layout("FOC_Controller")
    flat = flatten(layout)
    size = int(layout["byte_size"])
    buf = bytearray(size)
    # 动态找到第一个 float 字段，写入已知测试值（offset 由 DWARF 给出，不硬编码）
    target = next(f for f in flat if f["kind"] == "float" and f["size"] == 4)
    test_value = 1234.5
    struct.pack_into("<f", buf, target["offset"], test_value)
    rows = parse(layout, bytes(buf), None)
    got = next(r for r in rows if r["path"] == target["path"])
    assert abs(got["value"] - test_value) < 1e-3, "合成值回读不一致"
    print("自检 1 通过: 合成 float %.1f 写入 %s@%d，回读 %.1f"
          % (test_value, target["path"], target["offset"], got["value"]))

    try:
        parse(layout, bytes(buf[:size // 2]), None)
    except ParseError as exc:
        print("自检 2 通过: 短 buffer 被明确拒绝 -> %s" % str(exc).splitlines()[0])
    else:
        raise AssertionError("短 buffer 未被拒绝")
    return 0


def main(argv: Optional[List[str]] = None) -> int:
    _configure_stdio()
    parser = argparse.ArgumentParser(
        description="按 DWARF 布局解析内存 hex，输出带字段名的表格（含 buffer 与非法 float 自检）"
    )
    parser.add_argument("input", nargs="?", help="hex 字符串，或含 mem 读回数据的文件路径")
    parser.add_argument("struct", nargs="?", help="结构体名（需在布局缓存中）")
    parser.add_argument("--layout", help="指定 foc_layout.json 路径（默认同目录）")
    parser.add_argument("--axf", help="axf 路径：直接从其 DWARF 提取布局，并校验缓存 sha256")
    parser.add_argument("--base", help="读回数据的起始地址，如 0x20000123（仅用于显示字段地址）")
    parser.add_argument("--json", action="store_true", help="输出 JSON 而非表格")
    parser.add_argument("--selftest", action="store_true", help="运行合成数据自检")
    args = parser.parse_args(argv)

    try:
        if args.selftest:
            return selftest(args.axf)
        if not args.input or not args.struct:
            parser.error("需要同时给出 <输入 hex/文件> 和 <结构体名>")
        base = None
        if args.base:
            base = int(args.base, 0)
        layout, source = load_layout(args)
        buf, data_source = read_input(args.input)
        if not buf:
            raise ParseError("未能从输入中提取任何 hex 字节，请检查输入内容/格式")
        rows = parse(layout, buf, base)
        if args.json:
            print(json.dumps({
                "struct": layout.get("struct"),
                "byte_size": layout.get("byte_size"),
                "dwarf_version": layout.get("dwarf_version"),
                "buffer_length": len(buf),
                "base": base,
                "layout_source": source,
                "fields": rows,
                "warnings": [r["path"] for r in rows if r["warning"]],
            }, indent=2, ensure_ascii=False))
        else:
            print_table(layout, rows, source, data_source, len(buf))
        return 0
    except ParseError as exc:
        sys.stderr.write("解析失败: %s\n" % exc)
        return 3
    except (ValueError, OSError, json.JSONDecodeError) as exc:
        sys.stderr.write("错误: %s\n" % exc)
        return 2


if __name__ == "__main__":
    sys.exit(main())
