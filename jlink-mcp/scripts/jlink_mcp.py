#!/usr/bin/env python3
# Copyright (c) 2026 BreezeKitte
# SPDX-License-Identifier: MIT

"""Jlink-MCP — single stdio MCP server unifying all J-Link capabilities.

Design (user directive 2026-12-02):
  * Commander  -> writes / flash / CPU control / core registers / DWARF static
  * HSS        -> pure data monitoring and reading, especially high-frequency

The server does NOT re-implement anything. It imports the two existing server
modules as libraries and exposes a compact, deduplicated tool surface:
  39 tools (Commander 28 + Live-Monitor 11) -> 14 tools.

No tool is deleted from the underlying skills: the old servers remain usable
for rollback. Only this unified entry point hides the duplicates.

Cross-probe guard: Commander persistent sessions and HSS DLL sessions both
own the probe exclusively; opening one while the other is alive is refused.
"""
import json
import os
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
_SKILLS = os.path.dirname(os.path.dirname(HERE))
_BUNDLED = os.path.normpath(os.path.join(HERE, os.pardir, "_backend"))


def _resolve_backend(env_name, skill_name):
    """Locate one back end's scripts dir.

    Resolution order (v1.2.0, self-contained layout):
      1. explicit env override, only when that directory really exists;
      2. the copy merged into this skill at _backend/<skill>/scripts;
      3. a sibling skill installed next to this one (legacy layout).

    The merged copies keep the two skills as siblings, so the relative paths
    they use internally (bootstrap .deps/vendor, bridge.py ../jlink-commander)
    stay valid without editing their code.
    """
    candidates = [
        os.environ.get(env_name),
        os.path.join(_BUNDLED, skill_name, "scripts"),
        os.path.join(_SKILLS, skill_name, "scripts"),
    ]
    for candidate in candidates:
        if candidate and os.path.isdir(candidate):
            return os.path.abspath(candidate)
    return os.path.abspath(os.path.join(_BUNDLED, skill_name, "scripts"))


CMD_DIR = _resolve_backend("JLINK_COMMANDER_SKILL_DIR", "jlink-commander")
LM_DIR = _resolve_backend("JLINK_LIVE_MONITOR_SKILL_DIR", "jlink-live-monitor")
# bridge.py reads these process-wide: pin them to what we actually resolved so a
# stale value in the environment can never point the back ends somewhere else.
os.environ["JLINK_COMMANDER_SKILL_DIR"] = CMD_DIR
os.environ["JLINK_LIVE_MONITOR_SKILL_DIR"] = LM_DIR
for _d in (CMD_DIR, LM_DIR):
    if _d not in sys.path:
        sys.path.insert(0, _d)

try:
    import jlink_commander_mcp as CMD
    import jlink_live_monitor_mcp as LM
    from live_monitor import selftest as lm_selftest
    _IMPORT_ERROR = None
except Exception as exc:  # noqa: BLE001
    CMD = LM = lm_selftest = None
    _IMPORT_ERROR = "%s: %s" % (type(exc).__name__, exc)

# ---------------------------------------------------------------------------
# Single engine version (user directive 2026-12-02):
#   Commander spawns JLink.exe, HSS loads JLink_x64.dll directly, and RTT /
#   SystemView will follow the same rule. Every channel MUST use the SAME
#   installed version, and that version MUST be the newest one installed.
# The Commander resolver already picks the newest JLink_V* install, so we pin the
# HSS DLL to that very install instead of letting each channel search on its own
# (which is how the old HSS ended up on V8.88 while Commander ran V9.88).
# ---------------------------------------------------------------------------
ENGINE_EXE = None
ENGINE_DLL = None
try:
    if CMD is not None:
        from jlink_commander import core as _cmd_core

        ENGINE_EXE = _cmd_core.resolve_exe()
        _shared_dll = os.path.join(os.path.dirname(ENGINE_EXE), "JLink_x64.dll")
        if os.path.isfile(_shared_dll):
            ENGINE_DLL = _shared_dll
            os.environ["JLINK_DLL_PATH"] = _shared_dll
except Exception:  # noqa: BLE001
    ENGINE_EXE = None
    ENGINE_DLL = None

VERSION = "1.3.0"
IRON_RULE = ("R11: omega/theta/appState are NOT proof of rotation. "
             "Only Hall bits toggling over time + user on-site look/listen.")

