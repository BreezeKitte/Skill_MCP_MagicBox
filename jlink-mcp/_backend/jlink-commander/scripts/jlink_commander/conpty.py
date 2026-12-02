#!/usr/bin/env python3
# Copyright (c) 2026 BreezeKitte
# SPDX-License-Identifier: MIT

"""纯 ctypes 的 Windows ConPTY 封装 —— 零第三方依赖。

======================================================================
为什么不用 pywinpty
======================================================================
本 skill 要能直接分享给别人用（换台电脑、换个 Python，即插即用），
所以不能把 pywinpty（C 扩展，需要匹配版本/架构的 .pyd + 编译期依赖）
当成硬依赖。ConPTY 是 Windows 10 1809 起内置的公开 API：

    CreatePseudoConsole / ResizePseudoConsole / ClosePseudoConsole

直接用 ctypes 调这三个函数即可拿到"真假终端"，让控制台程序
（JLink.exe）不进入全缓冲模式。功能等价于 pywinpty，但不需要安装
任何东西；pywinpty 仅作为可选回退保留（见 session.py）。

======================================================================
为什么必须要伪终端
======================================================================
JLink.exe 是控制台程序。stdout 被重定向到 pipe 时 CRT 判定"非终端"，
转为全缓冲：实测 subprocess.Popen(stdout=PIPE) 下 banner 长度恒为 0，
一个字节都拿不到，直到进程退出才 flush —— 无法做交互式会话。

======================================================================
最小用法
======================================================================
    t = ConPty([r"C:\\Program Files\\SEGGER\\JLink_V988\\JLink.exe"], cwd="C:/temp")
    t.read(4096)          # 阻塞读，返回 str（已按 UTF-8 容错解码）
    t.write("device S32K144\\r\\n")
    t.is_alive()
    t.terminate(force=True)

平台/版本门槛：Windows 10 1809 (build 17763) 及以上。
低于此版本 CreatePseudoConsole 不存在 → ConPtyUnavailable，由调用方回退。
"""

import ctypes
import os
import time
from ctypes import wintypes

# ---- Win32 常量 ----
PROC_THREAD_ATTRIBUTE_PSEUDOCONSOLE = 0x00020016
EXTENDED_STARTUPINFO_PRESENT = 0x00080000
CREATE_UNICODE_ENVIRONMENT = 0x00000400
STILL_ACTIVE = 259

_k32 = ctypes.WinDLL("kernel32", use_last_error=True)


class ConPtyUnavailable(RuntimeError):
    """当前系统不提供 ConPTY（Windows 10 1809 以下，或非 Windows）。"""


# ---- 结构体 ----
class COORD(ctypes.Structure):
    _fields_ = [("X", wintypes.SHORT), ("Y", wintypes.SHORT)]


class SECURITY_ATTRIBUTES(ctypes.Structure):
    _fields_ = [("nLength", wintypes.DWORD),
                ("lpSecurityDescriptor", ctypes.c_void_p),
                ("bInheritHandle", wintypes.BOOL)]


class STARTUPINFOW(ctypes.Structure):
    _fields_ = [
        ("cb", wintypes.DWORD),
        ("lpReserved", wintypes.LPWSTR),
        ("lpDesktop", wintypes.LPWSTR),
        ("lpTitle", wintypes.LPWSTR),
        ("dwX", wintypes.DWORD), ("dwY", wintypes.DWORD),
        ("dwXSize", wintypes.DWORD), ("dwYSize", wintypes.DWORD),
        ("dwXCountChars", wintypes.DWORD), ("dwYCountChars", wintypes.DWORD),
        ("dwFillAttribute", wintypes.DWORD), ("dwFlags", wintypes.DWORD),
        ("wShowWindow", wintypes.WORD), ("cbReserved2", wintypes.WORD),
        ("lpReserved2", ctypes.POINTER(ctypes.c_byte)),
        ("hStdInput", wintypes.HANDLE),
        ("hStdOutput", wintypes.HANDLE),
        ("hStdError", wintypes.HANDLE),
    ]


class STARTUPINFOEXW(ctypes.Structure):
    _fields_ = [("StartupInfo", STARTUPINFOW),
                ("lpAttributeList", ctypes.c_void_p)]


