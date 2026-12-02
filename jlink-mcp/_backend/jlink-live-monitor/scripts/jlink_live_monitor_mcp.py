#!/usr/bin/env python3
# Copyright (c) 2026 BreezeKitte
# SPDX-License-Identifier: MIT

"""Jlink-Live-Monitor MCP —— 运行时（attach 风格）观测 Cortex-M 固件的编排层。

定位（与 Jlink-Commander 的边界）：
  Jlink-Commander 提供原子工具（session_open/exec、nohalt_sample、write_ram、
  parse_struct、dwarf_resolve…）；本 MCP 不重实现它们，而是把"在线监控"这件
  事编排成一条**不可越界的状态机**：
      上电确认 -> connect(go=false) -> Sleep -> g -> 全程 NoHalt
  并把用户反复手算 offset、反复手工执行时序的坑固化为代码守卫。

铁律：
  R10  g 之后绝不 connect/halt（状态机强制拦截）；
  R11  omega/theta 不是真转判据，Hall 连续翻转 + 用户现场才是终判据；
  R12  读的长度一律从 DWARF byte_size 取，禁止手算（复用 parse_memory 三层自检）。
"""
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from live_monitor import bridge
from live_monitor.state import (MonitorSession, StateError, NoHaltViolation,
                                 RUNNING, STOPPED)
from live_monitor.sampling import (build_regions, capture_series, write_record_files,
                                    make_ab_write)
from live_monitor import selftest as selftest_mod

# 会话注册表（MCP server 进程内；重启后丢失，status 会如实报告）
_MONITORS = {}


class JLinkBackend:
    """把 jlink-commander.session.JLinkSession 适配成 MonitorSession 的 backend。"""

    def __init__(self, sess):
        self._s = sess
        self.exe = getattr(sess, "exe", "JLink.exe")

    def send(self, cmd, timeout=25.0):
        return self._s.send(cmd, timeout=timeout)

    def close(self, resume_cpu=True):
        return self._s.close(resume_cpu=resume_cpu)

    def is_alive(self):
        return self._s.is_alive()

    def age_s(self):
        return self._s.age_s()


def _get_monitor(sid):
    m = _MONITORS.get(sid)
    if m is None:
        raise StateError("在线监控会话 %r 不存在（MCP 重启后会话会丢失）。"
                         "请先 monitor_session_start。" % sid)
    return m


def _deps(args):
    """惰性加载复用模块；返回打包好的 m。"""
    return bridge.load()


def _resolve_addr_from_dwarf(m, axf, global_name, member):
    r = m["resolve_elf"](axf, {global_name: None},
                         {global_name: [[member, [member]]]} if member else {})
    if member:
        info = r.get("members", {}).get("%s.%s" % (global_name, member))
        if info and "abs" in info:
            return info["abs"]
    info = r.get("globals", {}).get(global_name)
    return info.get("addr") if info else None


# --------------------------------------------------------------------------
# 工具实现
# --------------------------------------------------------------------------
def t_selftest(args):
    return selftest_mod.run_selftest()


def t_session_start(args):
    sid = args.get("session_id") or "default"
    if sid in _MONITORS:
        raise StateError("监控会话 %r 已存在（state=%s）。请先 monitor_stop。"
                         % (sid, _MONITORS[sid].state))
    if not args.get("power_confirmed"):
        # 在创建 JLinkSession（会打开进程/占用探针）之前就拒绝，避免泄漏
        raise StateError(
            "拒绝启动：未确认目标已供电。请先用 it6721-control 确认 "
            "output=true 且 link_lost=false，或用 Jlink-Commander 的 "
            "jlink_hw_status 确认 VTref>1V，然后传 power_confirmed=true。")

    m = _deps(args)
    exe = m["resolve_exe"](args.get("jlink_exe"))
    sess = m["session"].JLinkSession(exe, cwd=args.get("cwd"))
    backend = JLinkBackend(sess)
    monitor = MonitorSession(sid, backend)
    try:
        started = monitor.start(
            device=args.get("device", "S32K144"),
            iface=str(args.get("iface", "1")),
            speed=int(args.get("speed", 4000)),
            settle_ms=int(args.get("settle_ms", 1800)),
            connect_timeout=float(args.get("connect_timeout", 40)),
            power_confirmed=True,
        )
    except Exception:
        try:
            backend.close(resume_cpu=False)
        except Exception:
            pass
        raise
    _MONITORS[sid] = monitor
    started["exe"] = exe
    started["deps_ok"] = bool((m.get("deps") or {}).get("ok", True))
    return started


