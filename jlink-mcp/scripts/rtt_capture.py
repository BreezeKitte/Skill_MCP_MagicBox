#!/usr/bin/env python3
# Copyright (c) 2026 BreezeKitte
# SPDX-License-Identifier: MIT
"""Real RTT capture over the J-Link DLL (no interactive JLinkRTTLogger).

Why this exists
---------------
JLinkRTTLogger.exe is interactive and its stdin piping is fragile (parameter
prompts are not consumed reliably, and auto-detection of the RTT control block
can hang at "Searching for RTT Control Block..."). This module drives the SAME
J-Link DLL directly via ctypes.

Connection sequence is copied verbatim from the already-proven HSS backend
(live_monitor/hss.py v0.2.3+, real-device tested) because naive JLINK_Open /
JLINK_ExecCommand calls cause access violations on Windows x64:
    JLINKARM_OpenEx(NULL, NULL) -> c_char_p error string (NULL = success)
    -> ExecCommand(SetBatchMode / HideDeviceSelection / SuppressControlPanel)
    -> ExecCommand("Device = <name>") -> TIF_Select(1=SWD) -> SetSpeed
    -> SetResetType -> Connect
Then RTT:
    ExecCommand("SetRTTAddr 0x...")        # UM08001 5.12.1.56, skip auto scan
    JLINK_RTTERMINAL_Control(0=START, NULL)
    JLINK_RTTERMINAL_Read(channel, buf, n) # loop -> raw bytes
    JLINK_RTTERMINAL_Control(1=STOP, NULL) -> JLINKARM_Close

API signatures: HSS backend (real-tested) for JLINKARM_*; SEGGER J-Link RTT
terminal API (cross-checked with Debian bluez monitor/jlink.c dlsym) for
JLINK_RTTERMINAL_Control/Read.

Self-contained: stdlib only + system J-Link DLL; no vendored dependency.
CLI:
    python rtt_capture.py --device S32K144 --addr 0x20000100 --channel 0 \
        --seconds 8 --out <path.bin> [--json <path.json>]
"""
import argparse
import ctypes
import glob
import json
import os
import re
import sys
import time

RTT_CTRL_START = 0   # JLINK_RTTERMINAL_Control command: START
RTT_CTRL_STOP = 1    # ... STOP


def find_jlink_dll(preferred_version=None):
    """Locate J-Link DLL portably (env override > common install dirs, newest first)."""
    candidates = []
    env = os.environ.get("JLINK_DLL_PATH")
    if env:
        candidates.append(env)
    if sys.platform == "win32":
        bases = ["C:/Program Files/SEGGER", "C:/Program Files (x86)/SEGGER"]
        pf = os.environ.get("ProgramFiles")
        if pf and pf.replace("\\", "/") not in bases:
            bases.append(pf.replace("\\", "/"))
        for base in bases:
            candidates += glob.glob(os.path.join(base, "JLink_*", "JLink_x64.dll"))
            candidates += glob.glob(os.path.join(base, "JLink_*", "JLink.dll"))
    elif sys.platform == "darwin":
        candidates += glob.glob("/Applications/SEGGER/JLink*/libjlinkarm.dylib")
    else:
        candidates += glob.glob("/opt/SEGGER/JLink*/libjlinkarm.so")

    def _version(p):
        m = re.search(r"V(\d+)", os.path.basename(os.path.dirname(p)))
        return int(m.group(1)) if m else 0

    candidates.sort(key=_version, reverse=True)
    if preferred_version:
        candidates.sort(key=lambda p: preferred_version not in p)
    seen = set()
    for p in candidates:
        key = os.path.normcase(os.path.abspath(p))
        if key in seen or not os.path.isfile(p):
            continue
        seen.add(key)
        return p
    return None