# ---------------------------------------------------------------------------
# Scene router (v1.1.0): pure-static, no hardware, no probe ownership.
# Lets the Agent pick the right channel from a natural-language task instead of
# guessing among 16 tools. Highest score wins; ties -> first (most specific).
# ---------------------------------------------------------------------------
ROUTES = [
    {"id": "orchestrate", "channel": "cmd_* + rtt(hss) 分两次连接",
     "keys": ["一条龙", "编排", "复位后采样", "写参数再抓", "先写后读", "整体", "自动化", "一键", "orchestrate"],
     "tools": ["cmd_session", "rtt(action=capture)"],
     "speed_khz": 20000,
     "flow": "阶段1(控制,4MHz): cmd_session(open,go=false)→settle→g→cmd_write→读回→close；"
             "阶段2(RTT,20MHz): rtt(action=capture,addr=...,speed=20000,fast=true)→分析→it6721_output(false)",
     "pre": "两阶段物理互斥(Commander 写 connect 复位 CPU，RTT capture 也复位)，绝不可同会话；"
            "关键参数固化进 main.c 更可靠(C56)；调试完必须关电回读",
     "note": "智能化编排：自动选通道+频率档+互斥切换，但跨协议单次连接物理上不成立",
     "plan": [
         {"step": 1, "channel": "cmd_*", "speed_khz": 4000, "action": "reset/write/verify", "probe": " Commander 独占"},
         {"step": 2, "channel": "rtt", "speed_khz": 20000, "action": "boot capture (R10 + fast)", "probe": "DLL 独占，先确认阶段1已 close"},
         {"step": 3, "action": "power off + readback", "tool": "it6721_output(false)"},
     ]},
    {"id": "waveform", "channel": "hss_*",
     "keys": ["波形", "采样", "高频", "电流环", "iq", "id", "观测器", "omega", "theta",
              "抖", "纹波", "噪声", "连续", "时序", "us", "µs", "高速", "sample", "waveform"],
     "tools": ["hss_session_start", "hss_capture", "hss_stop"],
     "speed_khz": 20000,
     "flow": "关 Commander 会话→hss_session_start(power_confirmed=true,speed=20000)→hss_capture(blocks)→hss_stop",
     "pre": "电源已确认；地址来自本次 .map；Hall/波形判据用物理证据",
     "note": "R13：读数据只用 HSS/Live Monitor，禁止单点 mem 读下动态结论"},
    {"id": "rotation", "channel": "hss_guard",
     "keys": ["真转", "转没转", "在抖", "原地抖", "hall", "霍尔", "位翻转", "验证旋转", "现场"],
     "tools": ["hss_guard"],
     "flow": "hss_session_start→hss_guard(hall_addr)→用户现场看/听→hss_stop",
     "pre": "Hall 引脚映射与位宽须从当前板级配置取证；读完整 32 位",
     "note": "永不自动确认真转；omega/theta/appState 不是判据（R11）"},
    {"id": "rtos", "channel": "sv (外部 GUI + 固件插桩)",
     "keys": ["任务切换", "中断嵌套", "cpu load", "cpu占用", "优先级", "os", "osek",
              "freertos", "调度", "时延", "deadline", "事件时序", "哪个中断", "卡在哪"],
     "tools": ["sv(action=assess)", "sv(action=record)"],
     "flow": "sv(assess)→确认固件已插桩 SEGGER_SYSVIEW_*→SystemView.exe 录制/导出 CSV",
     "pre": "固件需加 SEGGER_SYSVIEW + RTT(ROM<2KB/RAM~600B/<1%)；GUI 独占探针",
     "note": "当前固件无插桩→只能用 assess 看工具链；数据流要等插桩"},
    {"id": "log", "channel": "rtt (固件插桩 + 主机工具)",
     "keys": ["日志", "printf", "打印", "log", "串口", "uart", "文本回传", "状态打印",
              "逐拍", "二进制帧", "rtt", "吞吐", "抓数", "抓帧"],
     "tools": ["rtt(action=capture)", "rtt(action=assess)", "rtt(action=guide)"],
     "speed_khz": 20000,
     "flow": "rtt(action=capture,addr=0x...,speed=20000,fast=true) 一次 connect→R10 boot→紧密轮询→落盘；"
             "或 rtt(assess)→固件插桩→RTTLogger.exe",
     "pre": "固件需插桩 + 控制块地址(从 axf 的 _SEGGER_RTT 取)；同一时刻只允许一个主机程序读 RTT",
     "note": "实测 J-Link Ultra V7+S32K144：20MHz+fast=1.385MB/s/94.8%解码；30MHz 崩、50MHz 连不上"},
    {"id": "flash", "channel": "cmd_*",
     "keys": ["烧录", "刷写", "下载", "hex", "固件", "flash", "verify", "校验", "擦除", "erase"],
     "tools": ["cmd_flash"],
     "flow": "cmd_flash(action=flash)→cmd_flash(action=verify)",
     "pre": "核 hex sha256 + J-Link 通路 + 电源 + 跳线；写完必读回（R6）",
     "note": "烧录前关 HSS/SystemView"},
    {"id": "write", "channel": "cmd_*",
     "keys": ["写参数", "在线写", "改ram", "写ram", "写寄存器", "设变量", "write", "定标"],
     "tools": ["cmd_write", "cmd_session"],
     "flow": "cmd_session(open,go=false)→settle→g→cmd_write→读回→只在 NoHalt 会话内继续",
     "pre": "关键参数固化进 main.c 更可靠（RAM 写窗口窄，C56）",
     "note": "写完必读回；halt 会停电机"},
    {"id": "core", "channel": "cmd_*",
     "keys": ["复位", "reset", "halt", "暂停", "继续", "resume", "寄存器", "hardfault",
              "cfsr", "fault", "栈回溯", "内核", "断点"],
     "tools": ["cmd_control", "cmd_regs"],
     "flow": "cmd_control(action=reset/halt/resume) 或 cmd_regs(action=regs/fault)",
     "pre": "halt 冻结内核=电机停转，仅在安全时；fault 用 NoHalt 默认",
     "note": "一次性诊断可用 Commander；连续观测走 HSS"},
    {"id": "elf", "channel": "cmd_* (静态, 不碰硬件)",
     "keys": ["地址", "addr2line", "结构体", "dwarf", "axf", "全局变量", "符号", "栈", "类型", "宏"],
     "tools": ["cmd_dwarf", "cmd_build_script"],
     "flow": "cmd_dwarf(action=resolve/parse/addr2line/...)",
     "pre": "需要 .axf/.elf；纯静态解析，不占探针",
     "note": "R6：改 .bss 后必须从本次 .map 重算全部地址"},
    {"id": "status", "channel": "jlink_status",
     "keys": ["自检", "状态", "环境", "供电", "vtref", "连上没", "会话", "selftest"],
     "tools": ["jlink_status"],
     "flow": "jlink_status(check=selftest)→jlink_status(check=probe)",
     "pre": "check=selftest/sessions 不碰真机",
     "note": "先自检再上探针"},
    {"id": "trace", "channel": "外部工具 (不在 MCP)",
     "keys": ["指令级", "覆盖率", "coverage", "j-trace", "每条指令", "profiling", "otf"],
     "tools": [],
     "flow": "J-Trace + ETM（S32K144 是否引出 trace 引脚【待查证】）",
     "pre": "需硬件 trace 引脚 + J-Trace 探针",
     "note": "当前痛点=变量波形，HSS 已够；不据此采购"},
]

