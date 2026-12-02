# Changelog · it6721-control

本项目遵循语义化版本（SemVer）。版本标签使用**仓库内命名空间**格式：`it6721-control/vX.Y.Z`，
以便在本仓库（[`Skill_MCP_MagicBox`](https://github.com/BreezeKitte/Skill_MCP_MagicBox)）内与多个项目独立管理、互不干扰。

---

## [it6721-control/v1.3.0] - 2026-12-02

### Fixed（根因级，方案 C）
- **串口断连三症状一次性修复**（根因：v1.2.0 事务式释放断裂，详见工作区
  `IT6721串口断连根因定位_20261202.md`）：
  - 症状① `status` 后 `connected=false` 且读到假值（真实 11.92V 报 0.01V）；
  - 症状② `output(true)` 报「串口未连接」；
  - 症状③ 被迫每次调用前手动 `connect`。
- 改动（`scripts/it6721_mcp.py`）：
  1. **去掉 `finally` 里的每次调用后立即释放**（推翻 v1.2.0 的事务式释放）；
  2. 新增 `_ensure_connected()`：业务调用前若断连，用 `_LAST_CONNECT` 记住的上次成功参数透明重连；
  3. `t_status()` 主动 `read_measure()` 刷新轮询缓存后再 `snapshot()` —— 消除假值根因；
  4. 保留 20s 空闲 watchdog（防僵尸独占）与跨进程锁（与 APP 互认）。
- **APP 兼容性【已验证】**：不改 APP 一行代码。双进程实测锁协议字段一致、
  双向可见（MCP 持锁→APP 见 `proc=it6721-mcp`；APP 持锁→MCP 见 `proc=it6721-console`）。
  差异：MCP 由「用完即放」变「保持至 20s 空闲」，APP 若在该窗口 connect 会收到明确
  `PortBusyError`（非静默抢口），等 20s 或 TTL 12s 过期后可接管。

### Verified（真机，2026-12-02 12:5x）
- **真机 COM6 全 PASS（6/6）**，独立 Python 进程加载 v1.3.0 代码直驱真机
  （当前会话驻留 MCP 仍为 v1.2.0，已绕开），证据见 `verification/v1.3.0_real_machine_20261202.json`：
  - `connect COM6` 握手 0.15s 成功（IDN `ITECH,IT6721,1707220063,V01.67`）；
  - `set 12V/1.5A` 写入生效；
  - `output(true)` 不再报「串口未连接」（症状②消除）；
  - **连续两次 `status`：`connected=True` 保持（症状①消除）且 `v=11.933 / 11.946V` 真值**
    （v1.2.0 同场景报 0.01V 冻结假值）；
  - **强制内部断开后 `status` 经 `_ensure_connected` 自动重连成功（症状③消除）**，
    重连后 `v=11.946V`；
  - 收尾 `output(false)`，J-Link VTref=0.000V 独立确认板子掉电。
- 判据边界：本验证覆盖「输出开启时的 status 真值 + 断连自动重连」两条核心路径；
  watchdog 20s 空闲释放的真机路径未单独触发（sim 已验证），不影响本版修复结论。

### Changed（Token 优化，参考 Jlink-MCP 的 action 合并手法）
- **TOOLS 列表 20 → 10 个**（agent 可见 token 约减半），description 压成一行：
  - `set_voltage` / `set_current` / `apply` → `it6721_set(v?, i?)`；
  - `autotune_configure/set/nudge/start/stop` → `it6721_autotune(action=…)`；
  - `sequence_set_steps/run/stop/pause` → `it6721_sequence(action=…)`；
  - `record_start/stop` → `it6721_record(action=…)`。
- **DISPATCH 保留全部 14 个旧工具名作别名**（不进 TOOLS 列表）：旧调用不破坏，
  本次是「接口兼容 + token 减半」，不是删除能力。
- 全局锁守卫按合并工具的 `action` 判定，急停类（output off / 各 `action=stop`）仍放行。

### Deprecated（不删除，仅从 TOOLS 列表隐藏）
- `it6721_set_voltage` / `it6721_set_current` / `it6721_apply` → 用 `it6721_set`。
- `it6721_autotune_*`（5 个）→ 用 `it6721_autotune(action=…)`。
- `it6721_sequence_*`（4 个）→ 用 `it6721_sequence(action=…)`。
- `it6721_record_*`（2 个）→ 用 `it6721_record(action=…)`。
  以上旧名仍可通过 DISPATCH 调用（向后兼容），但不再出现在 `tools/list`。

### 验证（13/13 + 5/5 全 PASS，sim 模式，不碰真机）
- 功能 13/13：`version=1.3.0`、tools/list=10、**status 后仍 connected=True（核心）**、
  output 不报未连接、新合并工具与旧别名均可用、全局锁急停语义正确、
  **watchdog 释放后 status 自动重连（pre=False→post=True 核心）**。
- APP 锁兼容 5/5：字段一致、双向可见、MCP 持锁 APP 被拒、APP 释放后 MCP 可接管。
- `python -m py_compile` exit=0。

### Source
- 根因定位：`C:/00_BreezeKitte/00_WorkBuddy_Database/02_电机控制/IT6721串口断连根因定位_20261202.md`
- 用户指令：2026-12-02「如果选 C 不影响 APP 就走 C，token 优化参考 Jlink-MCP」。

---

## [it6721-control/v1.1.0] - 2026-11-14

### Changed
- **去除个人环境依赖（可分享给他人的关键）**：新增跨平台启动器 `scripts/it6721_mcp_launcher.{bat,sh}`，自动探测 Python 解释器（优先 WorkBuddy 自带 `~/.workbuddy/binaries/python/versions/*/python.exe`，其次系统 PATH 的 `python`/`py`），并基于启动器自身目录定位 `it6721_mcp.py`。
- 示例连接器配置 `examples/it6721-control.mcp.json` 的 `command` 由写死的 `python` + `C:\Users\<你的用户名>\...` 改为指向启动器，用户只需替换 `<你的用户名>` 即可，**无需手动改 Python 版本或脚本绝对路径**。
- README 安装步骤去掉「手动改 args 路径」与「python 必须在 PATH」提示；`command` 说明改为启动器自动探测。
- `it6721_mcp.py` 的 `serverInfo.version` 由 `1.0.0` 升到 `1.1.0`。

### Notes
- MCP 名称 `it6721-control` 保持不变：当前系统中**没有**与之重名的其他 MCP，无辨识冲突（命名规则仅要求"唯一可辨识"，本名已满足）。
- 其余代码零改动：MCP 服务本就基于 `__file__` 相对定位内嵌 `it6721/` 包与 `~/it6721_recordings` 数据目录，已具备可移植性。

---

## [it6721-control/v1.0.0] - 2026-11-10

### Added
- 初始发布：`it6721-control` Skill + 纯标准库 stdio MCP 服务。
- 内嵌 `it6721` 控制引擎 **v2.2.2**（零第三方依赖，自包含，默认即可运行）。
- **20 个 MCP 工具**：端口枚举、连接/断开、参数读写、输出控制（含急停）、自动微调（递增/递减/往复/跳跃）、多步序列、CSV 记录、全局锁、状态诊断。
- **三重安全边界**（继承自引擎，不可绕过）：量程 0–60 V / 0–8 A / ≤180 W；写帧前的 20H 远程模式应答链路门；全局锁。
- 内置 `sim` 模拟器，无需硬件即可演示与自测。
- 全源码 MIT 许可 + 逐文件 SPDX 头（`# Copyright (c) 2026 BreezeKitte` / `SPDX-License-Identifier: MIT`）。

### Notes
- 工具在 WorkBuddy 中暴露为 `mcp__it6721-control__it6721_*`（服务名与工具前缀重复出现 `it6721`，功能不受影响；未来可去掉工具声明前缀）。
- JLink 为第三方 npm 包，本仓库未纳入源码；后续可加 `jlink/` 子项目提供配置模板。
