# CHANGELOG

## 1.2.0 (2026-12-02, 自包含：两个后端并入 _backend/)
- **单一引擎版本（用户硬要求）**：Commander(`JLink.exe`)、HSS(`JLink_x64.dll`)、后续 RTT/SystemView，
  必须来自**同一个已安装版本，且是最新版本**。
  - 修复 `find_jlink_dll._version()`：`\d{5,}` 匹配不到 `JLink_V988`，全部安装被判版本 0，
    排序退化 => HSS 曾选 V8.88 而 Commander 跑 V9.88。
  - `jlink_mcp.py` 由 `resolve_exe()` 取最新安装，把 `JLINK_DLL_PATH` 钉成同目录 `JLink_x64.dll`。
- **HSS settle 修复**：`attach=true` 原先不 settle，而 `Connect` 仍复位目标 => 采到未初始化 `.bss`
  （全 0，曾被误判为"HSS 读不到 RAM"）。现两条路径都先 `settle_ms` 再 `Go`。
- 并入的 `jlink-live-monitor` 由仓库旧版 0.1.0 换成 0.2.7（0.1.0 缺 `t_hss_*`）。
- 真机验收见 `verification/v1.2.0_report.md`。


- 用户要求：把 jlink_mcp.py 内部依赖的 jlink-commander/scripts 与 jlink-live-monitor/scripts
  合并进 Jlink-MCP，使这两个 skill 可以删除。
- 实现：两个 skill 整棵树移入 `scripts/_backend/`，**保持互为同级**，因此它们内部的相对路径
  （bootstrap 的 .deps/vendor、live_monitor/bridge.py 的 `../jlink-commander/scripts`）无需改动。
- 解析顺序改为：环境变量（且目录真实存在）→ `_backend/<skill>/scripts` → 同级旧布局。
  进程内把 JLINK_COMMANDER_SKILL_DIR / JLINK_LIVE_MONITOR_SKILL_DIR 钉为实际解析结果，
  避免环境里残留的旧路径把 bridge 指到已删除的目录。
- 验证：两个旧 skill 目录**物理移除**、环境变量清空后，initialize=Jlink-MCP/1.2.0、tools/list=16、
  jlink_status(check=selftest) 走通，自报 commander_dir / live_monitor_dir 均在 `_backend/` 下。


## 1.1.0 (2026-12-02, 自动路由 + RTT/SystemView 通道)
- 用户诉求："SystemView 和 RTT 可以考虑加进来…让模型/Agent 根据使用场景自动选择"；
  补充：固件现有 OSEK OS、后续上 FreeRTOS、自用不违反授权、**当前代码无 RTT 包**。
- 一手核实（R15）：UM08027 §3.14 SystemView 有 CLI + TCP localhost:19050 控制 → 可进 MCP；
  RTT/SystemView 目标端均须插桩（ROM~500B/<2KB，RAM 24B+ch/~600B，<1%@200MHz）；
  本机 V888 DLL 实测导出 RTTERMINAL Control/Read/Write，有 RTTLogger/Client/Viewer.exe + SystemView.exe。
- 新增 3 工具（13→16）：`jlink_route`（纯静态场景路由，14/14 用例通过）、
  `rtt`(assess/guide/read)、`sv`(assess/guide/cli)。描述压缩：16 工具共 2231 字符（原 39 工具约 6000，-63%）。
- 两层自动选择：`jlink_route(task=...)` 运行时路由 + SKILL.md 决策表（Agent 可直接读表，零额外 token）。
- 探针守卫扩展为三方互斥（Commander / HSS / SystemView）。
- 诚实边界：当前固件无插桩 → rtt/sv 的 read/cli 只给指令和命令，不伪造数据；插桩后须 clean 重编 + 重新验收。
- 验证：py_compile OK；tools/list=16；initialize=1.1.0；路由 14/14；rtt/sv 六分支全通。全程未碰真机。

## 1.0.0 (2026-12-02, 统一入口 + 去重)

- 用户诉求："把目前 MCP 已经支持的所有 Jlink 服务整合到一起…尽可能降低 token…重复功能合并或删减"，
  随后细化为"充分使用和发挥 Jlink 功能，提炼个性化/可分享的 Jlink-MCP 和 skill"。
- 实现：`scripts/jlink_mcp.py` 作为单一 stdio server，import 两个现有 server 模块复用其 t_* 实现，
  不复制代码。工具面 39（Commander 28 + Live-Monitor 11）→ **13**。
- 去重策略：`jlink_reset/halt/resume`→`cmd_control`；`read_registers/read_fault_registers`→`cmd_regs`；
  `flash/verify/erase`→`cmd_flash`；`session_open/exec/status/close`→`cmd_session`；
  8 个 DWARF 静态工具→`cmd_dwarf`；`monitor_guard`（依赖慢速 Commander 会话）→ `hss_guard`（HSS 通道）。
- 新增守卫：Commander 持久会话与 HSS DLL 会话互斥，开其一前拒绝另一个（探针独占）。
- 修复：`jlink_status(check=selftest)` 初版调用 `lm_selftest.run()` 不存在 → 改 `run_selftest()`。
- 验证：导入 OK；tools/list 13；initialize serverInfo=Jlink-MCP/1.0.0；
  status sessions OK；selftest = Commander 环境 OK + mock 13/13；未知工具/非法 action 正确报错。
- **未做**：不改 `~/.workbuddy/mcp.json`，不注册 server —— 用户要求先看全景分析再决定。