# Probe owners are mutually exclusive: Commander sessions / HSS DLL / SystemView.
_SV_PROBE_NOTE = ("SystemView J-Link recorder also owns the probe. Close it before "
                  "cmd_*/hss_* and vice versa.")

TOOLS = [
    {"name": "jlink_status",
     "description": "Unified status. check=sessions(default, no HW)|probe(VTref, probe only)|selftest(both mock suites)|all.",
     "inputSchema": {"type": "object", "properties": {
         "check": {"type": "string", "enum": ["sessions", "probe", "selftest", "all"]}}}},
    {"name": "cmd_exec",
     "description": "Commander: run raw J-Link Commander commands (one-shot process). For CPU control/flash use the dedicated tools below.",
     "inputSchema": {"type": "object", "properties": {
         "commands": {"type": "array"}, "jlink_exe": {"type": "string"}, "timeout": {"type": "integer"}},
         "required": ["commands"]}},
    {"name": "cmd_session",
     "description": "Commander persistent session (one connect, no re-reset). action=open|exec|status|close. Use for writes/CPU control, NOT for data reading.",
     "inputSchema": {"type": "object", "properties": {
         "action": {"type": "string", "enum": ["open", "exec", "status", "close"]},
         "session_id": {"type": "string"}, "commands": {"type": "array"},
         "device": {"type": "string"}, "iface": {"type": "string"}, "speed": {"type": "integer"},
         "go": {"type": "boolean"}, "resume": {"type": "boolean"}, "timeout": {"type": "number"}},
         "required": ["action"]}},
    {"name": "cmd_flash",
     "description": "Commander: action=flash(.hex)|verify(.hex/.bin readback)|erase. Flash then verify is mandatory (R6).",
     "inputSchema": {"type": "object", "properties": {
         "action": {"type": "string", "enum": ["flash", "verify", "erase"]},
         "hex_path": {"type": "string"}, "file": {"type": "string"},
         "addr": {"type": "string"}, "length": {"type": "integer"},
         "reset_after": {"type": "boolean"}, "verbose": {"type": "boolean"},
         "device": {"type": "string"}, "iface": {"type": "string"}, "speed": {"type": "integer"}},
         "required": ["action"]}},
    {"name": "cmd_write",
     "description": "Commander: write one RAM word in a connect->g->wN->readback->q session. width=1/2/4/8. Resolves axf+global if addr omitted.",
     "inputSchema": {"type": "object", "properties": {
         "addr": {"type": "string"}, "value": {"type": "string"},
         "width": {"type": "integer", "enum": [1, 2, 4, 8]},
         "axf": {"type": "string"}, "global": {"type": "string"}, "member": {"type": "string"},
         "device": {"type": "string"}, "iface": {"type": "string"}, "speed": {"type": "integer"}},
         "required": ["value"]}},
    {"name": "cmd_control",
     "description": "Commander CPU control: action=reset|halt|resume. halt freezes the core (stops motor) - only when safe.",
     "inputSchema": {"type": "object", "properties": {
         "action": {"type": "string", "enum": ["reset", "halt", "resume"]},
         "reset_after": {"type": "boolean"}, "dry": {"type": "boolean"},
         "device": {"type": "string"}, "iface": {"type": "string"}, "speed": {"type": "integer"}},
         "required": ["action"]}},
    {"name": "cmd_regs",
     "description": "Commander: action=regs(CPU registers, implicitly halts)|fault(CFSR/HFSR/DFSR/MMFAR/BFAR decoded, NoHalt default).",
     "inputSchema": {"type": "object", "properties": {
         "action": {"type": "string", "enum": ["regs", "fault"]},
         "halt": {"type": "boolean"}, "dry": {"type": "boolean"},
         "device": {"type": "string"}, "iface": {"type": "string"}, "speed": {"type": "integer"}},
         "required": ["action"]}},
    {"name": "cmd_dwarf",
     "description": "Commander static DWARF/AXF (no HW): action=resolve|parse|addr2line|func|type|var|stack|macro. Pass the action's native args.",
     "inputSchema": {"type": "object", "properties": {
         "action": {"type": "string", "enum": ["resolve", "parse", "addr2line", "func", "type", "var", "stack", "macro"]},
         "axf": {"type": "string"}, "addr": {"type": "string"}, "name": {"type": "string"},
         "struct_name": {"type": "string"}, "hex_data": {"type": "string"},
         "type_name": {"type": "string"}, "var_name": {"type": "string"},
         "pc": {"type": "string"}, "globals": {"type": "object"},
         "member_paths": {"type": "object"}, "names": {"type": "array"}},
         "required": ["action"]}},
    {"name": "cmd_build_script",
     "description": "Commander: generate Commander script text for review (no execution). kind=connect|flash|write_ram.",
     "inputSchema": {"type": "object", "properties": {
         "kind": {"type": "string", "enum": ["connect", "flash", "write_ram"]},
         "device": {"type": "string"}, "iface": {"type": "string"}, "speed": {"type": "integer"},
         "hex_path": {"type": "string"}, "addr": {"type": "string"}, "value": {"type": "string"}},
         "required": ["kind"]}},
    {"name": "hss_session_start",
     "description": "HSS: DLL-direct open, connect resets once then no reset. For DATA READING. attach=true attaches without reset. Needs power_confirmed=true.",
     "inputSchema": {"type": "object", "properties": {
         "power_confirmed": {"type": "boolean"}, "session_id": {"type": "string"},
         "device": {"type": "string"}, "dll_path": {"type": "string"},
         "serial_number": {"type": "integer"}, "attach": {"type": "boolean"},
         "settle_ms": {"type": "integer"}},
         "required": ["power_confirmed"]}},
    {"name": "hss_capture",
     "description": "HSS: background sample RAM blocks, microsecond timestamps + measured rate. blocks=[{addr,num_bytes,struct?,name?}]. Optional axf/layout_path for named fields. Reusable without reconnect.",
     "inputSchema": {"type": "object", "properties": {
         "blocks": {"type": "array"}, "session_id": {"type": "string"},
         "period_us": {"type": "integer"}, "duration_s": {"type": "number"},
         "preview": {"type": "integer"}, "axf": {"type": "string"},
         "layout_path": {"type": "string"}, "path": {"type": "string"},
         "fmt": {"type": "string", "enum": ["csv", "json", "both"]}},
         "required": ["blocks"]}},
    {"name": "hss_guard",
     "description": "HSS true-rotation guard: sample Hall GPIO over time, count bit flips, output R11 verdict. Never auto-confirms rotation - user must check on site.",
     "inputSchema": {"type": "object", "properties": {
         "hall_addr": {"type": "string"}, "session_id": {"type": "string"},
         "samples": {"type": "integer"}, "interval_ms": {"type": "integer"},
         "observer_blocks": {"type": "array"}, "axf": {"type": "string"}},
         "required": ["hall_addr"]}},
    {"name": "hss_stop",
     "description": "HSS: stop capture, close DLL session, release probe.",
     "inputSchema": {"type": "object", "properties": {
         "session_id": {"type": "string"}}}},
    {"name": "jlink_route",
     "description": "START HERE: describe the task in plain words (task=...), get the recommended channel + tool sequence + prerequisites. Pure static, no probe. Use when unsure which tool to call.",
     "inputSchema": {"type": "object", "properties": {
         "task": {"type": "string"}}, "required": ["task"]}},
    {"name": "rtt",
     "description": "RTT text/binary log. action=assess(check host tools + optionally detect instrumentation via axf/elf/firmware)|guide(how to add SEGGER_RTT to firmware)|read(returns host commands only)|capture(REAL read via J-Link DLL: pin control block with addr, read a channel for seconds to out file; closes Commander/HSS first). Firmware instrumentation is project-specific; assess never assumes it.",
     "inputSchema": {"type": "object", "properties": {
         "action": {"type": "string", "enum": ["assess", "guide", "read", "capture"]},
         "axf": {"type": "string"}, "elf": {"type": "string"}, "firmware": {"type": "string"},
         "host": {"type": "string"}, "port": {"type": "integer"},
         "seconds": {"type": "number"}, "max_bytes": {"type": "integer"},
         "addr": {"type": "string", "description": "RTT control block address (e.g. 0x20000100); set when auto-detect hangs"},
         "channel": {"type": "integer", "description": "RTT channel to read (default 0)"},
         "device": {"type": "string", "description": "target device name (default S32K144)"},
         "speed": {"type": "integer", "description": "SWD speed kHz (default 20000 = measured optimum; stable 1000..20000, 30000 collapses, 50000 fails)"},
         "serial": {"type": "integer", "description": "J-Link serial number (0=auto)"},
         "settle": {"type": "number", "description": "settle seconds while halted at reset vector (R10, default 1.8)"},
         "fast": {"type": "boolean", "description": "tight poll, zero per-call logging (default true; prevents RTT up-buffer tearing)"},
         "out": {"type": "string", "description": "raw binary output path"},
         "json_out": {"type": "string", "description": "JSON stats/chunks output path"}},
         "required": ["action"]}},
    {"name": "sv",
     "description": "SystemView RTOS/event analysis. action=assess(check SystemView.exe + CLI capability)|guide(firmware SEGGER_SYSVIEW instrumentation steps; supports OSEK/FreeRTOS)|cli(build SystemView.exe command for start/stop/export - GUI owns probe). Instrumentation is project-specific and never assumed.",
     "inputSchema": {"type": "object", "properties": {
         "action": {"type": "string", "enum": ["assess", "guide", "cli"]},
         "op": {"type": "string", "enum": ["start", "stop", "save", "export", "export-contexts", "export-terminal", "quit"]},
         "device": {"type": "string"}, "if": {"type": "string"}, "speed": {"type": "integer"},
         "usb": {"type": "integer"}, "rttcbaddr": {"type": "string"},
         "file": {"type": "string"}, "delay": {"type": "integer"}},
         "required": ["action"]}},
]


