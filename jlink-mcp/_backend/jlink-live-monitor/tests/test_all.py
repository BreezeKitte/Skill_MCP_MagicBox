#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""两个调试 skill 的全量无真机测试 harness（A-H）。

原则：绝不碰硬件、不上电、不改核心功能代码。所有真机工具只做协议层注册检查，
所有 DWARF/内存解析工具只用真实 axf 做静态分析。

用法：python test_all.py
产物：test_results.json（供 TEST_REPORT 引用）
环境变量：JLINK_TEST_AXF 指向本地目标固件 .axf（分享时不含本机绝对路径，按需设置）。
"""
import hashlib
import importlib.util
import json
import math
import os
import py_compile
import shutil
import struct
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
# 相对本测试文件推导 skill 目录，杜绝本机绝对路径依赖（分享给他人可直接运行）
SKILL_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(HERE)))
BACKEND = os.path.join(SKILL_ROOT, "_backend")
CMD_ROOT = os.path.join(BACKEND, "jlink-commander")
CMD_SCRIPTS = os.path.join(CMD_ROOT, "scripts")
LM_ROOT = os.path.join(BACKEND, "jlink-live-monitor")
LM_SCRIPTS = os.path.join(LM_ROOT, "scripts")
AXF = os.environ.get("JLINK_TEST_AXF", "")

RESULTS = {}


def record(section, name, ok, evidence):
    RESULTS.setdefault(section, []).append(
        {"name": name, "ok": bool(ok), "evidence": str(evidence)[:4000]})


def brief(obj, n=600):
    s = json.dumps(obj, ensure_ascii=False, default=str)
    return s if len(s) <= n else s[:n] + " ...(truncated)"


# --------------------------------------------------------------------------
def call_mcp(handle, name, args=None, rid=1):
    """通过 handle_message 走完整 JSON-RPC tools/call，返回解析后的 data dict。"""
    resp = handle({"jsonrpc": "2.0", "id": rid, "method": "tools/call",
                   "params": {"name": name, "arguments": args or {}}})
    if resp is None:
        return {"_no_response": True}
    if "error" in resp:
        return {"_rpc_error": resp["error"]}
    result = resp.get("result") or {}
    if result.get("isError"):
        txt = result["content"][0]["text"]
        try:
            return {"_tool_error": json.loads(txt)}
        except Exception:
            return {"_tool_error_text": txt}
    txt = result["content"][0]["text"]
    try:
        return json.loads(txt)
    except Exception:
        return {"_raw_text": txt}


# ==========================================================================
def test_A():
    """A. 编译层：所有自有 .py 文件 py_compile 通过（排除 .deps/vendor/__pycache__）。"""
    files = []
    for root in (CMD_ROOT, LM_ROOT):
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = [d for d in dirnames
                           if d not in ("__pycache__", ".deps", "vendor", ".git")]
            for fn in filenames:
                if fn.endswith(".py"):
                    files.append(os.path.join(dirpath, fn))
    files = sorted(set(files))
    failed = []
    with tempfile.TemporaryDirectory() as td:
        for i, f in enumerate(files):
            cfile = os.path.join(td, "c%d.pyc" % i)
            try:
                py_compile.compile(f, cfile=cfile, doraise=True)
            except Exception as exc:
                failed.append("%s: %s" % (os.path.relpath(f), exc))
    record("A", "py_compile 全部 .py", not failed,
           "共编译 %d 个文件；失败 %d 个。%s"
           % (len(files), len(failed), ("失败明细: " + "; ".join(failed)) if failed
              else "全部通过（含两个 MCP server、核心脚本、bootstrap/state/sampling/selftest/bridge）"))
    return files


def test_B():
    """B. 依赖自举：在临时干净副本 + `-s -E` 环境下，离线从 vendor 装到 .deps。"""
    with tempfile.TemporaryDirectory() as td:
        skill = os.path.join(td, "jlink-commander")
        bdir = os.path.join(skill, "scripts", "jlink_commander")
        vdir = os.path.join(skill, "vendor")
        empty_pypath = os.path.join(td, "empty_pypath")
        for d in (bdir, vdir, empty_pypath):
            os.makedirs(d, exist_ok=True)
        shutil.copy2(os.path.join(CMD_SCRIPTS, "jlink_commander", "bootstrap.py"),
                     os.path.join(bdir, "bootstrap.py"))
        wheels = [f for f in os.listdir(os.path.join(CMD_ROOT, "vendor"))
                  if f.endswith(".whl")]
        for w in wheels:
            shutil.copy2(os.path.join(CMD_ROOT, "vendor", w), os.path.join(vdir, w))

        code = r'''
import sys, os, json, importlib.util
sys.path.insert(0, r"%s")
import bootstrap
report = bootstrap.ensure_deps()
print("REPORT=" + json.dumps(report, ensure_ascii=False))
import elftools
print("ELFTOOLS_FILE=" + elftools.__file__)
print("ELFTOOLS_SPEC=" + str(importlib.util.find_spec("elftools").origin))
try:
    import winpty
    print("WINPTY_FILE=" + winpty.__file__)
except Exception as e:
    print("WINPTY_FAIL=" + repr(e))
''' % bdir
        env = dict(os.environ)
        env["PYTHONNOUSERSITE"] = "1"
        env["PYTHONPATH"] = empty_pypath
        env.pop("PYTHONHOME", None)
        proc = subprocess.run([sys.executable, "-s", "-E", "-c", code],
                              capture_output=True, text=True, env=env, timeout=300)
        out = proc.stdout
        report = None
        elftools_file = ""
        winpty_line = ""
        for line in out.splitlines():
            if line.startswith("REPORT="):
                report = json.loads(line[len("REPORT="):])
            elif line.startswith("ELFTOOLS_FILE="):
                elftools_file = line[len("ELFTOOLS_FILE="):]
            elif line.startswith("WINPTY_"):
                winpty_line = line
        in_temp = bool(elftools_file) and os.path.normcase(td) in os.path.normcase(elftools_file)
        ok = (proc.returncode == 0 and report is not None
              and report.get("ok") is True
              and not report.get("still_missing")
              and report.get("missing_at_start")
              and in_temp)
        ev = ("exit=%s; missing_at_start=%s; ok=%s; still_missing=%s; "
              "actions=%s; elftools 从临时 .deps 加载=%s; %s; stderr_tail=%s"
              % (proc.returncode,
                 (report or {}).get("missing_at_start"),
                 (report or {}).get("ok"),
                 (report or {}).get("still_missing"),
                 brief((report or {}).get("actions"), 900),
                 in_temp, winpty_line or "(winpty 未单独输出)",
                 proc.stderr.strip()[-300:]))
        record("B", "干净环境离线自举 vendor -> .deps", ok, ev)
        # 第二个断言：不联网（pip 用 --no-index）、不装系统 Python（装到临时 .deps）
        pip_offline = all(a.get("via") in ("pip", "unzip") for a in (report or {}).get("actions", []))
        deps_local = bool(report) and os.path.normcase(td) in os.path.normcase(report.get("deps_dir", ""))
        record("B", "安装隔离（临时 .deps / 无系统污染）", pip_offline and deps_local,
               "deps_dir=%s; 动作通道=%s"
               % ((report or {}).get("deps_dir"),
                  [a.get("via") for a in (report or {}).get("actions", [])]))


def test_C():
    """C. jlink-commander MCP 协议层：initialize / tools/list / tools/call。"""
    sys.path.insert(0, CMD_SCRIPTS)
    import jlink_commander_mcp as mcp
    tools = mcp.TOOLS
    names = [t["name"] for t in tools]
    ok_count = len(tools) == 28 and len(mcp.DISPATCH) == 28 and len(set(names)) == 28
    record("C", "工具注册总数 = 28", ok_count,
           "TOOLS=%d, DISPATCH=%d, 唯一名称=%d；名称=%s"
           % (len(tools), len(mcp.DISPATCH), len(set(names)), names))

    init = mcp.handle_message({"jsonrpc": "2.0", "id": 1, "method": "initialize",
                               "params": {"protocolVersion": "2024-11-05"}})
    ok_init = (init and init["result"]["serverInfo"]["name"] == "Jlink-Commander"
               and init["result"]["capabilities"].get("tools") == {})
    record("C", "initialize 响应", bool(ok_init), brief(init))

    tl = mcp.handle_message({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
    lst = tl["result"]["tools"]
    shape_ok = (len(lst) == 28 and all(
        isinstance(t.get("name"), str) and isinstance(t.get("description"), str)
        and isinstance(t.get("inputSchema"), dict) and t["inputSchema"].get("type") == "object"
        for t in lst))
    record("C", "tools/list 结构与数量", shape_ok,
           "返回 %d 个工具；每个含 name/description/inputSchema(type=object)=%s"
           % (len(lst), shape_ok))

    # tools/call 走真实 dispatch（安全工具，挑一个不碰真机的）
    r = call_mcp(mcp.handle_message, "jlink_build_script", {"kind": "connect"})
    record("C", "tools/call 路径可用", "script" in r and "connect" in r.get("script", ""),
           brief(r, 400))

    unk = mcp.handle_message({"jsonrpc": "2.0", "id": 3, "method": "tools/call",
                              "params": {"name": "__no_such__", "arguments": {}}})
    record("C", "未知工具返回 -32602", unk.get("error", {}).get("code") == -32602, brief(unk))
    nf = mcp.handle_message({"jsonrpc": "2.0", "id": 4, "method": "bogus/method"})
    record("C", "未知方法返回 -32601", nf.get("error", {}).get("code") == -32601, brief(nf))
    ping = mcp.handle_message({"jsonrpc": "2.0", "id": 5, "method": "ping"})
    record("C", "ping 响应", ping.get("result") == {}, brief(ping))
    return mcp


def test_D(mcp):
    """D. 不碰真机工具用真实 axf / 数据各调用一次。"""
    # 1) selftest（不连真机）
    r = call_mcp(mcp.handle_message, "jlink_selftest", {})
    record("D", "jlink_selftest", "python_version" in r and "pyelftools" in r, brief(r, 500))

    # 2) build_script
    r = call_mcp(mcp.handle_message, "jlink_build_script",
                 {"kind": "connect", "device": "S32K144", "iface": "1", "speed": 4000})
    s = r.get("script", "")
    record("D", "jlink_build_script", "connect" in s and "q" in s,
           "script 片段=%r" % s[:160])

    # 3) dwarf_resolve（真实 axf）
    r = call_mcp(mcp.handle_message, "jlink_dwarf_resolve", {"axf": AXF, "names": ["s_foc"]})
    addr = (r.get("globals") or {}).get("s_foc", {}).get("addr")
    record("D", "jlink_dwarf_resolve", addr == 0x20000364,
           "s_foc.addr=%s (期望 0x20000364=536871780); %s" % (addr, brief(r, 400)))

    # 4) parse_struct（真实 axf 布局缓存，388 字节）
    import parse_memory
    from dwarf_layout import flatten
    layout, _src = parse_memory.load_layout_for_struct(
        "FOC_Controller", parse_memory.DEFAULT_STRUCT_CACHE, AXF)
    flat = flatten(layout)
    first_float = next(f for f in flat if f.get("kind") == "float" and f.get("size") == 4)
    payload = bytearray(int(layout["byte_size"]))
    struct.pack_into("<f", payload, int(first_float["offset"]), 209.29)
    hexdata = bytes(payload).hex()
    r = call_mcp(mcp.handle_message, "jlink_parse_struct",
                 {"struct_name": "FOC_Controller", "hex_data": hexdata,
                  "base": "0x20000364", "axf": AXF})
    ok = (r.get("byte_size") == 388 and r.get("buffer_length") == 388
          and len(r.get("fields", [])) > 0)
    val = next((f.get("value") for f in r.get("fields", [])
                if f["name"] == first_float["path"]), None)
    ok = ok and isinstance(val, float) and abs(val - 209.29) < 0.01
    record("D", "jlink_parse_struct（388 字节/真布局）", ok,
           "byte_size=%s, buffer=%s, 字段数=%s, %s=%s(期望209.29), warnings=%s"
           % (r.get("byte_size"), r.get("buffer_length"), len(r.get("fields", [])),
              first_float["path"], val, r.get("warnings")))

    # 5) addr2line 已知锚点
    r = call_mcp(mcp.handle_message, "jlink_addr2line", {"axf": AXF, "addr": "0xA758"})
    ok = (r.get("file", "").endswith("ap_fctn_table.c")
          and r.get("line") == 82 and r.get("function") == "Thread_5ms_LED")
    record("D", "jlink_addr2line 锚点 0xA758", ok,
           "file=%s, line=%s, function=%s, cu=%s"
           % (r.get("file"), r.get("line"), r.get("function"), r.get("compile_unit")))

    # 6) func_info
    r = call_mcp(mcp.handle_message, "jlink_func_info", {"axf": AXF, "name": "Thread_5ms_LED"})
    res = (r.get("results") or [{}])[0]
    ok = res.get("name") == "Thread_5ms_LED" and res.get("entry") == "0xa758"
    record("D", "jlink_func_info", ok, brief(r, 500))

    # 7) type_tree
    r = call_mcp(mcp.handle_message, "jlink_type_tree", {"axf": AXF, "type_name": "FOC_Controller"})
    tree = r.get("tree") or {}
    ok = tree.get("name") == "FOC_Controller" and len(json.dumps(tree)) > 200
    record("D", "jlink_type_tree", ok,
           "tree.name=%s, 序列化长度=%d, candidates=%s"
           % (tree.get("name"), len(json.dumps(tree)), r.get("candidates")))

    # 8) var_location
    r = call_mcp(mcp.handle_message, "jlink_var_location", {"axf": AXF, "var_name": "s_foc"})
    res = (r.get("results") or [{}])[0]
    loc = res.get("location") or {}
    ok = res.get("name") == "s_foc" and loc.get("address_hex") == "0x20000364"
    record("D", "jlink_var_location", ok, brief(r, 500))

    # 9) stack_trace
    r = call_mcp(mcp.handle_message, "jlink_stack_trace", {"axf": AXF, "pc": "0xA758"})
    ok = bool(r.get("fde")) and bool(r.get("cie")) and bool(r.get("frame_layout"))
    record("D", "jlink_stack_trace", ok,
           "fde=%s, cie.version=%s, cfa=%s, unwinding.status=%s"
           % (brief(r.get("fde"), 200), (r.get("cie") or {}).get("version"),
              brief((r.get("frame_layout") or {}).get("cfa"), 200),
              (r.get("unwinding") or {}).get("status")))

    # 10) macro_info（无宏时返回结构化说明，不算工具失败）
    r = call_mcp(mcp.handle_message, "jlink_macro_info", {"axf": AXF})
    ok = "available" in r and ("hint" in r or "sections_present" in r)
    record("D", "jlink_macro_info", ok,
           "available=%s, hint=%s, sections=%s"
           % (r.get("available"), (r.get("hint") or "")[:80], r.get("sections_present")))


def test_E():
    """E. live-monitor MCP：selftest / 8 工具 / status / power_confirmed 守卫。"""
    sys.path.insert(0, LM_SCRIPTS)
    import jlink_live_monitor_mcp as mcp
    names = [t["name"] for t in mcp.TOOLS]
    record("E", "工具注册总数 = 8", len(mcp.TOOLS) == 8 and len(mcp.DISPATCH) == 8
           and len(set(names)) == 8,
           "TOOLS=%d, DISPATCH=%d, 名称=%s" % (len(mcp.TOOLS), len(mcp.DISPATCH), names))

    r = call_mcp(mcp.handle_message, "monitor_selftest", {})
    ok = r.get("passed") == 9 and r.get("total") == 9 and r.get("ok") is True
    per = [(t["name"], t["ok"]) for t in r.get("tests", [])]
    record("E", "monitor_selftest 9/9", ok,
           "passed=%s/total=%s/ok=%s；逐项=%s"
           % (r.get("passed"), r.get("total"), r.get("ok"), per))

    mcp._MONITORS.clear()
    r = call_mcp(mcp.handle_message, "monitor_status", {})
    record("E", "monitor_status 无会话 count=0", r.get("count") == 0, brief(r))

    # power_confirmed 缺失/为 False 必须在打开 JLink 之前拒绝
    for label, args in [
        ("完全未传 power_confirmed", {"device": "S32K144"}),
        ("power_confirmed=false", {"device": "S32K144", "power_confirmed": False}),
    ]:
        mcp._MONITORS.clear()
        sentinel_called = {"v": False}
        orig_deps = mcp._deps
        def spy(_args):
            sentinel_called["v"] = True
            raise AssertionError("_deps 不应在供电未确认时被调用")
        mcp._deps = spy
        try:
            r = call_mcp(mcp.handle_message, "monitor_session_start", args)
        finally:
            mcp._deps = orig_deps
        err = r.get("_tool_error", {}) if isinstance(r, dict) else {}
        text = (err.get("error") or "") + " " + (err.get("type") or "")
        ok = ("拒绝启动" in text or "StateError" in text) and not sentinel_called["v"] \
            and len(mcp._MONITORS) == 0
        record("E", "session_start 供电守卫：%s" % label, ok,
               "返回=%s；_deps 被调用=%s；会话数=%d（0 表示未创建 JLink 会话/进程）"
               % (brief(r, 400), sentinel_called["v"], len(mcp._MONITORS)))

    init = mcp.handle_message({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
    record("E", "initialize serverInfo", init["result"]["serverInfo"]["name"] == "Jlink-Live-Monitor",
           brief(init))
    return mcp


def test_F():
    """F. 状态机守卫：RUNNING（g 之后）拒绝 8 种 reset/halt 命令。"""
    sys.path.insert(0, LM_SCRIPTS)
    from live_monitor.state import (MonitorSession, MockBackend, NoHaltViolation, RUNNING)

    sess = MonitorSession("guard-test", MockBackend())
    sess.start(power_confirmed=True, settle_ms=300)
    assert sess.state == RUNNING
    cmds = ["connect", "h", "halt", "r", "reset", "regs", "SetBP 1", "SetWP 0x1000"]
    log_start = len(sess.command_log)  # 排除 start() 里那条合法的 connect
    blocked, errors = [], []
    for c in cmds:
        try:
            sess.send(c)
            errors.append("未拦截: " + c)
        except NoHaltViolation as exc:
            blocked.append(c)
            if "R10 铁律" not in str(exc):
                errors.append("提示信息缺 R10: " + c)
    tail = sess.command_log[log_start:]
    blocked_flags = [e["blocked"] for e in tail]
    ok = (len(blocked) == len(cmds) and not errors and len(tail) == len(cmds)
          and blocked_flags == [True] * len(cmds))
    record("F", "RUNNING 拒绝 connect/h/halt/r/reset/regs/SetBP/SetWP", ok,
           "拦截=%s (%d/%d)；command_log.blocked=%s；errors=%s"
           % (blocked, len(blocked), len(cmds), blocked_flags, errors))

    # 附加：g 之后 NoHalt 读写仍须可用
    allowed_ok = True
    try:
        sess.send("mem 0x20000364,8 NoHalt")
        sess.send("w4 0x20000364,0x1")
        sess.send("Sleep 10")
    except Exception as exc:
        allowed_ok = False
        allowed_err = str(exc)
    else:
        allowed_err = ""
    record("F", "RUNNING 仍允许 NoHalt 读写", allowed_ok,
           "mem/w4/Sleep 均可用" if allowed_ok else ("被误拦: " + allowed_err))

    # 附加：状态机顺序（未 start 时 send 应拒绝 connect? 实际未 start 时守卫不拦截，
    # 但采样 require_running 拒绝）——验证 require_running 守卫
    from live_monitor.state import StateError
    fresh = MonitorSession("fresh", MockBackend())
    try:
        fresh.require_running()
        seq_ok = False
    except StateError:
        seq_ok = True
    record("F", "未 start 时 require_running 拒绝", seq_ok,
           "state=%s, require_running 抛出 StateError=%s" % (fresh.state, seq_ok))


def test_G(mcp):
    """G. 边界/错误路径。"""
    # 1) 错误结构名 -> 相似候选
    r = call_mcp(mcp.handle_message, "jlink_parse_struct",
                 {"struct_name": "FocCmd_t", "hex_data": "00" * 388})
    cands = r.get("similar_candidates") or []
    record("G", "错误结构名给相似候选", "FocApp_Cmd_t" in cands and bool(r.get("error")),
           "similar_candidates=%s；available=%s；error=%s"
           % (cands, r.get("available_structs"), (r.get("error") or "")[:120]))

    # 2) 非法地址 -> 结构化 error
    r = call_mcp(mcp.handle_message, "jlink_addr2line", {"axf": AXF, "addr": "NOT_AN_ADDR"})
    structured = isinstance(r, dict) and "error" in r
    record("G", "非法地址结构化 error", structured,
           brief(r, 500))

    # 3) axf sha256 不一致被拒
    with tempfile.TemporaryDirectory() as td:
        fake = os.path.join(td, "fake.axf")
        with open(fake, "wb") as fp:
            fp.write(b"NOT A REAL AXF " * 100)
        r = call_mcp(mcp.handle_message, "jlink_parse_struct",
                     {"struct_name": "FOC_Controller", "hex_data": "00" * 388, "axf": fake})
        ok = "sha256" in (r.get("error") or "") and "拒绝解析" in (r.get("error") or "")
        record("G", "axf sha256 不一致被拒", ok, (r.get("error") or "")[:300])
    # 对照：真实 axf 应放行
    r2 = call_mcp(mcp.handle_message, "jlink_parse_struct",
                  {"struct_name": "FOC_Controller", "hex_data": "00" * 388, "axf": AXF})
    record("G", "真实 axf 通过 sha256 校验", r2.get("byte_size") == 388,
           "byte_size=%s, error=%s" % (r2.get("byte_size"), r2.get("error")))

    # 4) NaN 注入 -> warning
    payload = bytearray(388)
    off = 8  # t_elapsed(float) 在 FOC_Controller 布局里的 offset
    struct.pack_into("<f", payload, off, float("nan"))
    r = call_mcp(mcp.handle_message, "jlink_parse_struct",
                 {"struct_name": "FOC_Controller", "hex_data": bytes(payload).hex()})
    warns = r.get("warnings") or []
    ok = any(w.get("field") == "t_elapsed" and "NaN" in (w.get("message") or "") for w in warns)
    record("G", "NaN 注入触发 warning", ok, "warnings=%s" % brief(warns, 500))

    # 5) J-Link mem 文本格式（0xADDR: xx xx / XXXXXX = XX XX）能解析
    jl = []
    for i in range(0, 388, 16):
        chunk = bytes(payload[i:i + 16])
        jl.append("0x%08X: %s" % (0x20000364 + i, " ".join("%02X" % b for b in chunk)))
    r = call_mcp(mcp.handle_message, "jlink_parse_struct",
                 {"struct_name": "FOC_Controller", "hex_data": "\n".join(jl)})
    ok = r.get("buffer_length") == 388 and len(r.get("fields", [])) > 0
    record("G", "J-Link mem 文本格式解析", ok,
           "buffer_length=%s, 字段数=%s, byte_size=%s"
           % (r.get("buffer_length"), len(r.get("fields", [])), r.get("byte_size")))

    # 6) 短 buffer 明确报缺 N 字节
    r = call_mcp(mcp.handle_message, "jlink_parse_struct",
                 {"struct_name": "FOC_Controller", "hex_data": "00" * 100})
    ok = "缺少 288 字节" in (r.get("error") or "")
    record("G", "短 buffer 明确报缺 N 字节", ok, (r.get("error") or "")[:250])


def test_H():
    """H. 跨 skill 集成：bridge 复用 jlink-commander 的 parse_struct_bytes，不复制代码。"""
    sys.path.insert(0, LM_SCRIPTS)
    from live_monitor import bridge

    sd = bridge.scripts_dir()
    ok_dir = os.path.normcase(os.path.normpath(sd)) == os.path.normcase(os.path.normpath(CMD_SCRIPTS))
    record("H", "bridge.scripts_dir 指向 jlink-commander/scripts", ok_dir, "scripts_dir=%s" % sd)

    info = bridge.ensure_deps()
    record("H", "bridge 复用 jlink-commander 依赖自举",
           info.get("deps", {}).get("ok") is True,
           "deps.ok=%s, deps=%s" % ((info.get("deps") or {}).get("ok"), brief(info.get("deps"), 400)))

    m = bridge.load()
    pm = m["parse_memory"]
    fn = pm.parse_struct_bytes
    src = os.path.normcase(os.path.abspath(getattr(fn, "__code__", type("x", (), {"co_filename": ""})).co_filename))
    in_cmd = os.path.normcase(CMD_SCRIPTS) in src
    record("H", "parse_struct_bytes 来自 jlink-commander（非复制）", in_cmd,
           "parse_memory.__file__=%s；parse_struct_bytes.co_filename=%s；模块=%s"
           % (pm.__file__, src, fn.__module__))

    # 功能验证：通过 bridge 注入的 parser 解析真实 388 字节 buffer
    layout, _ = pm.load_layout_for_struct("FOC_Controller", pm.DEFAULT_STRUCT_CACHE, AXF)
    buf = bytes(int(layout["byte_size"]))
    parser = bridge.struct_parser(pm)
    out = parser("FOC_Controller", buf, pm.DEFAULT_STRUCT_CACHE, 0x20000364, AXF)
    record("H", "bridge.struct_parser 端到端解析", out.get("byte_size") == 388
           and len(out.get("fields", [])) > 0,
           "byte_size=%s, 字段数=%s, layout_source=%s"
           % (out.get("byte_size"), len(out.get("fields", [])), out.get("layout_source")))

    # 静态检查：live-monitor 不得存在 parse_memory 副本/parse_struct_bytes 定义
    dup = []
    for dirpath, dirnames, filenames in os.walk(LM_ROOT):
        dirnames[:] = [d for d in dirnames if d not in ("__pycache__", "tests", ".git")]
        for f in filenames:
            if f.endswith(".py"):
                p = os.path.join(dirpath, f)
                txt = open(p, encoding="utf-8", errors="replace").read()
                if "def parse_struct_bytes" in txt or f == "parse_memory.py":
                    dup.append(os.path.relpath(p, LM_ROOT))
    record("H", "live-monitor 无解析代码副本", not dup,
           "发现副本: %s" % (dup or "无（仅通过 bridge 复用）"))


def main():
    test_A()
    test_B()
    mcp = test_C()
    test_D(mcp)
    test_E()
    test_F()
    test_G(mcp)
    test_H()
    out = os.path.join(HERE, "test_results.json")
    with open(out, "w", encoding="utf-8") as fp:
        json.dump(RESULTS, fp, ensure_ascii=False, indent=2)
    print("RESULT_FILE=" + out)
    for section, items in RESULTS.items():
        npass = sum(1 for i in items if i["ok"])
        print("%s: %d/%d PASS" % (section, npass, len(items)))
        for i in items:
            print("   [%s] %s" % ("PASS" if i["ok"] else "FAIL", i["name"]))
    print("ALL_OK=" + str(all(i["ok"] for items in RESULTS.values() for i in items)))


if __name__ == "__main__":
    main()
