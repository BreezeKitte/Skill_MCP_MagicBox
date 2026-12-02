#!/usr/bin/env python3
# Copyright (c) 2026 BreezeKitte
# SPDX-License-Identifier: MIT

"""桥接层：以 sys.path 引用同机 jlink-commander skill，绝不复制其代码。

设计要点：
  · 默认位置 = 与本 skill 同级的 ../jlink-commander/scripts；
    可用环境变量 JLINK_COMMANDER_SKILL_DIR 覆盖（跨机器/自定义目录）。
  · 复用 jlink-commander 已 vendor 的 pywinpty / pyelftools：
    调用其 bootstrap.ensure_deps() 离线自举，不下载、不装系统 Python。
  · 找不到依赖时给出清晰错误与修复步骤，不静默降级、不复制代码。
"""

import os
import sys

# bridge.py 位于 <skill>/scripts/live_monitor/bridge.py，上溯三级得到 skill 根
_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
_DEFAULT_SCRIPTS = os.path.normpath(
    os.path.join(_ROOT, os.pardir, "jlink-commander", "scripts"))


def scripts_dir():
    override = os.environ.get("JLINK_COMMANDER_SKILL_DIR")
    return os.path.normpath(override) if override else _DEFAULT_SCRIPTS


def ensure_deps():
    """把 jlink-commander 的 scripts 注入 sys.path 并自举其 vendor 依赖。"""
    d = scripts_dir()
    if not os.path.isdir(d):
        raise RuntimeError(
            "找不到 jlink-commander skill 的 scripts 目录：%s\n"
            "本 skill 不复制其代码，需同机安装 jlink-commander。\n"
            "修复：\n"
            "  1) 把 jlink-commander 放到 ~/.workbuddy/skills/jlink-commander；或\n"
            "  2) 设环境变量 JLINK_COMMANDER_SKILL_DIR 指向其 scripts 目录。" % d)
    if d not in sys.path:
        sys.path.insert(0, d)

    deps = {"ok": False, "error": "未执行"}
    try:
        from jlink_commander.bootstrap import ensure_deps as _ensure
        deps = _ensure()
    except Exception as exc:  # noqa: BLE001
        deps = {"ok": False, "error": "依赖自举失败: %s" % exc}
    return {"scripts_dir": d, "deps": deps}


def load():
    """导入并打包所有复用点。返回一个 dict；失败时抛带修复提示的 RuntimeError。"""
    info = ensure_deps()
    try:
        import parse_memory
        from jlink_commander import core
        from jlink_commander import session as session_mod
        from jlink_commander import resolve_exe, resolve_elf
    except Exception as exc:  # noqa: BLE001
        raise RuntimeError(
            "无法从 jlink-commander 导入复用模块（%s）。\n"
            "依赖报告：%s\n"
            "请确认 jlink-commander 安装完整、其 vendor/ 下的 wheel 可解压。"
            % (exc, info["deps"]))
    info.update({"parse_memory": parse_memory, "core": core,
                 "session": session_mod, "resolve_exe": resolve_exe,
                 "resolve_elf": resolve_elf})
    return info


# ---- 注入给 sampling.py 的真实实现 ----
def layout_getter(pm):
    def _get(struct_name, layout_path, axf):
        lp = layout_path or pm.DEFAULT_STRUCT_CACHE
        layout, _source = pm.load_layout_for_struct(struct_name, lp, axf)
        return layout
    return _get


def struct_parser(pm):
    def _parse(struct_name, buf, layout_path, base, axf):
        return pm.parse_struct_bytes(struct_name, buf,
                                     layout_path or pm.DEFAULT_STRUCT_CACHE,
                                     base, axf)
    return _parse


def mem_assembler(core):
    def _assemble(text, addr, length):
        lines = core.parse_mem_lines(text)
        return core.assemble_region_lines(lines, addr, length, 8)
    return _assemble


def global_resolver(resolve_elf, axf, globals_dict):
    if not axf:
        return None
    r = resolve_elf(axf, globals_dict or {}, {})
    gmap = r.get("globals", {})
    def _resolve(name):
        info = gmap.get(name)
        return info.get("addr") if info else None
    return _resolve
