#!/usr/bin/env python3
# Copyright (c) 2026 BreezeKitte
# SPDX-License-Identifier: MIT

"""HSS（High-Speed Sampling）通道 —— 通过 ctypes 直连 JLink_x64.dll。

与现有 Commander 文本命令通道的关系（R15 前置已核实，见 CHANGELOG v0.2.0）：

  * 现有 monitor_session_start/sample：Commander 子进程 + 逐点 mem 往返，5–10 Hz。
  * 本模块：DLL 进程内调用 + JLINK_HSS_* 后台批量采样，采样率由 Period_us 决定。

能力边界（采用前必须告知用户，R15）：
  1. DLL 直连独占探针，不能与 Commander 会话并存 —— 是替换通道，不是叠加。
  2. 与 Keil 调试器并存：官方仅对 J-Scope 自家工具承诺 parallel，第三方 DLL 未承诺，需实测。
  3. HSS 是 J-Link SDK 的一部分（付费授权）；DLL 虽导出函数，商用需 SEGGER SDK 许可。
     J-Scope 免费随 J-Link 软件包提供，个人学习/评估用途不受此限。
  4. 采样率上限取决于探针型号：普通 J-Link 1 kHz / 10 变量，Pro/Ultra+ 单变量 >10 kHz
     （SEGGER 官网 J-Scope Model comparison，2026-11-29 核实）。
  5. attach 语义（v0.2.2 更正）：Cortex-M 没有可靠的“免复位 attach”。SEGGER Type 7 =
     ADI_HALT_AFTER_KERNEL（会 SYSRESETREQ），不是 No reset；本项目空 ResetTarget 脚本
     跳过复位后 Go 曾在 800 ms 内 SLOCKUP。故本通道按 NORMAL(0) 在 connect 时复位一次，
     拿到确定起点后 Go，全程后台读；绝不调用 JLINK_Reset。旧“7=No reset”表述作废。

API 签名来源（交叉验证，2026-11-29 初核，2026-12-02 真机纠错后全文重核）：
  * SEGGER 知识库 kb.segger.com/J-Link_High-Speed_Sampling（概念、限制）
  * 开源实现 embedder-dev/pytrace jtrace/{link,hss,structs,constants,loader}.py
    （DLL 打开流程、HSS ctypes 布局与读法、TIF 枚举、HSS flag；2026-12-02 全文核对）
  * 开源实现 square/pylink pylink/{jlink,library}.py（OpenEx 双 NULL/错误字符串返回值、
    stdcall 混合调用、按 SN 选择；2026-12-02 全文核对）
  * 本机 JLink_V988/JLink_x64.dll PE 导出表实测（637 符号，HSS 四函数均在）

🔴 v0.2.3 真机纠错：旧版用 `JLINK_OpenEx(device,iface,speed)` 触发 access violation。
   正确流程（顺序不可换）：
     JLINKARM_OpenEx(NULL, NULL) -> c_char_p 错误串（NULL=成功）
     -> ExecCommand(SetBatchMode=1 / HideDeviceSelection=1 / SuppressControlPanel)
     -> ExecCommand("Device = <name>") -> TIF_Select(1=SWD) -> SetSpeed -> SetResetType
     -> Connect -> Sleep -> Go -> JLINK_HSS_GetCaps/Start/Read/Stop -> JLINKARM_Close
   注意 SWD=1（JTAG=0）；两个 Unknown J-Link driver 干扰时须按 SN 先 SelectByUSBSN。

本模块只依赖标准库；DLL 未加载 / 无硬件时用 MockDLL 自测。
"""

import ctypes
import glob
import os
import re
import struct
import sys
import time

HSS_FLAG_TIMESTAMP_US = 0x00000001

