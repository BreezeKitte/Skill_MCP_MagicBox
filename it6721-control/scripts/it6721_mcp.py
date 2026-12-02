# -*- coding: utf-8 -*-
# Copyright (c) 2026 BreezeKitte
# SPDX-License-Identifier: MIT
"""IT6721 程控电源 MCP 服务（stdio，纯标准库实现）。

通过 Model Context Protocol 把 IT6721 上位机能力暴露给任意支持 MCP 的客户端
（WorkBuddy 及其他 Agent）。零第三方依赖：仅用 Python 标准库实现 stdio 上的
JSON-RPC 2.0（newline-delimited），不引入 mcp PyPI 包，契合 IT6721_Console
「零依赖」工程约定。

控制面直接复用 it6721 包的设备层与引擎：
  - IT6721      设备会话（26 字节帧收发 / 功率校验 / 轮询）
  - AutoTuner   自动微调（递增 / 递减 / 往复 / 跳跃）
  - SequenceRunner  序列扫描
  - Recorder    CSV 记录
并保留原上位机的「全局锁」安全门：锁定时拦截所有写接口，仅放行
急停（输出 OFF / 自动停止 / 序列停止 / 解锁）。

安全约束（继承自 it6721 包，不可绕过）：
  - 电压 0–60 V、电流 0–8 A、功率 ≤180 W 三重校验；
  - 写设定前必须先发 20H 进入 PC 远程模式并获得应答，否则中止写入；
  - 真实硬件连接前，必须先拿到 ≥4/5 次合法 26 字节应答帧才允许下发写帧。

it6721 包默认随本仓库内嵌于 `scripts/it6721/`，开箱即用、无需任何环境变量；
亦可通过 IT6721_PACKAGE_DIR（直接指向 it6721/ 包目录）或 IT6721_CONSOLE_DIR
（指向含 it6721/ 的 IT6721_Console 仓库根）覆盖（详见仓库 README）。

串口生命周期（v1.3.0，方案 C：保持连接 + 自动重连 + 空闲兜底）：
  - 会话式保持：工具调用结束后不再立即释放串口（推翻 v1.2.0 的事务式释放）。
    v1.2.0 每次调用后 disconnect 停轮询但不清 self.v，snapshot 读冻结缓存 →
    status 报假值；下一次调用断连 → _frame 抛「串口未连接」。二者是同一根因。
  - 调用前自动重连 _ensure_connected()：若串口已断（空闲 watchdog 释放 / 异常），
    用上次成功参数透明重连；status 前另主动 read_measure() 刷新缓存。
  - 空闲兜底：守护线程空闲 20s（IT6721_IDLE_TIMEOUT）后释放串口（防僵尸独占）。
  - 跨进程锁：连接前写带心跳的锁文件，与 APP 共用 com.lock 协议；被占用时抛
    PortBusyError（含 PID），不静默抢口；锁过期（IT6721_LOCK_TTL，默认 12s）可接管。
  - 与 APP 的差异：APP 长连接（connect→心跳→disconnect），MCP 保持到 20s 空闲；
    两者靠同一锁文件 + TTL 互认，MCP 占用窗口内 APP connect 会收到明确 PortBusyError。
  - 注意：MCP 进程本身常驻（stdio 协议要求），释放的是串口句柄而非进程。

Token 优化（v1.3.0，参考 Jlink-MCP 的 action 合并手法）：
  - TOOLS 列表 20 → 10 个：set_voltage/set_current/apply → set；autotune 5→1；
    sequence 4→1；record 2→1；description 压成一行。
  - DISPATCH 仍保留全部旧工具名作别名（不进 TOOLS 列表），旧调用不破坏；
    这是「接口兼容 + agent token 减半」的组合，不是删除能力。
"""

import atexit
import json
import os
import sys
import tempfile
import threading
import time

# --------------------------------------------------------------------------
# 路径装配：定位 it6721 包与数据落盘目录
#
#   it6721 包发现优先级（从高到低）：
#     1) IT6721_PACKAGE_DIR —— 直接指向 it6721/ 包目录（最显式，便于指向自有副本）
#     2) IT6721_CONSOLE_DIR —— 兼容旧用法，指向含 it6721/ 的 IT6721_Console 仓库根
#     3) 内嵌副本           —— scripts/it6721/（随本仓库分发，开箱即用，无需环境变量）
# --------------------------------------------------------------------------
_PKG_DIR = os.environ.get("IT6721_PACKAGE_DIR")
if not _PKG_DIR:
    _console = os.environ.get("IT6721_CONSOLE_DIR")
    _PKG_DIR = (os.path.join(_console, "it6721") if _console
                else os.path.join(os.path.dirname(os.path.abspath(__file__)), "it6721"))
