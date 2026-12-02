# CHANGELOG

## 0.2.7 (2026-12-02, 单一引擎版本 + attach settle 修复)

- `find_jlink_dll._version()` 用 `\d{5,}` 匹配 `JLink_V988` 失败（3 位数字），所有安装被判版本 0，
  排序退化为目录顺序，真机实测因此选中旧 V8.88。改为 `V(\d+)`。
- `hss_session_start`：`attach=true` 时不 settle，但 `JLINKARM_Connect` 仍复位目标，
  导致复位后立即采样读到未初始化 `.bss`（全 0）。改为两种模式都先 settle 再 Go。
- 真机：100 µs 请求下 0.4 s 采 3104 点（≈7.75 kHz），tick 单调递增，DLL 与 Commander 同为 9.88。

## 0.2.6 (2026-12-02, 轻量分享模式：去掉 commander 硬依赖)

- **用户诉求**："hss 也可以支持分享给其他人吗？尽可能降低对本地环境的依赖，同时降低 token 消耗"。
  用户随后明确"不用独立包"→ 在**原 skill 内加开关**，不另建目录。
- **变更 1 — bridge 惰性化**：移除 MCP 顶层 `from live_monitor import bridge`；
  改为 `_deps()` 内导入并注入全局，慢通道功能不变，HSS 路径不再触碰 commander。
- **变更 2 — `--hss-only` 轻量模式**：MCP 启动带此参数（或 env `JLINK_HSS_ONLY=1`）时
  `tools/list` 只返回 3 个 `hss_*` 工具；三个 HSS 工具描述压缩为单行（token 降约 70%）。
  新增 `scripts/jlink_hss_only_launcher.bat/.sh` 与 `examples/jlink-hss-only.mcp.json`。
- **变更 3 — DLL 发现去机器绑定**：`find_jlink_dll` 默认不再偏好 V988；
  支持 Windows/macOS/Linux 常见安装路径、版本号倒序、`JLINK_DLL_PATH` 覆盖、去重。
  ⚠ 旧版本换机后会选错 DLL，属分享阻塞点。
- **边界不变**：HSS 属付费 SDK（商用需 SEGGER 许可）；DLL 独占探针；连接复位一次。
- **验证**：mock selftest 13/13；两种模式 `tools/list` 数量 11 / 3；未加载 bridge 无 NameError。

## 0.2.5 (2026-12-02, 真机 HSS 采样暴露 ctypes 数组指针 bug)

- **真机证据**：HSS `start()` 全流程已通过（SN=507004016 / DLL=V9.88 / caps=100 /
  phase=OPEN→SUPPRESS→DEVICE→RESET_TYPE→CONNECT→SETTLE→GO / CPU running）。
  但 `hss_start()` 调 `JLINK_HSS_Start` 抛 `ctypes.ArgumentError: argument 1:
  expected LP_HssMemBlockDesc instance instead of pointer to HssMemBlockDesc_Array_1`。
- **根因**：`_bind_api` 把 argtypes[0] 声明为 `POINTER(HssMemBlockDesc)`，
  代码却传 `byref(desc)`（desc 是 `HssMemBlockDesc*n` 数组，指针类型不匹配）。
- **修复**：改传 `ctypes.cast(desc, POINTER(HssMemBlockDesc))`，并保存 `self._hss_desc`
  防止数组被 GC（HSS 后台采样期间 DLL 持有该指针）。
- **Mock 自测盲点**：MockDLL 不校验 ctypes 类型，故 v0.2.4 自测 12/12 仍通过；
  真机 DLL 才暴露。→ 沉淀规则：ctypes argtypes 必须与真机签名一致，Mock 不可替代真机签名校验。
- **作废条目**：v0.2.4 "连续读"逻辑本身正确，唯 `hss_start` 首参数指针类型错误，本版修复。

## 0.2.4 (2026-12-02, 用户硬性要求：attach 模式 + 连续读)