def _need():
    if _IMPORT_ERROR:
        raise RuntimeError(
            "Cannot load the bundled J-Link back ends (see _resolve_backend). "
            "Expected them at jlink-mcp/_backend/<skill>/scripts, "
            "(or set JLINK_COMMANDER_SKILL_DIR / JLINK_LIVE_MONITOR_SKILL_DIR). "
            "Import error: %s" % _IMPORT_ERROR)


def _strip(args, keys):
    return {k: v for k, v in args.items() if k not in keys}


def _probe_guard(hss_wanted):
    """Commander persistent session and HSS DLL cannot own the probe together."""
    if _IMPORT_ERROR:
        return
    if hss_wanted:
        live = [s for s in (CMD.jl_session.list_sessions() or [])]
        if live:
            raise RuntimeError("Commander sessions alive: %s. Close them (cmd_session close) "
                               "before HSS - the DLL owns the probe exclusively." % live)
    else:
        if LM._HSS_SESSIONS:
            raise RuntimeError("HSS sessions alive: %s. Call hss_stop first - "
                               "Commander and HSS cannot share the probe." % list(LM._HSS_SESSIONS))


def t_status(args):
    _need()
    check = args.get("check", "sessions")
    out = {"server": "Jlink-MCP", "version": VERSION,
           "commander_dir": CMD_DIR, "live_monitor_dir": LM_DIR}
    if check in ("sessions", "all"):
        out["commander_sessions"] = CMD.t_session_status({})
        out["commander_legacy_sessions"] = LM.t_status({})
        out["hss_sessions"] = {k: v.status() for k, v in LM._HSS_SESSIONS.items()}
        out["routing"] = {"write/control/core": "cmd_*", "data/read/high-freq": "hss_*",
                          "auto-router": "jlink_route(task=...)", "rtos/events": "sv (needs firmware instrumentation)",
                          "text-log": "rtt (needs firmware instrumentation)"}
        import importlib.util as _ilu
        _cap_path = os.path.join(HERE, "rtt_capture.py")
        if os.path.isfile(_cap_path):
            _spec = _ilu.spec_from_file_location("rtt_capture", _cap_path)
            _cap = _ilu.module_from_spec(_spec)
            _spec.loader.exec_module(_cap)
            out["swd_speeds"] = {
                "profiles": _cap.SWD_SPEED_PROFILES,
                "default_khz": _cap.SWD_SPEED_DEFAULT,
                "stable_max_khz": _cap.SWD_SPEED_STABLE_MAX,
                "note": "Measured on J-Link Ultra V7 + S32K144 (2026-12-26, R15). "
                        "Other probes/targets: sweep before raising; 30000 collapses, 50000 fails connect.",
            }
    if check in ("probe", "all"):
        out["probe"] = CMD.t_hw_status(_strip(args, {"check"}))
    if check in ("selftest", "all"):
        out["selftest"] = {"commander_env": CMD.selftest(args.get("jlink_exe")),
                           "live_monitor_mock": lm_selftest.run_selftest()}
    return out