if os.path.isdir(_PKG_DIR) and _PKG_DIR not in sys.path:
    sys.path.insert(0, _PKG_DIR)

import it6721  # noqa: E402
from it6721 import device as dv  # noqa: E402
from it6721 import serial_port as sp  # noqa: E402
from it6721 import autotune as at  # noqa: E402
from it6721 import sequence as sq  # noqa: E402
from it6721 import recorder as rc  # noqa: E402

# --------------------------------------------------------------------------
# 数据目录：记录 CSV 的落盘位置
#   优先级：IT6721_DATA_DIR > IT6721_CONSOLE_DIR/data（旧兼容）> ~/it6721_recordings
# --------------------------------------------------------------------------
_DATA_DIR = os.environ.get("IT6721_DATA_DIR")
if not _DATA_DIR:
    _console = os.environ.get("IT6721_CONSOLE_DIR")
    _DATA_DIR = (os.path.join(_console, "data") if _console
                 else os.path.expanduser(os.path.join("~", "it6721_recordings")))
os.makedirs(_DATA_DIR, exist_ok=True)

# --------------------------------------------------------------------------
# 单例：整个 MCP 进程共享一个设备会话 / 微调引擎 / 记录器
# --------------------------------------------------------------------------
_LOCK = {"on": False}
_DEV = dv.IT6721()
_REC = rc.Recorder(_DATA_DIR)
_DEV.on_sample = _REC.on_sample                       # 轮询结果驱动 CSV 记录
_TUNE = at.AutoTuner(_DEV, can_write=lambda: not _LOCK["on"])
_SEQ = {"obj": None, "steps": list(rc.DEFAULT_STEPS),
        "loops": 1, "speed": 1.0}


def _log_event(text, level="info"):
    """把引擎事件写进设备内部日志（不输出到 stdout，避免污染 MCP 协议流）。"""
    _DEV._log("MCP", text, level)


# ==========================================================================
# 串口生命周期管理（v1.3.0，方案 C）
# ==========================================================================
class PortBusyError(Exception):
    """串口被另一个进程占用（锁文件新鲜且 PID 不同）。"""


_LOCK_DIR = os.environ.get(
    "IT6721_LOCK_DIR",
    os.path.join(tempfile.gettempdir(), "it6721-mcp-locks"))
_LOCK_FILE = os.path.join(_LOCK_DIR, "com.lock")
_LOCK_TTL = float(os.environ.get("IT6721_LOCK_TTL", "12"))     # 心跳有效期（秒）
_IDLE_TIMEOUT = float(os.environ.get("IT6721_IDLE_TIMEOUT", "20"))  # 空闲释放（秒）
_HB_INTERVAL = 2.0                                             # 心跳/巡检周期
_SESS = {"held": False, "port": "", "pid": os.getpid(),
         "heartbeat": 0.0, "last_use": time.monotonic()}
_WATCHDOG = {"thread": None, "stop": threading.Event()}
# v1.3.0：记住上次成功连接参数，供 _ensure_connected() 透明重连（不猜端口/波特率）
_LAST_CONNECT = {"port": None, "baud": dv.DEFAULT_BAUD,
                 "address": dv.DEFAULT_ADDRESS, "parity": "N",
                 "stop_bits": 1, "handshake": True, "check_mode": "sum8",
                 "sim": False, "auto": True}


def _lock_read():
    try:
        with open(_LOCK_FILE, "r", encoding="utf-8") as fh:
            return json.load(fh)
    except Exception:
        return None


