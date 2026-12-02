# Jlink-Live-Monitor 设计说明

> 在线监控 skill + MCP：运行时（attach 风格）观测 Cortex-M 固件。
> 版本 0.1.0 · 2026-11-20 · 纯静态开发验证，不连真机、不碰硬件、不改 mcp.json。

---

## 1. 它解决什么问题

S32K144 FOC 调试中反复出现三类错误：

1. **手算结构体 offset 出错**：把 `previous_applied_voltage` 读成 `step_count`，造出"−0.86V 电压偏置"假根因；把 observer theta 读成 40。
2. **手工执行 J-Link 时序出错**：漏掉 `g` 前的等待、或在 `g` 之后误 `connect`/`halt`，导致复位或 PDB SEQERR 伪影。
3. **判据误用**：把观测器 `omega/theta` 当成"电机真转"，误判。

本 skill 把这三件事固化为**代码守卫**：一次 `connect` 的常驻会话 + 状态机 + DWARF 自动布局 + 真转判据提示。

## 2. 与 jlink-commander 的边界（增量在哪里）

先做了只读审计：`jlink-commander` 已提供以下**原子能力**（本 skill 一行都不重实现）：

| 已有工具 | 覆盖的在线监控环节 |
|---|---|
| `jlink_session_open/exec/status/close` | 一次 connect 的持久会话、NoHalt 读写、在线写 RAM |
| `jlink_nohalt_sample` | 稳态 N 帧 NoHalt 采样、可选 A/B 写、CSV/JSON 输出 |
| `jlink_read_memory` / `jlink_write_ram` | 单次 NoHalt 读 / 同会话写+读回 |
| `jlink_parse_struct` | 按 DWARF 布局缓存解析内存为带字段名的表（三层自检） |
| `jlink_dwarf_resolve` / `dwarf_layout.py` | 全局/成员绝对地址解析 |
| `jlink_hw_status` | VTref 供电预检 |
| `scripts/parse_memory.py` / `core.py` / `session.py` | 可复用的解析、mem 解析、会话实现 |

**本 skill 的增量 = 编排层 + 状态机 + 防错守卫**（不是新原子工具）：

- 把"上电确认→connect(go=false)→Sleep→g"封装为**一个原子工具** `monitor_session_start`，
  内含显式状态机；用户不必记时序，也不可能漏步/乱序。
- **g 之后禁止 connect/halt 的守卫**进状态机（`state.py:guard_command`），
  任何危险命令被拒绝并记录，而不是靠人自觉。
- **字段名 + 时间戳的时间序列**：`monitor_sample` 直接返回 `{values: {字段名: 值}, t_ms, timestamp}`，
  不再让用户拿裸 hex 去手工 parse；长度一律从 `byte_size` 读（R12）。
- **长时间记录** `monitor_record`：波形落盘 CSV/JSON，响应只回预览，避免撑爆 token。
- **真转判据守卫** `monitor_guard`：把 R11 铁律写成结构化输出，工具**永不自动确认真转**。

复用方式：`scripts/live_monitor/bridge.py` 把 `jlink-commander/scripts` 插入 `sys.path`，
导入 `parse_memory` / `core` / `session` / `resolve_exe` / `resolve_elf`，通过依赖注入交给本 skill 的逻辑层。
找不到时给出清晰错误与安装步骤，**不复制任何代码**。

## 3. MCP 工具清单

注册名：`Jlink-Live-Monitor`（与 `Jlink-Commander` 区分）。

| 工具 | 作用 | 碰真机 |
|---|---|---|
| `monitor_selftest` | 9 项无真机自检（状态机/守卫/采样结构/长度防错/A-B/CSV） | 否 |
| `monitor_session_start` | R10 时序原子封装，进入 RUNNING | 是 |
| `monitor_sample` | 按 DWARF 布局周期采样，返回带字段名+时间戳时间序列 | 是 |
| `monitor_record` | 长时间记录到 CSV/JSON（path 为前缀） | 是 |
| `monitor_write_ab` | 同会话在线写 RAM + 读回验证（R6） | 是 |
| `monitor_guard` | 真转判据守卫（Hall 翻转 + 观测器量，标注 omega/theta 非判据） | 是 |
| `monitor_stop` | 关闭会话（resume_cpu 可选） | 是 |
| `monitor_status` | 会话状态/命令数/被拦截命令数 | 否 |

## 4. 关键设计

