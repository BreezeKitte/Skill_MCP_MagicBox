# 调试 skill 全量无真机测试报告（2026-11-20）

## 0. 测试原则与环境

- **绝不碰硬件、不上电、不改核心功能代码**：全部测试都在进程内调用 `handle_message` 或只读静态文件；唯一被执行的外部程序是 `JLink.exe -q`（版本探针，不含 `connect`，由 `jlink_selftest` 自带，不访问目标）。
- 未新增/修改任何核心功能代码；只在 `jlink-live-monitor/tests/` 下新增测试脚本与本报告。
- 测试脚本：`tests/test_all.py`；机器可核验结果：`tests/test_results.json`。

| 项目 | 值 |
|---|---|
| Python | 3.13.14（`C:\Users\wyxd3\.workbuddy\binaries\python\versions\3.13.12\python.exe`） |
| jlink-commander | `C:\Users\wyxd3\.workbuddy\skills\jlink-commander` |
| jlink-live-monitor | `C:\Users\wyxd3\.workbuddy\skills\jlink-live-monitor` |
| 真实 axf | `.../Breeze_FOC_S32K144.axf`，SHA256 `376414002193e579910a3677389e64314712f6e0804600754207a50768ff3251`（与布局缓存一致） |
| 复现命令 | `cd .../jlink-live-monitor/tests && python test_all.py` |

## 1. 总览

| 项 | 内容 | 结论 | 子项 |
|---|---|---|---|
| A | 编译层 py_compile | **PASS** | 1/1 |
| B | 依赖自举（干净环境离线） | **PASS** | 2/2 |
| C | jlink-commander MCP 协议层 | **PASS** | 7/7 |
| D | 10 个不碰真机工具真数据调用 | **PASS** | 10/10 |
| E | live-monitor MCP | **PASS** | 6/6 |
| F | 状态机守卫 | **PASS** | 3/3 |
| G | 边界/错误路径 | **PASS** | 7/7 |
| H | 跨 skill 集成 | **PASS** | 5/5 |
| **合计** | | **41/41 PASS** | |

**工具注册总数**：jlink-commander = **28**（`TOOLS=28`、`DISPATCH=28`、唯一名称 28，三者一致）；jlink-live-monitor = **8**。

---

## 2. 逐项证据

### A. 编译层 — PASS

- 命令：`py_compile.compile(f, cfile=<temp>, doraise=True)` 遍历两个 skill 下全部自有 `.py`（排除 `.deps/`、`vendor/`、`__pycache__`）。
- 结果：**共编译 20 个文件，失败 0 个**。覆盖两个 MCP server、`dwarf_extended.py`、`dwarf_layout.py`、`parse_memory.py`、`jlink_commander/{bootstrap,conpty,core,dwarf,selftest,session,__init__}.py`、`live_monitor/{bridge,sampling,selftest,state,__init__}.py`。

### B. 依赖自举 — PASS

- 方法：把 `bootstrap.py` 与 `vendor/*.whl` 复制到**临时目录副本** `tmp/jlink-commander/{scripts/jlink_commander,vendor}`，用 `python -s -E -c ...`（禁用 user site、忽略环境 PYTHONPATH，且 `PYTHONNOUSERSITE=1`）启动**全新子进程**，仅把临时 bootstrap 目录插入 `sys.path`，再调用 `bootstrap.ensure_deps()`。系统 user site 里确实装过 pyelftools，`-s` 后被隔离，因此是真正的"干净环境"。
- 证据：
  - `missing_at_start=['pywinpty','pyelftools']` → `ok=True`，`still_missing=[]`；
  - `actions=[{pkg:pywinpty, via:pip, rc:0}, {pkg:pyelftools, via:pip, rc:0}]`；
  - `elftools.__file__` 落在 `tmp/jlink-commander/.deps/py313/elftools/...`（非 user site）；`winpty` 同样落在临时 `.deps`；
  - `deps_dir=<临时目录>/.deps/py313`，pip 参数含 `--no-index --find-links vendor`，**不联网、不装系统 Python**。
- 结论：B 两个子项（离线装好 + 安装隔离）均 PASS。

### C. jlink-commander MCP 协议层 — PASS

- 命令：进程内 `import jlink_commander_mcp as mcp`，逐条 `mcp.handle_message({...})`。
- 证据：
  - 注册：`TOOLS=28, DISPATCH=28, 唯一名称=28`；28 个名称完整列出（selftest/build_script/exec/flash/dwarf_resolve/parse_struct/addr2line/func_info/type_tree/var_location/stack_trace/macro_info/nohalt_sample/write_ram/read_memory/save_memory/verify_flash/erase_flash/hw_status/read_registers/reset/halt/resume/read_fault_registers/session_open/session_exec/session_status/session_close）。
  - `initialize` → `{"protocolVersion":"2024-11-05","capabilities":{"tools":{}},"serverInfo":{"name":"Jlink-Commander","version":"1.4.0"}}`。
  - `tools/list` → 28 个工具，每个均有 `name` / `description` / `inputSchema.type=="object"`。
  - `tools/call` → `jlink_build_script(kind=connect)` 返回 `{"script":"device S32K144\nsi 1\nspeed 4000\nconnect\nq\n"}`。
  - 错误路径：未知工具 → `code=-32602`；未知方法 → `code=-32601`；`ping` → `{}`。