- **用户原话**："hss必须要支持attached模式，也要支持连续读"。
- **变更 1 — attach 免复位模式**：新增 `attach=True` 会话参数。一手依据（2026-12-02 核实）：
  SEGGER 命令 `ForceAttachTarget = 1`（DLL V8.10g+，本机 V9.88 支持），
  官方语义 "Attach mode active. Skipping halting core & work RAM init"
  （kb.segger.com/NXP_S32K3xx + IAR Systems 官博 2026-01 实证）；DLL 导出
  `JLINKARM_ForceAttachTarget` / `JLINK_ForceAttachTarget`。
  实现：在 `ExecCommand(Device=...)` 之前发 `ForceAttachTarget = 1`，
  `Connect` 前后不调用 `Reset`/`Halt`；`Go` 后立即确认 IsHalted=false。
  注意：此模式跳过 RAM 初始化，仅适用于"附着到已在跑的固件采样"，禁止用于烧录/下载。
  与项目 R10 的冲突说明：R10 的"connect 复位一次"是为 e_fault_clear 后拿确定起点；
  attach 模式是用户明确要求的新场景（不打断正在跑的电机），两者按 `attach` 开关二选一。
- **变更 2 — 连续读**：新增 `hss_stream(duration_s, poll_interval_s, on_frame)` 生成器：
  持续 `HSS_Read` 并按 µs 时间戳逐帧吐出，不丢帧；`t_hss_capture` 的 `duration_s` 改为
  真正的流式连续读（循环 Read 直到 deadline），不再是一次性快照。
- **变更 3 — SN 选择改命令字符串**：`JLINKARM_EMU_SelectByUSBSN` 真机实测会挂死（timeout），
  改用 `ExecCommand("SelectProbe = <SN>")`（SEGGER J-Link Commander 命令，见 kb.segger.com/J-Link_Commander
  §1.11 SelectProbe），失败才回退到不指定 SN 的通用 OpenEx。
- **作废条目**：v0.2.3 中"按 SN 选择用 EMU_SelectByUSBSN"作废（真机挂死）。
- **真机阻塞（非代码问题）**：Live Monitor MCP 的 `JLinkGUIServer` 常驻持有探针，
  第三方 DLL / 官方 JLinkExe 均无法打开（OpenEx=Cannot connect / Commander timeout）。
  需重启 MCP 服务进程加载 v0.2.4 后才能完成真机验证，待用户授权。

## 0.2.3 (2026-12-02)

- **重大更正（真机实测触发，先写 CHANGELOG 再改码）**：2026-11-29 交付的 v0.2.2 只过 Mock 自测，
  真机一调用 `hss_session_start` 即 `OSError: access violation writing 0x...`。逐 API 定位 + 一手权威
  实现（embedder-dev/pytrace `jtrace/link.py`、`jtrace/hss.py`、`jtrace/constants.py`；square/pylink
  `pylink/jlink.py`、`pylink/library.py`，均 2026-12-02 全文核对）确认三处签名/流程错误：
  1. `JLINK_OpenEx(device, iface, speed)` **签名不存在于本 DLL 的用法**：正确是
     `JLINKARM_OpenEx(pLog, pErr)`，无参设备/接口/速率，返回错误字符串指针（`c_char_p`，
     NULL=成功）；旧写法把 char* 返回值按 int 解读并写坏内存 → access violation。
  2. 设备名用 `JLINKARM_ExecCommand("Device = <name>", errbuf, bufsize)` 设置，
     不是 OpenEx 参数；并须先发 `SetBatchMode=1 / HideDeviceSelection=1 / SuppressControlPanel`
     抑制原生弹窗（缺此会挂死，真机两次 timeout）。
  3. `TIF_Select(iface)` 的 SWD=**1**，JTAG=0（pytrace constants.py 明确）；
     旧代码默认 `iface=0` 选成了 JTAG。
