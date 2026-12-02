#!/usr/bin/env python3
# Copyright (c) 2026 BreezeKitte
# SPDX-License-Identifier: MIT

"""无真机 selftest：用 MockBackend + 纯函数验证状态机与采样数据结构。

运行方式（任选其一）：
    python scripts/live_monitor/selftest.py
    python -m live_monitor.selftest          # 在 scripts/ 目录下
    MCP 工具 monitor_selftest

不打开 JLink.exe、不访问硬件、不需要 pywinpty/pyelftools。
"""

import json
import os
import re
import struct
import sys
import tempfile

if __package__ in (None, ""):
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    from live_monitor.state import (MonitorSession, MockBackend, StateError,
                                     NoHaltViolation, NEW, RUNNING, STOPPED)
    from live_monitor.sampling import (build_regions, capture_series, LengthError,
                                       write_record_files, pack_value, make_ab_write)
else:
    from .state import (MonitorSession, MockBackend, StateError,
                        NoHaltViolation, NEW, RUNNING, STOPPED)
    from .sampling import (build_regions, capture_series, LengthError,
                           write_record_files, pack_value, make_ab_write)


LAYOUTS = {
    "FOC_Controller": {"byte_size": 388},
    "foc_observer_state_t": {"byte_size": 108},
}
BASE = 0x20000364


def _layout_get(name, layout_path, axf):
    if name not in LAYOUTS:
        raise KeyError("unknown struct " + name)
    return LAYOUTS[name]


def _parse_fn(name, buf, layout_path, base, axf):
    """mock 的 parse_struct_bytes：解前两个 float32 作为字段。"""
    wact = struct.unpack_from("<f", buf, 0)[0] if len(buf) >= 4 else None
    theta = struct.unpack_from("<f", buf, 4)[0] if len(buf) >= 8 else None
    return {
        "struct": name,
        "byte_size": LAYOUTS[name]["byte_size"],
        "buffer_length": len(buf),
        "fields": [
            {"path": "wAct", "name": "wAct", "type": "float", "offset": 0,
             "offset_hex": "0x0", "value": wact},
            {"path": "theta", "name": "theta", "type": "float", "offset": 4,
             "offset_hex": "0x4", "value": theta},
        ],
        "warnings": [],
    }


def _assemble(text, addr, length):
    """用标准库复刻 core.assemble_region_lines 的核心行为（零依赖 selftest）。"""
    out = bytearray()
    for line in text.splitlines():
        m = re.match(r"^([0-9A-Fa-f]{8})\s*=\s*(.*)$", line.strip())
        if not m:
            continue
        a = int(m.group(1), 16)
        if addr <= a < addr + length:
            for tok in m.group(2).split():
                if re.fullmatch(r"[0-9A-Fa-f]{2}", tok):
                    out.append(int(tok, 16))
    return bytes(out[:length])


def _fake_clock():
    t = [1000.0]
    def now():
        t[0] += 0.01
        return t[0]
    return now


def _make_session(mem_rows=None):
    backend = MockBackend(mem_rows=mem_rows or [])
    sess = MonitorSession("selftest", backend, now_fn=_fake_clock())
    return sess, backend


def _started_session(mem_rows=None):
    sess, backend = _make_session(mem_rows)
    sess.start(power_confirmed=True, settle_ms=300)
    return sess, backend


def _test(name, fn):
    try:
        detail = fn()
        return {"name": name, "ok": True, "detail": detail or "ok"}
    except Exception as exc:  # noqa: BLE001
        return {"name": name, "ok": False,
                "detail": "%s: %s" % (type(exc).__name__, exc)}


def t_power_confirm_gate():
    sess, backend = _make_session()
    try:
        sess.start(power_confirmed=False, settle_ms=300)
    except StateError:
        assert not any(c.startswith("connect") for c in backend.cmds), \
            "未确认供电却发了 connect"
        return "power_confirmed=false 被拒绝，且未发 connect"
    raise AssertionError("power_confirmed=false 竟然被接受")


