# Changelog · jlink-commander

本项目遵循语义化版本（SemVer）。版本标签使用**仓库内命名空间**格式：`jlink-commander/vX.Y.Z`，
以便在本仓库（[`Skill_MCP_MagicBox`](https://github.com/BreezeKitte/Skill_MCP_MagicBox)）内与多个项目独立管理、互不干扰。

---

## [jlink-commander/v1.4.0] - 2026-11-16

### Added
- **持久会话（4 个新工具，共 21 个）**：`jlink_session_open` / `jlink_session_exec` /
  `jlink_session_status` / `jlink_session_close`。基于 ConPTY（`pywinpty`）维持一个常驻
  `JLink.exe`，**一次 `connect` 之后所有读写走同一条连接，不再复位目标**。
  解掉的长期痛点：每次观测都新建进程 → 每次 `connect` 都 `AIRCR.SYSRESETREQ` → 电机停机、
  状态机回 init、RAM 观测值全被重建。
  实机验证（v2.0.0 2Sh 固件 / 12V 空载 / S32K144）：单会话 9.5s 跑 14 条命令，
  `RCM_SSRS(0x4007F018)` 三次采样**恒为 `0x482`**（只有那一次 connect 的 SW 位）；
  同一会话内写 `switchFaultClear` 使 `appState` 1→2 (ready)、再写 `switchAppOnOff` 尝试启动，
  全程 5 次 `SSRS` 采样**一字未变**。
- `jlink_commander/session.py`：会话实现（读线程 + 队列 + `J-Link>` 提示符同步 +
  ANSI 光标序列/命令回显清洗）。

### Changed
- **B20 结论改写**：从「connect 复位会冲掉独立写入」升级为「connect 必发 `AIRCR.SYSRESETREQ`
  的完整因果链 + 跨调用观测应改用持久会话」。新增 **B27**（持久会话是"不复位观测"的唯一正解）。

### Added（可移植性：拿到就能用）
- `scripts/jlink_commander/bootstrap.py`：**离线依赖自举**。`vendor/` 随 skill 携带
  `pywinpty`（cp310/cp311/cp312/cp313 四份 win_amd64 wheel）+ `pyelftools`（`py3-none-any`）。
  MCP 启动时按**当前解释器版本**装进 `.deps/py3XX/`（`pip install --no-index --target`，
  不污染系统 Python、不需管理员权限、不需联网），并把该目录插到 `sys.path` 最前；
  pip 不可用时回退为**直接解压 wheel**（wheel 即 zip，按 `cp3XX`/`abi3`/`none-any` 自匹配）。
  *验证（模拟"别人的电脑"）*：全新 `python -m venv`（无任何三方包）→
  `missing_at_start=[pywinpty, pyelftools]` → 两条离线安装 rc=0 → `still_missing=[]`，
  `import winpty` 指向 `.deps/py313/winpty/__init__.py`；再用该 venv 启动 MCP，
  走完整 JSON-RPC（initialize / tools/list=21 / session_open / session_exec×3 / close）全部通过。
- `.deps/` 按 Python 版本分目录（`.deps/py313`）。pywinpty 的 `.pyd` 是 ABI 绑定的，
  同机多版本混装会互相覆盖成坏包。
- `scripts/jlink_commander/conpty.py`：纯 ctypes 的 Windows ConPTY 封装（**实验性**，
  默认不启用）。见下方 Investigated & Rejected。
- `.gitignore`：忽略 `.deps/`、`__pycache__`、`*.log`。

### Fixed（本轮实测暴露）
- `session.send()` **输出整体错位一条**：原来只以 `J-Link>` 提示符作为"本条命令结束"的判据，
  会把**上一条命令残留的提示符**当成本次响应（实测：`device` 拿到 banner 尾部、`si` 拿到
  `device`、`speed` 拿到 `si`…）。改为必须同时满足「看到**本条命令回显**」+「末尾是提示符」
  +「静默 120ms 无后续」；单字符命令（`g`/`h`/`q`）无法用回显做锚点，退化靠静默兜底。
- spawn 后**未消费启动 banner**，污染第一条命令输出。新增 `_drain_banner()`。
- `conpty.ConPty.is_alive()`：`PROCESS_INFORMATION.hProcess` 在 ctypes 里是 `int` 而非
  `HANDLE` 实例，取 `.value` 抛 `AttributeError`。改为直接按整数判空。

### Fixed（21 个工具全量实机验证发现，2026-11-16 02:40–03:00）

逐项跑完 21 个工具，发现并修复 5 个缺陷：

1. **`jlink_verify_flash` 对所有 hex 全面误报 `all_match=false`**（最严重）。
   根因：`build_verify_hex_script` 写的是 `mem 0x{addr},{len(data)}`，而 **Commander 的
   `<NumBytes>` 按十六进制解析** —— 16 字节记录实际读 `0x16=22` 字节，多出 6 字节"尾巴行"
   落在 `addr+0x10`；下一条记录拼装时把旧尾巴塞到新数据前面 → **从 offset 6 起全体错位**。
   实机证据：2436 条记录报 2395 条不匹配，而 `jlink_read_memory` 读回 `0x00000000..0x20`
   与 hex 解析结果**逐字节完全一致**（`00 70 00 20 81 0A 00 00 B9 0A ...`）。
   修复：① `mem`/`savebin` 的计数一律 `{n:X}`；② `assemble_region` 增加两道防护——
   **同地址只取最后一次读取**（去尾巴）、**地址必须连续否则立即停**（禁止跨段拼接）。
   验证：同一 hex 重跑 `records=2436 mismatch=0 all_match=True`。

2. **`jlink_verify_flash` 返回体过大**：全量 `results`(2436 条) + 原始输出 = **619,136 字符**，
   直接超过调用方 token 上限。改为默认只回摘要（`records/all_match/mismatch_count/first_mismatches`
   + `output_tail`），新增 `verbose=true` 才返回全量。

3. **`jlink_hw_status` 多余执行 `connect`**：它复用 `build_connect_lines()`（含 connect），
   电源关着就报 `Target voltage too low / Could not connect`，与该工具"上电前预检 VTref"的
   用途直接矛盾。改为只发 `device/si/speed/ShowHWStatus`（只连 probe），并额外解析
   `vtref_v` / `target_powered` 字段。

4. **`jlink_save_memory` 的 `length` 被当十六进制**：传 64 实际写出 100 字节（`0x64`）。
   改为 `{length:X}`，文件大小与调用方预期一致。

5. **`jlink_read_memory` / `jlink_nohalt_sample` 的 mem 计数同源问题**（多读但被截断，
   结果无害，仍统一为 hex 以免歧义）。

验证记录（全部实机，12V / S32K144 + J-Link Ultra V7 / DLL V9.88）：

| 分组 | 工具 | 结果 |
|---|---|---|
| 不碰真机 | `jlink_selftest` | ✅ `V9.88` / `probe_ok=true` / `pyelftools=true` |
| | `jlink_build_script` | ✅ 正确生成 write_ram 脚本 |
| | `jlink_dwarf_resolve` | ✅ 7 个全局地址全解析，与本项目 R6 记录逐一吻合 |
| | `jlink_session_status` | ✅ 无会话时 `{sessions:{},count:0}` |
| 只读 | `jlink_hw_status` | ✅ `VTref=4.857V` / `ITarget=0mA`（修复前多余 connect） |
| | `jlink_read_memory` | ✅ 20 字节 hex 正确 |
| | `jlink_read_registers` | ✅ `PC=0x00000A80` / `SP=0x20007000` |
| | `jlink_read_fault_registers` | ✅ `has_fault=false`，`DFSR.VCATCH` 为复位捕获痕迹 |
| 状态控制 | `jlink_halt` / `jlink_resume` / `jlink_reset` | ✅ 均按预期执行 |
| 写入/采样 | `jlink_write_ram` | ✅ `match=true`（写 0x20000208=0 读回一致） |
| | `jlink_save_memory` | ✅ 文件生成（修复后大小=传入值） |
| | `jlink_nohalt_sample` | ✅ 4 帧全 `appState=5 RUN`、`wAct` 204~214、`Udc=12.26` |
| Flash | `jlink_erase_flash` | ✅ 整片擦除 0.923s `Erasing done` |
| | `jlink_flash` | ✅ `O.K.` 40960B / 116 KB/s |
| | `jlink_verify_flash` | ✅ 修复后 `all_match=true`（修复前 2395 条误报） |
| 通用 | `jlink_exec` | ✅ 读到 `SSRS=0x00000482`，与既有结论一致 |
| 持久会话 | `jlink_session_open` / `_exec` / `_status` / `_close` | ✅ 见下 |

**持久会话关键实测**：同一会话 14 条命令 / 7.1 秒，`wRotElActual` = 209.95 → 208.09 → 212.20
（**在变化 = 读的是活的运行数据**）、`appState` 恒 5(RUN)、`permFaults` 恒 0、
`RCM_SSRS` 三次恒 `0x00000482`（**零新增复位**）。这组数据同时证明"2Sh 能稳定跑 1000rpm 闭环"。

### Investigated & Rejected（实机证伪，防止以后重走弯路）
- **「空 `ResetTarget()` 跳过复位」不可行**。挂 `-JLinkScriptFile` + 空 `ResetTarget()`
  确实让 connect 不再发 `SYSRESETREQ`（脚本接管，`ResetTarget() end - Took 1us`），
  但随后 `g` 恢复运行 **800ms 内目标 LOCKUP**（`RCM_SSRS` 由 0 变 `0x200`、`benchTel` 全 0、
  固件卡死）。对照组（默认复位 connect → `g`）：`SSRS` 保持 0、`appState=5 (RUN)`、
  `wAct=209.29`，3000/5000/7000ms 三次采样全 RUN 且 `permFaults=0`，稳定跑 1000rpm。
  原因：connect 的 halt 把固件打断在任意位置，复位正是为了给它一个确定起点
  （`VC_CORERESET` 停在复位向量第一条指令之前）；跳过复位 = 让固件从脏状态恢复 → fault → LOCKUP。
  脚本改名 `scripts/attach_noreset_DISPROVED.JLinkScript` 留档，**禁止用于运行态观测**。
- **不存在"关掉 connect 复位"的开关**：V9.88 实测 `-NoReset` → `Unknown command line option`；
  `SetResetBeforeConnect` / `SetResetAfterConnect` / `SetResetType` / `SetRestartOnClose`
  → 全部 `Unknown command`。命令表里只有 `RSetType <Type>`（短名 `Rst`，且需已连接目标）。
  对齐 Segger kb "J-Link Reset Strategies"：Cortex-M 只有 Type 0 normal / 1 core /
  2 reset pin / 12 reset-and-halt-after-bootloader，**没有 no-reset**；文档里唯一的
  "Type 3 no reset" 属于 **ARM7/9** 架构，Cortex-M 不适用。
- **管道交互不可行**：`JLink.exe` 是控制台程序，`stdout=PIPE` 时 CRT 转全缓冲，
  实测 banner 长度恒为 0（一个字节都收不到），退出时才 flush。必须伪终端。
- **纯 ctypes ConPTY 暂不可用**（代码保留为实验后端，默认不启用）。
  `CreatePipe` / `CreatePseudoConsole` / `CreateProcessW` 全部成功，子进程确实执行
  （`cmd /c echo PROOF_OK > file` 写出文件、`exit=0`），但 `PeekNamedPipe(h_out_read)`
  恒为 `avail=0` —— ConPTY 没有把输出写进我们这一端。
  已排除"句柄提前关闭"（MSDN 要求输入/输出句柄在 pseudoconsole 生命周期内保持打开，
  改为在 `ClosePseudoConsole` 之后才关，仍为 0）。
  故默认后端仍用 pywinpty；想试 ConPty 可设环境变量 `JLINK_SESSION_BACKEND=conpty`。

### Fixed
- 修正上一版把「connect 复位」简单当成"要规避的坏行为"的片面结论：**复位是必要的，
  该规避的是"重复 connect"**。

---

## [jlink-commander/v1.3.0] - 2026-11-15

### Added
- 4 个新 MCP 工具（共 17 个），补齐暂停/复位/故障定位能力：
  - `jlink_halt`（`connect → h`）：冻结内核；仅已停/故障后可接受短暂冻结时用。
  - `jlink_reset`（`connect → r → [g]`）：`reset_after=true` 末位 g 释放内核跑起来。
  - `jlink_resume`（`connect → g`）：释放内核，电机恢复运行。
  - `jlink_read_fault_registers`：读并解码 CFSR/HFSR/DFSR/MMFAR/BFAR，默认 NoHalt（B22），
    定位 HardFault / 精确总线错 / MemManage 根因。

### Fixed
- `jlink_read_fault_registers`：`mem32` 输出（`ADDR = 8位十六进制字`）被误用字节解析器 `parse_mem_output`
  → 恒报「未读全 5 个寄存器」。新增专用 `parse_mem32_output`，5 寄存器正确解析解码。
- `jlink_write_ram` 读回：`rcount = readback_len // width` 未考虑读回命令计数单位不统一
  （`mem8`/`mem` 按字节、`mem16` 按半字、`mem32` 按字）→ w4 读回只取 1 字节、误判 `match=false`。
  新增 `READ_UNIT = {1:1,2:2,4:1,8:4}` 换算，4 种宽度读回均正确。
- `jlink_write_ram` / `jlink_read_memory` / `jlink_build_script`：NoHalt 读取后内核仍在跑，
  脚本末尾冗余 `g` 会报 `CPU is not halted`。改为仅 halt 模式追加 `g`。

### Verified
- 17 个工具在 S32K144 目标上逐一实测（15 个 live，`erase`/`read_fault` 因破坏性/需重启用离线脚本验证）；
  全程原生 JLinkExe，无 GDB 路径；`jlink_flash` 烧录双电阻基线并 `verify_flash` 读回一致。

## [jlink-commander/v1.2.0] - 2026-11-14

### Added
- 内存读写宽度支持（吸收官方 JLink.exe V9.88 常用命令）：
  - `jlink_read_memory` 新增 `width` 8/16/32 → `mem`/`mem16`/`mem32`；解析按宽度翻转还原字节。
  - `jlink_write_ram` 新增 `width` 1/2/4/8 → `w1`/`w2`/`w4`/`w8`（64-bit 原子写）。
- 5 个新 MCP 工具（共 13 个）：
  - `jlink_save_memory`（`savebin`）：内存区间存 .bin，离线分析 / Flash 备份。
  - `jlink_verify_flash`（`verifybin` + Intel HEX 解析回读比对）：烧录后 R6 读回校验，
    `.hex` 自动逐记录比对 `all_match`，落实「烧录后必校验」铁律。
  - `jlink_erase_flash`（`erase`）：整片或区间擦除。
  - `jlink_hw_status`（`ShowHWStatus`）：读 VTref/ITarget，**无需目标供电**（probe 在 USB 即可），
    台架动作前电源预检。
  - `jlink_read_registers`（`regs`）：读 CPU 寄存器；会隐式 halt 内核，仅非实时场景用（B22）。
- `references/jlink_reference.md` §6 新增「补充常用命令」：宽度读写、savebin/verifybin/erase、
  ShowHWStatus/Power、regs/断点/IsHalted、RSetType/exec，语法均取自 V9.88 `?` 帮助（一手权威）。
- core.py 新增宽度感知解析（`parse_mem_lines`/`tokens_to_bytes`/`assemble_region_lines`）、
  Intel HEX 解析、各命令脚本构建器。

### Changed
- `jlink_read_memory` / `jlink_write_ram` 向后兼容：不传 `width` 时行为同 v1.1.0（字节读 / w4 写）。

### Docs
- 命令速查表与 B22/B20/R6 铁律同步更新到 SKILL.md、README.md 工具清单。

---

## [jlink-commander/v1.1.0] - 2026-11-14

### Changed
- **MCP 注册名由 `jlink-commander` 改为 `Jlink-Commander`**（大写 C）：系统里与另一个 `jlink` node MCP
  区分，避免多个 MCP 同名无法辨识。工具调用前缀相应变为 `mcp__Jlink-Commander__jlink_*`。
- **去除个人环境依赖，便于分享**：
  - 新增跨平台启动器 `scripts/jlink_commander_mcp_launcher.{bat,sh}`，自动探测 Python
    （优先 WorkBuddy 自带，其次系统 PATH），不再写死用户名 / Python 版本路径；
    示例连接器配置改为指向启动器。
  - `core.resolve_exe` 自动探测最新 `JLink_V*` 安装（Linux/macOS 探测 `/opt/SEGGER/JLink` 与
    PATH），去掉写死的 `JLink_V988` 路径；`JLINK_EXE` 仍可作覆盖。
  - `jlink_nohalt_sample` 输出目录默认改为系统临时目录下的 `jlink_commander_captures`
    （原先相对 CWD 的 `captures`），避免依赖不可预期的 MCP 工作目录。

### Notes
- 对已在用 v1.0.0 的用户是**破坏性改名**：工具前缀变化，需在连接器管理页重新 Trust `Jlink-Commander`
  （删除旧 `jlink-commander` 连接器）。

---

## [jlink-commander/v1.0.0] - 2026-11-14

### Added
- 初始发布：`jlink-commander` Skill + 纯标准库 stdio MCP 服务（Python）。
- **8 个 MCP 工具**：`jlink_selftest`（环境自检，不碰硬件）、`jlink_build_script`（生成脚本不执行）、
  `jlink_dwarf_resolve`（DWARF 解析全局/成员绝对地址，R6）、`jlink_flash`（烧录）、
  `jlink_nohalt_sample`（稳态 NoHalt 采样 + 可选同会话 `writes` 在线 A/B）、
  `jlink_write_ram`（同会话写 RAM 读回校验，B20）、`jlink_read_memory`（单次 NoHalt 读）、
  `jlink_exec`（执行任意 Commander 命令列表）。
- **核心模块** `scripts/jlink_commander/`：`core.py`（脚本生成 + 执行 + mem 解析）、
  `dwarf.py`（DWARF 全局/成员偏移解析，基于 pyelftools，可选依赖）、`selftest.py`（环境探针）。
- **知识资产** `references/jlink_reference.md`：官方命令速查（J-Link Commander V9.88 一手核对）、
  铁律台账（B20 同会话写读 / B22 禁 halt / B21 Keil 收纳 / R6 地址重算 / stale 数据）、
  标准工作流（烧录 / NoHalt 采样 / 在线 A/B / 定点读）、跨 MCU 可移植方法、安全边界。
- 内置硬经验：源自已验证的 `capture_global.py`（NoHalt 采样）与 `dwarf_offsets.py`（DWARF 解析），
  以及记忆台账 `B20/B21/B22/B23~B26` 与另一模型交叉评审结论；全程**禁用 J-Link GDB**。
- 全源码 MIT 许可 + 逐文件 SPDX 头。

### Notes
- 与 `it6721-control` 同范式（stdio JSON-RPC 2.0、自包含、MIT）。
- 本 skill 只管 J-Link，程控电源由 `it6721-control` 负责；台架动作前/后由后者确保断电。
- DWARF 解析依赖 `pyelftools`（`pip install pyelftools`）；显式 `addr_map` 采样模式不依赖它。