### D. 不碰真机工具真数据调用 — PASS（10/10）

全部经 `handle_message(... tools/call ...)`，使用真实 axf：

| 工具 | 证据摘要 |
|---|---|
| jlink_selftest | `python_version=3.13.14`, `pyelftools=true`, `probe_ok=true`, `jlink_version=V9.88`（仅 `q`，未 connect） |
| jlink_build_script | `kind=connect` → 脚本含 `connect`/`q` |
| jlink_dwarf_resolve | `names=["s_foc"]` → `s_foc.addr=536871780 = 0x20000364`（与 var_location 一致） |
| jlink_parse_struct | 从缓存布局取 `byte_size=388`，合成 buffer 写入 `t_elapsed=209.29`（offset 8）→ 返回 `byte_size=388, buffer=388, 字段数=104, t_elapsed=209.2899932861328, warnings=[]` |
| jlink_addr2line | `0xA758` → `file=OsekOS/cfg/ap_fctn_table.c, line=82, function=Thread_5ms_LED` — **与给定锚点完全一致** |
| jlink_func_info | `Thread_5ms_LED` → `entry=0xa758, end=0xa77a, size=34`，`symbol_crosscheck.size_consistent=true` |
| jlink_type_tree | `FOC_Controller` → `tree.name=FOC_Controller`，序列化 16605 字符，展开 typedef/struct/enum/位域 |
| jlink_var_location | `s_foc` → `absolute_address 0x20000364`, `section=RW_m_data_2`, `DW_OP_addr` |
| jlink_stack_trace | `pc=0xA758` → `fde{low:0xa758,high:0xa77a}`, `cie.version=4`, `cfa=R13+0`，并明确说明逐帧展开需实时快照 |
| jlink_macro_info | `available=false` + 提示需 `-g3`；列出实际存在的 7 个 section — 是结构化"未找到"结果，非工具崩溃 |

### E. live-monitor MCP — PASS

- 注册：`TOOLS=8, DISPATCH=8`，名称 = `monitor_selftest/session_start/sample/record/write_ab/guard/stop/status`。
- `monitor_selftest` 经协议层调用：`passed=9 / total=9 / ok=true`，9 项逐项 True（上电确认守卫、R10 时序、g 后禁 connect/halt、未 start 拒绝采样、采样数据结构、长度不足防错、在线 A/B 写后读回、CSV/JSON 记录、复用真实 core 解析）。
- `monitor_status` 无会话 → `{"sessions":{},"count":0}`。
- `monitor_session_start` 供电守卫（两种输入均未传/`false` `power_confirmed`）：返回 `StateError("拒绝启动：未确认目标已供电…")`；**用哨兵 monkeypatch `mcp._deps` 验证其未被调用，会话注册表仍为 0** —— 即在创建 `JLinkSession`、打开任何 JLink 进程之前就被拒绝。
- `initialize` → `serverInfo.name="Jlink-Live-Monitor", version="0.1.0"`。

### F. 状态机守卫 — PASS

- 方法：`MonitorSession("guard-test", MockBackend())`，`start(power_confirmed=True, settle_ms=300)` 进入 `RUNNING`，逐一 `sess.send(cmd)`。
- 证据：`connect / h / halt / r / reset / regs / SetBP 1 / SetWP 0x1000` **8/8 全部抛 `NoHaltViolation`**，`command_log[8:].blocked=[True]*8`，`errors=[]`，异常信息含 "R10 铁律"。
- 附加：`g` 之后 `mem ... NoHalt` / `w4` / `Sleep 10` 仍可用（无误拦）；新会话 `require_running()` 在 `NEW` 态抛 `StateError`。
- 备注：任务文字写"七种命令"但列出 8 个 token，测试按列出的 **8 个全测**（比 selftest 自带的 7 项多覆盖 `SetWP`）。

### G. 边界/错误路径 — PASS