# SEGGER 复位类型（UM08001 5.9.2 / kb.segger.com J-Link_Reset_Strategies）：
#   Cortex-M: 0=NORMAL(推荐, SYSRESETREQ), 1=CORE, 2=RESET_PIN, 7=ADI_HALT_AFTER_KERNEL
#             7 也会 SYSRESETREQ，绝不是 "No reset"（v0.2.0/v0.2.1 的错误已作废）。
#   "Type 3: no reset" 只属于 ARM7/9，不适用于 Cortex-M。
# 本项目实证：connect 复位一次是必要起点；跳过复位会让 S32K144 SLOCKUP。
RESET_TYPE_NORMAL = 0
RESET_TYPE_ADI_HALT_AFTER_KERNEL = 7


class HssError(RuntimeError):
    """HSS 通道错误（DLL 缺失、连接失败、API 返回负值）。"""


class HssMemBlockDesc(ctypes.Structure):
    """一个待采样内存块。字段顺序/类型经 pytrace + JLink_HSS.h 交叉验证。"""
    _fields_ = [
        ("Addr", ctypes.c_uint32),
        ("NumBytes", ctypes.c_uint32),
        ("Flags", ctypes.c_uint32),
    ]


def find_jlink_dll(preferred_version=None):
    """定位 J-Link 动态库（跨平台，无硬编码用户名/版本号，便于拷给他人）。

    优先级：JLINK_DLL_PATH > 显式 dll_path > 常见安装目录按版本号倒序。
    v0.2.7：移除本机 V988 偏好，否则换机器会选错 DLL。
    """
    candidates = []
    env = os.environ.get("JLINK_DLL_PATH")
    if env:
        candidates.append(env)
    if sys.platform == "win32":
        bases = []
        for key in ("ProgramFiles", "ProgramFiles(x86)"):
            pf = os.environ.get(key)
            if pf:
                bases.append(os.path.join(pf.replace("\\", "/"), "SEGGER"))
        if not bases:  # fallback only when env vars are absent
            bases = ["C:/Program Files/SEGGER", "C:/Program Files (x86)/SEGGER"]
        for base in bases:
            candidates += glob.glob(os.path.join(base, "JLink_*", "JLink_x64.dll"))
            candidates += glob.glob(os.path.join(base, "JLink_*", "JLink.dll"))
    elif sys.platform == "darwin":
        candidates += glob.glob("/Applications/SEGGER/JLink*/libjlinkarm.dylib")
    else:
        candidates += glob.glob("/opt/SEGGER/JLink*/libjlinkarm.so")

    def _version(p):
        # v0.2.7 修复：安装目录名是 JLink_V988（3~4 位数字），原来的 \d{5,} 永远
        # 匹配不到 -> 所有安装都被判成版本 0，排序退化为目录出现顺序，
        # 真机实测因此选中了旧的 V888 DLL，与 Commander 的 V9.88 不一致。
        m = re.search(r"V(\d+)", os.path.basename(os.path.dirname(p)))
        return int(m.group(1)) if m else 0

    candidates.sort(key=_version, reverse=True)
    if preferred_version:
        candidates.sort(key=lambda p: preferred_version not in p)
    seen = set()
    for p in candidates:
        key = os.path.normcase(os.path.abspath(p))
        if key in seen:
            continue
        seen.add(key)
        if os.path.isfile(p):
            return p
    name = "JLink_x64.dll" if sys.platform == "win32" else "libjlinkarm.so/dylib"
    raise HssError("未找到 %s。请安装 SEGGER J-Link 软件包，或设 JLINK_DLL_PATH 指向动态库绝对路径。" % name)


