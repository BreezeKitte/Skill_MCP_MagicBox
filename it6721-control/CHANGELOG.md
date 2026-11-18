# Changelog · it6721-control

本项目遵循语义化版本（SemVer）。版本标签使用**仓库内命名空间**格式：`it6721-control/vX.Y.Z`，
以便在本仓库（[`Skill_MCP_MagicBox`](https://github.com/BreezeKitte/Skill_MCP_MagicBox)）内与多个项目独立管理、互不干扰。

---

## [it6721-control/v1.2.0] - 2026-11-18

### 修复（核心：跨会话/跨进程串口争抢）
- **根因**：每个 WorkBuddy 会话各自启动一套 MCP 子进程，旧会话退出不回收；
  串口是进程级独占句柄，一个进程连上 COM6 不释放，另一个会话或上位机就打不开，
  表现为「it6721 调用后**概率性**连接不上」——实为确定性资源竞争。
- **A 事务式释放**：无活跃后台任务（autotune/sequence/record）时，每次工具调用
  结束后立即断开串口并释放锁；下次调用自动重连。串口占用窗口从「整个会话」缩短到「单次调用」。
- **B 空闲兜底**：后台守护线程 `it6721-idle-watchdog` 每 2 s 巡检，空闲超过
  `IT6721_IDLE_TIMEOUT`（默认 20 s）强制释放；持锁期间定期刷新心跳。
- **C 跨进程锁**：连接前写 `%TEMP%/it6721-mcp-locks/com.lock`（字段
  pid/port/wall/proc），与上位机 `it6721/port_lock.py` **共用同一协议**；
  被他人占用时返回明确 `PortBusyError`（含对方 PID 与端口），不再静默失败；
  锁 TTL（`IT6721_LOCK_TTL`，默认 12 s）过期后可安全接管；release 只删自己的锁。
- 修复变量名冲突：会话状态 `_SESS` 与全局操作锁 `_LOCK` 分离（原 `_LOCK` 被覆盖导致
  `KeyError: 'on'`，全局锁失效）。
- 顺带带入 v1.1.0 运行副本已有的 `auto_connect` 签名修复（仓库副本此前是旧签名，
  会抛 TypeError 导致重启后无法重连）——本次已对齐。
- `serverInfo.version` 1.1.0 → **1.2.0**。

### 兼容性
- 环境变量（均可选）：`IT6721_LOCK_DIR` / `IT6721_LOCK_TTL` / `IT6721_IDLE_TIMEOUT`。
  不设则用默认值，与上位机默认一致。
- MCP 进程仍常驻（stdio 协议要求）：**释放的是串口句柄而非进程**，这一点与
  「每次调用 kill server」有本质区别（后者会破坏 MCP 会话，宿主不会自动重建）。

### 验证（2026-11-18）
- 锁协议互通 **6/6**、MCP 生命周期 **5/5**（SIM）、真机 COM6 联调 **5/5**、
  上位机 webui **4/4**（SIM）：合计 **20/20**。
- 真机关键链路：MCP 连 COM6 持锁 → status 后锁释放 → 上位机立刻可占用 →
  上位机持锁时 MCP 明确报 PID → 上位机释放后锁清除。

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
