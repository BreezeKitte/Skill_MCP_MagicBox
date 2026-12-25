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

# SWD clock profiles measured on J-Link Ultra V7 + S32K144 (2026-12-26, R15):
#   speed_khz : throughput B/s (fast poll) / valid320 decode ratio
#   1000:  72.5K / 0.0%   (host read slower than up-buffer -> total loss)
#   2000: 143.9K / 32.2%
#   4000: 283.3K / 66.4%
#   8000: 557.1K / 82.4%
#  12000: 825.5K / 88.9%
#  16000: 1076.6K / 88.1%
#  20000: 1385.3K / 94.8%  <-- optimum: decode ratio peak, near-zero spurious anchors
#  30000: 1398.4K / 9.5%   (hard knee: throughput flat, decode collapses)
#  50000: Connect failed (-1)
# Root cause of tearing: RTT up-buffer overwrite when host read rate < firmware
# production rate. Raising SWD clock past production rate removes the tearing.
SWD_SPEED_PROFILES = [
    {"speed_khz": 1000, "throughput_Bps": 72485, "decode_pct": 0.0},
    {"speed_khz": 2000, "throughput_Bps": 143947, "decode_pct": 32.2},
    {"speed_khz": 4000, "throughput_Bps": 283322, "decode_pct": 66.4},
    {"speed_khz": 8000, "throughput_Bps": 557129, "decode_pct": 82.4},
    {"speed_khz": 12000, "throughput_Bps": 825501, "decode_pct": 88.9},
    {"speed_khz": 16000, "throughput_Bps": 1076582, "decode_pct": 88.1},
    {"speed_khz": 20000, "throughput_Bps": 1385327, "decode_pct": 94.8},
    {"speed_khz": 30000, "throughput_Bps": 1398417, "decode_pct": 9.5},
]
SWD_SPEED_DEFAULT = 20000      # measured optimum (highest decode ratio)
SWD_SPEED_STABLE_MAX = 20000   # 30000 collapses, 50000 fails connect


def find_jlink_dll(preferred_version=None):
    """Locate J-Link DLL portably (env override > ProgramFiles-derived dirs, newest first)."""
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
                   speed=SWD_SPEED_DEFAULT, serial_no=0, out=None, json_out=None,
                   buf_size=65536, settle=1.8, poll_s=0.002, reset_type=0,
                   fast=True):
    """Connect to probe, start RTT, read `channel` for `seconds`, write raw bytes.

    R10 sequence: connect resets+halts at reset vector -> SetRTTAddr while halted
    -> settle (power/pre-driver stable) -> Go -> RTT START immediately (no sleep)
    -> tight poll -> STOP. Never connect/halt after Go.

    fast=True (default): zero per-call Python logging, tight poll + direct write.
    This is the key anti-tearing measure: host read rate must exceed firmware
    up-buffer production rate, otherwise ring overwrite corrupts frame boundaries
    (measured 2026-12-26: 20MHz + fast -> 94.8% decode vs 12MHz -> 88.9%).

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

        # Pin RTT control block while halted so the auto-detect RAM scan (which hangs) is skipped.
        if addr is not None:
            a = int(addr, 0) if isinstance(addr, str) else int(addr)
            e = _exec(f, "SetRTTAddr 0x%08X" % a)
            phase("SET_RTT_ADDR", "0x%08X err=%s" % (a, e or "OK"))

        # R10: settle after reset with CPU halted at reset vector, then Go.
        time.sleep(settle)
        phase("SETTLE_DONE", "%.2fs" % settle)
        _check(f["go"](), "Go")
        phase("GO", "firmware initializing from reset vector")

        # Start RTT immediately after Go (<1ms in-process, no sleep) so the boot
        # segment from t0 is not lost to the small up-buffer.
        rc = f["rtt_ctrl"](RTT_CTRL_START, None)
        phase("RTT_START", "rc=%d" % rc)
        if rc != 0:
            raise RuntimeError("RTTERMINAL_Control(START) failed: %d" % rc)

        buf = ctypes.create_string_buffer(buf_size)
        chunks = []
        total = 0
        t0 = time.time()
        t_end = t0 + seconds
        fh = open(out, "wb") if out else None
        rtt_read = f["rtt_read"]
        ch = int(channel)
        try:
            if fast:
                # Zero Python per-call overhead: tight poll + direct write.
                while time.time() < t_end:
                    n = rtt_read(ch, buf, buf_size)
                    if n > 0:
                        if fh:
                            fh.write(buf.raw[:n])
                        total += n
            else:
                while time.time() < t_end:
                    n = rtt_read(ch, buf, buf_size)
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
    ap.add_argument("--speed", type=int, default=SWD_SPEED_DEFAULT,
                    help="SWD clock kHz (default %d = measured optimum; stable max %d)" %
                         (SWD_SPEED_DEFAULT, SWD_SPEED_STABLE_MAX))
    ap.add_argument("--serial", type=int, default=0)
    ap.add_argument("--settle", type=float, default=1.8, help="settle seconds while halted at reset vector (R10)")
    ap.add_argument("--out", default=None, help="raw binary output path")
    ap.add_argument("--json", dest="json_out", default=None)
    ap.add_argument("--no-reset", action="store_true", help="skip reset (attach to running target)")
    ap.add_argument("--no-fast", action="store_true", help="log per-call chunks instead of tight poll")
    a = ap.parse_args(argv)
    try:
        r = capture_frames(device=a.device, addr=a.addr, channel=a.channel,
                           seconds=a.seconds, speed=a.speed, serial_no=a.serial,
                           settle=a.settle, out=a.out, json_out=a.json_out,
                           reset_type=0 if not a.no_reset else 7,
                           fast=not a.no_fast)
        print(json.dumps(r, ensure_ascii=False, indent=2))
        return 0
    except Exception as exc:  # noqa: BLE001
        print(json.dumps({"ok": False, "error": str(exc), "type": type(exc).__name__},
                         ensure_ascii=False, indent=2))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