class PROCESS_INFORMATION(ctypes.Structure):
    _fields_ = [("hProcess", wintypes.HANDLE),
                ("hThread", wintypes.HANDLE),
                ("dwProcessId", wintypes.DWORD),
                ("dwThreadId", wintypes.DWORD)]


# ---- 函数原型 ----
_k32.CreatePipe.argtypes = [ctypes.POINTER(wintypes.HANDLE),
                            ctypes.POINTER(wintypes.HANDLE),
                            ctypes.POINTER(SECURITY_ATTRIBUTES), wintypes.DWORD]
_k32.CreatePipe.restype = wintypes.BOOL

_k32.CloseHandle.argtypes = [wintypes.HANDLE]
_k32.CloseHandle.restype = wintypes.BOOL

_k32.ReadFile.argtypes = [wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD,
                          ctypes.POINTER(wintypes.DWORD), ctypes.c_void_p]
_k32.ReadFile.restype = wintypes.BOOL

_k32.WriteFile.argtypes = [wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD,
                           ctypes.POINTER(wintypes.DWORD), ctypes.c_void_p]
_k32.WriteFile.restype = wintypes.BOOL

_k32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
_k32.GetExitCodeProcess.restype = wintypes.BOOL

_k32.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
_k32.TerminateProcess.restype = wintypes.BOOL

_k32.CreateProcessW.argtypes = [
    wintypes.LPCWSTR, wintypes.LPWSTR, ctypes.c_void_p, ctypes.c_void_p,
    wintypes.BOOL, wintypes.DWORD, ctypes.c_void_p, wintypes.LPCWSTR,
    ctypes.POINTER(STARTUPINFOEXW), ctypes.POINTER(PROCESS_INFORMATION)]
_k32.CreateProcessW.restype = wintypes.BOOL

_k32.InitializeProcThreadAttributeList.argtypes = [
    ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD, ctypes.POINTER(ctypes.c_size_t)]
_k32.InitializeProcThreadAttributeList.restype = wintypes.BOOL

_k32.UpdateProcThreadAttribute.argtypes = [
    ctypes.c_void_p, wintypes.DWORD, ctypes.c_size_t, ctypes.c_void_p,
    ctypes.c_size_t, ctypes.c_void_p, ctypes.c_void_p]
_k32.UpdateProcThreadAttribute.restype = wintypes.BOOL

_k32.DeleteProcThreadAttributeList.argtypes = [ctypes.c_void_p]
_k32.DeleteProcThreadAttributeList.restype = None

_k32.LocalFree.argtypes = [wintypes.HLOCAL]
_k32.LocalFree.restype = wintypes.HLOCAL

# CreatePseudoConsole 系列只在 Win10 1809+ 导出，动态取，缺失即不可用
_CreatePseudoConsole = getattr(_k32, "CreatePseudoConsole", None)
_ResizePseudoConsole = getattr(_k32, "ResizePseudoConsole", None)
_ClosePseudoConsole = getattr(_k32, "ClosePseudoConsole", None)
if _CreatePseudoConsole is not None:
    _CreatePseudoConsole.argtypes = [COORD, wintypes.HANDLE, wintypes.HANDLE,
                                     wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE)]
    _CreatePseudoConsole.restype = ctypes.c_long      # HRESULT
    _ResizePseudoConsole.argtypes = [wintypes.HANDLE, COORD]
    _ResizePseudoConsole.restype = ctypes.c_long
    _ClosePseudoConsole.argtypes = [wintypes.HANDLE]
    _ClosePseudoConsole.restype = None


def available():
    """当前环境是否支持 ConPTY。"""
    return (os.name == "nt" and _CreatePseudoConsole is not None
            and _ClosePseudoConsole is not None)


def _raise_last(what):
    err = ctypes.get_last_error()
    raise OSError(err, "%s failed (WinError %d)" % (what, err))


def _quote(arg):
    if not arg:
        return '""'
    if " " in arg or "\t" in arg:
        return '"%s"' % arg.replace('"', '\\"')
    return arg