def _lock_acquire(port):
    """获取 COM 口锁；被他人占用则抛 PortBusyError。返回 True/False(sim)。"""
    if str(port).upper() == "SIM":
        return False
    now = time.monotonic()
    cur = _lock_read()
    if cur:
        pid = int(cur.get("pid", -1))
        # 心跳用 wall clock 写入，便于跨进程判断新鲜度
        age = time.time() - float(cur.get("wall", 0))
        if pid != os.getpid() and age < _LOCK_TTL:
            raise PortBusyError(
                "串口 %s 正被另一进程占用（PID %s，心跳 %.1fs 前，端口 %s）。"
                "请关闭该会话/上位机后重试，或等待 %.0fs 锁过期。"
                % (cur.get("port", "?"), pid, age,
                   cur.get("port", "?"), max(0, _LOCK_TTL - age)))
    os.makedirs(_LOCK_DIR, exist_ok=True)
    _lock_write(port)
    return True


def _lock_write(port):
    payload = {"pid": os.getpid(), "port": str(port),
               "wall": time.time(), "proc": "it6721-mcp"}
    tmp = _LOCK_FILE + ".%d.tmp" % os.getpid()
    try:
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False)
        os.replace(tmp, _LOCK_FILE)
    except Exception:
        pass
    _SESS["held"] = True
    _SESS["port"] = str(port)
    _SESS["heartbeat"] = time.monotonic()


def _lock_release():
    """仅当锁属于自己的 PID 时删除，避免误删他人锁。"""
    if not _SESS["held"]:
        return
    try:
        cur = _lock_read()
        if cur and int(cur.get("pid", -1)) == os.getpid():
            os.remove(_LOCK_FILE)
    except Exception:
        pass
    _SESS["held"] = False
    _SESS["port"] = ""


def _has_active_job():
    """是否有需要保持串口的后台任务（autotune / sequence / record）。"""
    try:
        if _TUNE.state().get("active"):
            return True
    except Exception:
        pass
    try:
        if _SEQ["obj"] and _SEQ["obj"].is_alive():
            return True
    except Exception:
        pass
    try:
        if _REC.recording:
            return True
    except Exception:
        pass
    return False


def _release_serial(quiet=True):
    """释放串口句柄 + 锁（不动芯片输出状态；若 remote 会交还前面板）。"""
    try:
        _DEV.disconnect(quiet=quiet)
    except Exception:
        pass
    _lock_release()
    _SESS["last_use"] = time.monotonic()


def _touch():
    """标记一次设备活动；刷新锁心跳。"""
    _SESS["last_use"] = time.monotonic()
    if _SESS["held"] and (time.monotonic() - _SESS["heartbeat"] >= _HB_INTERVAL):
        _lock_write(_SESS["port"] or "SIM")


def _watchdog_loop():
    """守护线程：定期刷新锁心跳；空闲超时则释放串口。"""
    while not _WATCHDOG["stop"].wait(_HB_INTERVAL):
        try:
            if _DEV.connected and not _has_active_job():
                idle = time.monotonic() - _SESS["last_use"]
                if idle >= _IDLE_TIMEOUT:
                    _log_event("空闲 %.0fs 超时，自动释放串口 %s"
                               % (idle, _SESS["port"] or "?"), "warn")
                    _release_serial()
            elif _SESS["held"]:
                _lock_write(_SESS["port"])
        except Exception:
            pass


def _start_watchdog():
    if _WATCHDOG["thread"] is None or not _WATCHDOG["thread"].is_alive():
        t = threading.Thread(target=_watchdog_loop, name="it6721-idle-watchdog")
        t.daemon = True
        _WATCHDOG["thread"] = t
        t.start()


# --------------------------------------------------------------------------
# v1.3.0 方案 C 核心：调用前自动重连 + status 主动刷新
# --------------------------------------------------------------------------
_SERIAL_TOOLS = frozenset({
    "it6721_status", "it6721_set", "it6721_output",
    "it6721_autotune", "it6721_sequence", "it6721_record",
    # 旧别名
    "it6721_set_voltage", "it6721_set_current", "it6721_apply",
    "it6721_autotune_configure", "it6721_autotune_set", "it6721_autotune_nudge",
    "it6721_autotune_start", "it6721_autotune_stop",
    "it6721_sequence_set_steps", "it6721_sequence_run",
    "it6721_sequence_stop", "it6721_sequence_pause",
    "it6721_record_start", "it6721_record_stop",
})


def _ensure_connected():
    """若串口断开，用上次成功参数透明重连。返回 None 或抛异常。

    这是 v1.2.0「释放后无重连」断裂点的修复：watchdog 空闲释放或异常断连后，
    下一次业务调用自动恢复，不再要求用户显式 connect。
    """
    if _DEV.connected and _DEV.port is not None:
        return
    if not _LAST_CONNECT["port"]:
        raise RuntimeError("串口未连接且无历史连接参数，请先 it6721_connect")
    t_connect(dict(_LAST_CONNECT))   # 成功即刷新 _LAST_CONNECT 与锁心跳