def _bind(dll):
    """Bind ctypes signatures. JLINKARM_* from proven HSS backend; RTT_* from SEGGER API."""
    f = {}
    # --- connection (JLINKARM_* prefix, real-device proven in hss.py) ---
    f["open"] = dll.JLINKARM_OpenEx
    f["open"].argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    f["open"].restype = ctypes.c_char_p          # NULL = success
    f["is_open"] = dll.JLINKARM_IsOpen
    f["is_open"].restype = ctypes.c_int
    f["close"] = dll.JLINKARM_Close
    f["close"].restype = ctypes.c_int
    f["exec"] = dll.JLINKARM_ExecCommand
    f["exec"].argtypes = [ctypes.c_char_p, ctypes.c_void_p, ctypes.c_int]
    f["exec"].restype = None                      # error string written into buf
    f["tif"] = dll.JLINKARM_TIF_Select
    f["tif"].argtypes = [ctypes.c_int]
    f["tif"].restype = ctypes.c_int
    f["speed"] = dll.JLINKARM_SetSpeed
    f["speed"].argtypes = [ctypes.c_int]
    f["speed"].restype = ctypes.c_int
    f["reset"] = dll.JLINKARM_SetResetType
    f["reset"].argtypes = [ctypes.c_int]
    f["reset"].restype = ctypes.c_int
    f["connect"] = dll.JLINKARM_Connect
    f["connect"].restype = ctypes.c_int
    f["is_conn"] = dll.JLINKARM_IsConnected
    f["is_conn"].restype = ctypes.c_int
    f["is_halted"] = dll.JLINKARM_IsHalted
    f["is_halted"].restype = ctypes.c_int
    f["go"] = dll.JLINKARM_Go
    f["go"].restype = ctypes.c_int
    # --- RTT terminal API (JLINK_ prefix) ---
    f["rtt_ctrl"] = dll.JLINK_RTTERMINAL_Control
    f["rtt_ctrl"].argtypes = [ctypes.c_int, ctypes.c_void_p]
    f["rtt_ctrl"].restype = ctypes.c_int
    f["rtt_read"] = dll.JLINK_RTTERMINAL_Read
    f["rtt_read"].argtypes = [ctypes.c_int, ctypes.c_void_p, ctypes.c_int]
    f["rtt_read"].restype = ctypes.c_int
    return f


def _exec(f, command):
    """JLINKARM_ExecCommand -> error string (empty = success)."""
    buf = ctypes.create_string_buffer(256)
    f["exec"](command.encode("ascii") if isinstance(command, str) else command,
              buf, len(buf))
    return buf.value.decode("ascii", "replace").strip()


def _check(rc, what):
    if rc < 0:
        raise RuntimeError("%s failed, DLL returned %d" % (what, rc))
    return rc