class ConPty:
    """一个 ConPTY 托管的子进程。接口刻意与 pywinpty.PtyProcess 对齐。"""

    def __init__(self, argv, cwd=None, cols=240, rows=80, env=None):
        if not available():
            raise ConPtyUnavailable(
                "本机不提供 ConPTY（CreatePseudoConsole 未导出）。"
                "需要 Windows 10 1809+；或安装 pywinpty 作为回退。")
        self._closed = False
        self._hpc = wintypes.HANDLE()
        self._h_in_write = wintypes.HANDLE()
        self._h_out_read = wintypes.HANDLE()
        self._pi = PROCESS_INFORMATION()
        self._attr_list = None

        sa = SECURITY_ATTRIBUTES()
        sa.nLength = ctypes.sizeof(SECURITY_ATTRIBUTES)
        sa.lpSecurityDescriptor = None
        sa.bInheritHandle = True

        # 我们写 → ConPTY 读
        h_in_read = wintypes.HANDLE()
        if not _k32.CreatePipe(ctypes.byref(h_in_read), ctypes.byref(self._h_in_write),
                               ctypes.byref(sa), 0):
            _raise_last("CreatePipe(in)")
        # ConPTY 写 → 我们读
        h_out_write = wintypes.HANDLE()
        if not _k32.CreatePipe(ctypes.byref(self._h_out_read), ctypes.byref(h_out_write),
                               ctypes.byref(sa), 0):
            _k32.CloseHandle(h_in_read)
            _k32.CloseHandle(self._h_in_write)
            _raise_last("CreatePipe(out)")

        size = COORD(int(cols), int(rows))
        hr = _CreatePseudoConsole(size, h_in_read, h_out_write, 0,
                                  ctypes.byref(self._hpc))
        if hr != 0:  # S_OK
            for h in (h_in_read, h_out_write, self._h_in_write, self._h_out_read):
                _k32.CloseHandle(h)
            raise OSError("CreatePseudoConsole failed: HRESULT=0x%08X" % (hr & 0xFFFFFFFF))

        # ⚠ 关键：h_in_read / h_out_write 是 ConPTY 自己的两端，
        # MSDN 要求它们在 pseudoconsole 生命周期内**保持打开**，等
        # ClosePseudoConsole() 之后再关。曾因在 CreateProcess 之前就关闭，
        # 导致子进程能跑（cmd /c echo 写文件成功、exit=0）但输出全丢失、
        # 交互程序（JLink.exe）读 stdin 立即 EOF 退出。2026-11-16 实机定位。
        self._h_in_read = h_in_read
        self._h_out_write = h_out_write

        # ---- STARTUPINFOEX + 属性列表 ----
        si_ex = STARTUPINFOEXW()
        si_ex.StartupInfo.cb = ctypes.sizeof(STARTUPINFOEXW)

        needed = ctypes.c_size_t(0)
        _k32.InitializeProcThreadAttributeList(None, 1, 0, ctypes.byref(needed))
        self._attr_list = ctypes.create_string_buffer(needed.value)
        if not _k32.InitializeProcThreadAttributeList(
                ctypes.cast(self._attr_list, ctypes.c_void_p), 1, 0,
                ctypes.byref(needed)):
            self._cleanup_after_fail()
            _raise_last("InitializeProcThreadAttributeList")

        hpc_val = wintypes.HANDLE(self._hpc.value)
        if not _k32.UpdateProcThreadAttribute(
                ctypes.cast(self._attr_list, ctypes.c_void_p), 0,
                PROC_THREAD_ATTRIBUTE_PSEUDOCONSOLE,
                ctypes.byref(hpc_val), ctypes.sizeof(hpc_val), None, None):
            self._cleanup_after_fail()
            _raise_last("UpdateProcThreadAttribute")

        si_ex.lpAttributeList = ctypes.cast(self._attr_list, ctypes.c_void_p)

        cmdline = ctypes.create_unicode_buffer(
            " ".join(_quote(a) for a in argv))
        cwd_w = cwd if cwd else None
        flags = EXTENDED_STARTUPINFO_PRESENT
        env_block = None
        if env is not None:
            flags |= CREATE_UNICODE_ENVIRONMENT
            env_block = ctypes.create_unicode_buffer(
                "".join("%s=%s\0" % (k, v) for k, v in env.items()) + "\0")

        if not _k32.CreateProcessW(
                None, cmdline, None, None, True, flags,
                ctypes.cast(env_block, ctypes.c_void_p) if env_block else None,
                cwd_w, ctypes.byref(si_ex), ctypes.byref(self._pi)):
            self._cleanup_after_fail()
            _raise_last("CreateProcessW")

        _k32.CloseHandle(self._pi.hThread)
        self._pi.hThread = wintypes.HANDLE()

    # ---------------- 内部 ----------------
    def _cleanup_after_fail(self):
        try:
            if self._attr_list is not None:
                _k32.DeleteProcThreadAttributeList(
                    ctypes.cast(self._attr_list, ctypes.c_void_p))
                self._attr_list = None
        except Exception:
            pass
        try:
            if self._hpc and self._hpc.value:
                _ClosePseudoConsole(self._hpc)
                self._hpc = wintypes.HANDLE()
        except Exception:
            pass
        for attr in ("_h_in_read", "_h_out_write", "_h_in_write", "_h_out_read"):
            h = getattr(self, attr, None)
            if h is not None and h.value:
                try:
                    _k32.CloseHandle(h)
                except Exception:
                    pass
                setattr(self, attr, wintypes.HANDLE())

    # ---------------- 公开接口 ----------------
    def write(self, s):
        if isinstance(s, str):
            data = s.encode("utf-8")
        else:
            data = s
        written = wintypes.DWORD(0)
        buf = ctypes.create_string_buffer(data, len(data))
        if not _k32.WriteFile(self._h_in_write, buf, len(data),
                              ctypes.byref(written), None):
            _raise_last("WriteFile")
        return written.value

    def read(self, size=4096):
        """阻塞读到至少 1 字节，返回 str（解码失败用替换符）。"""
        buf = ctypes.create_string_buffer(int(size))
        nread = wintypes.DWORD(0)
        ok = _k32.ReadFile(self._h_out_read, buf, int(size),
                           ctypes.byref(nread), None)
        if not ok or nread.value == 0:
            return ""
        return bytes(buf.raw[:nread.value]).decode("utf-8", "replace")

    def is_alive(self):
        if self._closed:
            return False
        # 注意：PROCESS_INFORMATION.hProcess 在 ctypes 结构体里被解析成 int，
        # 不是 wintypes.HANDLE 实例，不能取 .value（曾因此 AttributeError）。
        h = self._pi.hProcess
        if not h:
            return False
        code = wintypes.DWORD(0)
        if not _k32.GetExitCodeProcess(h, ctypes.byref(code)):
            return False
        return code.value == STILL_ACTIVE

    def exitstatus(self):
        code = wintypes.DWORD(0)
        if _k32.GetExitCodeProcess(self._pi.hProcess, ctypes.byref(code)):
            return code.value
        return None

    def pid(self):
        return self._pi.dwProcessId

    def resize(self, cols, rows):
        try:
            _ResizePseudoConsole(self._hpc, COORD(int(cols), int(rows)))
        except Exception:
            pass

    def terminate(self, force=True):
        try:
            if self.is_alive():
                _k32.TerminateProcess(self._pi.hProcess, 1)
                for _ in range(50):          # 最多等 0.5s
                    if not self.is_alive():
                        break
                    time.sleep(0.01)
        except Exception:
            pass
        self.close()

    def close(self):
        if self._closed:
            return
        self._closed = True
        try:
            if self._pi.hProcess:
                _k32.CloseHandle(self._pi.hProcess)
        except Exception:
            pass
        try:
            if self._attr_list is not None:
                _k32.DeleteProcThreadAttributeList(
                    ctypes.cast(self._attr_list, ctypes.c_void_p))
                self._attr_list = None
        except Exception:
            pass
        # 顺序：先关 pseudoconsole，再关它的两端管道（MSDN 要求）
        try:
            if self._hpc and self._hpc.value:
                _ClosePseudoConsole(self._hpc)
                self._hpc = wintypes.HANDLE()
        except Exception:
            pass
        for attr in ("_h_in_read", "_h_out_write", "_h_in_write", "_h_out_read"):
            h = getattr(self, attr, None)
            if h is None:
                continue
            try:
                if h.value:
                    _k32.CloseHandle(h)
            except Exception:
                pass
            setattr(self, attr, wintypes.HANDLE())