def t_cmd_exec(args):
    _need(); _probe_guard(False)
    return CMD.t_exec(args)


def t_cmd_session(args):
    _need()
    action = args.get("action")
    a = _strip(args, {"action"})
    if action == "open":
        _probe_guard(False)
        return CMD.t_session_open(a)
    if action == "exec":
        return CMD.t_session_exec(a)
    if action == "status":
        return CMD.t_session_status(a)
    if action == "close":
        return CMD.t_session_close(a)
    raise ValueError("cmd_session action must be open|exec|status|close")


def t_cmd_flash(args):
    _need(); _probe_guard(False)
    action = args.get("action")
    a = _strip(args, {"action"})
    if action == "flash":
        return CMD.t_flash(a)
    if action == "verify":
        return CMD.t_verify_flash(a)
    if action == "erase":
        return CMD.t_erase_flash(a)
    raise ValueError("cmd_flash action must be flash|verify|erase")


def t_cmd_write(args):
    _need(); _probe_guard(False)
    a = dict(args)
    if not a.get("addr") and a.get("axf") and a.get("global"):
        r = CMD.resolve_elf(a["axf"], {a["global"]: None},
                            {a["global"]: [[a["global"], [a["member"]]]]} if a.get("member") else {})
        if a.get("member"):
            info = r.get("members", {}).get("%s.%s" % (a["global"], a["member"]))
            addr = (info or {}).get("abs")
        else:
            addr = (r.get("globals", {}).get(a["global"]) or {}).get("addr")
        if addr is None:
            raise ValueError("DWARF could not resolve %s.%s" % (a["global"], a.get("member")))
        a["addr"] = hex(int(addr))
    return CMD.t_write_ram(a)


def t_cmd_control(args):
    _need(); _probe_guard(False)
    action = args.get("action")
    a = _strip(args, {"action"})
    if action == "reset":
        return CMD.t_reset(a)
    if action == "halt":
        return CMD.t_halt(a)
    if action == "resume":
        return CMD.t_resume(a)
    raise ValueError("cmd_control action must be reset|halt|resume")


def t_cmd_regs(args):
    _need(); _probe_guard(False)
    action = args.get("action")
    a = _strip(args, {"action"})
    if action == "regs":
        return CMD.t_read_registers(a)
    if action == "fault":
        return CMD.t_read_fault_registers(a)
    raise ValueError("cmd_regs action must be regs|fault")


_DWARF_ACTIONS = {
    "resolve": "t_dwarf_resolve", "parse": "t_parse_struct",
    "addr2line": "t_addr2line", "func": "t_func_info",
    "type": "t_type_tree", "var": "t_var_location",
    "stack": "t_stack_trace", "macro": "t_macro_info",
}


def t_cmd_dwarf(args):
    _need()
    action = args.get("action")
    if action not in _DWARF_ACTIONS:
        raise ValueError("cmd_dwarf action must be one of %s" % sorted(_DWARF_ACTIONS))
    return getattr(CMD, _DWARF_ACTIONS[action])(_strip(args, {"action"}))


def t_cmd_build_script(args):
    _need()
    return CMD.t_build_script(args)


def t_hss_start(args):
    _need(); _probe_guard(True)
    return LM.t_hss_session_start(args)


def t_hss_capture(args):
    _need()
    return LM.t_hss_capture(args)


def t_hss_stop(args):
    _need()
    return LM.t_hss_stop(args)


def t_route(args):
    """Pure-static scene router. Never touches hardware, never owns the probe."""
    task = str(args.get("task") or "").lower()
    if not task:
        raise ValueError("task required: describe what you want to do in plain words")
    scored = []
    for r in ROUTES:
        hits = [k for k in r["keys"] if k.lower() in task]
        if hits:
            scored.append((len(hits), r, hits))
    scored.sort(key=lambda x: -x[0])
    if not scored:
        return {"matched": False, "task": task,
                "suggestion": "No keyword matched. Try jlink_status(check=selftest) first, "
                              "or rephrase with one of: 波形/真转/烧录/写参数/任务切换/日志/地址/自检.",
                "channels": sorted({r["channel"] for r in ROUTES})}
    best = scored[0]
    _, r, hits = best
    out = {"matched": True, "task": task, "route": r["id"], "channel": r["channel"],
           "tools": r["tools"], "flow": r["flow"], "prerequisites": r["pre"],
           "note": r["note"], "matched_keywords": hits,
           "alternatives": [{"id": x[1]["id"], "channel": x[1]["channel"]}
                            for x in scored[1:4]]}
    if "speed_khz" in r:
        out["speed_khz"] = r["speed_khz"]
    if "plan" in r:
        out["plan"] = r["plan"]
    out["speed_profiles_note"] = "SWD speed is configurable per call (speed_khz); see jlink_status(check=sessions).swd_speeds"
    return out


