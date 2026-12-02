#!/usr/bin/env python3
# Copyright (c) 2026 BreezeKitte
# SPDX-License-Identifier: MIT

"""持久 J-Link Commander 会话（ConPTY 后端）。

======================================================================
为什么需要这个东西（2026-11-16 实机定位的完整因果链）
======================================================================

【事实 1】J-Link Commander 的 `connect` 默认会整片复位目标
    reset type = NORMAL（J-Link 官方默认），connect 过程打印：
        Reset type: NORMAL (https://kb.segger.com/J-Link_Reset_Strategies)
        Reset: Halt core after reset via DEMCR.VC_CORERESET.
        Reset: Reset device via AIRCR.SYSRESETREQ.
    硬件侧实证（S32K144 RCM 复位源寄存器）：
        connect 之后 RCM_SSRS(0x4007F018) 被置上 SSW(0x400) 位，
        SSRS 由 0x82(POR+LVD) 变为 0x482(POR+LVD+SW)。
    对 FOC 台架的含义：每新建一个 JLink.exe 进程做一次观测，电机就停机、
    状态机回到 init、所有 RAM 观测值被重新初始化一次。

【事实 2】"跳过复位"是陷阱，不是修复
    给 J-Link 挂空 ResetTarget() 脚本（本项目曾写成 attach_noreset.JLinkScript）
    确实能让 connect 不再发 SYSRESETREQ（脚本接管后是 1us 空操作）。
    但实测：清空 SSRS → 脚本 attach → `g` 恢复运行 →
        800ms 内 SSRS 变成 0x200 (SLOCKUP)，benchTel 全 0，固件卡死。
    对照组（默认复位 connect → g）：
        SSRS 保持 0，appState=5 (RUN)，wAct=209.29 rad/s，3000/5000/7000ms
        三次采样全部 RUN 且 permFaults=0，稳定跑 1000rpm。
    原因：connect 的 halt 会把固件打断在任意位置，复位正是为了给它一个
    确定起点（VC_CORERESET 停在复位向量第一条指令之前）。跳过复位 =
    让固件从脏状态恢复 → fault → LOCKUP。
    ⇒ 复位本身是对的，错的是"反复 connect"。

【事实 3】管道交互不可行，必须伪终端
    JLink.exe 是控制台程序，stdout 重定向到 pipe 时 CRT 转全缓冲：
    实测 subprocess.Popen(stdout=PIPE) 下 banner 长度恒为 0，一个字节都
    拿不到。给它 ConPTY（pywinpty）后逐条命令即时响应。

【结论】解法 = 一次 connect 的常驻会话
    open 时 connect 一次（该复位就复位，得到干净起点），之后所有读/写/
    采样都在同一条连接里做，不再触碰 connect，也就不再复位。
    这是"观察正在运行的固件"唯一正确姿势。

======================================================================
工具契约
======================================================================
    jlink_session_open   启会话 + 配置 + connect(+g)
    jlink_session_exec   在会话里执行命令（可多条），返回每条输出
    jlink_session_status 会话是否活着、开了多久、执行过多少条命令
    jlink_session_close  （可选 g）→ q → 终止进程

边界：
    · 会话保存在 MCP server 进程内。MCP 重启/工作树重载后会话丢失，
      需重新 open（status 会如实报告）。
    · J-Link 物理探针只能被一个进程占用。会话开着时，其它 jlink_* 工具
      （各自 spawn 新的 JLink.exe）会抢不到探针而报错。这是设计使然：
      要么用会话，要么用一次性工具，不要混用。
"""

import os
import re
import queue
import threading
import time

PROMPT = "J-Link>"

# ConPTY 会回显输入并夹带光标定位序列，统一清掉
_ANSI_RE = re.compile(
    r"\x1b\[[0-9;?]*[a-zA-Z]"      # CSI ... 字母
    r"|\x1b\][^\x07\x1b]*(\x07|\x1b\\)"  # OSC ... BEL/ST
    r"|\x1b[()][A-Z0-9]"           # 字符集选择
    r"|\x1b[=>]"                   # 键区模式
)


def _strip_ansi(s):
    return _ANSI_RE.sub("", s)