- **变更**：`hss.py` 用 `JLINKARM_*` 前缀重绑全部 API；OpenEx 改为两回调参数 + c_char_p 返回值；
  新增 ExecCommand 设备选择与批处理抑制阶段；TIF 默认 1；新增按 SN 选择探针 `serial_number` 参数
  （真机有两个 Unknown J-Link driver 干扰通用 OpenEx）；`close()` 改 `JLINKARM_Close`。
  MockDLL 同步新调用序列；selftest 增加"API 名/顺序/SWD=1/OpenEx 双 NULL/无弹窗缺失"断言。
- **证据**：真机 J-Link Ultra SN=507004016（USB VID_1366&PID_1020，`Get-PnpDevice` 2026-12-02 09:3x），
  DLL V9.88 (`JLINK_GetDLLVersion()=98800`)，枚举 `JLINKARM_EMU_GetList(HOST_IF_ALL=3)` 返回 1 个探针。
- **作废条目**：v0.2.0–v0.2.2 中"已在真机可用/交付完成"的结论作废（此前仅 Mock 自测）；
  旧 `JLINK_OpenEx` 三参数签名、旧 `iface=0` 默认值全部作废。
- **未验证**：真实 HSS 采样率、连接复位语义、与 Keil 并存。须本版改完后真机复测。

## 0.2.2 (2026-11-29)

- **重大更正（先写 CHANGELOG 再改码）**：v0.2.0/v0.2.1 把 `JLINK_SetResetType(7)` 注释为
  “No reset / 真 attach”，**这是错的**。一手核实：
  - SEGGER UM08001 5.9.2（本机 `JLink_V988/Doc/Manuals/UM08001_JLink.pdf` 为 Getting Started 节选，
    全文条目经 kb.segger.com/J-Link_Reset_Strategies + Manualslib UM08001 p.123/156 交叉核对）：
    Cortex-M 的 Type 7 = **ADI_HALT_AFTER_KERNEL，会置位 AIRCR.SYSRESETREQ**；
    “Type 3: no reset”只属于 ARM7/9，不适用于 Cortex-M。
  - 本项目实证（`jlink-commander/scripts/jlink_commander/session.py:11-43`）：
    S32K144 上 Commander `connect` 默认 NORMAL 复位一次（SSRS 0x82→0x482）；
    用空 ResetTarget 脚本跳过复位后 `g` → 800 ms 内 SSRS=0x200(SLOCKUP) 卡死。
  - **结论**：DLL 直连能 attach，但语义是“connect 时按 NORMAL 复位一次拿确定起点 → Go → 全程后台读”，
    与 Commander 通道一致；**不存在可用的 Cortex-M 免复位 attach**。旧"免复位"表述全部作废。
- **变更**：`hss.py` 删除 `RESET_TYPE_NO_RESET=7`，默认 `RESET_TYPE_NORMAL=0`；
  `start()` 不再声称 no-reset，且从不调用 `JLINK_Reset`；MCP 默认值同步；
  自测改为断言 reset_type=0 且无 Reset 调用。
- **同时修掉的 2 个真 bug（复验发现，非文档问题）**：
  1. `hss_capture` 的 `series` 预览直接返回 `bytes`，MCP `json.dumps` 会抛
     `Object of type bytes is not JSON serializable` → 原版一调用就失败；预览统一转十六进制字符串。
  2. `hss_capture` 收到 `struct` 参数时只返回“请自己解析”的提示，与 SKILL.md 示例/docstring 不符；
     现按 DWARF 布局缓存解析命名字段（布局只加载一次），按 byte_size 校验长度（R12），
     CSV 直接输出字段名（`axf` / `layout_path` 可选）。
