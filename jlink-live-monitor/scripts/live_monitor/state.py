#!/usr/bin/env python3
# Copyright (c) 2026 BreezeKitte
# SPDX-License-Identifier: MIT

"""在线监控会话状态机 —— 把 R10 时序与 NoHalt 铁律固化成代码。

背景（见 jlink-commander/references/jlink_reference.md B20/B22/R10）：
  · Commander 的 connect 默认 reset type=NORMAL，会整片复位目标；
    反复 connect 会让正在跑的固件反复归零 -> 观测值全是假象。
  · g 之后若再 connect/halt，会把电机 ISR 打断在脏状态，触发 PDB SEQERR
    伪影，甚至 LOCKUP。
  · 因此在线监控只有一条正确路径：
        上电确认 -> connect(go=false) -> Sleep 等稳 -> g -> 全程 NoHalt 读写
    本模块用一个显式状态机强制这条路径，并在进入 RUNNING（已 g）后
    拒绝任何会 reset/halt 内核的命令。

本模块只依赖 Python 标准库，且后端可注入（MockBackend 用于无真机 selftest）。
"""

import re
import time

# --- 状态 ---
NEW = "NEW"                       # 尚未 start
POWER_CONFIRMED = "POWER_CONFIRMED"  # 已确认目标供电（外部 it6721-control / hw_status）
HALTED = "HALTED"                 # connect 完成，CPU 停在复位向量
SETTLING = "SETTLING"             # 已发 Sleep，等待电源/预驱稳定
RUNNING = "RUNNING"               # 已发 g，核心运行；NoHalt 铁律生效
STOPPED = "STOPPED"               # 会话已关闭

_ALLOWED_TRANSITIONS = {
    NEW: (POWER_CONFIRMED,),
    POWER_CONFIRMED: (HALTED,),
    HALTED: (SETTLING,),
    SETTLING: (RUNNING,),
    RUNNING: (STOPPED,),
    STOPPED: (NEW,),              # 允许显式重开一个全新会话
}

# g 之后禁止的命令 token（J-Link Commander 单字符命令也算）：
#   connect -> 复位；h/halt -> 冻结 ISR；r/reset -> 复位；
#   regs/SetBP/SetWP -> 隐式 halt。
_FORBIDDEN_TOKENS = frozenset({
    "connect", "h", "halt", "r", "reset", "regs",
    "setbp", "setwp", "resettarget", "resetdevice", "reset target",
})

_MIN_SETTLE_MS = 200


class StateError(RuntimeError):
    """状态机被非法调用（未 start / 顺序错 / 重复 start）。"""


class NoHaltViolation(RuntimeError):
    """在 RUNNING（g 之后）试图执行会 halt/reset 内核的命令。"""


def _first_token(cmd):
    s = str(cmd).strip()
    if not s:
        return ""
    # 兼容 "ResetTarget" 这类无空格命令：取连续非空白 token
    return s.split()[0].lower()


