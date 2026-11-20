# jlink-commander

把 **J-Link Commander** 在 S32K144 FOC 电机控制等 Cortex-M 调试中沉淀的实战技巧，封装成
**Skill + 纯标准库 Python MCP**：烧录、不停机读 RAM 全局/结构体字段（NoHalt）、同一会话
内写 RAM 做在线单变量 A/B、DWARF 解析全局地址。核心立场：**只用 Commander，禁用 J-Link GDB**
（GDB 会 halt 内核、冻住 ISR 触发 PDB 序列错误伪影）。

版本：`jlink-commander/v1.3.0` ｜ 路径：`jlink-commander/`
注册名（MCP）：**`Jlink-Commander`**（连接器里显示的名字，大写 C，与另一个 `jlink` node MCP 区分）

---

## 安装（从本仓库）

```bash
# 1) 克隆（只需一次；所有项目共用同一份克隆）
git clone https://github.com/BreezeKitte/Skill_MCP_MagicBox.git
cd Skill_MCP_MagicBox

# 2) 把 jlink-commander 复制到 WorkBuddy 用户级技能目录
cp -r jlink-commander "$HOME/.workbuddy/skills/jlink-commander"

# 3) 复制连接器配置模板，改成你本机的启动器绝对路径
cp jlink-commander/examples/jlink-commander.mcp.json "$HOME/.workbuddy/Jlink-Commander.json"
#   然后编辑该文件，把 command 里的 <你的用户名> 改成你自己的用户名（脚本路径由启动器 %~dp0 推算，无需改）
```

然后**完全重启 WorkBuddy** → 打开**连接器管理页（右上角）→ 自定义连接器** → 找到
`Jlink-Commander` → 点 **Trust** 启用。工具以 `mcp__Jlink-Commander__jlink_*` 暴露。

> 中央 `~/.workbuddy/mcp.json` 也同步列出该服务（与 `it6721-control` 并列，二者注册名不同、互不混淆）。

---

## 前置依赖

- **J-Link Software and Documentation Pack**：脚本会**自动探测最新安装的 `JLink_V*`**（不再写死版本号）；
  特殊安装位可用环境变量 `JLINK_EXE` 覆盖。Linux/macOS 下也会探测 `/opt/SEGGER/JLink` 与 PATH。
- **Python ≥ 3.10**：由随附启动器 `scripts/jlink_commander_mcp_launcher.{bat,sh}` 自动定位
  （优先 WorkBuddy 自带 python，其次系统 PATH 的 `python`/`py`）。**无需把 Python 加进 PATH**，
  也无需写死任何用户名 / 版本路径——这正是本 skill 可分享给他人的关键。
- **可选**：`pip install pyelftools` —— 仅 `jlink_dwarf_resolve` 需要；显式 `addr_map` 采样模式
  不依赖它。

---

## 工具清单（28 个）

| 工具 | 碰真机？ | 作用 |
|---|---|---|
| `jlink_selftest` | 否 | 环境自检：JLink.exe 是否存在、版本探针、pyelftools 就绪 |
| `jlink_build_script` | 否 | 按参数生成 Commander 脚本文本（不执行），便于审阅 |
| `jlink_dwarf_resolve` | 否（只读文件） | 解析 .axf/.elf，取全局基址 + 成员绝对地址（R6） |
| `jlink_parse_struct` | 否 | 按 DWARF 布局缓存把内存 bytes 解析成带字段名的表（三层自检，不碰硬件） |
| `jlink_addr2line` | 否 | 地址→源文件:行号+函数名（HardFault PC 定位，纯静态） |
| `jlink_func_info` | 否 | 函数名→入口/结束地址/size/参数/返回类型（DWARF + symtab 交叉核对） |
| `jlink_type_tree` | 否 | 类型名→展开 typedef/struct/union/enum/数组/位域树（含 offset/size） |
| `jlink_var_location` | 否 | 全局变量名→DWARF location 可读描述（绝对地址/寄存器/帧偏移） |
| `jlink_stack_trace` | 否 | 给定 PC 的 CFI 帧布局描述（.debug_frame，不假装脱离硬件完整回溯） |
| `jlink_macro_info` | 否 | 探测 .debug_macro/.debug_macinfo，缺失明确提示需 -g3 重编译 |
| `jlink_flash` | 是 | `connect → r → loadfile → r → g` 烧录 |
| `jlink_nohalt_sample` | 是 | 稳态 NoHalt 采样，可选同会话 `writes` 做 A/B，输出 CSV/JSON |
| `jlink_write_ram` | 是 | 同会话写 RAM 字并读回校验（B20）；`width` 1/2/4/8 → w1/w2/w4/w8 |
| `jlink_read_memory` | 是 | 单次读内存，默认 NoHalt；`width` 8/16/32 → mem/mem16/mem32 |
| `jlink_save_memory` | 是 | `savebin` 把内存区间存成 .bin（离线分析 / Flash 备份） |
| `jlink_verify_flash` | 是 | R6 读回校验：.bin→verifybin；.hex→解析后逐记录回读比对 |
| `jlink_erase_flash` | 是 | `erase` 整片或区间擦除 |
| `jlink_hw_status` | 仅 probe | `ShowHWStatus` 读 VTref/ITarget，台架前电源预检 |
| `jlink_read_registers` | 是 | `regs` 读 CPU 寄存器（会隐式 halt，非实时场景用） |
| `jlink_exec` | 是 | 执行任意 Commander 命令列表（RSetType/exec/SetBP 等高级用法） |
| `jlink_halt` | 是 | `connect → h` 冻结内核（停电机；仅已停/故障后观测用） |
| `jlink_reset` | 是 | `connect → r → [g]` 复位；`reset_after=true` 释放内核跑起来 |
| `jlink_resume` | 是 | `connect → g` 释放内核，电机恢复运行 |
| `jlink_read_fault_registers` | 是 | 读并解码 CFSR/HFSR/DFSR/MMFAR/BFAR，定位 HardFault/总线/MemManage 根因；默认 NoHalt |
| `jlink_session_open` | 是 | **持久会话·开**：常驻 JLink.exe（伪终端）→ connect →(g)。整个调试只 connect 这一次 |
| `jlink_session_exec` | 是 | **持久会话·执行**：同一条连接里跑任意命令，**不再复位** |
| `jlink_session_status` | 否 | **持久会话·状态**：存活时长 / 已执行命令数 / 最后一条命令 |
| `jlink_session_close` | 是 | **持久会话·关**：(可选 g) → q → 终止；安全停机传 `resume=false` |