def _sample_common(args, write_files=False):
    sid = args.get("session_id") or "default"
    monitor = _get_monitor(sid)
    m = _deps(args)
    pm, core = m["parse_memory"], m["core"]
    axf = args.get("axf")

    globals_dict = {}
    for spec in (args.get("regions_spec") or []):
        g = spec.get("global")
        if g:
            globals_dict[g] = None
    resolver = bridge.global_resolver(m["resolve_elf"], axf, globals_dict)
    regions = build_regions(args, bridge.layout_getter(pm), resolver)

    result = capture_series(
        monitor, regions, bridge.struct_parser(pm), bridge.mem_assembler(core),
        duration_s=args.get("duration_s", 1.0),
        interval_ms=int(args.get("interval_ms", 200)),
        prefix_fields=args.get("prefix_fields"),
        sleep_fn=lambda ms: monitor.send("Sleep %d" % ms, timeout=max(10.0, ms / 1000.0 + 10)),
    )
    if write_files:
        path = args.get("path")
        if not path:
            raise ValueError("monitor_record 需要 path 参数（输出文件前缀）")
        fmt = args.get("fmt", "both")
        paths = write_record_files(result, path, fmt=fmt)
        # 大记录不把全量 series 回传，只给预览，避免撑爆响应
        preview = result.copy()
        preview["series"] = result["series"][:3]
        preview["series_truncated"] = len(result["series"]) > 3
        preview["files"] = paths
        return preview
    return result


def t_sample(args):
    return _sample_common(args, write_files=False)


def t_record(args):
    return _sample_common(args, write_files=True)


def t_write_ab(args):
    sid = args.get("session_id") or "default"
    monitor = _get_monitor(sid)
    m = _deps(args)
    addr = args.get("addr")
    if addr is None:
        axf = args.get("axf")
        g = args.get("global")
        member = args.get("member")
        if not (axf and g):
            raise ValueError("需提供 addr，或 axf + global(+member) 让 DWARF 解析地址")
        addr = _resolve_addr_from_dwarf(m, axf, g, member)
        if addr is None:
            raise ValueError("DWARF 未能解析 %s.%s 的地址" % (g, member))
    res = make_ab_write(
        monitor, addr, args.get("value"), width=int(args.get("width", 4)),
        assemble_fn=bridge.mem_assembler(m["core"]))
    if args.get("global"):
        res["global"] = args["global"]
    if args.get("member"):
        res["member"] = args["member"]
    return res


def t_stop(args):
    sid = args.get("session_id") or "default"
    monitor = _get_monitor(sid)
    res = monitor.stop(resume_cpu=bool(args.get("resume_cpu", True)))
    _MONITORS.pop(sid, None)
    return res


def t_status(args):
    sid = args.get("session_id")
    if sid:
        m = _MONITORS.get(sid)
        if m is None:
            return {"session_id": sid, "alive": False,
                    "note": "不存在或 MCP 已重启（会话保存在进程内）"}
        return m.status()
    return {"sessions": {k: v.status() for k, v in _MONITORS.items()},
            "count": len(_MONITORS)}


def t_guard(args):
    """真转判据守卫：读 Hall GPIO + 观测器量，输出 R11 铁律结论。

    工具**永不自动判定"电机真转"**：它只给出 Hall 翻转证据与醒目的铁律提示，
    终判据必须由用户现场看/听确认。
    """
    sid = args.get("session_id") or "default"
    monitor = _get_monitor(sid)
    monitor.require_running()
    m = _deps(args)
    pm, core = m["parse_memory"], m["core"]
    n = int(args.get("samples", 12))
    interval_ms = int(args.get("interval_ms", 100))
    if n < 2:
        raise ValueError("samples 至少 2 才能观察 Hall 翻转")

    hall_addr = args.get("hall_addr")
    hall_values = []
    hall_flips = 0
    if hall_addr is not None:
        addr = int(hall_addr, 0) if isinstance(hall_addr, str) else int(hall_addr)
        prev = None
        for _ in range(n):
            monitor.send("Sleep %d" % interval_ms)
            out = monitor.send("mem 0x%08X,4 NoHalt" % addr, timeout=15.0)
            buf = bridge.mem_assembler(core)(out, addr, 4)
            if len(buf) < 4:
                raise ValueError("Hall GPIO 读回不足 4 字节，检查 hall_addr/接线")
            val = int.from_bytes(buf[:4], "little")
            hall_values.append("0x%08X" % val)
            if prev is not None:
                hall_flips += (val ^ prev).bit_count()
            prev = val

    observer = {}
    if args.get("regions_spec"):
        globals_dict = {}
        for spec in args["regions_spec"]:
            g = spec.get("global")
            if g:
                globals_dict[g] = None
        resolver = bridge.global_resolver(m["resolve_elf"], args.get("axf"), globals_dict)
        regions = build_regions({"regions_spec": args["regions_spec"]},
                                bridge.layout_getter(pm), resolver)
        obs = capture_series(monitor, regions, bridge.struct_parser(pm),
                             bridge.mem_assembler(core),
                             duration_s=max(0.1, n * interval_ms / 1000.0),
                             interval_ms=interval_ms,
                             sleep_fn=lambda ms: monitor.send("Sleep %d" % ms))
        observer = {
            "omega": [s["values"].get("omega") for s in obs["series"]],
            "theta": [s["values"].get("theta") for s in obs["series"]],
            "fields": obs["regions"],
        }

    continuous = hall_flips >= 2
    iron_rule = ("R11 铁律：观测器 omega/theta、状态机 appState 都不是“电机真转”的判据；"
                 "真转只认 Hall 位按时间连续翻转 + 用户现场看/听。本工具永不自动确认真转。")
    if hall_addr is None:
        interpretation = ("未提供 hall_addr，未采集 Hall 证据；"
                          "任何 omega/theta 数值都不能作为真转结论。")
    elif continuous:
        interpretation = ("观测到 Hall 连续翻转（累计 %d 次位变化），属于“真转候选”；"
                          "仍需用户现场看/听确认后才能定论。" % hall_flips)
    else:
        interpretation = ("Hall 未见连续翻转（累计 %d 次），不能判真转；"
                          "请检查接线/上电/相位，或延长采样。" % hall_flips)

    return {
        "session_id": sid,
        "hall_addr": ("0x%08X" % int(hall_addr, 0)) if isinstance(hall_addr, str) and hall_addr else hall_addr,
        "hall_values": hall_values,
        "hall_bit_flips": hall_flips,
        "observer": observer,
        "verdict": {
            "hall_continuous_toggle": continuous,
            "auto_confirmed_true_rotation": False,
            "requires_user_site_confirmation": True,
            "iron_rule": iron_rule,
            "interpretation": interpretation,
        },
    }


