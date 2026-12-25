# J-Link 服务全景（一手资料核于 2026-12-02）

来源：SEGGER 官网 J-Link / J-Trace / RTT / J-Scope(UM08028) / Ozone / SystemView 页面，
链接见文末。数字均为原文引用；本机实测另标。

## 1. 服务清单（按"是否值得进 MCP"排序）

| 服务 | 本质 | 优点 | 缺点 / 代价 | 本项目适配 | MCP 建议 |
|---|---|---|---|---|---|
| Commander（已覆盖） | 文本命令通道 JLink.exe | 烧录/复位/断点/寄存器/DWARF 万能；离线自举 | 逐点往返 5–10 Hz；halt 会冻 ISR | ✅ 写入/控制/内核 | 保留为 `cmd_*` |
| HSS（已覆盖） | DLL 直连 `JLINK_HSS_*` | µs 时间戳；Ultra 实测 9965 Hz@100µs，上限≈11 kHz | 独占探针；属付费 SDK；只读 | ✅ 高频波形/主数据源 | 保留为 `hss_*` |
| RTT | 目标端环形缓冲 + 调试口 | 双向、无需额外引脚；512B 缓冲可达 3.5 MB/s（Pro 50MHz）/普通 J-Link 1.1 MB/s；代码≈500B ROM+24B/channel | **需在固件里插桩** `SEGGER_RTT_*`；占用 RAM | 替代 UART 日志；本机 V888 导出 RTTERMINAL Control/Read/Write + RTTLogger.exe | **v1.1 已进 MCP**：`rtt`(assess/guide/read)；当前固件无插桩→只给指引 |
| J-Scope | 免费 GUI 波形工具 | HSS 模式免插桩；RTT 模式更快；CSV 导出 | GUI 程序，非 API；12 变量上限(RTT) | ⚠ 与 HSS 重叠，GUI 可视化更强 | 不进 MCP；作为人工核对工具 |
| SystemView | RTOS/中断事件分析 | 时间精度到单 CPU cycle(200MHz 下 5ns)；<2KB ROM/600B RAM，开销<1%；CLI+TCP19050 可自动化（UM08027 §3.14） | 需插桩 SEGGER_SYSVIEW；GUI 独占探针；商用需许可（自用 Friendly License 免费） | 有 OSEK OS、后续 FreeRTOS → 看任务切换/中断嵌套有用；本机有 SystemView.exe | **v1.1 已进 MCP**：`sv`(assess/guide/cli)；当前固件无插桩→只给指引 |
| Ozone | 图形调试+性能分析 | 源码级、profiling、coverage、可脚本自动化 | 需 GUI/许可（PLUS/Ultra/Pro 含免费许可） | ⚠ 分析 HardFault 时有用 | 不进 MCP；列工具箱 |
| J-Flash | 量产/多 Flash 烧录 | GUI+命令行；多 bank | 与 Commander 烧录重叠 | ❌ 单板调试不需要 | 不进 |
| Flasher | 量产离线编程 | 脱机、产线 | 需额外硬件 | ❌ | 不进 |
| J-Link GDB Server | GDB/LLDB/OpenOCD 桥 | 标准化接口 | **用户铁律禁用 GDB**（会 halt 内核） | ❌ | 明确不进 |
| VCOM | J-Link 虚拟串口 | 不用额外 USB-TTL | 需在 Configurator 启用；4 线 JTAG 时不可用 | ⚠ 可替代日志线 | 可选：写进 README |
| J-Trace / ETM 流式追踪 | 指令级 trace | 不限时长全指令流、live coverage/profiling；TPIU 300MHz、trace clock 150MHz、USB3+Ethernet | 需芯片引出 trace 引脚 + 硬件贵；S32K144 是否支持 ETM **未查到一手确认（待查证）** | ❓ 该板大概率只有 SWD/SWO | 暂不采购；见下节 |

## 2. J-Trace 用途（回答用户问题）

官方原文用途：
- "Record complete instruction traces over unlimited periods of time"
- "Analyze runtime behavior with live code coverage and live code profiling"
- "Captures every executed instruction non-intrusively in real time"
- streaming trace：传统探针只有内部 buffer，停下来才传；J-Trace 实时连续送到 PC，
  "instruction tracing of the whole system execution from the startup to its current point"。
- 附带完整 J-Link Pro 授权（含 Unlimited Flash Breakpoints、RTT、Ozone）。

大白话：HSS/RTT 是"看几个变量随时间怎么变"；J-Trace 是"看 CPU 每条指令怎么走、
哪行代码跑了哪行没跑"。抓偶发 HardFault、中断嵌套错乱、代码覆盖率时才是刚需。

**对本项目判断（诚实标注）**：
- 我们痛点是电流环抖/观测器失锁 → 变量波形问题，HSS 已够，J-Trace 不解决。
- S32K144 是否有 ETM trace 引脚：在 SEGGER 支持页与 NXP datasheet 链接**未取到一手确认**
  （datasheet URL 404，SEGGER 页列表被截断）。**标【待查证】，不据此采购**。
- 若未来做 "为什么这句 ISR 没执行 / 中断嵌套顺序" 类问题，再查 NXP S32K144 RM 的
  Debug 章节 + 板子是否引出 trace 针脚，再考虑。

## 2.5 SWD 时钟 × RTT 吞吐实测（v1.3.0，2026-12-26）

