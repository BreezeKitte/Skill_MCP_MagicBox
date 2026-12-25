# CHANGELOG

## 1.3.0 (2026-12-26, SWD 时钟可配置 + 20MHz 默认 + fast 紧密轮询 + 一条龙编排)

- 用户诉求：把"12MHz SWD + RTT"升级进 Jlink-MCP/Skill，实测最高稳定频率、频率可配置/可选，去绝对路径依赖（分享给其他人），上传 GitHub 版本管理；尽可能简单化/自动化/智能化。
- **A · SWD 频率实测**（`bench/_scripts/sweep_swd_speed_20261226.py`，J-Link Ultra V7 / DLL V9.88 / 3s 每档）：
  - 20MHz + fast 最优：`1385327 B/s`、`94.78%` 解码率、`12309` clean 帧、`10056` CLOSED 帧，`valid320_hits≈clean_frames` 零伪锚；
  - 30MHz 硬拐点崩溃（解码 9.46%）、50MHz Connect 失败；1000kHz 吞吐 72KB/s 无法解码；
  - 订正旧误判：真实瓶颈是主机读速不足导致 RTT up-buffer 覆盖撕裂，提频 + fast 紧密轮询把读速拉过产帧率后撕裂基本消失（不是"帧同步"问题）。
- **B1 · 时钟可配置化**：`rtt_capture.py` 新增 `SWD_SPEED_PROFILES`（8 档实测表）、`SWD_SPEED_DEFAULT=20000`、`SWD_SPEED_STABLE_MAX=20000`；`capture_frames` 暴露 `speed`/`settle`/`fast`，默认 20MHz + `fast=True` + R10 boot 时序（halt→SetRTTAddr→settle1.8s→Go→立刻 RTT_START→tight poll，Go 后不 connect/halt）。
- **B2 · 统一编排入口**：`jlink_route` 新增 `orchestrate` 路由（一条龙：`cmd_*` 4MHz 写/复位 → `rtt` 20MHz 抓 → `it6721_output(false)`），返回 `speed_khz` 与 `plan`；`jlink_status(check=sessions)` 暴露 `swd_speeds` 档位表；工具数保持 16 不增。
- **B3 · 吞吐加固**：`fast=True` 零 Python per-call 记录、紧密轮询 + 直接写盘，避免 chunks.append 把调用频率压低导致 ring 撕裂。
- **去绝对路径**：`rtt_capture.py` / `hss.py` / `core.py` 的 `find_jlink_dll()` / `_candidate_exe_paths()` 改用 `ProgramFiles`/`ProgramFiles(x86)` 环境变量推导，仅缺失时回退固定 SEGGER 目录；`jlink_mcp.py` 的 SystemView 路径同样改 env 推导。
- **真机 E2E 验证**（2026-12-26，重烧交付基线 `38d24f15…a3be` 后）：`capture_frames(speed=20000, fast=True)` 抓 `4159689 B / 3s = 1386563 B/s`，解码率 `94.58%`、`12295` clean 帧（零伪锚）、`9996` CLOSED 帧，与 A 扫频基准吻合；随后 `it6721_output(false)` 回读 `v=0.174V / i=0.0A / link_lost=false`。
- 文档同步：`SKILL.md`、`references/jlink-service-landscape.md` 写入 20MHz 档位表、R10+fast 时序、orchestrate 路由、分享规则。
- 验证：`py_compile` 通过；initialize=1.3.0、tools/list=16、6 个 route 用例全通过。
- 工具数不变（16）；分享性：运行时代码 0 用户名路径依赖，`_backend/*/tests/` 历史证据含本机路径仅留档不参与运行。

## 1.2.2 (2026-12-16, rtt capture：真实 RTT 读取，绕过交互式 Logger)

- 新增 `rtt(action="capture")`：用 ctypes 直调 J-Link DLL 的 `JLINK_ExecCommand("SetRTTAddr 0x…")` +
  `JLINK_RTTERMINAL_Control(0=START)` + `JLINK_RTTERMINAL_Read(ch, buf, n)` 循环读，落盘 raw bin + 可选 JSON 统计。
- 起因：`JLinkRTTLogger.exe` 交互式喂参不可靠、自动检测控制块卡在 "Searching for RTT Control Block..."（2026-12-16 实测）。
- 新脚本 `scripts/rtt_capture.py`：仅 stdlib + 系统 J-Link DLL，`find_jlink_dll()` 自动定位（与 live-monitor 同策略），
  可独立 CLI 运行；API 签名来自 SEGGER RTT Terminal API（对照 Debian bluez monitor/jlink.c 的 dlsym）。
- `t_rtt` 的 capture 分支强制 `_probe_guard(hss_wanted=True)`：Commander/HSS 会话活着时拒绝（探针独占）。
- SKILL.md 决策表 + 能力边界补充 capture 用法（必传 `addr` 从 axf 的 `_SEGGER_RTT` 取）。
- 分享性不变：整个目录拷给对方即可，无本地路径/项目状态硬编码。
- 验证：`py_compile` 通过；`rtt_capture.py --help` / `find_jlink_dll()` 硬件无关自检通过。

## 1.2.1 (2026-12-02, 分享就绪：去项目状态与本地路径依赖)

- 用户要求：本 skill 会分享给其他人，**本地环境/路径 0 依赖**。
- `rtt(action=assess)` 原先硬编码 `firmware_instrumented: false` + "Current FOC has no SEGGER_RTT package (user confirmed 2026-12-02)"，对任何其它项目都是假结论。改为：
  - 接受 `axf`/`elf`/`firmware` 参数，扫描固件二进制中的 `SEGGER_RTT*` 符号动态判定；
  - 未指定固件时返回 `None`（unknown）而非 `false`，并明确提示"不要假设任何项目的状态"。
- `rtt(action=read)` 删除 "Neither is present now" 的项目状态断言，改为只返回主机命令。
- `sv(action=assess)` 同样去掉 "Current FOC has no SEGGER_SYSVIEW" 硬编码，改为 `None` + 项目无关提示；授权说明不再声称"user confirmed self-use"，改为让使用者自行核对。
- `jlink_route` 的 rotation 路由前置条件由硬编码 "TLE9185 Hall: PTB0/PTB12/PTD4" 改为"从当前板级配置取证"。
- `_seg_dir()` 不再硬编码 `C:/Program Files`，改用 `ProgramFiles` / `ProgramFiles(x86)` 环境变量；非 Windows 增加 `/usr/local/SEGGER/JLink*`；仅当环境变量缺失时回退到根目录下的 `Program Files`。
- 验证：`py_compile` 通过；`rtt(assess)` 无 axf → `None`，带本项目 axf → `True` 且证据列出 `SEGGER_RTT_Write`/`WriteString`/`SEGGER RTT`。

## 1.2.0 (2026-12-02, 自包含：两个后端并入 _backend/)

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
