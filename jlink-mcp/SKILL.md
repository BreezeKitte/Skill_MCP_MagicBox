---
name: jlink-mcp
slug: jlink-mcp
displayName: "Jlink-MCP 统一调试入口"
version: "1.3.0"
description: "Unified J-Link MCP: one server, 16 tools. Use cmd_* for writes/flash/CPU control/core registers/DWARF static; hss_* for pure data reading (µs timestamps, kHz waveforms); jlink_route to auto-pick the channel from a plain-language task; rtt/sv for text logs & RTOS event analysis (need firmware instrumentation). Trigger on J-Link/Jlink, 烧录, 在线采样, 读波形, 高速采样, HSS, 电流环波形, CPU 控制, 内核寄存器, DWARF 地址, RTT, SystemView, 任务切换, FreeRTOS, OSEK, printf 日志, Jlink-MCP."
agent_created: true
---

# Jlink-MCP（统一入口）

一个 **自包含** stdio MCP server 收编全部 J-Link 能力。v1.2.0 起把 `jlink-commander` 与
`jlink-live-monitor` 整棵树合并进 `scripts/_backend/`（两者仍互为同级，内部相对路径不变），
因此这两个 skill 不再需要单独安装，可以直接删除。

## 自动选择（用户 2026-12-02 定："让模型/Agent 按场景自动选"）
**第一动作：把任务原话丢给 `jlink_route(task="…")`，它返回通道+工具序列+前置条件（纯静态、不占探针）。**
Agent 也可直接按下面决策表选，不必先调工具。两层都是同一张表，不额外烧 token。

| 场景（关键词） | 通道 | 首选工具 |
|---|---|---|
| 波形/采样/高频/电流环/观测器/抖/噪声 | 纯数据读取 | `hss_*`（start→capture→stop） |
| 真转/转没转/Hall 位翻转/现场 | 真转守卫 | `hss_guard`（永不自动确认真转，R11） |
| 烧录/刷写/hex/校验/擦除 | 写 | `cmd_flash(action=…)` |
| 写参数/在线写/RAM 写 | 写 | `cmd_write` / `cmd_session` |
| 复位/halt/寄存器/HardFault/CFSR | 内核 | `cmd_control` / `cmd_regs` |
| 地址/结构体/DWARF/axf/栈回溯 | 静态解析（不碰硬件） | `cmd_dwarf` |
| 任务切换/中断嵌套/CPU 占用/OS（OSEK/FreeRTOS） | RTOS 事件 | `sv`（**需固件插桩**） |
| printf/日志/串口替代 | 文本日志 | `rtt`（**需固件插桩**） |
| 逐拍二进制帧/观测器 cycle/打点抓取 | RTT 真读 | `rtt(action="capture", addr=0x..., channel=0, out=..., speed=20000, fast=true)`（**需固件插桩 + 控制块地址**；默认 20MHz + fast 紧密轮询） |
| 复位后写参数再抓数 / 一条龙 | 编排（分两次连接） | `jlink_route` 返回 `orchestrate` 的 `plan`：`cmd_*`(4MHz 写/复位) → `rtt`(20MHz 抓) → `it6721_output(false)` |
| 指令级覆盖率/J-Trace | 外部工具（不在 MCP） | 需 ETM 引脚【待查证】 |
| 自检/供电/会话/频率档位表 | 状态 | `jlink_status`（`check=sessions` 暴露 `swd_speeds` 实测档位表） |

- **互斥守卫**：Commander 会话 / HSS DLL / SystemView(CLI) / RTT capture 都独占探针，任一开着就拒绝另一个。
- **读写分工（不可同一次连接混用）**：写/复位/烧录走 `cmd_*`；连续读走 HSS 或 RTT；Commander 写会复位 CPU，与 HSS/RTT 采样不能同会话共存。
- 只读数据**永远走 HSS/RTT 连续采样**（R13 铁律：禁止单点 mem 读下高频结论）。

## 16 个工具（原 39 个去重压缩）
`jlink_route`(自动路由) · `jlink_status` · `cmd_exec` · `cmd_session` · `cmd_flash` ·
`cmd_write` · `cmd_control` · `cmd_regs` · `cmd_dwarf` · `cmd_build_script` ·
`hss_session_start` · `hss_capture` · `hss_guard` · `hss_stop` ·
`rtt`(assess/guide/read/capture) · `sv`(assess/guide/cli)