# ==========================================================================
# 工具底层实现：接收 arguments(dict)，返回可 JSON 序列化的结果 dict
# ==========================================================================
def t_list_ports(args):
    return {"ports": sp.list_ports(), "default": sp.default_port(),
            "candidates": dv.BAUD_CANDIDATES}


def t_connect(args):
    port = args.get("port") or sp.default_port()
    sim = bool(args.get("sim")) or str(port).upper() == "SIM"
    baud = int(args.get("baud", dv.DEFAULT_BAUD))
    address = int(args.get("address", dv.DEFAULT_ADDRESS))
    parity = str(args.get("parity", "N")).upper()[:1]
    stop_bits = int(args.get("stop_bits", 1))
    handshake = not bool(args.get("no_handshake", False))
    check_mode = str(args.get("check_mode", "sum8")).lower()
    auto = bool(args.get("auto", True)) and not sim
    if auto:
        # 对齐内嵌 it6721 包的 auto_connect 签名：遍历 BAUD_CANDIDATES，
        # 收 addresses（复数）/parity/stop_bits/handshake，不收 baud/address/check_mode。
        # 旧代码误传 baud/address/check_mode 会 TypeError，已在此修复。
        r = _DEV.auto_connect(port, addresses=[address], parity=parity,
                              stop_bits=stop_bits, handshake=handshake)
    else:
        _DEV.connect(port, baud, sim=sim, parity=parity, stop_bits=stop_bits,
                     handshake=handshake, address=address, check_mode=check_mode)
        ok, reply = _DEV.handshake()
        r = {"ok": ok, "idn": reply, "sim": sim, "port": _DEV.port_name,
             "remote": _DEV.remote_ok}
    # 连接成功后才持锁（连接失败不占用）；锁失败则回滚已建立的连接
    try:
        held = _lock_acquire(port)
    except Exception:
        try:
            _DEV.disconnect(quiet=True)
        except Exception:
            pass
        raise
    _SESS["held"] = _SESS["held"] or held
    # v1.3.0：记录成功参数，供 _ensure_connected 复用
    _LAST_CONNECT.update({"port": port, "baud": baud, "address": address,
                          "parity": parity, "stop_bits": stop_bits,
                          "handshake": handshake, "check_mode": check_mode,
                          "sim": sim, "auto": auto})
    _touch()
    return r


def t_disconnect(args):
    _release_serial(quiet=False)
    return {"ok": True, "connected": False}


def _seq_state():
    st = _SEQ["obj"].state() if _SEQ["obj"] else {"status": "idle"}
    st.update({"loops": _SEQ["loops"], "speed": _SEQ["speed"],
               "steps": len(_SEQ["steps"])})
    return st


def t_status(args):
    # v1.3.0：确保在线（否则读的是冻结缓存 = v1.2.0 假值根因）
    _ensure_connected()
    # 主动发一次 26H 读回实际 V/I，把轮询缓存刷新到当前物理状态
    try:
        _DEV.read_measure()
    except Exception:
        pass   # 读失败仍返回 snapshot（含 link_lost/errors 供诊断）
    return dict(_DEV.snapshot(), tune=_TUNE.state(), seq=_seq_state(),
                rec={"recording": _REC.recording, "rows": _REC.rows,
                     "path": _REC.path, "preview": _REC.preview(4)},
                locked=bool(_LOCK["on"]),
                port_held=bool(_SESS["held"]))


def t_set_voltage(args):
    _DEV.set_voltage(float(args["v"]))
    return _DEV.snapshot()


def t_set_current(args):
    _DEV.set_current(float(args["i"]))
    return _DEV.snapshot()


def t_apply(args):
    _DEV.apply(v=args.get("v"), i=args.get("i"))
    return _DEV.snapshot()


def t_set(args):
    """v1.3.0 合并工具：set_voltage / set_current / apply 三合一。"""
    if args.get("v") is None and args.get("i") is None:
        raise ValueError("it6721_set 需要 v 和/或 i")
    return t_apply(args)


def t_output(args):
    _DEV.set_output(bool(args.get("on")))
    return _DEV.snapshot()