| 场景 | 证据 |
|---|---|
| 错误结构名 | `FocCmd_t` → `similar_candidates=['FocApp_Cmd_t']`，并给出 5 个 `available_structs` |
| 非法地址 | `addr=NOT_AN_ADDR` → `{"error":"地址 格式非法: 'NOT_AN_ADDR'","hint":"用 0x 前缀十六进制，如 0x0000A758"}`（结构化 error，非崩溃） |
| axf sha256 不一致 | 伪造 axf → `error="axf sha256 与布局缓存不一致！缓存基于 376414002193e579...，当前 axf 为 6aa5bd91e56411cf...，拒绝解析"`；对照真实 axf → `byte_size=388, error=None` |
| NaN 注入 | 在 `t_elapsed`(offset 8) 写 NaN → `warnings=[{field:"t_elapsed", offset:8, message:"非法 float: NaN（offset 错 / 未初始化 / 非 float 区）"}]` |
| J-Link mem 文本 | `"0x20000364: AA BB ..."` 多行文本 → `buffer_length=388, 字段数=104` |
| 短 buffer | 读回 100 字节 → `error="内存长度不足：FOC_Controller 的 DWARF byte_size = 388 字节，但只读回 100 字节，缺少 288 字节。"` |

### H. 跨 skill 集成 — PASS

- `bridge.scripts_dir()` → `C:\Users\wyxd3\.workbuddy\skills\jlink-commander\scripts`（默认相对路径推导正确）。
- `bridge.ensure_deps()` → `deps.ok=True`（复用 jlink-commander 的 bootstrap，未另装依赖）。
- `parse_struct_bytes` 来源核验：`parse_memory.__file__ = ...\jlink-commander\scripts\parse_memory.py`，`parse_struct_bytes.__code__.co_filename` 同路径，模块名 `parse_memory` —— **确为复用而非复制**。
- 端到端：`bridge.struct_parser(pm)("FOC_Controller", 388字节...)` → `byte_size=388, 字段数=104`，`layout_source` 指向 jlink-commander 的 `foc_layout_breeze_gd3000.json`。
- 静态扫描：live-monitor 全目录（排除 tests/__pycache__）无 `def parse_struct_bytes`、无 `parse_memory.py` 副本。

---

## 3. 工具注册数量汇总

| MCP server | 注册工具数 | 说明 |
|---|---|---|
| Jlink-Commander（v1.4.0） | **28** | `TOOLS` / `DISPATCH` / 唯一名称三者一致 |
| Jlink-Live-Monitor（v0.1.0） | **8** | 同上 |

## 4. 发现的问题清单

### 4.1 阻断性问题：**无**

A–H 共 41 个检查项全部 PASS，未发现影响核心功能的 bug。

### 4.2 测试执行过程中的一次假阴性（已挖到底并澄清）

- **现象**：F 项首轮报 FAIL。
- **定位**：8 条危险命令实际 **8/8 全部被正确拦截**（异常、提示、`blocked` 标记均正确）。FAIL 源于测试脚本自身的断言缺陷 —— `start()` 阶段本身会合法发送一次 `connect`（`blocked=False`），我按命令名过滤 `command_log` 时把这条也计入，得到 9 条 `[False, True×8]`，误判为失败。
- **处理**：修正断言为只检查测试发起后的 8 条日志切片（`sess.command_log[len_before:]`），重跑 8/8 PASS。**产品代码无需修改**，这不是产品 bug。

### 4.3 低优先级观察（不影响 A–H 受测路径，建议后续处理）

- **文件:行号**：`jlink-commander/scripts/parse_memory.py:35`
  - `DEFAULT_LAYOUT = os.path.join(HERE, "foc_layout.json")`
  - 实际 scripts 目录下只有 `foc_layout_breeze_gd3000.json`，**没有 `foc_layout.json`**。
  - 影响：CLI 直接执行 `python parse_memory.py <hex> FOC_Controller`（不带 `--layout` 也不带 `--axf`）会报 `找不到布局缓存 .../foc_layout.json`。MCP 路径用的是 `DEFAULT_STRUCT_CACHE`（第 251 行，指向存在的文件），因此**本次 A–H 全部不受影响**。
  - 复现步骤：`cd .../jlink-commander/scripts && python parse_memory.py 00 FOC_Controller` → `解析失败: 找不到布局缓存 .../foc_layout.json`。
  - 建议修法：把第 35 行默认值改为 `foc_layout_breeze_gd3000.json`（或与 `DEFAULT_STRUCT_CACHE` 共用同一常量），或在 scripts 目录补一个指向真实缓存的 `foc_layout.json`。

## 5. 结论

两个 skill 及各自 MCP server 在**全程无真机**条件下通过全部 41 项测试：编译、离线依赖自举、28+8 工具注册与 JSON-RPC 协议、10 个静态工具在真实 axf 上的数据准确性（含 addr2line 锚点 0xA758 精确命中）、供电确认守卫、RUNNING 状态机 8 命令拦截、错误路径结构化反馈、以及跨 skill 代码复用。未发现阻断性缺陷；仅 1 处 CLI 默认布局路径的低优先级观察。