def _seg_dir():
    """Locate SEGGER J-Link install dir portably (no hard-coded drive letter)."""
    import glob as _g
    bases = [os.environ.get("SEGGER_DIR")]
    if sys.platform == "win32":
        # Derive Program Files roots from the environment so the skill works on
        # any drive letter and on non-English Windows installs.
        pf = os.environ.get("ProgramFiles")
        pf86 = os.environ.get("ProgramFiles(x86)")
        if pf:
            bases.append(os.path.join(pf, "SEGGER", "JLink_*"))
        if pf86:
            bases.append(os.path.join(pf86, "SEGGER", "JLink_*"))
        # Fallback only when the environment variables are absent.
        if not pf and not pf86:
            bases += [os.path.join(os.path.abspath(os.sep), "Program Files", "SEGGER", "JLink_*")]
    else:
        bases += ["/opt/SEGGER/JLink*", "/usr/local/SEGGER/JLink*"]
    for b in bases:
        if not b:
            continue
        for d in sorted(_g.glob(b), reverse=True):
            if os.path.isdir(d):
                return d
    return None


def t_rtt(args):
    """RTT assess/guide/read. assess+guide are hardware-free; read uses Telnet :19021."""
    action = args.get("action")
    seg = _seg_dir()
    tools = {}
    if seg:
        for name in ("JLinkRTTLogger.exe", "JLinkRTTClient.exe", "JLinkRTTViewer.exe"):
            tools[name] = os.path.isfile(os.path.join(seg, name))
    if action == "assess":
        # Firmware instrumentation must NEVER be hard-coded per project. Probe the
        # caller-supplied ELF/AXF (or source dir) when given; otherwise report
        # "unknown" instead of a stale false that misleads every other project.
        fw = args.get("axf") or args.get("elf") or args.get("firmware")
        instrumented = None
        evidence = []
        if fw:
            fw = str(fw)
            if os.path.isfile(fw):
                try:
                    with open(fw, "rb") as _fp:
                        _blob = _fp.read()
                    for _sym in (b"SEGGER_RTT_Write", b"SEGGER_RTT_WriteString",
                                 b"SEGGER_RTT", b"SEGGER RTT"):
                        if _sym in _blob:
                            evidence.append(_sym.decode("ascii", "replace"))
                    instrumented = bool(evidence)
                except OSError as _e:
                    evidence.append("read failed: %s" % _e)
            else:
                evidence.append("firmware file not found: %s" % fw)
        if instrumented is None:
            note = ("firmware not specified — pass axf/elf/firmware to detect instrumentation. "
                    "Do not assume any particular project's state.")
        elif instrumented:
            note = "RTT symbols found in firmware: %s" % ", ".join(evidence)
        else:
            note = "no RTT symbols in firmware; add SEGGER_RTT + a Write call first"
        return {"host_tools": tools, "segger_dir": seg,
                "dll_rtt_api_exported": _dll_has_rtt(),
                "firmware_instrumented": instrumented,
                "firmware_evidence": evidence,
                "firmware_note": note,
                "bandwidth": "512B buffer: up to 3.5MB/s (high iface) / 1.1MB/s (regular J-Link); "
                             "ROM~500B, RAM 24B+(24+buffer)/ch (SEGGER official)",
                "next": "rtt(action=guide) for exact firmware steps; rtt(action=read) for host commands"}
    if action == "guide":
        return {"title": "Add SEGGER RTT to Keil FOC firmware",
                "steps": [
                    "1. Copy SEGGER_RTT.c/.h + SEGGER_RTT_Conf.h from https://github.com/SEGGERMicro/RTT into the Keil project.",
                    "2. Call SEGGER_RTT_Init() once after clock init (before any RTT write).",
                    "3. Replace/redirect printf to SEGGER_RTT_WriteString(0, ...) for channel-0 terminal log.",
                    "4. For high-rate text use channel 1 + SEGGER_RTT_ConfigUpBuffer(1,...); log via JLinkRTTLogger.exe.",
                    "5. Keep non-blocking mode (default) so RTT costs ~0 when no debugger is attached.",
                    "6. Rebuild clean + verify hex sha changed; only then start a host reader.",
                    "7. Read via: JLinkRTTLogger.exe (ch1 -> file) OR Telnet localhost:19021 (ch0) while a J-Link connection is active.",
                ],
                "caveats": ["Only ONE host app may read RTT at a time (else fragmented logs).",
                            "RTT is a text/log channel, not a replacement for HSS waveform sampling.",
                            "Instrumentation occupies ROM/RAM and touches firmware -> rebuild + re-verify required."]}
    if action == "read":
        if not seg:
            raise RuntimeError("SEGGER J-Link install dir not found. Set SEGGER_DIR or install J-Link software.")
        if not tools.get("JLinkRTTLogger.exe"):
            raise RuntimeError("JLinkRTTLogger.exe not found in %s." % seg)
        return {"status": "instructions_only",
                "reason": "RTT read requires (a) firmware instrumentation and (b) a host reader that owns the probe. "
                          "This tool returns the exact commands; use JLinkRTTLogger interactively or an active "
                          "debug session with Telnet :19021. Probing state is NOT assumed here.",
                "commands": [
                    "Terminal/channel 0: connect a Telnet client to %s:%d (after a debug session opens RTT)."
                    % (args.get("host") or "localhost", args.get("port") or 19021),
                    "File/channel 1: JLinkRTTLogger.exe -Device S32K144 -Interface SWD -Speed 4000 -Channel 1 "
                    "-RTTAddress <addr from .map> -LogFile <path> -ExitOnError 0",
                    "RTT control block: put _SEGGER_RTT address from .map, or let J-Link auto-detect (needs exact device name).",
                ],
                "probe_note": _SV_PROBE_NOTE}
    if action == "capture":
        # Real RTT read via the J-Link DLL (no interactive JLinkRTTLogger).
        # The DLL owns the probe exclusively: refuse if Commander/HSS are alive.
        _probe_guard(hss_wanted=True)
        import importlib.util as _ilu
        cap_path = os.path.join(HERE, "rtt_capture.py")
        if not os.path.isfile(cap_path):
            raise RuntimeError("rtt_capture.py not found at %s (skill incomplete?)" % cap_path)
        spec = _ilu.spec_from_file_location("rtt_capture", cap_path)
        cap = _ilu.module_from_spec(spec)
        spec.loader.exec_module(cap)
        return cap.capture_frames(
            device=args.get("device") or "S32K144",
            addr=args.get("addr"),
            channel=int(args.get("channel", 0)),
            seconds=float(args.get("seconds", 5.0)),
            speed=int(args.get("speed", cap.SWD_SPEED_DEFAULT)),
            serial_no=int(args.get("serial", 0)),
            settle=float(args.get("settle", 1.8)),
            out=args.get("out"),
            json_out=args.get("json_out"),
            fast=bool(args.get("fast", True)),
        )
    raise ValueError("rtt action must be assess|guide|read|capture")