def t_autotune_configure(args):
    _TUNE.configure(
        target=args.get("target"), value=args.get("value"),
        vmin=args.get("min"), vmax=args.get("max"),
        step=args.get("step"), interval=args.get("interval"),
        jump_points=args.get("jump_points"),
    )
    return _TUNE.state()


def t_autotune_set(args):
    _TUNE.set_value(float(args["value"]))
    return _TUNE.state()


def t_autotune_nudge(args):
    _TUNE.nudge(float(args.get("delta", 0)))
    return _TUNE.state()


def t_autotune_start(args):
    _TUNE.start(str(args.get("mode", "up")))
    return _TUNE.state()


def t_autotune_stop(args):
    _TUNE.stop("手动停止")
    return _TUNE.state()


_AUTO_TUNE_ACTIONS = {"configure": t_autotune_configure, "set": t_autotune_set,
                      "nudge": t_autotune_nudge, "start": t_autotune_start,
                      "stop": t_autotune_stop}


def t_autotune(args):
    """v1.3.0 合并工具：autotune 5→1，按 action 分派。"""
    action = str(args.get("action", "")).lower()
    fn = _AUTO_TUNE_ACTIONS.get(action)
    if not fn:
        raise ValueError("it6721_autotune action 需为 %s" % sorted(_AUTO_TUNE_ACTIONS))
    return fn(args)


def t_sequence_set_steps(args):
    raw = args.get("steps") or []
    steps = [rc.SequenceStep(float(s["v"]), float(s["i"]), float(s.get("hold", 1.0)))
             for s in raw]
    for s in steps:
        dv.validate(s.v, s.i)            # 任一越限立即抛 ValidationError
    _SEQ["steps"] = steps
    return {"ok": True, "count": len(steps),
            "steps": [s.as_dict() for s in steps]}


def t_sequence_run(args):
    if _SEQ["obj"] and _SEQ["obj"].is_alive():
        _SEQ["obj"].stop()
    _SEQ["loops"] = max(1, int(args.get("loops", _SEQ["loops"])))
    _SEQ["speed"] = max(0.1, float(args.get("speed", _SEQ["speed"])))
    runner = sq.SequenceRunner(_DEV, steps=_SEQ["steps"], loops=_SEQ["loops"],
                               speed=_SEQ["speed"], on_event=_log_event)
    _SEQ["obj"] = runner
    runner.start()
    return {"ok": True, "status": "running"}


def t_sequence_stop(args):
    if _SEQ["obj"]:
        _SEQ["obj"].stop()
    return _seq_state()


def t_sequence_pause(args):
    if _SEQ["obj"]:
        _SEQ["obj"].pause(bool(args.get("on", True)))
    return _seq_state()


_SEQ_ACTIONS = {"set_steps": t_sequence_set_steps, "run": t_sequence_run,
                "stop": t_sequence_stop, "pause": t_sequence_pause}


def t_sequence(args):
    """v1.3.0 合并工具：sequence 4→1，按 action 分派。"""
    action = str(args.get("action", "")).lower()
    fn = _SEQ_ACTIONS.get(action)
    if not fn:
        raise ValueError("it6721_sequence action 需为 %s" % sorted(_SEQ_ACTIONS))
    return fn(args)


def t_record_start(args):
    path = _REC.start(_DATA_DIR)
    return {"ok": True, "path": path}


def t_record_stop(args):
    path = _REC.stop()
    return {"ok": True, "path": path, "rows": _REC.rows}


_RECORD_ACTIONS = {"start": t_record_start, "stop": t_record_stop}


def t_record(args):
    """v1.3.0 合并工具：record 2→1，按 action 分派。"""
    action = str(args.get("action", "")).lower()
    fn = _RECORD_ACTIONS.get(action)
    if not fn:
        raise ValueError("it6721_record action 需为 %s" % sorted(_RECORD_ACTIONS))
    return fn(args)


def t_set_lock(args):
    _LOCK["on"] = bool(args.get("on", True))
    if _LOCK["on"]:
        _TUNE.stop("全局锁定")
    return {"ok": True, "locked": _LOCK["on"]}


