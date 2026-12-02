---
name: jlink-commander
description: "This skill should be used when a task needs to drive an ARM Cortex-M target through J-Link Commander (NOT J-Link GDB) — flashing firmware, live-reading global variables / struct fields from RAM while the core keeps running (NoHalt), single-variable A/B tuning by writing RAM in the same Commander session, or parsing DWARF from an .axf/.elf to resolve absolute addresses after code changes. Trigger on mentions of J-Link, JLink, Commander, 烧录, 在线采样, 读内存, NoHalt, 改 RAM 变量, 不停机观测, 无感/观测器调试, or any Cortex-M live-debug task that must avoid halting the firmware's ISR."
agent_created: true
---

# J-Link Commander 调试技巧

## Purpose
把在 S32K144 FOC 电机控制（以及其它 Cortex-M 工程）调试中沉淀下来的 **J-Link Commander
实战技巧** 封装成 Skill + 纯标准库 Python MCP，让任意 WorkBuddy 任务都能：
- 烧录固件（`loadfile`）；
- **不停机**读取固件运行时的全局变量 / 结构体字段（NoHalt 读 RAM，绝不 halt 内核）；
- 在同一 Commander 会话内写 RAM 做在线单变量 A/B（规避 `connect` 复位冲掉独立写入）；
- 用 DWARF（.axf/.elf）自动解析全局/成员绝对地址，改结构后无需手写死地址。

底层永远是 **J-Link Commander 脚本 + `JLink.exe`**，**绝不使用 J-Link GDB**——GDB 会
halt 内核、冻住电机控制 ISR，导致 PDB 序列错误等伪影（见 references/jlink_reference.md §2 B22）。

## When to use
- 需要烧录 / 复位 Cortex-M 目标。
- 需要在固件**运行**时读取变量（观测器角度、电流、状态机、故障标志等），且不能打断 ISR。
- 需要在线改一个 `volatile` 配置量做单变量对照，而不重烧固件。
- 改完源码/结构后，需要重新解析全局变量地址（DWARF）。

## How to use
MCP 服务以 **`Jlink-Commander`** 注册名（注意大写 C，与系统里另一个 `jlink` node MCP 区分）
写入 `~/.workbuddy/Jlink-Commander.json`（并同步列入中央 `~/.workbuddy/mcp.json`），stdio 传输。
用户在连接器管理页 **Trust** 启用后，工具以 `mcp__Jlink-Commander__jlink_*` 形式暴露，直接按完整名调用。

典型流程：
1. `jlink_selftest` — 自检 JLink.exe 是否存在、版本探针（不连真机）、pyelftools 是否就绪。
2. `jlink_hw_status` — 台架动作前电源预检：读 `VTref`/`ITarget`（probe 在 USB 即可，无需目标供电）。
3. `jlink_dwarf_resolve` — 解析 `.axf` 拿到全局基址与成员偏移（R6 地址重算，必须在改结构后做）。
4. `jlink_nohalt_sample` — 核心：给定 `axf`+`regions_spec`（或显式 `addr_map`），稳态
   NoHalt 采样 N 帧，输出 CSV/JSON；可带 `writes` 做同一会话内的在线单变量 A/B。
5. `jlink_write_ram` — 同会话写 RAM 字并读回校验（B20 铁律）。`width` 取 1/2/4/8 映射到 w1/w2/w4/w8。
6. `jlink_read_memory` — 单次读内存，默认 NoHalt；`width` 取 8/16/32 映射到 mem/mem16/mem32。
7. `jlink_flash` — 烧录；烧录后**务必 `jlink_verify_flash` 读回校验（R6）**。
8. `jlink_save_memory` — `savebin` 把内存区间存成 .bin（离线分析 / Flash 备份）。
9. `jlink_erase_flash` — `erase` 整片或区间擦除（烧录前清保护扇区时用）。
10. `jlink_read_registers` — `regs` 读 CPU 寄存器；**会隐式 halt 内核**，仅故障/断点后或非实时场景用（见 B22）。
11. `jlink_exec` — 执行任意 Commander 命令列表（RSetType / exec / SetBP 等高级用法走这里）。
12. `jlink_halt` — `connect → h` 冻结内核（**停电机**，仅已停/故障后可接受短暂冻结时用）。
13. `jlink_reset` — `connect → r → [g]`，`reset_after=true`（默认）末位 g 释放内核跑起来。
14. `jlink_resume` — `connect → g` 释放内核，电机恢复运行。
15. `jlink_read_fault_registers` — 读并解码 CFSR/HFSR/DFSR/MMFAR/BFAR，定位 HardFault / 总线 / MemManage 根因；默认 NoHalt 不冻结内核（B22）。
16. `jlink_session_open` — **持久会话·开**：启动常驻 `JLink.exe`（ConPTY 后端）→ device/si/speed
    → connect →（go 时）g。整个调试过程只 connect 这一次，之后用 exec 反复读写**都不会再复位**
    （B27）。connect 自身按 J-Link 默认 reset type NORMAL 会复位一次，这是必要且正确的起点。