class MonitorSession:
    """一个在线监控会话 + 强制 R10 时序的状态机。

    backend 需实现：
        send(cmd, timeout=...) -> str
        close(resume_cpu=...) -> str   （stop 时使用）
    可选：exe 属性、age_s()。
    """

    def __init__(self, session_id, backend, now_fn=None):
        self.session_id = session_id
        self.backend = backend
        self._now = now_fn or time.time
        self.created_at = self._now()
        self.state = NEW
        self.go_at = None
        self.stopped_at = None
        self.phase_log = []        # [{phase, ts_s, detail}]
        self.command_log = []      # [{cmd, ts_s, blocked, note}]

    # ---------------- 内部 ----------------
    def _ts(self):
        return round(self._now() - self.created_at, 3)

    def _phase(self, phase, detail=""):
        self.phase_log.append({"phase": phase, "ts_s": self._ts(), "detail": detail})

    def _transition(self, to, detail=""):
        if to not in _ALLOWED_TRANSITIONS.get(self.state, ()):
            raise StateError("非法状态转移：%s -> %s（当前会话 %r）"
                             % (self.state, to, self.session_id))
        self.state = to
        self._phase(to, detail)

    # ---------------- 守卫 ----------------
    def guard_command(self, cmd):
        """R10 铁律：一旦进入 RUNNING（已发 g），禁止任何 reset/halt 命令。"""
        token = _first_token(cmd)
        if self.state == RUNNING and token in _FORBIDDEN_TOKENS:
            msg = ("R10 铁律：会话 %r 已处于 RUNNING（g 之后），禁止命令 %r —— "
                   "它会 reset/halt 内核、打断 ISR 并制造 PDB SEQERR / LOCKUP 伪影。"
                   "在线监控全程只能 NoHalt 读写；若确需停机，请先 monitor_stop。"
                   % (self.session_id, str(cmd).strip()))
            self.command_log.append({"cmd": str(cmd), "ts_s": self._ts(),
                                     "blocked": True, "note": msg})
            raise NoHaltViolation(msg)
        return str(cmd)

    def send(self, cmd, timeout=25.0):
        """经守卫转发一条 Commander 命令到后端。"""
        self.guard_command(cmd)
        out = self.backend.send(str(cmd), timeout=timeout)
        self.command_log.append({"cmd": str(cmd), "ts_s": self._ts(),
                                 "blocked": False, "note": ""})
        return out

    def require_running(self):
        if self.state != RUNNING:
            raise StateError(
                "会话 %r 当前状态 %s，未进入 RUNNING。请先 monitor_session_start "
                "完成 R10 时序（connect(go=false) -> Sleep -> g）。"
                % (self.session_id, self.state))

    # ---------------- R10 时序 ----------------
    def start(self, device="S32K144", iface="1", speed=4000,
              settle_ms=1800, connect_timeout=40.0, power_confirmed=False,
              cmd_timeout=15.0):
        """封装 R10 时序：确认供电 -> connect(go=false) -> Sleep -> g -> RUNNING。

        注意：本函数**不碰电源**。power_confirmed 必须由调用方在外部确认
        （it6721-control output=true / link_lost=false，或 jlink_hw_status
        读 VTref>1V）后显式传入 True，否则拒绝启动。
        """
        if self.state != NEW:
            raise StateError("会话 %r 已 start 过（状态 %s）。monitor_stop 后"
                             "才能开新会话，或用新 session_id。" % (self.session_id, self.state))
        if not power_confirmed:
            raise StateError(
                "拒绝启动：未确认目标已供电。请先用 it6721-control 确认 "
                "output=true 且 link_lost=false，或用 Jlink-Commander 的 "
                "jlink_hw_status 确认 VTref>1V，然后传 power_confirmed=true。")

        settle_ms = int(settle_ms)
        if settle_ms < _MIN_SETTLE_MS:
            raise ValueError("settle_ms 至少 %d ms（电源/预驱需要稳定时间）" % _MIN_SETTLE_MS)

        steps = []
        # 1) 配置（不发 connect，不复位）
        for c in ("device %s" % device, "si %s" % iface, "speed %d" % int(speed)):
            steps.append({"cmd": c, "out": self.send(c, timeout=cmd_timeout)})
        self._transition(POWER_CONFIRMED, "power_confirmed=true（外部确认）")

        # 2) connect(go=false)：只 connect 这一次，CPU 停在复位向量
        steps.append({"cmd": "connect",
                      "out": self.send("connect", timeout=float(connect_timeout))})
        self._transition(HALTED)

        # 3) 等待电源/预驱稳定（此时 halt 态，安全）
        steps.append({"cmd": "Sleep %d" % settle_ms,
                      "out": self.send("Sleep %d" % settle_ms, timeout=max(30.0, settle_ms / 1000.0 + 10))})
        self._transition(SETTLING)

        # 4) g：释放内核。此后 NoHalt 铁律生效。
        steps.append({"cmd": "g", "out": self.send("g", timeout=10.0)})
        self._transition(RUNNING)
        self.go_at = self._now()

        return {
            "session_id": self.session_id,
            "state": self.state,
            "go_at_ts": round(self.go_at - self.created_at, 3),
            "steps": steps,
            "iron_rule": "g 之后不再 connect/halt，全程 NoHalt 读写；"
                         "omega/theta 不是真转判据（见 monitor_guard）。",
        }

    def stop(self, resume_cpu=True):
        """关闭会话。g 之后允许 g/q 收尾；stop 不经过普通命令守卫。"""
        if self.state == STOPPED:
            return {"session_id": self.session_id, "closed": False,
                    "note": "会话已关闭"}
        note = "会话未进入 RUNNING，直接收尾"
        if self.state == RUNNING:
            note = "在线监控会话已停止"
        self.state = STOPPED
        self.stopped_at = self._now()
        self._phase("STOPPED", note)
        backend_note = ""
        if hasattr(self.backend, "close"):
            try:
                backend_note = self.backend.close(resume_cpu=resume_cpu) or ""
            except Exception as exc:  # noqa: BLE001
                backend_note = "close 异常: %s" % exc
        return {"session_id": self.session_id, "closed": True,
                "resume_cpu": bool(resume_cpu),
                "elapsed_s": round(self.stopped_at - self.created_at, 2),
                "phase_log": list(self.phase_log),
                "note": (note + ("; " + backend_note if backend_note else ""))}

    def status(self):
        return {
            "session_id": self.session_id,
            "state": self.state,
            "age_s": round(self._now() - self.created_at, 2),
            "go_at_ts": round(self.go_at - self.created_at, 3) if self.go_at else None,
            "phases": list(self.phase_log),
            "commands": len(self.command_log),
            "blocked_commands": sum(1 for c in self.command_log if c.get("blocked")),
            "backend_alive": bool(getattr(self.backend, "is_alive", lambda: True)()),
        }