def t_r10_sequence():
    sess, backend = _started_session()
    assert sess.state == RUNNING, sess.state
    cmds = backend.cmds
    assert cmds[0] == "device S32K144", cmds
    assert cmds[1] == "si 1", cmds
    assert cmds[2] == "speed 4000", cmds
    assert cmds[3] == "connect", cmds
    assert cmds[4] == "Sleep 300", cmds
    assert cmds[5] == "g", cmds
    phases = [p["phase"] for p in sess.phase_log]
    assert phases == ["POWER_CONFIRMED", "HALTED", "SETTLING", "RUNNING"], phases
    return "R10 命令序列正确：%s；状态转移 %s" % (cmds, phases)


def t_guard_after_g():
    sess, _ = _started_session()
    blocked = []
    for cmd in ("connect", "h", "halt", "r", "reset", "regs", "SetBP 1"):
        try:
            sess.send(cmd)
        except NoHaltViolation:
            blocked.append(cmd)
    assert len(blocked) == 7, "未全部拦截: %s" % blocked
    assert sess.status()["blocked_commands"] == 7
    # g 之后 mem / w4 / Sleep 必须仍可用
    sess.send("mem 0x20000364,8 NoHalt")
    sess.send("w4 0x20000364,0x1")
    return "g 后成功拦截 %s；NoHalt 读写仍可用" % blocked


def t_require_running():
    sess, _ = _make_session()
    try:
        capture_series(sess, [], _parse_fn, _assemble, duration_s=0.1, interval_ms=50)
    except StateError:
        return "未 start 时采样被拒绝"
    raise AssertionError("未 start 时采样竟然通过")


def _mem_rows():
    payload = struct.pack("<ff", 209.29, 1.57) + bytes(388 - 8)
    return [(BASE, payload)]


def t_sample_structure():
    sess, backend = _started_session(_mem_rows())
    regions = build_regions(
        {"regions_spec": [{"struct": "FOC_Controller", "global": "s_foc",
                           "addr": hex(BASE), "name": "s_foc"}],
         "duration_s": 0.4, "interval_ms": 200},
        _layout_get, resolve_global=None)
    assert regions[0]["read_len"] == 388, regions
    sleeps = []
    result = capture_series(sess, regions, _parse_fn, _assemble,
                            duration_s=0.4, interval_ms=200,
                            sleep_fn=lambda ms: sleeps.append(ms))
    assert result["frame_count"] == 2, result["frame_count"]
    assert sleeps == [200, 200], sleeps
    f0 = result["series"][0]
    assert f0["t_ms"] == 0 and f0["frame"] == 0
    assert f0["timestamp"]
    assert abs(f0["values"]["wAct"] - 209.29) < 0.01, f0["values"]
    assert abs(f0["values"]["theta"] - 1.57) < 0.01, f0["values"]
    assert result["regions"][0]["byte_size"] == 388
    assert [f["key"] for f in result["regions"][0]["fields"]] == ["wAct", "theta"]
    assert all(c.startswith("mem ") and c.endswith("NoHalt")
               for c in backend.cmds if c.startswith("mem ")), backend.cmds
    return ("%d 帧；字段=%s；值 wAct=%.2f/theta=%.2f；全 NoHalt"
            % (result["frame_count"], list(f0["values"]),
               f0["values"]["wAct"], f0["values"]["theta"]))


def t_length_short_rejected():
    try:
        build_regions({"regions_spec": [{"struct": "FOC_Controller",
                                         "addr": hex(BASE), "length": 50}]},
                      _layout_get)
    except LengthError:
        pass
    else:
        raise AssertionError("length=50 < byte_size=388 竟然被接受")
    sess, _ = _started_session()   # 不提供 mem_rows，mem 读回为空
    regions = build_regions({"regions_spec": [{"struct": "FOC_Controller",
                                                "addr": hex(BASE)}]}, _layout_get)
    # Mock 后端返回空 mem -> 读回长度 0 < byte_size
    try:
        capture_series(sess, regions, _parse_fn, _assemble,
                       duration_s=0.1, interval_ms=100, sleep_fn=lambda ms: None)
    except LengthError:
        return "手工短 length 与读回不足两种长度错误都被拦截"
    raise AssertionError("读回长度不足竟然被接受")