def capture_frames(device="S32K144", addr=None, channel=0, seconds=5.0,
                   speed=4000, serial_no=0, out=None, json_out=None,
                   buf_size=4096, settle=0.3, poll_s=0.002, reset_type=0):
    """Connect to probe, start RTT, read `channel` for `seconds`, write raw bytes.

    The J-Link DLL owns the probe for the whole call: close Commander/HSS
    sessions before calling (the MCP wrapper enforces this via _probe_guard).
    """
    dll_path = find_jlink_dll()
    if not dll_path:
        raise RuntimeError("J-Link DLL not found; set JLINK_DLL_PATH")
    dll = ctypes.CDLL(dll_path)
    f = _bind(dll)

    events = []
    def phase(name, detail=""):
        events.append({"phase": name, "detail": detail})

    # --- connection: exact proven sequence from hss.py ---
    err = f["open"](None, None)
    if err:
        raise RuntimeError("JLINKARM_OpenEx failed: %s" %
                           (err.decode("ascii", "replace") if isinstance(err, bytes) else err))
    try:
        if not f["is_open"]():
            raise RuntimeError("OpenEx returned OK but IsOpen=false")
        phase("OPEN")
        for cmd in ("SetBatchMode = 1", "HideDeviceSelection = 1", "SuppressControlPanel"):
            e = _exec(f, cmd)
            if e:
                phase("SUPPRESS", "%s -> %s" % (cmd, e))
        if serial_no:
            e = _exec(f, "SelectProbe = %d" % int(serial_no))
            phase("SELECT_SN", "SN=%d err=%s" % (int(serial_no), e or "OK"))
        e = _exec(f, "Device = %s" % device)
        if e:
            raise RuntimeError("select device %s failed: %s" % (device, e))
        phase("DEVICE", device)
        _check(f["tif"](1), "TIF_Select(SWD)")     # 1 = SWD
        _check(f["speed"](int(speed)), "SetSpeed")
        _check(f["reset"](int(reset_type)), "SetResetType")  # 0=NORMAL(SYSRESETREQ)
        _check(f["connect"](), "Connect")
        if not f["is_conn"]():
            raise RuntimeError("Connect did not establish target (check power/VTref)")
        phase("CONNECT", "halted=%s" % bool(f["is_halted"]()))

        # R10: settle after reset, then run the firmware before reading RTT.
        time.sleep(settle)
        _check(f["go"](), "Go")
        time.sleep(0.2)
        phase("GO", "firmware running")

        # Pin RTT control block so the auto-detect RAM scan (which hangs) is skipped.
        if addr is not None:
            a = int(addr, 0) if isinstance(addr, str) else int(addr)
            e = _exec(f, "SetRTTAddr 0x%08X" % a)
            phase("SET_RTT_ADDR", "0x%08X err=%s" % (a, e or "OK"))

        rc = f["rtt_ctrl"](RTT_CTRL_START, None)
        phase("RTT_START", "rc=%d" % rc)
        if rc != 0:
            raise RuntimeError("RTTERMINAL_Control(START) failed: %d" % rc)

        buf = ctypes.create_string_buffer(buf_size)
        chunks = []
        total = 0
        t0 = time.time()
        fh = open(out, "wb") if out else None
        try:
            while (time.time() - t0) < seconds:
                n = f["rtt_read"](int(channel), buf, buf_size)
                if n > 0:
                    data = buf.raw[:n]
                    if fh:
                        fh.write(data)
                    chunks.append({"t_s": round(time.time() - t0, 6), "n": n})
                    total += n
                else:
                    time.sleep(poll_s)
        finally:
            if fh:
                fh.close()
        f["rtt_ctrl"](RTT_CTRL_STOP, None)
        phase("RTT_STOP", "total=%d bytes in %.2fs" % (total, time.time() - t0))

        result = {
            "ok": True, "dll": dll_path, "device": device, "channel": channel,
            "addr": addr, "seconds": seconds, "total_bytes": total,
            "read_chunks": len(chunks), "out": out,
            "throughput_Bps": round(total / seconds, 1) if seconds else 0,
            "events": events,
        }
        if json_out:
            with open(json_out, "w", encoding="utf-8") as jf:
                json.dump({"summary": result, "chunks": chunks}, jf, indent=2)
        return result
    finally:
        f["close"]()


def main(argv=None):
    ap = argparse.ArgumentParser(description="Real RTT capture via J-Link DLL (no interactive logger)")
    ap.add_argument("--device", default="S32K144")
    ap.add_argument("--addr", default=None, help="RTT control block address, e.g. 0x20000100")
    ap.add_argument("--channel", type=int, default=0)
    ap.add_argument("--seconds", type=float, default=5.0)
    ap.add_argument("--speed", type=int, default=4000)
    ap.add_argument("--serial", type=int, default=0)
    ap.add_argument("--out", default=None, help="raw binary output path")
    ap.add_argument("--json", dest="json_out", default=None)
    ap.add_argument("--no-reset", action="store_true", help="skip reset (attach to running target)")
    a = ap.parse_args(argv)
    try:
        r = capture_frames(device=a.device, addr=a.addr, channel=a.channel,
                           seconds=a.seconds, speed=a.speed, serial_no=a.serial,
                           out=a.out, json_out=a.json_out,
                           reset_type=0 if not a.no_reset else 7)
        print(json.dumps(r, ensure_ascii=False, indent=2))
        return 0
    except Exception as exc:  # noqa: BLE001
        print(json.dumps({"ok": False, "error": str(exc), "type": type(exc).__name__},
                         ensure_ascii=False, indent=2))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