class MockBackend:
    """无真机的假后端：记录命令序列，返回可预期的 mem 文本。

    仅用于 selftest / 单元测试；不打开任何进程、不访问硬件。
    """

    def __init__(self, exe="MOCK-JLink.exe", mem_rows=None):
        self.exe = exe
        self.cmds = []
        self.closed_with = None
        self._mem_rows = list(mem_rows or [])   # [(addr, bytes)]
        self._alive = True

    def send(self, cmd, timeout=25.0):
        self.cmds.append(str(cmd))
        s = str(cmd).strip()
        if s.startswith("mem "):
            return self._render_mem(s)
        if s.lower() == "q":
            self._alive = False
        return "MOCK-OK: " + s

    def _render_mem(self, cmd):
        # 形如 "mem 0x20000364,20 NoHalt"
        m = re.search(r"0x([0-9a-fA-F]+)\s*,\s*(\d+)", cmd)
        if not m:
            return ""
        addr = int(m.group(1), 16)
        length = int(m.group(2))
        lines = []
        for a, data in self._mem_rows:
            if a <= addr < a + len(data):
                off = addr - a
                chunk = data[off:off + length]
                for i in range(0, len(chunk), 16):
                    row_addr = addr + i
                    bs = chunk[i:i + 16]
                    # 与 J-Link Commander 真实 mem 输出格式一致，便于 selftest
                    # 直接复用 jlink_commander.core.parse_mem_lines/assemble_region_lines
                    lines.append("%08X = %s" % (
                        row_addr, " ".join("%02X" % b for b in bs)))
                break
        return "\n".join(lines)

    def close(self, resume_cpu=True):
        self.closed_with = {"resume_cpu": resume_cpu}
        self._alive = False
        return "MOCK-CLOSED"

    def is_alive(self):
        return self._alive

    def age_s(self):
        return 0.0