# --------------------------------------------------------------------------
# 全局锁守卫（合并工具按 action 判定；急停/只读/解锁单独放行）
# --------------------------------------------------------------------------
def _guard_allows(name, args):
    if not _LOCK["on"]:
        return True
    if name in ("it6721_set_lock", "it6721_disconnect", "it6721_status",
                "it6721_list_ports", "it6721_connect"):
        return True
    if name == "it6721_output" and not bool(args.get("on", True)):
        return True                                   # 输出 OFF = 急停
    act = str(args.get("action", "")).lower()
    if act == "stop" and name in ("it6721_autotune", "it6721_sequence",
                                   "it6721_record"):
        return True
    if name in ("it6721_autotune_stop", "it6721_sequence_stop",
                "it6721_record_stop"):
        return True                                   # 旧别名急停
    return False


# v1.3.0：TOOLS（agent 可见，10 个）与 DISPATCH（含旧别名，全兼容）
TOOLS = [
    {"name": "it6721_list_ports",
     "description": "枚举本机串口(只读)，返回端口/默认/候选波特率。",
     "inputSchema": {"type": "object", "properties": {}}},
    {"name": "it6721_connect",
     "description": "连接IT6721。port或SIM；auto默认true逐档自适应握手(仅只读帧)，命中后允许写帧。",
     "inputSchema": {"type": "object", "properties": {
         "port": {"type": "string"}, "sim": {"type": "boolean"},
         "baud": {"type": "integer"}, "auto": {"type": "boolean"},
         "address": {"type": "integer"}, "parity": {"type": "string", "enum": ["N", "O", "E"]},
         "stop_bits": {"type": "integer", "enum": [1, 2]},
         "no_handshake": {"type": "boolean"},
         "check_mode": {"type": "string", "enum": ["sum8", "xor", "neg"]}}}},
    {"name": "it6721_disconnect",
     "description": "断开并释放串口(尽力交还前面板)。安全/急停类。",
     "inputSchema": {"type": "object", "properties": {}}},
    {"name": "it6721_status",
     "description": "读完整状态:V/I/P/设定/输出/远程/链接/锁/tune/seq/rec。只读;自动重连并主动刷新实测值。",
     "inputSchema": {"type": "object", "properties": {}}},
    {"name": "it6721_set",
     "description": "设定电压和/或电流(原子校验,可只给其一)。0-60V/0-8A/≤180W。代替旧set_voltage/set_current/apply。",
     "inputSchema": {"type": "object", "properties": {
         "v": {"type": "number", "minimum": 0, "maximum": 60},
         "i": {"type": "number", "minimum": 0, "maximum": 8}}}},
    {"name": "it6721_output",
     "description": "输出ON/OFF。on=false为急停，全局锁下仍放行。",
     "inputSchema": {"type": "object", "properties": {
         "on": {"type": "boolean"}}}},
    {"name": "it6721_autotune",
     "description": "自动微调。action=configure|set|nudge|start|stop;stop为急停。",
     "inputSchema": {"type": "object", "properties": {
         "action": {"type": "string", "enum": ["configure", "set", "nudge", "start", "stop"]},
         "target": {"type": "string", "enum": ["V", "I"]},
         "value": {"type": "number"}, "min": {"type": "number"}, "max": {"type": "number"},
         "step": {"type": "number"}, "interval": {"type": "number"},
         "jump_points": {"type": "array", "items": {"type": "number"}},
         "delta": {"type": "number"},
         "mode": {"type": "string", "enum": ["off", "up", "down", "pingpong", "jump"]}},
         "required": ["action"]}},
    {"name": "it6721_sequence",
     "description": "多步序列。action=set_steps([{v,i,hold}])|run(loops,speed)|stop|pause(on);stop为急停。",
     "inputSchema": {"type": "object", "properties": {
         "action": {"type": "string", "enum": ["set_steps", "run", "stop", "pause"]},
         "steps": {"type": "array", "items": {"type": "object", "properties": {
             "v": {"type": "number"}, "i": {"type": "number"}, "hold": {"type": "number"}}}},
         "loops": {"type": "integer", "minimum": 1}, "speed": {"type": "number", "minimum": 0.1},
         "on": {"type": "boolean"}}, "required": ["action"]}},
    {"name": "it6721_record",
     "description": "CSV记录。action=start|stop;stop为急停。落盘IT6721_DATA_DIR或~/it6721_recordings。",
     "inputSchema": {"type": "object", "properties": {
         "action": {"type": "string", "enum": ["start", "stop"]}}, "required": ["action"]}},
    {"name": "it6721_set_lock",
     "description": "全局操作锁。on=true拦截所有写接口(急停除外);on=false解锁。始终放行。",
     "inputSchema": {"type": "object", "properties": {
         "on": {"type": "boolean"}}}},
]