def _make_backend(exe, cwd, rows, cols):
    """选伪终端后端。默认 pywinpty（已实机验证），ConPty 为实验性回退。

    返回 (obj, name)。接口约定：obj 需提供
        read(size) -> str      阻塞读
        write(s)               写
        is_alive()/isalive()   是否存活
        terminate(force=)      终止

    为什么默认不是 ConPty（零依赖那个）
    ------------------------------------
    `conpty.py` 用纯 ctypes 调 Windows 内置 CreatePseudoConsole，理论上零依赖。
    实测（2026-11-16 03:0x）：CreatePipe / CreatePseudoConsole / CreateProcessW
    全部成功，子进程确实跑了（`cmd /c echo X > file` 写出文件、exit=0），
    但 `PeekNamedPipe(h_out_read)` 恒为 avail=0 —— ConPTY 没把输出写进我们这一端。
    已排除：句柄提前关闭（改为在 ClosePseudoConsole 之后才关，仍为 0）。
    尚待排查：可能与本进程无控制台、或 ConPTY 对管道句柄的额外要求有关。
    故 ConPty 仅保留为 `JLINK_SESSION_BACKEND=conpty` 时的实验后端，
    **不作为默认**，避免把未验证的东西当交付。
    """
    prefer = (os.environ.get("JLINK_SESSION_BACKEND") or "pywinpty").strip().lower()
    errs = []
    if prefer == "conpty":
        from . import conpty
        if conpty.available():
            try:
                return (conpty.ConPty([exe], cwd=cwd, cols=cols, rows=rows),
                        "conpty(ctypes,实验性)")
            except Exception as exc:  # noqa: BLE001
                errs.append("conpty: %s" % exc)
    try:
        from winpty import PtyProcess  # 主路径：随 skill 一起 vendor 打包
        return PtyProcess.spawn([exe], cwd=cwd, dimensions=(rows, cols)), "pywinpty"
    except Exception as exc:  # noqa: BLE001
        errs.append("pywinpty: %s" % exc)
    from . import conpty  # 兜底
    if conpty.available():
        try:
            return (conpty.ConPty([exe], cwd=cwd, cols=cols, rows=rows),
                    "conpty(ctypes,回退)")
        except Exception as exc:  # noqa: BLE001
            errs.append("conpty: %s" % exc)
    raise RuntimeError(
        "无法建立伪终端会话（J-Link 交互必需）。"
        "正常情况下 vendor/ 里的 pywinpty wheel 会被自动离线安装到 .deps/；"
        "若失败，请手动 `pip install pywinpty`。详细：" + " | ".join(errs))


def _alive(obj):
    for name in ("is_alive", "isalive"):
        fn = getattr(obj, name, None)
        if callable(fn):
            try:
                return bool(fn())
            except Exception:
                return False
    return False