# --------------------------------------------------------------------------
# MCP tools/list + stdio JSON-RPC 2.0（与 Jlink-Commander 同范式）
# --------------------------------------------------------------------------
TOOLS = [
    {"name": "monitor_selftest",
     "description": "无真机自检：MockBackend 验证 R10 状态机、g 后禁 connect 守卫、采样结构、长度防错、A/B 读写、CSV/JSON 记录。安全，不打开 JLink.exe。",
     "inputSchema": {"type": "object", "properties": {}}},
    {"name": "monitor_session_start",
     "description": "【R10 时序·开】封装 上电确认→connect(go=false)→Sleep 等稳→g→标记 RUNNING。"
                    "g 之后由状态机强制 NoHalt：任何 connect/halt/reset/regs 都被拒绝。"
                    "必须先由 it6721-control 或 jlink_hw_status 确认供电，传 power_confirmed=true。"
                    "本工具自己开会话，勿与 Jlink-Commander 的 jlink_session_open 混用（探针独占）。",
     "inputSchema": {"type": "object", "properties": {
         "session_id": {"type": "string", "description": "会话名，默认 default"},
         "power_confirmed": {"type": "boolean", "description": "确认目标已供电（必须显式 true）"},
         "device": {"type": "string"}, "iface": {"type": "string"},
         "speed": {"type": "integer", "description": "kHz"},
         "settle_ms": {"type": "integer", "description": "g 前等待电源/预驱稳定的毫秒数，默认 1800"},
         "connect_timeout": {"type": "number"},
         "jlink_exe": {"type": "string"}, "cwd": {"type": "string"}},
         "required": ["power_confirmed"]}},
    {"name": "monitor_sample",
     "description": "按 DWARF 布局周期采样多个结构字段，返回带字段名+时间戳的时间序列。"
                    "长度从 byte_size 读取，禁止手算；复用 parse_memory 三层自检。"
                    "仅在 RUNNING 会话可用，全程 NoHalt。",
     "inputSchema": {"type": "object", "properties": {
         "session_id": {"type": "string"},
         "axf": {"type": "string", "description": "用于解析全局变量地址（可选；也可用 regions_spec.addr）"},
         "layout_path": {"type": "string", "description": "DWARF 布局缓存 JSON（默认复用 jlink-commander 的缓存）"},
         "regions_spec": {"type": "array", "description": "[{struct, global?, addr?, name?, length?}]，length 省略=byte_size"},
         "duration_s": {"type": "number", "description": "采样总时长秒"},
         "interval_ms": {"type": "integer", "description": "采样间隔毫秒"},
         "prefix_fields": {"type": "boolean", "description": "字段名是否带地区名前缀（默认多地区时自动加）"}},
         "required": ["regions_spec"]}},
    {"name": "monitor_record",
     "description": "长时间记录到 CSV/JSON 文件（path 为文件前缀），便于事后画电流/速度波形。"
                    "与 monitor_sample 共用防错采样逻辑；响应只回前 3 帧预览避免过大。",
     "inputSchema": {"type": "object", "properties": {
         "session_id": {"type": "string"},
         "path": {"type": "string", "description": "输出文件前缀，如 C:/tmp/foc_wave"},
         "fmt": {"type": "string", "enum": ["csv", "json", "both"], "description": "默认 both"},
         "axf": {"type": "string"}, "layout_path": {"type": "string"},
         "regions_spec": {"type": "array"},
         "duration_s": {"type": "number"}, "interval_ms": {"type": "integer"}},
         "required": ["path", "regions_spec"]}},
    {"name": "monitor_write_ab",
     "description": "同一 RUNNING 会话在线写 RAM 做单变量 A/B：wN 写→mem NoHalt 读回→比对（R6）。"
                    "地址可显式给 addr，或 axf+global(+member) 由 DWARF 解析。",
     "inputSchema": {"type": "object", "properties": {
         "session_id": {"type": "string"},
         "addr": {"type": "string", "description": "0x 十六进制地址（与 axf+global 二选一）"},
         "axf": {"type": "string"}, "global": {"type": "string"}, "member": {"type": "string"},
         "value": {"description": "0x 十六进制 / 十进制整数 / 浮点（float32 IEEE754）"},
         "width": {"type": "integer", "enum": [1, 2, 4, 8], "description": "默认 4"}},
         "required": ["value"]}},
    {"name": "monitor_guard",
     "description": "真转判据守卫：读 Hall GPIO 位翻转 + 观测器量，输出 R11 铁律结论。"
                    "明确标注 omega/theta 不是真转判据；本工具永不自动确认真转，"
                    "终判据 = Hall 连续翻转 + 用户现场看/听。",
     "inputSchema": {"type": "object", "properties": {
         "session_id": {"type": "string"},
         "hall_addr": {"type": "string", "description": "Hall GPIO 输入数据寄存器地址，0x..."},
         "regions_spec": {"type": "array", "description": "观测器结构地区（可选）"},
         "samples": {"type": "integer", "description": "Hall 采样次数，默认 12"},
         "interval_ms": {"type": "integer", "description": "采样间隔毫秒，默认 100"},
         "axf": {"type": "string"}, "layout_path": {"type": "string"}}}},
    {"name": "monitor_stop",
     "description": "关闭监控会话：resume_cpu=true（默认，发 g 让固件继续跑）或 false（安全停机）。",
     "inputSchema": {"type": "object", "properties": {
         "session_id": {"type": "string"},
         "resume_cpu": {"type": "boolean"}}}},
    {"name": "monitor_status",
     "description": "查看监控会话状态（存活/状态/已执行命令/被拦截命令）。不传 session_id 列出全部。不碰真机。",
     "inputSchema": {"type": "object", "properties": {"session_id": {"type": "string"}}}},
]