**SWD 是两线物理通道（`SWDIO` + `SWCLK`），不是独立上层功能**；12/20MHz 是 SWD 时钟频率，
Commander / HSS / RTT 均复用这条物理链路，探针独占互斥。SEGGER 官方型号上限：
Pro/Ultra `50 MHz`、PLUS/BASE/WiFi `15 MHz`、EDU Mini `4 MHz`；
本机 `J-Link Ultra V7`（S/N 507004016，DLL V9.88）报 `1600 MHz/n (n>=32) => 50000kHz... + Adaptive clocking`。

实测（3s/档、`rtt_capture_boot.py --fast`、交付基线 `38d24f15…a3be`、控制块 `0x200000ec`）：

| SWD 时钟 kHz | 吞吐 B/s | 320B clean 帧 | 解码率 | CLOSED 帧 |
|---:|---:|---:|---:|---:|
| 1000 | 72485 | 0 | 0.0% | 0 |
| 2000 | 143947 | 434 | 32.2% | 349 |
| 4000 | 283322 | 1764 | 66.4% | 1392 |
| 8000 | 557129 | 4302 | 82.4% | 3426 |
| 12000 | 825501 | 6877 | 88.9% | 5422 |
| 16000 | 1076582 | 8893 | 88.1% | 6985 |
| **20000** | **1385327** | **12309** | **94.8%** | **10056** |
| 30000 | 1398417 | 1240 | 9.5% | 750 |
| 50000 | Connect 失败 | — | — | — |

结论：20MHz 为默认最优；30MHz 硬拐点崩溃、50MHz Connect 失败。
真实瓶颈是主机读速不足导致 RTT up-buffer 覆盖撕裂，提频 + `fast` 紧密轮询把读速拉过产帧率后撕裂基本消失。
R10 boot 时序与 `orchestrate` 一条龙编排见 `SKILL.md` 能力边界。

## 3. 统一后工具映射（39 → 16；v1.1 加自动路由 + RTT/SystemView）

v1.1 新增：`jlink_route`（任务原话→通道/工具/前置，纯静态，14/14 用例）、
`rtt`(assess/guide/read)、`sv`(assess/guide/cli)。探针守卫扩展为三方互斥（Commander/HSS/SystemView）。
自动选择两层：SKILL.md 决策表（Agent 直接读，零 token）+ `jlink_route` 运行时路由。

### 旧映射（39 → 13，仍有效）


| 原工具（旧两个 server） | 新工具 |
|---|---|
| jlink_reset / halt / resume | cmd_control(action=…) |
| jlink_read_registers / read_fault_registers | cmd_regs(action=…) |
| jlink_flash / verify_flash / erase_flash | cmd_flash(action=…) |
| jlink_session_open / exec / status / close | cmd_session(action=…) |
| jlink_parse_struct / dwarf_resolve / addr2line / func_info / type_tree / var_location / stack_trace / macro_info | cmd_dwarf(action=…) |
| jlink_write_ram / monitor_write_ab | cmd_write（DWARF global 自动解析） |
| jlink_exec / jlink_build_script | cmd_exec / cmd_build_script |
| monitor_guard | hss_guard（改走 HSS，不再依赖慢速会话） |
| hss_session_start / hss_capture / hss_stop | 同名 hss_* |
| jlink_selftest / monitor_selftest / jlink_hw_status / monitor_status / jlink_session_status | jlink_status(check=…) |

**删减的是"入口重复"，不是能力**：底层模块仍保留，旧 server 可继续用做回滚。

## 4. Token 量化

- 工具数 39 → 16（-59%）；v1.0 曾到 13，v1.1 为自动路由+RTT/SV 加回 3 个。
- 工具描述字符：原约 6000 → 16 条约 2231（-63%）。
- 自动选择主要靠 SKILL.md 决策表（加载 skill 时读一次），不靠反复调路由工具，额外开销近零。

## 5. 一句话建议（v1.1 更新）

**现在就够**：Jlink-MCP 16 工具覆盖全部场景——写/控制/内核/静态（cmd_*）、高频数据与真转（hss_*）、
自动选择（jlink_route）、RTOS 事件与文本日志（sv/rtt，需先插桩）。
**真正解锁 RTT/SystemView 的前置**：给固件加 SEGGER_RTT / SEGGER_SYSVIEW 插桩 → clean 重编 +
读回 hex sha + 重新验收电机控制（属于独立改动，别和 FOC 调参混）。
**不进**：Ozone / J-Flash / Flasher / GDB(禁用) / J-Scope(GUI 与 HSS 重叠)。
**J-Trace**：S32K144 ETM 引脚【待查证】，当前痛点=变量波形，HSS 已够，不据此采购。

## 来源链接
- J-Link：https://www.segger.com/products/debug-probes/j-link/
- J-Trace：https://www.segger.com/products/debug-probes/j-trace/
- Streaming trace：https://www.segger.com/products/debug-probes/j-trace/technology/streaming-trace/
- RTT：https://www.segger.com/products/debug-probes/j-link/technology/about-real-time-transfer/
- RTT Viewer：https://www.segger.com/products/debug-probes/j-link/tools/rtt-viewer/
- J-Scope UM08028：https://kb.segger.com/J-Scope
- Ozone：https://www.segger.com/products/development-tools/ozone-j-link-debugger/
- SystemView：https://www.segger.com/products/development-tools/systemview/
- J-Flash：https://www.segger.com/products/debug-probes/j-link/tools/j-flash/about-j-flash/