def _dll_has_rtt():
    """Hardware-free: check whether the installed J-Link DLL exports RTT terminal API."""
    try:
        from live_monitor.hss import find_jlink_dll
        import ctypes
        dll = ctypes.CDLL(find_jlink_dll())
        return {"JLINK_RTTERMINAL_Control": hasattr(dll, "JLINK_RTTERMINAL_Control"),
                "JLINK_RTTERMINAL_Read": hasattr(dll, "JLINK_RTTERMINAL_Read"),
                "JLINK_RTTERMINAL_Write": hasattr(dll, "JLINK_RTTERMINAL_Write")}
    except Exception as exc:  # noqa: BLE001
        return {"error": str(exc)}


def t_sv(args):
    """SystemView assess/guide/cli. assess+guide hardware-free; cli builds a command string."""
    action = args.get("action")
    sv_exe = None
    if sys.platform == "win32":
        bases = [os.environ.get("SYSTEMVIEW_EXE")]
        for key in ("ProgramFiles", "ProgramFiles(x86)"):
            pf = os.environ.get(key)
            if pf:
                bases.append(os.path.join(pf.replace("\\", "/"), "SEGGER", "SystemView", "SystemView.exe"))
        if not any(bases):  # fallback only when env vars are absent
            bases.append("C:/Program Files/SEGGER/SystemView/SystemView.exe")
        for base in bases:
            if base and os.path.isfile(base):
                sv_exe = base
                break
    if action == "assess":
        return {"systemview_exe": sv_exe,
                "cli_supported": True,
                "cli_source": "SEGGER UM08027 SystemView User Guide v4.10, section 3.14 Command Line Options",
                "capabilities": ["-start / -stop / -save / -load / -export / -export-contexts / -export-terminal",
                                 "-single -port : control a running instance on localhost TCP 19050",
                                 "-recorder J-Link|UART|IP; -device; -if SWD|JTAG; -speed; -usb SN; -rttcbaddr"],
                "footprint": "ROM<2KB, RAM~600B, <1% overhead @200MHz/10k events/s; timestamp 1 CPU cycle (5ns@200MHz)",
                "rtos": "OSEK (via generic user events) / FreeRTOS V8-V11 native (V11 built-in); or bare-metal ISR events",
                "firmware_instrumented": None,
                "firmware_note": "Instrumentation is project-specific and not auto-detected here; pass axf/elf or inspect symbols before claiming a data path.",
                "licensing": "SEGGER Friendly License free for non-commercial/self-use; commercial use needs a SEGGER license — verify for your own use case.",
                "next": "sv(action=guide) for firmware steps; sv(action=cli,op=...) to build the host command."}
    if action == "guide":
        return {"title": "Add SEGGER SystemView to OSEK / future FreeRTOS firmware",
                "steps": [
                    "1. Copy SystemView Src/ (SEGGER_SYSVIEW.c/.h, SEGGER_RTT.c/.h, Config/*) from https://github.com/SEGGERMicro/SystemView into Keil.",
                    "2. For FreeRTOS: include the matching Src/Sample/FreeRTOSV*_Config + hooks; V11 has native support.",
                    "3. For OSEK (not natively listed): instrument task enter/exit + ISR enter/exit with SEGGER_SYSVIEW_OnTaskStartExec/StopExec and RecordEnterISR/ExitISR (2 lines per hook).",
                    "4. Call SEGGER_SYSVIEW_Conf() + SEGGER_SYSVIEW_Start() after OS init.",
                    "5. Set SEGGER_SYSVIEW_GET_TIMESTAMP() to DWT->CYCCNT (S32K144 Cortex-M4F) for cycle-accurate stamps.",
                    "6. Assign the .axf to the SystemView project -> ELF-based names, no string transmission needed.",
                    "7. Rebuild clean, verify hex sha; then use sv(action=cli) to launch/export.",
                ],
                "caveats": ["SystemView J-Link recorder owns the probe -> not parallel with HSS or Commander.",
                            "GUI app on host; MCP can build/issue CLI commands but interpretation is visual/CSV-based.",
                            "Instrumentation changes firmware timing -> re-verify motor control after adding."]}
    if action == "cli":
        if not sv_exe:
            raise RuntimeError("SystemView.exe not found. Install SEGGER SystemView.")
        op = args.get("op") or "start"
        device = args.get("device") or "S32K144"
        iface = args.get("if") or "SWD"
        speed = args.get("speed") or 4000
        parts = ['"%s"' % sv_exe, "-recorder J-Link", "-device %s" % device,
                 "-if %s" % iface, "-speed %s" % speed]
        if args.get("usb"):
            parts.append("-usb %s" % args["usb"])
        if args.get("rttcbaddr"):
            parts.append("-rttcbaddr %s" % args["rttcbaddr"])
        parts.append("-%s" % op)
        if args.get("file") and op in ("save", "load", "export", "export-contexts", "export-terminal"):
            parts[-1] += ' "%s"' % args["file"]
        if args.get("delay"):
            parts.append("-delay %s" % args["delay"])
        parts.append("-single -port 19050")
        return {"status": "command_ready",
                "command": " ".join(parts),
                "op": op, "note": _SV_PROBE_NOTE,
                "workflow": "First call with op=start (opens GUI + single instance), then send op=stop/save/export "
                            "to the same instance via -single -port 19050 or TCP localhost:19050.",
                "hint": "Export CSV: op=export-contexts file=C:/path/ctx.csv for task/ISR stats Agent can parse."}
    raise ValueError("sv action must be assess|guide|cli")