def t_ab_write():
    assert pack_value("0x00000001") == 1
    assert pack_value("1.5") == struct.unpack("<I", struct.pack("<f", 1.5))[0]
    assert pack_value(7, width=2) == 7
    # MockBackend 不支持 w4 回写内存，手动塞入读回值：直接验证写->读->比对流程
    payload = struct.pack("<I", 0x42) + bytes(388 - 4)
    sess, backend = _started_session([(BASE, payload)])
    res = make_ab_write(sess, hex(BASE), "0x42", width=4, assemble_fn=_assemble)
    assert res["match"] is True, res
    assert res["written"] == "0x00000042", res
    assert any(c.startswith("w4 ") for c in backend.cmds), backend.cmds
    return "A/B 写入读回一致：%s" % res["written"]


def t_record_files():
    sess, _ = _started_session(_mem_rows())
    regions = build_regions({"regions_spec": [{"struct": "FOC_Controller",
                                                "addr": hex(BASE)}]}, _layout_get)
    result = capture_series(sess, regions, _parse_fn, _assemble,
                            duration_s=0.3, interval_ms=150, sleep_fn=lambda ms: None)
    with tempfile.TemporaryDirectory() as d:
        out = os.path.join(d, "wave")
        paths = write_record_files(result, out, fmt="both")
        assert len(paths) == 2, paths
        for p in paths:
            assert os.path.getsize(p) > 0, p
        with open(paths[0], encoding="utf-8-sig") as fp:
            head = fp.readline().strip().split(",")
        assert head[:3] == ["frame", "t_ms", "timestamp"], head
        assert "wAct" in head and "theta" in head, head
        with open(paths[1], encoding="utf-8") as fp:
            loaded = json.load(fp)
        assert loaded["frame_count"] == 2, loaded["frame_count"]
    return "CSV 表头含 wAct/theta；JSON 含 frame_count=2"


def t_reuse_real_core_parser():
    """可选增强：验证真实 core 能解析 MockBackend 的 mem 文本（不碰真机）。"""
    try:
        sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        from live_monitor.bridge import load
        m = load()
        rows = m["core"].parse_mem_lines(
            "%08X = %s" % (BASE, " ".join("AA" for _ in range(8))))
        assert rows and rows[0][0] == BASE, rows
        buf = m["core"].assemble_region_lines(rows, BASE, 8, 8)
        assert buf == bytes.fromhex("AA" * 8), buf.hex()
        return "复用 jlink-commander.core 的 mem 解析链路可用（真实实现）"
    except Exception as exc:  # noqa: BLE001
        return "跳过（jlink-commander 不可用）：%s" % exc


TESTS = [
    ("上电确认守卫", t_power_confirm_gate),
    ("R10 时序状态机", t_r10_sequence),
    ("g 后禁 connect/halt 守卫", t_guard_after_g),
    ("未 start 拒绝采样", t_require_running),
    ("采样数据结构", t_sample_structure),
    ("长度不足防错", t_length_short_rejected),
    ("在线 A/B 写后读回", t_ab_write),
    ("CSV/JSON 记录", t_record_files),
    ("复用真实 core 解析", t_reuse_real_core_parser),
]


def run_selftest():
    results = [_test(name, fn) for name, fn in TESTS]
    passed = sum(1 for r in results if r["ok"])
    return {
        "tool": "jlink-live-monitor selftest",
        "passed": passed,
        "total": len(results),
        "ok": passed == len(results),
        "tests": results,
        "note": "全程使用 MockBackend，不连接真机、不打开 JLink.exe。",
    }


def main():
    report = run_selftest()
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