DISPATCH = {
    # v1.3.0 合并工具（agent 可见）
    "it6721_list_ports": t_list_ports,
    "it6721_connect": t_connect,
    "it6721_disconnect": t_disconnect,
    "it6721_status": t_status,
    "it6721_set": t_set,
    "it6721_output": t_output,
    "it6721_autotune": t_autotune,
    "it6721_sequence": t_sequence,
    "it6721_record": t_record,
    "it6721_set_lock": t_set_lock,
    # v1.2.0 旧工具名别名（不进 TOOLS 列表，旧调用不破坏）
    "it6721_set_voltage": t_set_voltage,
    "it6721_set_current": t_set_current,
    "it6721_apply": t_apply,
    "it6721_autotune_configure": t_autotune_configure,
    "it6721_autotune_set": t_autotune_set,
    "it6721_autotune_nudge": t_autotune_nudge,
    "it6721_autotune_start": t_autotune_start,
    "it6721_autotune_stop": t_autotune_stop,
    "it6721_sequence_set_steps": t_sequence_set_steps,
    "it6721_sequence_run": t_sequence_run,
    "it6721_sequence_stop": t_sequence_stop,
    "it6721_sequence_pause": t_sequence_pause,
    "it6721_record_start": t_record_start,
    "it6721_record_stop": t_record_stop,
}


# ==========================================================================
# 协议层：stdio + JSON-RPC 2.0（newline-delimited）
# ==========================================================================
def _make_result(rid, result):
    return {"jsonrpc": "2.0", "id": rid, "result": result}


def _make_error(rid, code, message):
    return {"jsonrpc": "2.0", "id": rid, "error": {"code": code, "message": message}}


def _error_result(rid, payload):
    return _make_result(rid, {"content": [{"type": "text", "text": json.dumps(
        payload, ensure_ascii=False)}], "isError": True})


def _handle_tool_call(rid, params):
    name = params.get("name", "")
    args = params.get("arguments") or {}
    if name not in DISPATCH:
        return _make_error(rid, -32602, "Unknown tool: %s" % name)
    if not _guard_allows(name, args):
        return _error_result(rid, {
            "error": "全局操作锁已启用，请先 it6721_set_lock on:false 解锁（急停动作仍可用）",
            "locked": True})
    _start_watchdog()
    try:
        # v1.3.0 方案 C：业务调用前确保串口在线（v1.2.0 断裂点修复）
        if name in _SERIAL_TOOLS:
            _ensure_connected()
        data = DISPATCH[name](args)
    except PortBusyError as exc:
        return _error_result(rid, {
            "error": str(exc), "type": "PortBusyError",
            "hint": "另一 WorkBuddy 会话或上位机正占用该串口。关闭其会话/页面，"
                    "或等待锁 TTL 过期后重试；不要反复重连。"})
    except Exception as exc:   # noqa: BLE001 — 任意异常转 isError，不让进程崩
        return _error_result(rid, {"error": str(exc), "type": type(exc).__name__})
    finally:
        _touch()
        # v1.3.0：不再每次调用后立即释放；由 20s 空闲 watchdog 统一释放
    return _make_result(rid, {"content": [{"type": "text", "text": json.dumps(
        data, ensure_ascii=False, default=str)}]})


def handle_message(msg):
    """返回响应 dict；若是通知（无 id）返回 None。"""
    if not isinstance(msg, dict):
        return None
    method = msg.get("method")
    rid = msg.get("id")
    params = msg.get("params") or {}

    if method == "initialize":
        return _make_result(rid, {
            "protocolVersion": params.get("protocolVersion") or "2024-11-05",
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "it6721-control", "version": "1.3.0"}})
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


def _cleanup():
    _WATCHDOG["stop"].set()
    _release_serial(quiet=True)


def main():
    # 强制 UTF-8，避免 Windows 默认 GBK 把含中文的 JSON 写坏
    try:
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stdin.reconfigure(encoding="utf-8")
    except Exception:
        pass
    atexit.register(_cleanup)
    out = sys.stdout
    for raw in sys.stdin:                 # 父进程关闭 stdin → EOF → 退出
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