- **J-Scope 语义对齐（用户 2026-11-29 15:11 澄清）**：J-Scope 也是连接时复位；连上之后
  Stop/Start 采样不复位 MCU。HSS 会话同样：一次 connect → 可反复 `hss_capture` / 内部 HSS_Stop，
  不重连不复位；只有 `hss_stop` 才释放探针。自测新增断言验证该行为。
- **作废条目**：v0.2.0 能力边界中“SetResetType=7(no-reset 真 attach)”作废；
  v0.2.1 报告 HTML 中同一表述作废并随本版重出。

## 0.2.1 (2026-11-29)

- **变更**：修复交付前复验发现的两个一致性问题：
  1. `selftest.py` 的 HSS 用例写成硬编码相对导入 `from .hss import ...`，
     直接 `python scripts/live_monitor/selftest.py` 运行时报
     `ImportError: attempted relative import with no known parent package`（9/10）；
     改为按 `__package__` 分支，脚本直跑与 `python -m` 两种模式均 10/10。
  2. MCP `initialize` 的 `serverInfo.version` 仍为 `0.1.0`，更新为 `0.2.1`。
- **理由**：版本管控规则 8 —— 修改前先写 CHANGELOG；四处版本同步。
- **作废条目**：无。

## 0.2.0 (2026-11-29)

- **变更**：新增 HSS（High-Speed Sampling）高速通道，绕开 Commander 逐点往返的 5–10 Hz 瓶颈。
  新增 `live_monitor/hss.py`（ctypes 直连 JLink_x64.dll，含 MockDLL 无硬件自测）；
  MCP 新增 `hss_session_start` / `hss_capture` / `hss_stop` 三个工具；
  `monitor_selftest` 纳入 HSS 自测。原有 Commander 通道（5–10 Hz）完全保留不变。
- **理由**：用户 2026-11-29 发现 Live Monitor 只有 5–10 Hz（用了半个月），要求提速。
  一手核实：SEGGER 官网 J-Scope HSS/RTT 规格 + kb.segger.com HSS 页 + 本机 JLink_V988
  DLL 导出表（637 符号，JLINK_HSS_* 四函数齐全）+ 开源实现交叉验证签名。
  R15（能力边界前置验证）由此产生。
- **能力边界（采用前已告知用户）**：
  1. DLL 直连独占探针，与 Commander 会话二选一，不能并存；
  2. 与 Keil 调试器并存官方仅对 J-Scope 自家工具承诺，第三方需实测；
  3. HSS 属 J-Link SDK（付费授权），J-Scope 免费随软件包提供；
  4. 采样率上限看探针型号：普通 J-Link 1 kHz@10 变量，Pro/Ultra+ 单变量 >10 kHz。
- **作废条目**：无。旧 `monitor_sample` 的"100~500 Hz"描述作废（实测源码仅 5–10 Hz）。

## 0.1.0 (2026-11-20)

首个版本：运行时（attach 风格）在线监控 skill + MCP。

- 新增 `Jlink-Live-Monitor` MCP，8 个工具：
  `monitor_selftest` / `monitor_session_start` / `monitor_sample` / `monitor_record` /
  `monitor_write_ab` / `monitor_guard` / `monitor_stop` / `monitor_status`。
- 新增 R10 时序状态机（`state.py`）：上电确认 → connect(go=false) → Sleep → g → RUNNING；
  g 之后拒绝 connect/halt/reset/regs/SetBP/SetWP 并记录。
- 新增带字段名+时间戳的采样与 CSV/JSON 记录（`sampling.py`），
  长度从 DWARF byte_size 读取，复用 parse_memory 三层自检。
- 新增真转判据守卫 `monitor_guard`：明确 omega/theta 非真转判据，
  Hall 连续翻转 + 用户现场才是终判据；工具永不自动确认真转。
- 通过 `sys.path` 复用 `jlink-commander`（不复制代码），
  用其 vendor 的 pywinpty/pyelftools 离线自举依赖。
- 无真机 selftest：9/9 通过；py_compile 与 stdio MCP 协议均验证通过。
