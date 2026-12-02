#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
dwarf_layout.py — 从 Keil axf (ELF / DWARF) 提取 C 结构体内存布局。

设计原则：所有字段 offset 均来自 DWARF 的 DW_AT_data_member_location，
脚本中不存在任何硬编码的字段偏移。支持 typedef / 嵌套结构 / 数组 / 枚举 / 位域。

用法:
  # 单个结构，输出 JSON 到 stdout
  python3 dwarf_layout.py <axf> FOC_Controller
  # 展开嵌套结构为扁平字段列表
  python3 dwarf_layout.py <axf> FOC_Controller --flat
  # 生成多结构缓存（带时间戳 + axf sha256）
  python3 dwarf_layout.py <axf> --cache FOC_Controller foc_observer_state_t -o foc_layout.json
  # 列出名字包含关键字的结构/typedef
  python3 dwarf_layout.py <axf> --list foc

依赖: pyelftools (pip install pyelftools)
"""
from __future__ import annotations

import argparse
import datetime
import hashlib
import json
import os
import re
import sys
from typing import Any, Dict, List, Optional, Tuple

try:
    from elftools.elf.elffile import ELFFile
    from elftools.dwarf.dwarf_expr import DWARFExprParser
    from elftools.dwarf.enums import ENUM_DW_ATE
except ImportError:  # pragma: no cover
    sys.stderr.write("缺少依赖 pyelftools，请执行: pip install pyelftools\n")
    raise

# 只透传这些限定符，不改变实际布局
QUALIFIER_TAGS = {
    "DW_TAG_const_type",
    "DW_TAG_volatile_type",
    "DW_TAG_restrict_type",
    "DW_TAG_atomic_type",
    "DW_TAG_shared_type",
}
STRUCT_TAGS = {"DW_TAG_structure_type", "DW_TAG_union_type", "DW_TAG_class_type"}


class ExtractionError(Exception):
    """DWARF 提取失败（找不到结构、偏移无法解析等）。"""


class DwarfLayout:
    """对单个 axf 的 DWARF 信息进行查询与布局提取。"""

    def __init__(self, axf_path: str):
        self.axf_path = axf_path
        self._fp = open(axf_path, "rb")
        self.elf = ELFFile(self._fp)
        if not self.elf.has_dwarf_info():
            raise ExtractionError("axf 不含 DWARF 调试信息（.debug_info 缺失？是否用了 release 构建？）")
        self.dwarf = self.elf.get_dwarf_info()
        first_cu = next(self.dwarf.iter_CUs(), None)
        if first_cu is None:
            raise ExtractionError("DWARF 中没有任何编译单元")
        self.dwarf_version = int(first_cu["version"])
        self._type_cache: Dict[int, Dict[str, Any]] = {}
        self._busy: set = set()

    def close(self) -> None:
        self._fp.close()

    def __enter__(self) -> "DwarfLayout":
        return self

    def __exit__(self, *args: Any) -> None:
        self.close()

    # ---------- 基础工具 ----------

    @staticmethod
    def _name(die: Any) -> Optional[str]:
        attr = die.attributes.get("DW_AT_name")
        if not attr:
            return None
        value = attr.value
        if isinstance(value, bytes):
            return value.decode("utf-8", "replace")
        return str(value)

    @staticmethod
    def _const_from_expr(die: Any, value: Any) -> Optional[int]:
        """把 DWARF 常量属性/表达式转成整数（data_member_location / byte_size）。"""
        if isinstance(value, int):
            return value
        if isinstance(value, (bytes, bytearray)):
            try:
                ops = DWARFExprParser(die.cu.structs).parse_exprloc(value)
            except Exception:
                ops = []
            for op in ops:
                if op.op in ("DW_OP_plus_uconst", "DW_OP_constu", "DW_OP_const1u",
                             "DW_OP_const2u", "DW_OP_const4u", "DW_OP_const8u"):
                    try:
                        return int(op.args[0])
                    except (IndexError, TypeError):
                        pass
            # 兜底：手工解析 DW_OP_plus_uconst(0x23) / DW_OP_constu(0x10) 的 ULEB128
            data = bytes(value)
            for i in range(len(data) - 1):
                if data[i] in (0x23, 0x10):
                    result, shift, j = 0, 0, i + 1
                    while j < len(data) and shift < 64:
                        byte = data[j]
                        result |= (byte & 0x7F) << shift
                        j += 1
                        if not byte & 0x80:
                            return result
                        shift += 7
        return None

    def _byte_size(self, die: Any) -> Optional[int]:
        attr = die.attributes.get("DW_AT_byte_size")
        return self._const_from_expr(die, attr.value) if attr else None

    @staticmethod
    def _deref(die: Any) -> Optional[Any]:
        attr = die.attributes.get("DW_AT_type")
        if not attr:
            return None
        return die.get_DIE_from_attribute("DW_AT_type")

    def _member_location(self, die: Any) -> int:
        attr = die.attributes.get("DW_AT_data_member_location")
        if not attr:
            # union 成员 / 缺省偏移均为 0
            return 0
        value = self._const_from_expr(die, attr.value)
        if value is None:
            raise ExtractionError(
                "无法解析成员 '%s' 的 DW_AT_data_member_location (form=%s)"
                % (self._name(die), attr.form)
            )
        return value

    # ---------- 类型解析 ----------

    @staticmethod
    def _encoding_name(enc: Any) -> str:
        """DW_AT_encoding 在 pyelftools 中是整数枚举值，转成 'DW_ATE_*' 名称。
        ENUM_DW_ATE 的映射方向是 {名称: 数值}，因此需要反查。"""
        if isinstance(enc, int):
            for name, value in ENUM_DW_ATE.items():
                if value == enc:
                    return name
            return "DW_ATE_unknown"
        return str(enc) if enc else ""

    @classmethod
    def _kind_from_encoding(cls, enc: Any) -> str:
        name = cls._encoding_name(enc)
        if "float" in name:
            return "float"
        if "signed_char" in name or name in ("DW_ATE_signed", "DW_ATE_signed_char"):
            return "int"
        if "unsigned" in name or "boolean" in name or "char" in name:
            return "uint"
        return "unknown"

    def _enumerators(self, die: Any) -> Dict[str, int]:
        out: Dict[str, int] = {}
        for child in die.iter_children():
            if child.tag != "DW_TAG_enumerator":
                continue
            name = self._name(child)
            attr = child.attributes.get("DW_AT_const_value")
            if name and attr is not None:
                try:
                    out[name] = int(attr.value)
                except (TypeError, ValueError):
                    pass
        return out

    def _array_count(self, die: Any) -> Optional[int]:
        count, found = 1, False
        for child in die.iter_children():
            if child.tag != "DW_TAG_subrange_type":
                continue
            attr = child.attributes.get("DW_AT_count")
            if attr is not None and isinstance(attr.value, int):
                count *= int(attr.value)
                found = True
                continue
            lo = child.attributes.get("DW_AT_lower_bound")
            hi = child.attributes.get("DW_AT_upper_bound")
            if (lo is not None and hi is not None
                    and isinstance(lo.value, int) and isinstance(hi.value, int)):
                count *= int(hi.value) - int(lo.value) + 1
                found = True
        return count if found else None

    def type_info(self, die: Any, depth: int = 0) -> Dict[str, Any]:
        """返回规范化类型描述，含 kind / size / 枚举表 / 数组元素 / 嵌套成员。"""
        if die is None:
            return {"kind": "unknown", "name": "?", "size": None}
        if depth > 32:
            return {"kind": "recursive", "name": "...", "size": None}
        key = die.offset
        if key in self._type_cache:
            return dict(self._type_cache[key])
        if key in self._busy:
            # 自引用（通过指针才会出现，指针分支不递归 children，这里仅兜底）
            return {"kind": "recursive", "name": self._name(die), "size": None}
        self._busy.add(key)
        try:
            info = self._type_info_uncached(die, depth)
        finally:
            self._busy.discard(key)
        self._type_cache[key] = info
        return dict(info)

    def _type_info_uncached(self, die: Any, depth: int) -> Dict[str, Any]:
        tag = die.tag
        name = self._name(die)
        size = self._byte_size(die)

        if tag in QUALIFIER_TAGS:
            return self.type_info(self._deref(die), depth + 1)

        if tag == "DW_TAG_typedef":
            info = dict(self.type_info(self._deref(die), depth + 1))
            info["typedef_name"] = name
            if not info.get("name"):
                info["name"] = name or "?"
            if size is not None:
                info["size"] = size
            return info

        if tag in ("DW_TAG_pointer_type", "DW_TAG_reference_type", "DW_TAG_rvalue_reference_type"):
            return {"kind": "pointer", "name": name or "pointer", "size": size or 4}

        if tag == "DW_TAG_enumeration_type":
            return {
                "kind": "enum",
                "name": name or "enum",
                "size": size or 4,
                "enumerators": self._enumerators(die),
            }

        if tag == "DW_TAG_array_type":
            elem = self.type_info(self._deref(die), depth + 1)
            return {
                "kind": "array",
                "name": name or elem.get("name"),
                "size": size,
                "count": self._array_count(die),
                "elem": elem,
            }

        if tag in STRUCT_TAGS:
            return {
                "kind": "union" if tag == "DW_TAG_union_type" else "struct",
                "name": name or "(anonymous)",
                "size": size,
                "children": self._struct_fields(die, depth + 1),
            }

        if tag == "DW_TAG_base_type":
            attr = die.attributes.get("DW_AT_encoding")
            return {
                "kind": self._kind_from_encoding(attr.value if attr else None),
                "name": name or "?",
                "size": size,
                "encoding": self._encoding_name(attr.value) if attr else "",
            }

        if tag == "DW_TAG_subroutine_type":
            return {"kind": "func_ptr", "name": name or "function", "size": size or 4}

        return {"kind": "unknown", "name": name or tag, "size": size}

    def _struct_fields(self, die: Any, depth: int) -> List[Dict[str, Any]]:
        """收集一个 struct/union 的直接成员（含继承基类成员）。"""
        if depth > 32:
            return []
        fields: List[Dict[str, Any]] = []
        for child in die.iter_children():
            if child.tag == "DW_TAG_inheritance":
                off = self._member_location(child)
                base = self._deref(child)
                if base is not None:
                    info = self.type_info(base, depth + 1)
                    for sub in info.get("children", []):
                        item = dict(sub)
                        item["offset"] = off + int(sub["offset"])
                        item["name"] = "%s::%s" % (info.get("name", "base"), sub["name"])
                        fields.append(item)
                continue
            if child.tag != "DW_TAG_member":
                continue

            off = self._member_location(child)  # 唯一 offset 来源：DWARF
            type_die = self._deref(child)
            info = self.type_info(type_die, depth + 1)
            size = self._byte_size(type_die) if type_die is not None else None
            if size is None:
                size = info.get("size")

            field: Dict[str, Any] = {
                "name": self._name(child) or "(anonymous)",
                "offset": off,
                "size": size,
                "type": info.get("typedef_name") or info.get("name") or "?",
                "kind": info.get("kind", "unknown"),
            }
            if info.get("encoding"):
                field["encoding"] = info["encoding"]

            bit_size = child.attributes.get("DW_AT_bit_size")
            if bit_size is not None:
                field["bit_size"] = int(bit_size.value) if isinstance(bit_size.value, int) else None
                bit_off = child.attributes.get("DW_AT_bit_offset")
                field["bit_offset"] = int(bit_off.value) if (
                    bit_off is not None and isinstance(bit_off.value, int)) else None

            if info.get("enumerators") is not None:
                field["enumerators"] = info["enumerators"]
            if info.get("count") is not None:
                field["count"] = info["count"]
                field["elem"] = info["elem"]
            if info.get("children") is not None:
                field["children"] = info["children"]
            fields.append(field)
        return fields

    # ---------- 结构查找与布局 ----------

    def _all_candidates(self) -> List[Tuple[str, int, Any]]:
        out: List[Tuple[str, int, Any]] = []
        for cu_index, cu in enumerate(self.dwarf.iter_CUs()):
            for die in cu.iter_DIEs():
                if die.tag not in STRUCT_TAGS and die.tag != "DW_TAG_typedef":
                    continue
                name = self._name(die)
                if name:
                    out.append((name, cu_index, die))
        return out

    @staticmethod
    def _name_tokens(text: str) -> List[str]:
        """按驼峰/下划线切分名字，用于找不到结构时给出有用的相似候选。"""
        spaced = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", text)
        return [t for t in re.findall(r"[a-z0-9]+", spaced.lower()) if len(t) >= 2]

    def find_struct(self, name: str) -> Tuple[Tuple[str, int, Any], List[str]]:
        exact: List[Tuple[str, int, Any]] = []
        fuzzy = set()
        needle = name.lower().replace("_", "")
        needle_tokens = self._name_tokens(name)
        for item in self._all_candidates():
            nm, _, _ = item
            if nm == name:
                exact.append(item)
                continue
            compact = nm.lower().replace("_", "")
            candidate_tokens = set(self._name_tokens(nm))
            token_match = bool(needle_tokens) and all(t in candidate_tokens for t in needle_tokens)
            if needle and (needle in compact or compact in needle) or token_match:
                fuzzy.add(nm)
        if not exact:
            hint = sorted(fuzzy)[:12]
            raise ExtractionError(
                "DWARF 中找不到结构体 '%s'。相似候选: %s"
                % (name, ", ".join(hint) if hint else "(无)")
            )

        def score(item: Tuple[str, int, Any]) -> Tuple[int, int]:
            _, _, die = item
            base = die
            if die.tag == "DW_TAG_typedef":
                base = self._deref(die) or die
            byte_size = self._byte_size(base) or 0
            member_count = sum(1 for c in base.iter_children() if c.tag == "DW_TAG_member")
            return byte_size, member_count

        # 多 CU 可能有重复 typedef，取尺寸最大、成员最多（最完整）的那份
        best = max(exact, key=score)
        duplicates = sorted({nm for nm, _, _ in exact})
        return best, duplicates

    def _underlying_struct(self, die: Any) -> Any:
        base = die
        while base.tag in QUALIFIER_TAGS or base.tag == "DW_TAG_typedef":
            nxt = self._deref(base)
            if nxt is None:
                break
            base = nxt
        return base

    def layout(self, name: str) -> Dict[str, Any]:
        (resolved_name, cu_index, die), duplicates = self.find_struct(name)
        base = self._underlying_struct(die)
        size = self._byte_size(base)
        if size is None:
            size = self._byte_size(die)
        fields = self._struct_fields(base, 0)
        line_attr = die.attributes.get("DW_AT_decl_line")
        return {
            "struct": name,
            "resolved_name": resolved_name,
            "die_offset": hex(die.offset),
            "base_die_offset": hex(base.offset),
            "cu_index": cu_index,
            "dwarf_version": int(self.dwarf_version),
            "byte_size": size,
            "field_count": len(fields),
            "decl_line": int(line_attr.value) if line_attr is not None and isinstance(line_attr.value, int) else None,
            "duplicate_definitions": duplicates,
            "fields": fields,
        }

    def build_cache(self, names: List[str]) -> Dict[str, Any]:
        with open(self.axf_path, "rb") as fp:
            digest = hashlib.sha256(fp.read()).hexdigest()
        return {
            "schema_version": 1,
            "generated_at": datetime.datetime.now().astimezone().isoformat(timespec="seconds"),
            "axf": {
                "path": os.path.abspath(self.axf_path),
                "sha256": digest,
                "size": os.path.getsize(self.axf_path),
                "dwarf_version": int(self.dwarf_version),
            },
            "structs": {name: self.layout(name) for name in names},
        }


def flatten(layout: Dict[str, Any]) -> List[Dict[str, Any]]:
    """把嵌套结构展开为带绝对 offset 的扁平字段列表，按 offset 排序。"""
    result: List[Dict[str, Any]] = []

    def walk(fields: List[Dict[str, Any]], prefix: str, base: int) -> None:
        for field in fields:
            path = prefix + str(field["name"])
            item = {
                "path": path,
                "offset": base + int(field["offset"]),
                "size": field.get("size"),
                "type": field.get("type"),
                "kind": field.get("kind"),
                "bit_size": field.get("bit_size"),
                "bit_offset": field.get("bit_offset"),
                "enumerators": field.get("enumerators"),
                "count": field.get("count"),
                "elem": field.get("elem"),
            }
            result.append(item)
            if field.get("children"):
                walk(field["children"], path + ".", item["offset"])

    walk(layout.get("fields", []), "", 0)
    result.sort(key=lambda x: x["offset"])
    return result


def _configure_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8")
        except Exception:
            pass


def main(argv: Optional[List[str]] = None) -> int:
    _configure_stdio()
    parser = argparse.ArgumentParser(
        description="从 axf 的 DWARF 调试信息提取 C 结构体布局（所有 offset 来自 DWARF）"
    )
    parser.add_argument("axf", help="Keil 生成的 .axf 路径")
    parser.add_argument("structs", nargs="*", help="结构体/typedef 名称（单个查询时使用）")
    parser.add_argument("--flat", action="store_true", help="展开嵌套结构为扁平字段")
    parser.add_argument("--cache", action="store_true", help="生成多结构缓存（带 sha256 与时间戳）")
    parser.add_argument("--list", dest="list_pattern", help="列出名称包含该关键字的结构/typedef")
    parser.add_argument("-o", "--out", help="输出到文件（默认 stdout）")
    args = parser.parse_args(argv)

    try:
        with DwarfLayout(args.axf) as extractor:
            if args.list_pattern:
                names = sorted({nm for nm, _, _ in extractor._all_candidates()
                                if args.list_pattern.lower() in nm.lower()})
                result: Any = names
            elif args.cache:
                if not args.structs:
                    parser.error("--cache 需要至少一个结构体名")
                result = extractor.build_cache(args.structs)
            else:
                if len(args.structs) != 1:
                    parser.error("需要且仅需要一个结构体名（或用 --cache / --list）")
                layout = extractor.layout(args.structs[0])
                if args.flat:
                    result = {
                        "struct": layout["struct"],
                        "byte_size": layout["byte_size"],
                        "fields": flatten(layout),
                    }
                else:
                    result = layout

        text = json.dumps(result, indent=2, ensure_ascii=False)
        if args.out:
            with open(args.out, "w", encoding="utf-8") as fp:
                fp.write(text + "\n")
            sys.stderr.write("已写入 %s\n" % args.out)
        else:
            print(text)
        return 0
    except (ExtractionError, OSError) as exc:
        sys.stderr.write("错误: %s\n" % exc)
        return 2


if __name__ == "__main__":
    sys.exit(main())