class HssSession:
    """一次 DLL 直连 + HSS 采集会话。严格复现 R10 时序。

    生命周期：
        s = HssSession(device="S32K144", power_confirmed=True)
        s.start()                      # OpenEx -> TIF/Speed -> SetResetType -> Connect -> Sleep -> Go
        caps = s.capabilities()        # JLINK_HSS_GetCaps
        s.hss_start(blocks, period_us)
        samples = s.hss_read(max_samples)
        s.hss_stop()
        s.close()
    """

    def __init__(self, dll_path=None, device="S32K144", iface=1, speed_khz=4000,
                 settle_ms=1800, power_confirmed=False, reset_type=RESET_TYPE_NORMAL,
                 dll=None, now_fn=None, serial_number=None, attach=False):
        if not power_confirmed:
            raise HssError("拒绝启动：power_confirmed 必须为 True。"
                           "请先用 it6721-control 确认 output=true / link_lost=false，"
                           "或 jlink_hw_status 确认 VTref>1V。")
        self.device = device
        self.iface = int(iface)
        self.speed_khz = int(speed_khz)
        self.settle_ms = int(settle_ms)
        self.reset_type = int(reset_type)
        self.serial_number = serial_number
        self.attach = bool(attach)   # True=免复位附着到正在跑的固件（ForceAttachTarget=1）
        self._now = now_fn or time.time
        self.created_at = self._now()
        self.started_at = None
        self.closed_at = None
        self.state = "NEW"       # NEW -> READY -> HSS_RUNNING -> CLOSED
        self.phase_log = []
        self.dll_path = dll_path
        self._dll = dll
        self._blocks = ()
        self._timestamped = True
        self._bind_api()

    # ---------------- DLL 绑定 ----------------
    def _bind_api(self):
        if self._dll is not None:
            lib = self._dll
            is_mock = True
        else:
            self.dll_path = self.dll_path or find_jlink_dll()
            lib = ctypes.CDLL(self.dll_path)
            self._dll = lib
            is_mock = False
        self.lib = lib
        if is_mock:
            # Python 方法没有 argtypes 属性；mock 直接按名字调用即可。
            return
        # v0.2.3 真机纠错：全部改用 JLINKARM_* 前缀（pytrace/pylink 权威实现）。
        # Windows x64 下 cdecl/stdcall 调用约定统一，ctypes.CDLL 即可。
        # OpenEx 返回 char* 错误串（NULL=成功），绝不按 int 解读——这是 access violation 根因。
        lib.JLINKARM_OpenEx.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        lib.JLINKARM_OpenEx.restype = ctypes.c_char_p
        lib.JLINKARM_EMU_SelectByUSBSN.argtypes = [ctypes.c_uint32]
        lib.JLINKARM_EMU_SelectByUSBSN.restype = ctypes.c_int
        lib.JLINKARM_ExecCommand.argtypes = [ctypes.c_char_p, ctypes.c_void_p, ctypes.c_int]
        lib.JLINKARM_ExecCommand.restype = None
        lib.JLINKARM_Close.argtypes = []
        lib.JLINKARM_Close.restype = ctypes.c_int
        lib.JLINKARM_IsOpen.argtypes = []
        lib.JLINKARM_IsOpen.restype = ctypes.c_int
        lib.JLINKARM_TIF_Select.argtypes = [ctypes.c_int]
        lib.JLINKARM_TIF_Select.restype = ctypes.c_int
        lib.JLINKARM_SetSpeed.argtypes = [ctypes.c_int]
        lib.JLINKARM_SetSpeed.restype = ctypes.c_int
        lib.JLINKARM_SetResetType.argtypes = [ctypes.c_int]
        lib.JLINKARM_SetResetType.restype = ctypes.c_int
        lib.JLINKARM_Connect.argtypes = []
        lib.JLINKARM_Connect.restype = ctypes.c_int
        lib.JLINKARM_IsConnected.argtypes = []
        lib.JLINKARM_IsConnected.restype = ctypes.c_int
        lib.JLINKARM_Halt.argtypes = []
        lib.JLINKARM_Halt.restype = ctypes.c_int
        lib.JLINKARM_Go.argtypes = []
        lib.JLINKARM_Go.restype = ctypes.c_int
        lib.JLINKARM_IsHalted.argtypes = []
        lib.JLINKARM_IsHalted.restype = ctypes.c_int
        lib.JLINKARM_GetSN.argtypes = []
        lib.JLINKARM_GetSN.restype = ctypes.c_int
        lib.JLINKARM_GetHardwareVersion.argtypes = []
        lib.JLINKARM_GetHardwareVersion.restype = ctypes.c_int
        lib.JLINKARM_GetDLLVersion.argtypes = []
        lib.JLINKARM_GetDLLVersion.restype = ctypes.c_int
        lib.JLINK_HSS_GetCaps.argtypes = [ctypes.POINTER(ctypes.c_uint32)]
        lib.JLINK_HSS_GetCaps.restype = ctypes.c_int
        lib.JLINK_HSS_Start.argtypes = [ctypes.POINTER(HssMemBlockDesc),
                                        ctypes.c_int, ctypes.c_int, ctypes.c_int]
        lib.JLINK_HSS_Start.restype = ctypes.c_int
        lib.JLINK_HSS_Read.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
        lib.JLINK_HSS_Read.restype = ctypes.c_int
        lib.JLINK_HSS_Stop.argtypes = []
        lib.JLINK_HSS_Stop.restype = ctypes.c_int

    def _phase(self, name, detail=""):
        self.phase_log.append({"phase": name,
                               "ts_s": round(self._now() - self.created_at, 3),
                               "detail": detail})

    def _check(self, rc, what):
        if rc < 0:
            raise HssError("%s 失败，DLL 返回 %d" % (what, rc))
        return rc

    # ---------------- R10 时序 ----------------
    def _exec_command(self, command):
        """JLINKARM_ExecCommand：返回缓冲区里的错误串（空串=成功）。"""
        buf = ctypes.create_string_buffer(256)
        self.lib.JLINKARM_ExecCommand(command.encode("ascii") if isinstance(command, str)
                                      else command, buf, len(buf))
        return buf.value.decode("ascii", "replace").strip()

    def start(self):
        if self.state != "NEW":
            raise HssError("会话已 start（state=%s）" % self.state)

        # 0) 可选：按 SN 选择探针。
        # v0.2.4 更正：JLINKARM_EMU_SelectByUSBSN 真机实测挂死（timeout），
        # 改用 Commander 命令字符串 SelectProbe（kb.segger.com/J-Link_Commander §1.11）。
        # 注意：该命令须在 OpenEx 之后才可用；若构造时给了 SN，则在步骤 2 后发命令。
        self._phase("SELECT_SN_DEFERRED", "SN=%s（OpenEx 后用 ExecCommand SelectProbe）"
                    % self.serial_number)

        # 1) 打开探针：两回调 NULL；返回错误字符串指针，NULL=成功（v0.2.3 根因）
        err = self.lib.JLINKARM_OpenEx(None, None)
        if err:
            text = err.decode("ascii", "replace") if isinstance(err, bytes) else str(err)
            raise HssError("JLINKARM_OpenEx 失败：%s" % text)
        if not self.lib.JLINKARM_IsOpen():
            raise HssError("JLINKARM_OpenEx 返回成功但 IsOpen=false。")
        self.probe_sn = self.lib.JLINKARM_GetSN()
        self.probe_hw = self.lib.JLINKARM_GetHardwareVersion()
        self.dll_ver = self.lib.JLINKARM_GetDLLVersion()
        self._phase("OPEN", "SN=%d HW=%d DLL=%d" %
                    (self.probe_sn, self.probe_hw, self.dll_ver))

        # 2) 抑制原生弹窗（缺此在无头环境会挂死，真机两次 timeout 实证）
        for cmd in ("SetBatchMode = 1", "HideDeviceSelection = 1", "SuppressControlPanel"):
            e = self._exec_command(cmd)
            if e:
                self._phase("SUPPRESS", "%s -> %s" % (cmd, e))
        self._phase("SUPPRESS", "batch/dialog suppressed")

        # 3) 按 SN 选择（OpenEx 后命令才可用）。失败不致命：仅记录，回退通用连接。
        if self.serial_number is not None:
            e = self._exec_command("SelectProbe = %d" % int(self.serial_number))
            self._phase("SELECT_SN", "SN=%d err=%s" % (int(self.serial_number), e or "OK"))

        # 4) attach 模式：发 ForceAttachTarget=1（V8.10g+），跳过 halt 与 RAM 初始化。
        # 一手依据：kb.segger.com/NXP_S32K3xx "Attach mode active. Skipping halting core & work RAM init"
        # 严禁用于烧录/下载；仅用于附着到已在跑的固件采样。
        if self.attach:
            e = self._exec_command("ForceAttachTarget = 1")
            if e:
                raise HssError("ForceAttachTarget=1 失败：%s" % e)
            self._phase("FORCE_ATTACH", "ForceAttachTarget=1（免复位/免停机附着）")

        # 5) 设备名用 ExecCommand 设置，不是 OpenEx 参数
        e = self._exec_command("Device = %s" % self.device)
        if e:
            raise HssError("选择设备 %s 失败：%s" % (self.device, e))
        self._phase("DEVICE", self.device)

        # 6) 接口/速率/复位策略。SWD=1，JTAG=0（pytrace constants.py）
        self._check(self.lib.JLINKARM_TIF_Select(self.iface), "JLINKARM_TIF_Select")
        self._check(self.lib.JLINKARM_SetSpeed(self.speed_khz), "JLINKARM_SetSpeed")
        if self.attach:
            # attach 模式不调用 SetResetType（ForceAttach 已接管连接语义），避免任何复位意图。
            self._phase("RESET_TYPE", "ATTACH 模式：不设 reset_type，跳过复位/停机/RAM 初始化")
        else:
            self._check(self.lib.JLINKARM_SetResetType(self.reset_type), "JLINKARM_SetResetType")
            self._phase("RESET_TYPE", "iface=%d(1=SWD) speed=%dkHz reset_type=%d"
                        % (self.iface, self.speed_khz, self.reset_type))

        # 7) 连接。
        self._check(self.lib.JLINKARM_Connect(), "JLINKARM_Connect")
        if not self.lib.JLINKARM_IsConnected():
            raise HssError("JLINKARM_Connect 后未连接目标，请检查接线/供电/VTref。")
        self._phase("CONNECT", "halted=%s" % bool(self.lib.JLINKARM_IsHalted()))

        # 8) settle → Go。
        # v0.2.7 真机实测（2026-12-02）：attach=True 时 Connect 依然会复位目标，
        # 而旧代码只在 non-attach 分支 sleep，导致复位后立刻采样，读到的是尚未
        # 初始化的 .bss（s_foc 全 0），被误判成" HSS 读不到 RAM"。
        # 因此两条路径都必须等固件重新初始化完再 Go/采样。
        time.sleep(self.settle_ms / 1000.0)
        self._phase("SETTLE", "%d ms (attach=%s)" % (self.settle_ms, self.attach))
        self._check(self.lib.JLINKARM_Go(), "JLINKARM_Go")
        if self.lib.JLINKARM_IsHalted():
            raise HssError("Go 后 CPU 仍未运行，HSS 要求目标在跑。")
        self._phase("GO", "CPU running — 之后全程后台读，不再 halt")
        self.started_at = self._now()
        self.state = "READY"
        return self.status()

    def capabilities(self):
        caps = ctypes.c_uint32(0)
        rc = self._check(self.lib.JLINK_HSS_GetCaps(ctypes.byref(caps)),
                         "JLINK_HSS_GetCaps")
        return {"rc": rc, "caps": caps.value, "hss_supported": bool(caps.value)}

    def hss_start(self, blocks, period_us=1000, timestamps=True):
        """blocks: [(addr, num_bytes), ...]；period_us: 采样周期（微秒）。"""
        if self.state != "READY":
            raise HssError("请先 start() 进入 READY（当前 %s）" % self.state)
        blocks = [(int(a), int(n)) for a, n in (blocks or [])]
        if not blocks:
            raise HssError("HSS 至少需要 1 个内存块")
        desc = (HssMemBlockDesc * len(blocks))()
        for i, (addr, nbytes) in enumerate(blocks):
            desc[i].Addr = addr
            desc[i].NumBytes = nbytes
            desc[i].Flags = 0
        flags = HSS_FLAG_TIMESTAMP_US if timestamps else 0
        # v0.2.5 真机修复：argtypes[0]=POINTER(HssMemBlockDesc)，必须传首元素指针，
        # 不能传数组指针 byref(desc)（ctypes 报 Array_1 类型不匹配）。
        # 同时保存数组引用，防止 HSS 后台采样期间被 GC 回收导致 DLL 持有悬空指针。
        desc_ptr = ctypes.cast(desc, ctypes.POINTER(HssMemBlockDesc))
        rc = self._check(self.lib.JLINK_HSS_Start(desc_ptr, len(blocks),
                                                   int(period_us), flags),
                         "JLINK_HSS_Start")
        self._hss_desc = desc  # 保活：DLL 在 HSS_Stop 前持续引用
        self._blocks = tuple(blocks)
        self._timestamped = bool(timestamps)
        self.state = "HSS_RUNNING"
        self._phase("HSS_START", "blocks=%d period_us=%d flags=%d rc=%d"
                    % (len(blocks), period_us, flags, rc))
        return {"blocks": [{"addr": hex(a), "num_bytes": n} for a, n in blocks],
                "period_us": int(period_us), "timestamps": self._timestamped,
                "requested_rate_hz": round(1e6 / int(period_us), 1) if period_us > 0 else None}

    @property
    def sample_size(self):
        payload = sum(n for _, n in self._blocks)
        return payload + (4 if self._timestamped else 0)

    def hss_read(self, max_samples=256):
        """批量读取样本。返回 [{timestamp_us, blocks:[bytes,...]}, ...]。"""
        if self.state != "HSS_RUNNING":
            raise HssError("HSS 未运行（当前 %s）" % self.state)
        stride = self.sample_size
        if stride <= 0:
            return []
        buf = (ctypes.c_uint8 * (stride * int(max_samples)))()
        count = self._check(self.lib.JLINK_HSS_Read(buf, stride * int(max_samples)),
                            "JLINK_HSS_Read")
        blob = bytes(buf)
        out = []
        for i in range(count // stride):
            off = i * stride
            ts = None
            if self._timestamped:
                ts = struct.unpack_from("<I", blob, off)[0]
                off += 4
            parts = []
            for _, nbytes in self._blocks:
                parts.append(blob[off:off + nbytes])
                off += nbytes
            out.append({"timestamp_us": ts, "blocks": parts})
        return out

    def hss_stream(self, duration_s, poll_interval_s=0.01, max_samples=4096, time_fn=None):
        """连续读生成器（v0.2.4 用户硬性要求）：持续 HSS_Read 直到 deadline，不丢帧。

        用法（CPU 全程运行，不重连、不复位）：
            for frame in s.hss_stream(duration_s=1.0):
                ...  # frame = {timestamp_us, blocks:[bytes,...]}
        注意：HSS 缓冲区满会丢最旧的样本；poll_interval 应远小于 缓冲区/采样率。
        """
        if self.state != "HSS_RUNNING":
            raise HssError("HSS 未运行（当前 %s），请先 hss_start" % self.state)
        clock = time_fn or time.monotonic
        deadline = clock() + float(duration_s)
        while clock() < deadline:
            batch = self.hss_read(max_samples=max_samples)
            if batch:
                for frame in batch:
                    yield frame
            else:
                time.sleep(float(poll_interval_s))

    def hss_stop(self):
        if self.state == "HSS_RUNNING":
            try:
                self.lib.JLINK_HSS_Stop()
            except Exception:
                pass
            self.state = "READY"
            self._phase("HSS_STOP", "")

    def close(self):
        self.hss_stop()
        if self.state != "CLOSED":
            try:
                if self.state != "NEW":
                    self.lib.JLINKARM_Close()
            except Exception:
                pass
            self.state = "CLOSED"
            self.closed_at = self._now()
            self._phase("CLOSE", "")

    def status(self):
        return {
            "state": self.state,
            "device": self.device,
            "dll": self.dll_path or "MOCK",
            "reset_type": self.reset_type,
            "attach": self.attach,
            "probe": {"sn": getattr(self, "probe_sn", None),
                      "hw": getattr(self, "probe_hw", None),
                      "dll_ver": getattr(self, "dll_ver", None)},
            "elapsed_s": round(((self.closed_at or self._now()) - self.created_at), 3),
            "phases": list(self.phase_log),
            "hss_blocks": [{"addr": hex(a), "num_bytes": n} for a, n in self._blocks],
            "sample_size": self.sample_size if self._blocks else 0,
            "iron_rule": "DLL 直连独占探针；connect 时 NORMAL 复位一次 → g → 全程后台读，"
                         "不再 connect/halt，且永不调用 JLINK_Reset（R10）",
        }


class MockDLL:
    """无硬件自测用：假装所有 DLL 调用成功，HSS_Read 返回可预期的合成样本。

    _hss_payload: 每次 Read 返回的原始字节串（含可选 4 字节时间戳 + 各块数据）。
    """

    def __init__(self, hss_payload=b"", connected=True, halted_after_go=False):
        self._payload = hss_payload
        self._connected = connected
        self._halted_after_go = halted_after_go
        self.calls = []

    def _rec(self, name, *args):
        self.calls.append((name, args))
        return 0

    def JLINKARM_EMU_SelectByUSBSN(self, *a): return self._rec("SelectByUSBSN", *a)
    def JLINKARM_OpenEx(self, *a): return self._rec("OpenEx", *a) or None
    def JLINKARM_IsOpen(self, *a): return 1
    def JLINKARM_ExecCommand(self, cmd, buf, size):
        self._rec("ExecCommand", cmd)
        ctypes.memset(buf, 0, size)  # 空错误串 = 成功
    def JLINKARM_GetSN(self, *a): return 507004016
    def JLINKARM_GetHardwareVersion(self, *a): return 70000
    def JLINKARM_GetDLLVersion(self, *a): return 98800
    def JLINKARM_Close(self, *a): return self._rec("Close", *a)
    def JLINKARM_TIF_Select(self, *a): return self._rec("TIF_Select", *a)
    def JLINKARM_SetSpeed(self, *a): return self._rec("SetSpeed", *a)
    def JLINKARM_SetResetType(self, *a): return self._rec("SetResetType", *a)
    def JLINKARM_Connect(self, *a): return self._rec("Connect", *a)
    def JLINKARM_IsConnected(self, *a): return 1 if self._connected else 0
    def JLINKARM_Halt(self, *a): return self._rec("Halt", *a)
    def JLINKARM_Reset(self, *a): return self._rec("Reset", *a)  # 仅用于自测断言：HSS 永不调用
    def JLINKARM_Go(self, *a): return self._rec("Go", *a)
    def JLINKARM_IsHalted(self, *a): return 1 if self._halted_after_go else 0
    def JLINK_HSS_GetCaps(self, p):
        # ctypes.byref -> CArgObject._obj；pointer -> .contents。
        # 不能写 `a or b`：c_uint32(0) 布尔为 False，会错误回退到 p 本身。
        if hasattr(p, "_obj"):
            p._obj.value = 1        # byref 的 ._obj 是 c_uint32 标量
        elif hasattr(p, "contents"):
            p.contents.value = 1    # pointer 的 .contents 同理
        else:
            p.value = 1
        return self._rec("HSS_GetCaps")
    def JLINK_HSS_Start(self, *a): return self._rec("HSS_Start", *a)
    def JLINK_HSS_Stop(self, *a): return self._rec("HSS_Stop", *a)
    def JLINK_HSS_Read(self, buf, size):
        self._rec("HSS_Read", size)
        data = self._payload[:size]
        ctypes.memmove(buf, data, len(data))
        return len(data)