DISPATCH = {
    "monitor_selftest": t_selftest,
    "monitor_session_start": t_session_start,
    "monitor_sample": t_sample,
    "monitor_record": t_record,
    "monitor_write_ab": t_write_ab,
    "monitor_guard": t_guard,
    "monitor_stop": t_stop,
    "monitor_status": t_status,
}


def _result(rid, data):
    return {"jsonrpc": "2.0", "id": rid,
            "result": {"content": [{"type": "text",
                                     "text": json.dumps(data, ensure_ascii=False, default=str)}]}}


def _error(rid, code, message):
    return {"jsonrpc": "2.0", "id": rid, "error": {"code": code, "message": message}}


def handle_message(msg):
    if not isinstance(msg, dict):
        return None
    method, rid = msg.get("method"), msg.get("id")
    params = msg.get("params") or {}
    if method == "initialize":
        return {"jsonrpc": "2.0", "id": rid,
                "result": {"protocolVersion": params.get("protocolVersion") or "2024-11-05",
                           "capabilities": {"tools": {}},
                           "serverInfo": {"name": "Jlink-Live-Monitor", "version": "0.1.0"}}}
    if method == "notifications/initialized":
        return None
    if method == "ping":
        return {"jsonrpc": "2.0", "id": rid, "result": {}}
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": rid, "result": {"tools": TOOLS}}
    if method == "tools/call":
        name = params.get("name", "")
        args = params.get("arguments") or {}
        if name not in DISPATCH:
            return _error(rid, -32602, "Unknown tool: %s" % name)
        try:
            return _result(rid, DISPATCH[name](args))
        except Exception as exc:  # noqa: BLE001
            return {"jsonrpc": "2.0", "id": rid,
                    "result": {"content": [{"type": "text", "text": json.dumps(
                        {"error": str(exc), "type": type(exc).__name__}, ensure_ascii=False)}],
                        "isError": True}}
    if method in ("resources/list", "prompts/list"):
        return {"jsonrpc": "2.0", "id": rid,
                "result": {"resources": []} if method == "resources/list" else {"prompts": []}}
    if rid is not None:
        return _error(rid, -32601, "Method not found: %s" % method)
    return None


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