class JLinkSession:
    """一个常驻 JLink.exe 进程 + 读线程 + 提示符同步。"""

    def __init__(self, jlink_exe, cwd=None, rows=80, cols=400):
        self.exe = jlink_exe
        self.created_at = time.time()
        self.cmd_count = 0
        self.history = []            # [{cmd, out, ts}]
        self._q = queue.Queue()
        self._stop = False
        self._p, self.backend = _make_backend(jlink_exe, cwd, rows, cols)
        self._reader = threading.Thread(target=self._read_loop, daemon=True)
        self._reader.start()
        self.banner = self._drain_banner()

    # ---------------- 启动 banner ----------------
    def _drain_banner(self, timeout=10.0):
        """消费启动 banner，避免污染第一条命令的输出。

        JLink.exe 启动后先打印版本/探针信息再停在 `J-Link>` 提示符；
        不消费的话第一次 send() 的返回值会混进 banner 尾部（实测：
        `device S32K144` 会带回 `VTref=4.88V / Type "connect" ...`）。
        """
        buf = ""
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                chunk = self._q.get(timeout=0.05)
            except queue.Empty:
                if buf and _strip_ansi(buf).rstrip().endswith(PROMPT):
                    break
                if not self.is_alive():
                    break
                continue
            if chunk is None:
                break
            buf += chunk
            if _strip_ansi(buf).rstrip().endswith(PROMPT):
                time.sleep(0.1)
                try:
                    buf += self._q.get_nowait()
                    continue
                except queue.Empty:
                    break
        return _strip_ansi(buf)

    # ---------------- 读线程 ----------------
    def _read_loop(self):
        while not self._stop:
            try:
                data = self._p.read(4096)
            except Exception:
                break
            if data:
                self._q.put(data)
            else:
                if not self.is_alive():
                    break
                time.sleep(0.01)
        self._q.put(None)  # 结束哨兵

    def _drain(self):
        while True:
            try:
                self._q.get_nowait()
            except queue.Empty:
                return

    # ---------------- 基础属性 ----------------
    def is_alive(self):
        return _alive(self._p)

    def age_s(self):
        return round(time.time() - self.created_at, 1)

    # ---------------- 命令执行 ----------------
    def send(self, cmd, timeout=25.0):
        """发一条命令，读到提示符为止，返回清洗后的输出。"""
        if not self.is_alive():
            raise RuntimeError(
                "会话已结束（JLink.exe 已退出）。请重新 jlink_session_open。")
        self._drain()
        self._p.write(cmd + "\r\n")
        buf = ""
        deadline = time.time() + timeout
        got_prompt = False
        # 判据必须同时满足「看到本条命令的回显」+「末尾是提示符」。
        # 只看提示符会把上一条命令残留的 J-Link> 当成本条响应，
        # 导致整体输出错位一条（2026-11-16 端到端实测：device 拿到 banner、
        # si 拿到 device、speed 拿到 si…）。PTY 一定会回显输入，用回显做锚点。
        key = cmd.strip()[:12]
        while time.time() < deadline:
            try:
                chunk = self._q.get(timeout=0.05)
            except queue.Empty:
                if not self.is_alive():
                    break
                continue
            if chunk is None:
                break
            buf += chunk
            clean = _strip_ansi(buf)
            if clean.rstrip().endswith(PROMPT):
                # 提示符出现后先等一小段"静默期"，确认没有后续输出。
                # 单字符命令（g / h / q）没法用回显做锚点，靠静默兜底。
                time.sleep(0.12)
                extra = ""
                while True:
                    try:
                        extra += self._q.get_nowait()
                    except queue.Empty:
                        break
                if extra:
                    buf += extra
                    continue
                flat = clean.replace("\r", "").replace("\n", "")
                if len(key) < 3 or key in flat:
                    got_prompt = True
                    break
        out = self._clean(buf, cmd)
        self.cmd_count += 1
        self.history.append({"cmd": cmd, "out": out,
                             "ts": round(time.time() - self.created_at, 2),
                             "prompt": got_prompt})
        return out

    def _clean(self, raw, cmd):
        """去 ANSI、去命令回显、去提示符，保留正文。"""
        text = _strip_ansi(raw).replace("\r\n", "\n").replace("\r", "\n")
        lines = [ln.rstrip() for ln in text.split("\n")]
        out = []
        echo_dropped = False
        for ln in lines:
            s = ln.strip()
            if not s:
                continue
            if s == PROMPT or s.startswith(PROMPT):
                # 提示符后可能跟同一行的残留，丢弃提示符本身
                continue
            if not echo_dropped and s == cmd.strip():
                echo_dropped = True      # 只丢第一条回显
                continue
            out.append(s)
        return "\n".join(out)

    def close(self, resume_cpu=True, timeout=8.0):
        """（可选）g 释放内核 → q → 强制终止。返回收尾输出。"""
        notes = []
        if self.is_alive():
            if resume_cpu:
                try:
                    self.send("g", timeout=3.0)
                    notes.append("已发 g 释放内核")
                except Exception as exc:  # noqa: BLE001
                    notes.append("g 失败: %s" % exc)
            try:
                self._p.write("q\r\n")
                time.sleep(0.4)
            except Exception:
                pass
        self._stop = True
        try:
            self._p.terminate(force=True)
        except Exception:
            pass
        time.sleep(0.2)
        return "; ".join(notes) or "已关闭"


# --------------------------------------------------------------------------
# 会话注册表（MCP server 进程内单例）
# --------------------------------------------------------------------------
_SESSIONS = {}
_REG_LOCK = threading.Lock()


def get(sid="default"):
    with _REG_LOCK:
        s = _SESSIONS.get(sid)
        if s is not None and not s.is_alive():
            try:
                s.close(resume_cpu=False)
            except Exception:
                pass
            _SESSIONS.pop(sid, None)
            return None
        return s


def put(sid, sess):
    with _REG_LOCK:
        _SESSIONS[sid] = sess


def drop(sid):
    with _REG_LOCK:
        return _SESSIONS.pop(sid, None)


def list_sessions():
    with _REG_LOCK:
        return {k: {"alive": v.is_alive(), "age_s": v.age_s(),
                    "cmds": v.cmd_count} for k, v in _SESSIONS.items()}


def load_script_helper():
    """返回 attach_noreset 脚本路径（保留仅为历史证伪，不建议使用）。"""
    return os.path.join(os.path.dirname(os.path.abspath(__file__)),
                        "attach_noreset_DISPROVED.JLinkScript")
