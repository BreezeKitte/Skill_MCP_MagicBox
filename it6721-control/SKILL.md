---
name: it6721-control
description: "This skill should be used when a task needs to control, monitor, or automate the ITECH IT6721 programmable DC power supply (0-60 V / 0-8 A / 180 W) through the it6721 MCP server. Use it for setting or reading voltage/current, switching the output on/off, running an auto-sweep (递增/递减/往复/跳跃) or multi-step sequence scan, recording measurements to CSV, or diagnosing a non-responsive serial link. Trigger on mentions of IT6721, 程控电源, 直流稳压电源, 电源控制, 负载供电, or any power-supply automation involving this device."
agent_created: true
---

# IT6721 程控电源控制

## Purpose
把 ITECH IT6721 经济型数控直流电源（0–60 V / 0–8 A / 180 W）以一组 MCP 工具的形式暴露出来，
让任意 WorkBuddy 任务都能直接驱动机台或内置模拟器。底层引擎是 IT6721_Console 仓库里的
`it6721` Python 包；本 skill 只说明如何通过 MCP 服务调用它。

## When to use
- 需要设定或读取 IT6721 的电压 / 电流 / 功率。
- 需要开关电源输出（含急停）。
- 需要跑自动扫描（递增 / 递减 / 往复 / 跳跃）或多步序列。
- 需要把测量值记录成 CSV。
- 需要排查串口不通（TTL 电平、线序、通讯地址）。

## How to use
MCP 服务以 **`it6721-control`** 为注册名写入 `~/.workbuddy/it6721-control.json`（连接器管理页实际
读取的每服务配置文件；中央 `~/.workbuddy/mcp.json` 同步列出），stdio 传输。用户在连接器
管理页 **Trust** 启用后，WorkBuddy 会把工具以 `mcp__it6721-control__it6721_*` 形式暴露
（声明名 `it6721_*` 前叠加服务名前缀），直接按完整名调用即可。

典型流程（v1.3.0，10 个工具）：
1. `it6721_list_ports` — 枚举本机串口，确认端口（或模拟器可用）。
2. `it6721_connect` — 连接。`sim: true` 进入内置模拟器（无需硬件）；否则传端口（如 `COM6`）。
   自适应握手（4800 8N1，仅发 31H 只读帧）先跑；建立合法链路后才允许下发写帧。
   **v1.3.0：连接会保持到空闲 20s，期间任何工具调用不再需要手动重连；若已断会自动重连。**
3. 真机改动前先 `it6721_set_lock` 带 `on: true`（全局安全门）。
4. `it6721_set(v, i)` 设定电压/电流（原子校验）、`it6721_output(on)` 开关输出。
5. `it6721_status` 回读 V/I/P、输出状态、自动微调/序列/记录状态与锁状态。
   **v1.3.0：读前主动发 26H 帧刷新实测值，不再返回冻结缓存假值。**
6. 扫描/序列/记录用合并工具：`it6721_autotune(action=configure|set|nudge|start|stop)`、
   `it6721_sequence(action=set_steps|run|stop|pause)`、`it6721_record(action=start|stop)`。
7. `it6721_set_lock` 带 `on: false` 解锁；结束 `it6721_disconnect`。

**工具合并映射（v1.3.0）**：`set_voltage`/`set_current`/`apply` → `it6721_set`；
`autotune_*`(5) → `it6721_autotune(action=…)`；`sequence_*`(4) → `it6721_sequence(action=…)`；
`record_*`(2) → `it6721_record(action=…)`。旧名仍可调用（DISPATCH 别名，向后兼容），但不在 `tools/list`。

完整工具清单、参数与安全边界见 `references/it6721_reference.md`。

## Safety envelope（必须遵守）
- **量程**：0–60 V、0–8 A、≤180 W。任何会越限的设定在到达设备前即被拒绝。
- **链路门**：写帧（20H/21H/23H/24H）仅在 20H 远程模式应答确认后才下发；此前只允许读帧（31H/26H）。
- **全局锁**：锁定时所有写工具被拒，仅急停类（输出 OFF、自动/序列停止、记录停止、解锁）放行。
  真机改动前应先上锁，仅在明确要做那一步改动时解锁。
- **硬件现实**：后面板 DB9 是 **TTL 电平**，必须走 IT-E121/IT-E122 模块或第三方 USB-TTL
  （CH340/CP2102/FT232）+ 交叉线；**严禁标准 RS232（±12 V）直连**。COM 口号随机器/模块变化，
  **绝不写死**——由 `it6721_connect` 自动探测或接受用户给出的端口。

## Notes
- **版本 v1.3.0（2026-12-02）**：修复 v1.2.0 事务式释放导致的串口断连三症状（status 假值 /
  output 报未连接 / 被迫手动 connect），并把 tools/list 从 20 个压到 10 个（旧名保留为别名）。
  根因与验证见工作区 `IT6721串口断连根因定位_20261202.md` 与 CHANGELOG v1.3.0。
- **与 APP 共存**：MCP 连接保持到空闲 20s（v1.2.0 是每次调用即释放）；APP 是长连接。
  两者共用 `com.lock` 锁文件。MCP 持锁期间 APP connect 会收到明确 `PortBusyError`，
  等 20s 空闲释放或 TTL 12s 过期后可接管；反向同理。这是明确互斥，不是静默抢口。
- MCP 服务为纯标准库实现（不依赖 pip 包），与 IT6721_Console「零依赖」工程约定一致。
- **自包含**：`it6721` 引擎已内嵌于 `scripts/it6721/`，开箱即用，无需任何环境变量。
- 可选覆盖：用 `IT6721_PACKAGE_DIR` 直接指向自有 `it6721/` 包目录，或用 `IT6721_CONSOLE_DIR`
  指向含 `it6721/` 的 IT6721_Console 仓库根（兼容旧用法）。记录 CSV 落盘目录可用
  `IT6721_DATA_DIR` 覆盖（默认 `~/it6721_recordings`）。
- 安装与版本迭代流程见仓库根 `README.md`：clone → 复制 skill 到
  `~/.workbuddy/skills/it6721-control` → 复制 `examples/it6721-control.mcp.json` 到
  `~/.workbuddy/it6721-control.json` → 在连接器管理页 Trust。