### 4.1 R10 状态机（state.py）
状态：`NEW → POWER_CONFIRMED → HALTED → SETTLING → RUNNING → STOPPED`。
- `start()` 只在 `power_confirmed=true` 时推进；未确认供电时不打开 JLink 进程。
- 发 `g` 后进入 RUNNING，之后 `guard_command()` 拒绝所有 reset/halt 类命令。
- backend 可注入：`JLinkBackend`（真实）/ `MockBackend`（selftest）。

### 4.2 采样数据防错（sampling.py + parse_memory）
- `build_regions()`：`length` 省略自动取 `byte_size`；给小于 `byte_size` 的值直接 `LengthError`。
- `capture_series()`：每帧 `mem <addr>,<read_len> NoHalt`，经真实 `parse_struct_bytes` 解析，
  读回不足 `byte_size` 报 `LengthError`；复用三层自检（长度/越界/非法 float）。
- 字段名来自 DWARF `field.path`，多地区自动加 `<region>.` 前缀。

### 4.3 判据守卫（monitor_guard）
`verdict` 永远包含：
- `auto_confirmed_true_rotation: false`
- `requires_user_site_confirmation: true`
- `iron_rule`: "omega/theta 不是真转判据；Hall 连续翻转 + 用户现场看/听才是终判据"

## 5. 依赖与跨机器安装

**依赖清单**
- Python 3.10+（Windows 启动器自动探测 WorkBuddy 自带 Python，其次系统 PATH）。
- 同机 `jlink-commander` skill（提供会话、DWARF、mem 解析与 vendor 依赖）。
- `pywinpty` / `pyelftools`：复用 `jlink-commander/vendor/` 的 wheel 离线自举，不联网。
- J-Link Commander 可执行文件（`JLINK_EXE` 可覆盖，否则自动探测最新 SEGGER 安装）。

**安装步骤（另一台机器）**
1. 把本目录整个复制为 `~/.workbuddy/skills/jlink-live-monitor`。
2. 确认 `~/.workbuddy/skills/jlink-commander` 已安装（本 skill 不复制其代码）。
3. 若 jlink-commander 不在默认位置，设 `JLINK_COMMANDER_SKILL_DIR` 指向它的 `scripts` 目录。
4. 复制 `examples/jlink-live-monitor.mcp.json` 到 `~/.workbuddy/Jlink-Live-Monitor.json`，
   把其中 `command` 改为本机 launcher 绝对路径，并同步列入 `~/.workbuddy/mcp.json`（如需）。
5. 连接器管理页 Trust 启用 `Jlink-Live-Monitor`。
6. 先调 `monitor_selftest` 确认 9/9 通过，再上真机。

## 6. 验证结果（本次静态验证）

| 项目 | 结果 |
|---|---|
| `py_compile` 所有 `.py`（主入口 + 4 模块） | 通过 |
| 无真机 `selftest`（`python scripts/live_monitor/selftest.py`） | **9/9 通过** |
| stdio JSON-RPC 握手 / `tools/list` / `tools/call` | 通过，8 个工具全部注册 |
| `monitor_selftest` 经 MCP 调用 | `passed=9, total=9, ok=true` |
| 复用真实 `jlink-commander.core` 的 mem 解析链路 | 通过（selftest 内验证） |

9 项 selftest 明细：上电确认守卫、R10 命令序列、g 后禁 connect/halt（7 种命令全拦截）、
未 start 拒绝采样、采样数据结构（字段名/时间戳/值）、长度不足防错（手工短 length + 读回不足）、
A/B 写后读回、CSV/JSON 记录、复用真实 core 解析。

未做（按边界）：不连真机、不上电、不打开 JLink.exe、不改 jlink-commander、不改工程源码、不改 mcp.json。
真机回归需在用户台架上按第 3 节流程执行。

## 7. 文件结构

```
jlink-live-monitor/
├── SKILL.md
├── README.md                        本设计说明
├── CHANGELOG.md
├── examples/jlink-live-monitor.mcp.json
└── scripts/
    ├── jlink_live_monitor_mcp.py     MCP 入口：TOOLS + DISPATCH + stdio
    ├── jlink_live_monitor_mcp_launcher.bat / .sh
    └── live_monitor/
        ├── __init__.py
        ├── state.py                  R10 状态机 + g 后守卫 + MockBackend
        ├── sampling.py               采样/记录/A-B 纯逻辑（依赖注入）
        ├── bridge.py                 sys.path 复用 jlink-commander
        └── selftest.py               无真机单元测试
```
