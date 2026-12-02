---
name: jlink-live-monitor
slug: jlink-live-monitor
displayName: "J-Link 在线监控"
version: "0.2.6"
description: "This skill should be used when a task needs runtime (attach-style) observation of a Cortex-M firmware through J-Link — e.g. S32K144 FOC live monitoring. Two channels: (1) Commander text-command channel with enforced R10 timing (power confirm -> connect(go=false) -> settle -> g -> NoHalt forever), DWARF-named field sampling at 5-10 Hz, CSV/JSON waveforms, online A/B writes, and 'true rotation' guard (Hall toggling + user site, NOT omega/theta); (2) NEW HSS high-speed channel via ctypes direct JLink_x64.dll, JLINK_HSS_* background sampling at kHz rates (model-dependent) with microsecond timestamps; connect once with NORMAL reset, then repeated start/stop capture without reconnect or MCU reset. Trigger on 在线监控, 运行时观测, attach 调试, 不停机采样, NoHalt, R10 时序, 真转判据, Hall 翻转, 波形记录, 在线 A/B, 电机在线调试, HSS, 高速采样, 高频波形, J-Scope 替代."
agent_created: true
---

# J-Link 在线监控（Jlink-Live-Monitor）

## Purpose

把"观察**正在运行**的 Cortex-M 固件"这件事，从一串需要手工记忆、反复执行的
J-Link 时序，封装成**两条通道 + 11 个 MCP 工具**。

⚠ **能力边界（R15，采用前必读，2026-11-29 核实）**：
- **Commander 通道**（`monitor_*`）：5–10 Hz，逐点 Python→PTY→Commander 往返，
  **只能看慢变量**（速度环/状态机），看不了 10 kHz 电流环波形。
- **HSS 通道**（`hss_*`）：DLL 直连 `JLink_x64.dll`，进程内批量采样，µs 时间戳，
  **采样率上限看探针型号**：普通 J-Link 1 kHz@10 变量 / Pro·Ultra+ 单变量 >10 kHz
  （SEGGER 官网 J-Scope Model comparison）。超出型号上限的请求会被硬件降采样。
- HSS **DLL 独占探针**，与 Commander 会话二选一；与 Keil 调试器并存官方仅对 J-Scope
  自家工具承诺，第三方 DLL 未承诺（需实测）。
- HSS 属 **J-Link SDK 授权范围**（付费）；J-Scope 免费随 J-Link 软件包提供。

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

### 轻量分享模式（只给 HSS、降低本地依赖与 token）
拷给其他人时不必装 `jlink-commander`：用 `scripts/jlink_hss_only_launcher.bat/.sh`
（内部传 `--hss-only`）注册成独立 MCP `Jlink-HSS`，配置见 `examples/jlink-hss-only.mcp.json`。
该模式**只暴露 3 个 `hss_*` 工具**，不加载 bridge / pywinpty / pyelftools；
`find_jlink_dll` 跨平台按版本自动选最新，可用 `JLINK_DLL_PATH` 指定。
唯一外部条件 = 对方机器已装 SEGGER J-Link 软件包（DLL 不可随包分发）。
完整模式不变，仍用原 launcher 注册 11 个工具。

### 典型流程（务必照顺序）
1. `monitor_selftest` — 无真机自检（12 项，含 R10 状态机、g 后禁 connect 守卫、HSS JSON/字段解析）。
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

### HSS 高速通道（看电流环波形用这条）

```text
0. 先 monitor_stop 关闭所有 Commander 会话（DLL 独占探针，不能并存）
1. hss_session_start(power_confirmed=true, device="S32K144", settle_ms=1800,
                     serial_number=507004016)   # 多个探针/Unknown driver 时必填 SN
   → 内部 JLINKARM_OpenEx(NULL,NULL) → ExecCommand(弹窗抑制 + Device=S32K144)
   → TIF_Select(1=SWD) → Speed → SetResetType=0(NORMAL) → Connect → Sleep → Go
   → 连接时复位一次拿确定起点（与 J-Scope 一致）；返回 capabilities + SN/HW/DLL 版本
2. hss_capture(blocks=[{addr:"0x20000364", num_bytes:388, struct:"FOC_Controller", name:"s_foc"}],
               period_us=100, duration_s=1, path="C:/tmp/hss_wave", fmt="both",
               axf=".../xxx.axf", layout_path=".../foc_layout.json")
   → 返回 measured_rate_hz（实测帧率，以此为准）、µs 时间戳样本、命名字段、落盘 CSV/JSON
   → 可反复调用：内部 HSS_Stop 只停采样，不重连、不复位 MCU（等同 J-Scope 的 Stop/Start）
3. hss_stop() → 关闭会话 + JLINKARM_Close，释放探针独占
```

**HSS 与普通通道的选择判据**：看速度环/状态机/慢变量 → `monitor_*`（够用、免 DLL 授权）；
看电流环/开关纹波/抖振/高频动态 → `hss_*`（且探针需 Pro/Ultra+ 才有 >10 kHz）。

### 两条通道功能对照（能不能互相替代）

| 能力 | Commander 通道 `monitor_*` | HSS 通道 `hss_*` |
|---|---|---|
| 采样率 | 5–10 Hz（逐点命令往返） | 请求 1–10 kHz，上限看探针型号，实测为准 |
| 时间戳 | 主机侧毫秒级 | 探针侧 µs 级 |
| 字段名解析 | 自动（DWARF + byte_size 校验） | v0.2.2 起同样自动（`struct` + `axf`/`layout_path`） |
| 在线写参数 A/B | ✅ `monitor_write_ab`，写后读回 | ❌ HSS 只读，无写通道 |
| 状态机 / 真转守卫 | ✅ `monitor_guard`（Hall + 用户现场） | ❌ 无 |
| 会话内反复采样 | ✅ | ✅（Stop/Start 不重连、不复位） |
| 连接行为 | connect 时 NORMAL 复位一次 | connect 时 NORMAL 复位一次（与 J-Scope 相同） |
| 探针占用 | 独占，与 HSS 二选一 | 独占，与 Commander 二选一 |
| 授权 | 随 J-Link 软件包 | HSS 属 J-Link SDK，商用需 SEGGER 许可 |

**结论**：HSS **不能**完全替代 Commander。它只是把"读波形"这一件事做快；在线写参数、
真转守卫、慢变量状态机观测仍必须保留 `monitor_*`。实际用法是同一调试会话里按需求切换通道，
不是卸载其中一条。

**Cortex-M attach 语义更正（v0.2.2）**：`SetResetType(7)` 不是 No reset，而是
ADI_HALT_AFTER_KERNEL（会 SYSRESETREQ）；"Type 3: no reset" 只属于 ARM7/9。
本项目实证：跳过 connect 复位会让 S32K144 在 `g` 后 800 ms 内 SLOCKUP。
所以"不复位附着到正在跑的 MCU"在本板上不可用；正确做法就是连接一次、期间反复采样。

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