17. `jlink_session_exec` — **持久会话·执行**：在同一条连接里按序执行命令（`mem ... NoHalt`、`w4`、
    `Sleep`、`g`、`h`、`Regs`），返回每条输出。跨工具调用的"读一次→判断→再读"就靠它。
18. `jlink_session_status` — **持久会话·状态**：存活秒数 / 已执行命令数 / 最后一条命令；不传
    `session_id` 列出全部。MCP 重启后会话丢失，此工具会如实报 `alive=false`。
19. `jlink_session_close` — **持久会话·关**：（可选 g）→ q → 终止进程。安全停机传 `resume=false`，
    或先断电再关。会话占用探针期间不要混用其它一次性 `jlink_*` 工具。

命令速查与每条命令的实测语法见 `references/jlink_reference.md`（§6 收录宽度读写、savebin/
verifybin/erase、ShowHWStatus、regs/断点、RSetType/exec 等常用命令）。

完整命令速查、铁律（B20/B21/B22…）、标准工作流与可移植方法见
`references/jlink_reference.md`。

## Safety envelope（必须遵守）
- **禁用 J-Link GDB**：所有读/写走 Commander，不允许 `halt` 内核的稳态采样（`jlink_nohalt_sample`
  默认 `halt=false`，加 `NoHalt` 读内存）。
- **同会话写读**（B20）：写 RAM 必须在 `connect` 之后的同一会话里完成读回，否则下一次
  `connect` 会复位冲掉写入。需要**跨调用连续观测**（尤其是观察正在跑电机的固件）时，
  用 `jlink_session_*` 持久会话（B27），一次 connect 之后全程不复位。
  ⚠ **不要用"空 `ResetTarget()` 脚本跳过复位"**：已实机证伪——跳过复位后 halt 把固件打断在
  脏状态，`g` 恢复 800ms 内即 LOCKUP（`RCM_SSRS=0x200`），比复位更糟。
  脚本仅留作证伪档案：`scripts/attach_noreset_DISPROVED.JLinkScript`。
- **地址靠 DWARF**（R6）：改结构后旧地址漂移，必须用 `jlink_dwarf_resolve` 重算，禁止写死。
- **🔴 字段偏移禁止手算（R12，2026-11-20 血泪铁律）**：读回 hex dump 后，**绝对不许手工数
  十六进制字节算字段 offset**——已在 s_foc / observer_state / startup_state 上各错一次
  （偏移 4 字节），直接造出"电压偏置 −0.86V"这种不存在的根因，浪费大量上电轮次。
  必须用 `scripts/parse_memory.py` 从 DWARF 自动解析：
  ```bash
  python3 scripts/parse_memory.py <hex字符串或mem读回文件> <结构体名> --base 0xADDR [--axf ../xxx.axf]
  ```
  自带三层自检：①长度不足明确报"缺 N 字节"（不再有 buffer 越界误判）②逐字段越界检查
  ③float NaN/Inf/|v|>1e6 当场警告。改了 axf 必须重生成 `foc_layout_*.json`（带 axf sha256，
  不一致会拒绝解析）。详见 `scripts/STRUCT_PARSE_README.md`。
- **电源归 it6721-control 管**：本 skill 不碰程控电源；台架动作前/后由 it6721-control
  确保 `output=false` 并读回 `link_lost=false`。任何烧录/写 RAM 前先确认前置条件
  （镜像存在且 sha 一致、接线正确、电源状态已知）。