## 最短流程
1. `jlink_status(check="selftest")` → 环境 + mock 自检（不碰真机）。
2. `jlink_status(check="probe")` → VTref 供电预检。
3. **写/控制**：`cmd_session(action="open", go=false)` → settle → `cmd_session(action="exec", commands=["g"])` → 之后只 NoHalt。
4. **读数据**：先关 Commander 会话 → `hss_session_start(power_confirmed=true)` → `hss_capture(blocks=[{addr:"0x...",num_bytes:...}], period_us=100, duration_s=1)` → `hss_stop()`。
5. 真转判定：`hss_guard(hall_addr="0x...")`；**永不自动确认真转**，需 Hall 连续翻转 + 用户现场看/听（R11）。

## 依赖与分享
- **无需**单独安装 `jlink-commander` / `jlink-live-monitor`：两者已并入 `scripts/_backend/`。
  解析顺序 = 环境变量（且目录真实存在）→ `_backend/<skill>/scripts` → 同级旧布局。
- 第三方依赖由 `_backend/jlink-commander/vendor` 离线自举；HSS 只需系统 J-Link DLL。
- 分享：拷整个 `jlink-mcp/` 给对方，按 `examples/jlink-mcp.mcp.json` 注册后 Trust；
  **运行时代码无用户名绝对路径依赖**（SEGGER 目录由 `ProgramFiles`/`ProgramFiles(x86)` 环境变量推导，仅缺失时回退）；
  `_backend/*/tests/` 下的历史测试证据含本机路径，仅作留档、不参与运行。
- 不要把它注册成与旧两个 server 同名；旧 server 用于回滚，同一时刻只用一条通道。

## 能力边界（R15——采用前必读，数字带出处）
- **探针独占三选一**：Commander / HSS / SystemView，任一活着另一个被拒。
- HSS 速率上限看探针型号（Ultra 单变量实测约 11 kHz，本机 2026-12-02）；属 J-Link SDK 授权，商用需 SEGGER 许可。
- **RTT**：主机侧本机 V888 导出 `JLINK_RTTERMINAL_Control/Read/Write` + 有 `JLinkRTTLogger/Client/Viewer.exe`；
  但**目标固件必须插桩**（ROM~500B、RAM 24B+(24+buffer)/ch；512B 缓冲 3.5MB/s@Pro / 1.1MB/s@普通，SEGGER 官方）。