> **持久会话解决什么问题**：Commander 的 `connect` 默认 reset type = NORMAL，必发
> `AIRCR.SYSRESETREQ` 整片复位（实测 `RCM_SSRS` 0x82→0x482），于是"每观测一次就重启一次"。
> 而"跳过复位"已实机证伪（会让固件从 halt 打断的脏状态恢复 → LOCKUP，`SSRS=0x200`）。
> 正解是**一次 connect 的常驻会话**：会话内 14 条命令 / 7.1 秒，`wRotElActual` 在变
> （活的运行数据）、`appState` 恒 5(RUN)、`permFaults` 恒 0、`SSRS` 三次恒 `0x482`（零复位）。
>
> **离线依赖自举**：`vendor/` 随包携带 `pywinpty`（cp310/311/312/313）+ `pyelftools`，
> 启动时 `bootstrap.ensure_deps()` 按当前解释器版本装进 `.deps/py3XX/`（不污染系统 Python、
> 不需管理员、不需联网），pip 不可用时回退直接解压 wheel。换台电脑即可用。

> 内存读写宽度命令（`mem8/mem16/mem32`、`w1/w2/w8`）与 `savebin/verifybin/erase/
> ShowHWStatus/regs` 的精确语法见 `references/jlink_reference.md` §6（均取自 JLink.exe V9.88
> 内置 `?` 帮助，非凭记忆）。

---

## 冒烟自检（不碰硬件）

```bash
# 1) 定位一个 Python 解释器（WorkBuddy 自带或系统 PATH 上的 python3）
PY=$(ls -d ~/.workbuddy/binaries/python/versions/*/python.exe 2>/dev/null | sort -r | head -1)
: "${PY:=$(command -v python3 || command -v python)}"
SK=~/.workbuddy/skills/jlink-commander/scripts   # 或本仓库 jlink-commander/scripts

# 2) 语法编译
"$PY" -m py_compile $SK/jlink_commander_mcp.py $SK/jlink_commander/*.py

# 3) 环境自检（会探针 JLink 版本，不连目标）
"$PY" -c "import sys; sys.path.insert(0,'$SK'); from jlink_commander import selftest; import json; print(json.dumps(selftest(), indent=2, ensure_ascii=False))"

# 4) 生成一段 no-halt 采样脚本看看（不执行）
"$PY" -c "import sys; sys.path.insert(0,'$SK'); from jlink_commander import build_nohalt_sample_script as b; print(b([('drv',0x20000000,16)], samples=3, period_ms=100, init_ms=500))"
```

全部无报错即说明服务可用。真机动作在 WorkBuddy 内经由 MCP 工具触发。

---

## 最小用法示例（伪代码）

```text
# 1) 解析 S32K144 工程的观测层地址
jlink_dwarf_resolve(axf="MCSPTE1AK144_PMSM_FOC_2Sh_Keil.axf",
                    globals={"g_obsTel":"ObsTel_t","g_coreCfg":"ObsCoreCfg_t"},
                    member_paths={"g_obsTel":[["dTheta",["dTheta"]],["omegaSelf",["omegaSelf"]]],
                                  "g_coreCfg":[["mode",["mode"]]]})

# 2) 稳态采样 60 帧，并把 mode 在线改成 2.0（自主角度接管），不重烧
jlink_nohalt_sample(axf=..., samples=60, period_ms=250, init_ms=5000,
                    regions_spec=[{global:"g_obsTel",member:"dTheta",length:4},
                                  {global:"g_obsTel",member:"omegaSelf",length:4}],
                    writes=[{addr:"0x1FFF8974", value:"2.0"}],
                    decode=[{region:"g_obsTel",type:"f32",offset:80,name:"dTheta"},
                            {region:"g_obsTel",type:"f32",offset:76,name:"omegaSelf"}])
```

---

## 铁律速记（详见 `references/jlink_reference.md`）

- **B20**：`connect` 复位冲掉独立 `w4` → 写 RAM 与读回必须在同一 Commander 会话。
- **B22**：稳态采样默认 `NoHalt`，**绝不 `h` halt 内核**（否则 PDB SEQERR 伪影）。
- **R6**：改结构后地址漂移 → 用 `jlink_dwarf_resolve` 重算，禁止写死。
- **禁 GDB**：全程 Commander，不用 J-Link GDB。

---

## 许可证

[MIT](../../LICENSE) © 2026 BreezeKitte ｜ 源码头带 SPDX：`SPDX-License-Identifier: MIT`