- **依赖自带、离线自举**：`vendor/` 里随 skill 一起打包了 `pywinpty`（cp310/cp311/cp312/cp313
  四份 win_amd64 wheel）与 `pyelftools`（`py3-none-any`，纯 Python）。MCP 启动时
  `jlink_commander.bootstrap.ensure_deps()` 会**按当前解释器版本**把它们装进
  `skill/.deps/py3XX/`（`pip install --no-index --target`，不污染系统 Python、不需要管理员权限、
  不需要联网），再把该目录插到 `sys.path` 最前面。pip 不可用时回退为直接解压 wheel
  （wheel 本质是 zip，按 `cp3XX`/`abi3`/`none-any` 标签自行匹配）。
  ⇒ 换台电脑、换个 Python 版本都能直接跑；`pywinpty` 缺失只影响持久会话，
  其余 `jlink_*` 工具照常工作。
- **`regs`/`SetBP`/`SetWP` 会 halt 内核**：`jlink_read_registers` 与 `jlink_exec` 里的
  断点/观察点命中即冻结 Cortex-M 内核。仅在固件已停（故障/断点后）或可接受短暂冻结时
  使用；**电机 ISR 活跃时禁用**（B22：halt → PDB SEQERR 伪影）。
- **烧录后必做 R6 读回校验**：`jlink_flash` 之后立即 `jlink_verify_flash`（.hex 自动逐记录
  比对），`all_match=true` 才判有效；任一条不符立即停，不轻信 "loadfile 成功"。

## 在线读结构体的标准流程（R10 + DWARF 闭环，必须照做）
读运行时结构体字段（如 s_foc / 观测器 / 状态机）时，按顺序执行，任一环节跳过都会重蹈覆辙：

1. **确认前置**：先读结构 byte_size（`python3 scripts/dwarf_layout.py <axf> <结构名>`），
   记下要读多少字节。**读的长度必须 ≥ byte_size**——只读一半然后解析是反复踩的坑。
2. **R10 时序**（先上电 halt、后释放）：
   - 电源 `output=true`，等电压稳定；
   - `jlink_session_open(go=false)` → CPU halt 在复位向量（Regs 验证 PC/CycleCnt）；
   - 同会话 `Sleep 1500~2000` 等电源/预驱稳；
   - 同会话 `session_exec(["g"])` 释放，**之后全程 NoHalt 读写，绝不 connect/halt**。
3. **读内存**：`mem 0xBASE,<byte_size+余量> NoHalt`（一个结构一次读全，不要分多次拼）。
4. **解析**：`python3 scripts/parse_memory.py <hex> <结构名> --base 0xBASE`——
   带字段名+类型输出，自检会拦住长度不足/NaN。
5. **判断可信度**：观测器 `omega/theta`、状态 `appState` **不是"电机真转"的判据**；
   真转只认 Hall 位按时间连续翻转 + 用户现场看/听（R11 铁律）。

⚠ 典型反面案例（本 skill 诞生原因）：手算 offset 把 previous_applied_voltage 读成 step_count，
造出"−0.86V 电压偏置"假根因；把 observer theta 读成 40（角度不可能 40，当时没警觉）。
用上面流程可完全避免。

## Notes
- MCP 服务为纯标准库 Python（仅 DWARF 解析可选依赖 pyelftools），与 it6721-control 同范式。
- **自包含 / 零个人环境依赖**：核心模块 `scripts/jlink_commander/`（core/dwarf/selftest）开箱即用；
  Python 由启动器 `scripts/jlink_commander_mcp_launcher.{bat,sh}` 自动探测（优先 WorkBuddy 自带、
  其次系统 PATH），不再写死用户名 / Python 版本路径；J-Link 可执行文件由 `core.resolve_exe`
  **自动探测最新 `JLink_V*` 安装**（环境变量 `JLINK_EXE` 仍可覆盖）。因此分享给他人时只需把
  连接器配置的 `command` 指向其本机启动器路径即可。
- 安装与版本迭代见仓库根 `README.md`：clone → 复制 skill 到
  `~/.workbuddy/skills/jlink-commander` → 复制 `examples/jlink-commander.mcp.json` 到
  `~/.workbuddy/Jlink-Commander.json` → 在连接器管理页 Trust。