def t_hss_guard(args):
    """R11 guard re-implemented on the HSS channel (no slow Commander session)."""
    _need()
    sid = args.get("session_id") or "hss_default"
    if sid not in LM._HSS_SESSIONS:
        raise RuntimeError("No HSS session %r. Call hss_session_start first." % sid)
    hall_addr = args.get("hall_addr")
    if hall_addr is None:
        raise ValueError("hall_addr required (Hall GPIO input data register)")
    n = max(2, int(args.get("samples", 12)))
    interval_ms = max(10, int(args.get("interval_ms", 100)))
    blocks = [{"addr": hall_addr, "num_bytes": 4}]
    for b in (args.get("observer_blocks") or []):
        blocks.append(b)
    cap_args = {"session_id": sid, "blocks": blocks,
                "period_us": interval_ms * 1000,
                "duration_s": n * interval_ms / 1000.0,
                "preview": n}
    if args.get("axf"):
        cap_args["axf"] = args["axf"]
    cap = LM.t_hss_capture(cap_args)
    values, flips, prev = [], 0, None
    for row in cap.get("series", []):
        raw = row.get("blocks", [None])[0]
        if not raw:
            continue
        val = int.from_bytes(bytes.fromhex(raw) if isinstance(raw, str) else raw, "little")
        values.append("0x%08X" % val)
        if prev is not None:
            flips += (val ^ prev).bit_count()
        prev = val
    continuous = flips >= 2
    interp = ("Hall toggled %d times - rotation candidate, but user must confirm on site."
              % flips) if continuous else (
              "No continuous Hall toggling (%d flips). Do NOT claim rotation; "
              "omega/theta/appState are not valid proof." % flips)
    return {"hall_values": values, "hall_bit_flips": flips,
            "hall_continuous_toggle": continuous,
            "sample_count": cap.get("sample_count"),
            "measured_rate_hz": cap.get("measured_rate_hz"),
            "verdict": {"auto_confirmed_true_rotation": False,
                        "requires_user_site_confirmation": True,
                        "iron_rule": IRON_RULE, "interpretation": interp}}


DISPATCH = {
    "jlink_status": t_status, "cmd_exec": t_cmd_exec,
    "cmd_session": t_cmd_session, "cmd_flash": t_cmd_flash,
    "cmd_write": t_cmd_write, "cmd_control": t_cmd_control,
    "cmd_regs": t_cmd_regs, "cmd_dwarf": t_cmd_dwarf,
    "cmd_build_script": t_cmd_build_script,
    "hss_session_start": t_hss_start, "hss_capture": t_hss_capture,
    "hss_guard": t_hss_guard, "hss_stop": t_hss_stop,
    "jlink_route": t_route, "rtt": t_rtt, "sv": t_sv,
}


def _ok(rid, data):
    return {"jsonrpc": "2.0", "id": rid, "result": {"content": [
        {"type": "text", "text": json.dumps(data, ensure_ascii=False, default=str)}]}}


def _err(rid, code, msg):
    return {"jsonrpc": "2.0", "id": rid, "error": {"code": code, "message": msg}}


def handle_message(msg):
    if not isinstance(msg, dict):
        return None
    method, rid = msg.get("method"), msg.get("id")
    params = msg.get("params") or {}
    if method == "initialize":
        return {"jsonrpc": "2.0", "id": rid, "result": {
            "protocolVersion": params.get("protocolVersion") or "2024-11-05",
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "Jlink-MCP", "version": VERSION}}}
    if method == "notifications/initialized":
        return None
    if method == "ping":
        return {"jsonrpc": "2.0", "id": rid, "result": {}}
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": rid, "result": {"tools": TOOLS}}
    if method == "tools/call":
        name, args = params.get("name", ""), params.get("arguments") or {}
        if name not in DISPATCH:
            return _err(rid, -32602, "Unknown tool: %s" % name)
        try:
            return _ok(rid, DISPATCH[name](args))
        except Exception as exc:  # noqa: BLE001
            return {"jsonrpc": "2.0", "id": rid, "result": {"content": [
                {"type": "text", "text": json.dumps(
                    {"error": str(exc), "type": type(exc).__name__}, ensure_ascii=False)}],
                "isError": True}}
    if method in ("resources/list", "prompts/list"):
        return {"jsonrpc": "2.0", "id": rid, "result": {
            "resources": []} if method == "resources/list" else {"prompts": []}}
    return _err(rid, -32601, "Method not found: %s" % method) if rid is not None else None


def main():
    try:
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stdin.reconfigure(encoding="utf-8")
    except Exception:
        pass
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
            sys.stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
            sys.stdout.flush()


if __name__ == "__main__":
    main()