- **`rtt(action="capture")` 真实读取（v1.2.2 新增）**：`JLinkRTTLogger.exe` 交互式喂参不可靠、且自动检测控制块常卡在
  "Searching for RTT Control Block..."。`capture` 直接用 ctypes 调 DLL 的 `JLINK_ExecCommand("SetRTTAddr 0x…")`
  + `JLINK_RTTERMINAL_Control(0=START)` + `JLINK_RTTERMINAL_Read(ch, buf, n)` 循环读，落盘 raw bin + 可选 JSON 统计。
  - **必传 `addr`**：控制块地址，从 axf 符号 `_SEGGER_RTT` 取（`fromelf -s <axf> | grep _SEGGER_RTT`）；不传则依赖自动检测（易卡）。
  - 独占探针：call 前必须关 Commander 会话 + HSS（`_probe_guard` 强制）；capture 内部自带 Open→Connect→Read→STOP→Close。
  - 通道：channel 0 是 terminal（64B 二进制帧如 g_kseg_last 也走这里），1+ 需固件 `SEGGER_RTT_ConfigUpBuffer`。
  - 实现见 `scripts/rtt_capture.py`（仅 stdlib + 系统 J-Link DLL，无第三方依赖，可独立 CLI 运行）。
  - 分享：整个 `jlink-mcp/` 目录拷给对方即可；DLL 由 `find_jlink_dll()` 自动定位（env `JLINK_DLL_PATH` 可覆盖）。
  - **v1.3.0：默认 20MHz + `fast=true` 紧密轮询 + R10 boot 时序**（实测 2026-12-26，J-Link Ultra V7 / DLL V9.88 / 3s 抓数）：

    | SWD 时钟 kHz | 吞吐 B/s | 320B clean 帧 | 解码率 | CLOSED 帧 | 判定 |
    |---:|---:|---:|---:|---:|---|
    | 1000 | 72485 | 0 | 0.0% | 0 | 太慢 |
    | 2000 | 143947 | 434 | 32.2% | 349 | 撕裂 |
    | 4000 | 283322 | 1764 | 66.4% | 1392 | 撕裂 |
    | 8000 | 557129 | 4302 | 82.4% | 3426 | 可用 |
    | 12000 | 825501 | 6877 | 88.9% | 5422 | 可用 |
    | 16000 | 1076582 | 8893 | 88.1% | 6985 | 可用 |
    | **20000** | **1385327** | **12309** | **94.8%** | **10056** | **默认最优** |
    | 30000 | 1398417 | 1240 | 9.5% | 750 | 硬拐点崩溃 |
    | 50000 | Connect 失败 | — | — | — | 不可用 |

    - **根因订正**：瓶颈不是"帧同步"而是主机读速不足导致 RTT up-buffer 覆盖撕裂；提频 + `fast` 紧密轮询把主机读速拉过产帧率后撕裂基本消失（`valid320_hits ≈ clean_frames`，零伪锚）。
    - **R10 boot 时序**：`connect(go=false)` 让 CPU halt 在复位向量（Regs 验证 PC=复位向量）→ `SetRTTAddr`（halted 态先设，跳过会 hang 的自动检测）→ `settle=1.8s` 等电源/预驱稳 → `Go` → 立刻 `RTT_CTRL_START`（<1ms，无 sleep）→ tight poll → `STOP`；**Go 后绝不 connect/halt**。
    - **可配置**：`speed`(kHz) / `settle`(s) / `fast`(bool) 三个参数暴露给 `rtt(action="capture")`；`jlink_status(check=sessions)` 可查 `swd_speeds` 档位表。
    - **FW 地址**：RTT 控制块地址按目标固件从 axf 符号 `_SEGGER_RTT` 取，不硬编码；本项目基线为 `0x200000ec`。
    - **⚠ 上游缓冲长抓撕裂边界（C137 工具铁律，2026-12-26 实测）**：`rtt(action="capture")` 的吞吐受**目标固件 RTT up-buffer 大小**硬约束，不是 SWD 时钟 alone 能解。本项目固件 `_acUpBuffer=4096B`（`0x200001a4`），产帧率 `5kHz×320B=1.6MB/s` vs 20MHz+fast 读速约 `1.518MB/s`（余量仅 ~5%）；4096B 环约 2.6ms 覆盖一圈，长抓遇 Windows 调度抖动即帧头错位（非 320 整数倍）并**永久失同步**。实测 20s 抓 30.37MB 仅前 876KB（约 0.67s 运行时间）可解码、后 26MB `valid320=0`。⇒ **短抓（≤3s）可放心用；长稳考核须换 HSS（DMA 真 NoHalt）或增大目标固件 up-buffer，禁拿 4096B 环 20s 长抓下长稳结论。** 换固件增大 up-buffer 属改固件→须 clean 重编 + 读回 hex sha + 重新验收。
- **SystemView**：本机有 `SystemView.exe` + CLI（UM08027 v4.10 §3.14：`-start/-stop/-save/-export`，TCP `localhost:19050` 控单实例）；
  固件插桩 SEGGER_SYSVIEW（ROM<2KB/RAM~600B/<1% @200MHz 10k events/s；时间戳 1 CPU cycle=5ns@200MHz）；
  支持 OSEK（经通用事件）、FreeRTOS V8–V11（V11 原生）。**当前固件无插桩→同样只 assess/guide/cli。**
  授权：自用走 SEGGER Friendly License（用户确认自用）。
- 真转只认 Hall + 用户现场；`omega/theta/appState` 不是判据。
- 把 RTT/SystemView 插桩进固件 = 改固件 → 必须 clean 重编 + 读回 hex sha + 重新验收电机控制，不可当"只加调试"。

详细服务对比见 `references/jlink-service-landscape.md`（按需读取）。