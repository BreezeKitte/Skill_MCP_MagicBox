---
name: jlink-live-monitor
slug: jlink-live-monitor
displayName: "J-Link 在线监控"
version: "0.1.0"
description: "This skill should be used when a task needs runtime (attach-style) observation of a Cortex-M firmware through J-Link Commander — e.g. S32K144 FOC live monitoring. It wraps the R10 timing (power confirm -> connect(go=false) -> settle -> g -> NoHalt forever) into an enforced state machine, samples DWARF-named structure fields into timestamped time series, records long waveforms to CSV/JSON, does same-session online A/B RAM writes with readback, and guards the 'true rotation' verdict (Hall toggling + user site, NOT omega/theta). Trigger on 在线监控, 运行时观测, attach 调试, 不停机采样, NoHalt, R10 时序, 真转判据, Hall 翻转, 波形记录, 在线 A/B, 电机在线调试."
agent_created: true
---

# J-Link 在线监控（Jlink-Live-Monitor）

## Purpose

把"观察**正在运行**的 Cortex-M 固件"这件事，从一串需要手工记忆、反复执行的
J-Link Commander 时序，封装成一个**不可越界的状态机 + 8 个 MCP 工具**。

它解决三个反复出现的痛点：
1. 手算结构体 offset / 读一半内存 → 读出假数据（R12）；
2. 手工执行 R10 时序时漏步/乱序，或在 `g` 之后误 `connect`/`halt` → 复位或打断 ISR（R10/B22）；
3. 把观测器 `omega/theta` 当成"电机真转" → 误判（R11）。

**本 skill 不重实现原子工具**：J-Link 会话、NoHalt 读、写 RAM、DWARF 解析、
mem 输出解析全部通过 `sys.path` 复用同机的 `jlink-commander` skill。
本 skill 只做"在线监控"这一层的编排、防错与判据守卫。

## When to use
- 需要在固件运行时观测全局变量 / 结构体字段（电流、速度、观测器角度、状态机），且不能 halt ISR。
- 需要带**字段名 + 时间戳**的时间序列，或长时间记录电流/速度波形供事后分析。
- 需要在同一会话里在线改一个 `volatile` 变量做 A/B，且要写后读回验证。
- 需要判断"电机是否真转"，并希望工具明确提醒判据边界。

不适用：烧录、擦除、读 CPU 寄存器、HardFault 解码——这些用 `jlink-commander` 的原工具。

## How to use

MCP 服务以 **`Jlink-Live-Monitor`** 注册名（与 `Jlink-Commander` 不同，避免冲突），
stdio 传输，连接器配置示例见 `examples/jlink-live-monitor.mcp.json`。
把示例中的 `command` 改成你本机 `scripts/jlink_live_monitor_mcp_launcher.bat`（Windows）
或 `.sh`（POSIX）的绝对路径，然后在连接器管理页 **Trust** 启用。
工具以 `mcp__Jlink-Live-Monitor__monitor_*` 形式暴露。

### 典型流程（务必照顺序）
1. `monitor_selftest` — 无真机自检（9 项，含 R10 状态机与 g 后禁 connect 守卫）。
2. **外部确认供电**：`mcp__Jlink-Commander__jlink_hw_status` 读 `VTref > 1V`，
   或用 `it6721-control` 确认 `output=true / link_lost=false`。本 skill 不碰电源。
3. `monitor_session_start(power_confirmed=true, settle_ms=1800)` —
   一次性完成 `connect(go=false) → Sleep → g`，进入 RUNNING。
4. `monitor_sample(regions_spec=[{struct:"FOC_Controller", global:"s_foc", addr:"0x..."}], duration_s=2, interval_ms=200)`
   — 按 DWARF 布局返回带字段名的时间序列。
   或 `monitor_record(path="C:/tmp/foc_wave", fmt="both", ...)` 长时间记录到文件。
5. `monitor_write_ab(addr="0x2000....", value="1.5", width=4)` — 同会话写后读回（R6）。
6. `monitor_guard(hall_addr="0x40...", regions_spec=[观测器])` — 真转判据守卫。
7. `monitor_stop(resume_cpu=false)` — 安全停机；要固件继续跑则 `resume_cpu=true`。

`monitor_status` 可随时查看会话状态、已执行命令数、被守卫拦截的命令数。

## Safety envelope（铁律，违反会误判或制造硬件伪影）

- **R10：`g` 之后绝不 connect/halt。** 状态机进入 RUNNING 后，
  `connect / h / halt / r / reset / regs / SetBP / SetWP` 全部被拒绝并记录；
  只有 `mem ... NoHalt`、`wN`、`Sleep`、`g` 可通过。采样全程 NoHalt。
- **R11：真转判据守卫。** `omega/theta/appState` **不是**电机真转的判据。
  `monitor_guard` 输出的 `verdict.auto_confirmed_true_rotation` 永远是 `false`；
  终判据 = **Hall 位连续翻转 + 用户现场看/听**。工具只提供 Hall 翻转证据，不代替人下结论。
- **R12：长度从 DWARF byte_size 读，禁止手算。** `regions_spec.length` 省略即自动取
  `byte_size`；若手工给小于 `byte_size` 的值直接报错。复用 `parse_memory` 的三层自检
  （总长不足 / 字段越界 / 非法 float）。
- **只 connect 一次。** 会话占用探针期间，不要混用 `jlink-commander` 的一次性
  `jlink_*` 工具（它们会各自 spawn 新 JLink.exe 抢探针）。
- **电源归 `it6721-control` / 用户管。** 本 skill 只在 `power_confirmed=true` 时启动，
  不打开程控电源、不碰硬件电源开关。
- **MCP 重启后会话丢失**：`monitor_status` 会如实报 `alive=false`，需重新 start。

## 依赖与共享

- 复用同机 `jlink-commander` skill 的 `scripts/`（默认 `~/.workbuddy/skills/jlink-commander/scripts`，
  可用环境变量 `JLINK_COMMANDER_SKILL_DIR` 覆盖），通过 `sys.path` 引用，**不复制代码**。
- 第三方依赖 `pywinpty` / `pyelftools` 复用 `jlink-commander/vendor/` 的 wheel，
  由其 `bootstrap.ensure_deps()` 离线自举到 `.deps/`，不联网、不装系统 Python。
- 核心逻辑只用 Python 标准库；`selftest` 完全不依赖上述模块也能跑。
- 跨机器安装步骤、能力清单与验证结果见 `README.md`。
