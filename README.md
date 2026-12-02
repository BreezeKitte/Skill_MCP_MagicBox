# Skill_MCP_MagicBox

一个 **WorkBuddy 技能 / MCP 服务集合仓库（mono-repo）**，把多个可独立安装、独立版本化的
Skill 与 MCP 服务放在一起，方便统一管理、分享与协作。

每个子项目是一个**自包含的目录**，可单独复制安装，互不依赖。

---

## 项目目录

| 项目 | 说明 | 版本 | 路径 |
|---|---|---|---|
| **it6721-control** | ITECH IT6721 程控直流电源（0–60V/8A/180W）的 Skill + 纯标准库 MCP 服务，20 个工具、内置模拟器、三重安全边界 | `it6721-control/v1.0.0` | [`it6721-control/`](it6721-control/) |
| **jlink-commander** | J-Link Commander 实战技巧 Skill + 纯标准库 Python MCP：烧录、不停机 NoHalt 读 RAM、同会话写 RAM 在线 A/B、DWARF 解析绝对地址、宽度读写(mem8/16/32,w1-8)、savebin/verifybin/erase、ShowHWStatus 电源预检、故障寄存器解码、持久会话（一次 connect 不复位）。**禁用 J-Link GDB**。MCP 注册名 **`Jlink-Commander`**（大写 C，与系统里 `jlink` node MCP 区分），28 个工具 | `jlink-commander/v1.4.0`（另含 7 个尚未打 tag 的 DWARF 新工具：parse_struct/addr2line/func_info/type_tree/var_location/stack_trace/macro_info，源码共 28 个工具；详见下方验证报告） | [`jlink-commander/`](jlink-commander/) |
| **jlink-live-monitor** | J-Link 在线监控 Skill + MCP：把 R10 时序（供电确认 → `connect(go=false)` → settle → `g` → 全程 NoHalt）固化为状态机 + 8 个工具，按 DWARF 字段名+时间戳采样、长波形 CSV/JSON 记录、在线 A/B 写读回、真转判据守卫（omega/theta 非判据）。**不重实现原子能力**，通过 `sys.path` 复用同机的 `jlink-commander`。MCP 注册名 **`Jlink-Live-Monitor`**（大写 L/M） | `0.1.0`（首版，待打 tag） | [`jlink-live-monitor/`](jlink-live-monitor/) |
| **jlink-mcp** | **统一 J-Link MCP 入口**：单一 stdio server 把 commander/live-monitor 共 39 个工具去重压缩到 16 个，按用途二分路由——写/CPU/内核/静态 → `cmd_*`，纯数据读取（尤其高频）→ `hss_*`；新增 `jlink_route`（Agent 场景自动选通道）、`rtt`（评估/指引）、`sv`（SystemView CLI/指引）。**复用前两个 skill 的实现，不复制代码**；MCP 注册名 **`Jlink-MCP`** | `jlink-mcp/v1.1.0` | [`jlink-mcp/`](jlink-mcp/) |

> **三 skill 层级**：`jlink-commander`（原子层）→ `jlink-live-monitor`（编排层）→ `jlink-mcp`（统一入口层）。`jlink-mcp` 依赖前两者同级安装；详见下方专项说明。

> 新增项目时，在仓库根目录下新建一个与项目同名的子目录，结构参照 `it6721-control/`
> （`SKILL.md` + `README.md` + `CHANGELOG.md` + `examples/` + `references/` + `scripts/`）。

---

## 通用安装（安装其中任意一个项目）

```bash
# 1) 克隆（只需一次；所有项目共用同一份克隆）
git clone https://github.com/BreezeKitte/Skill_MCP_MagicBox.git
cd Skill_MCP_MagicBox

# 2) 把目标项目目录复制到 WorkBuddy 用户级技能目录
cp -r <项目名> "$HOME/.workbuddy/skills/<项目名>"

# 3) 复制该项目的连接器配置模板，改成你本机的脚本绝对路径
cp <项目名>/examples/*.mcp.json "$HOME/.workbuddy/<项目名>.json"
```

然后**完全重启 WorkBuddy** → 打开**连接器管理页（右上角）→ 自定义连接器** → 找到对应服务 → 点 **Trust** 启用。

---

## J-Link 三 skill 专项说明（`jlink-commander` + `jlink-live-monitor` + `jlink-mcp`）

> **现状（2026-12-02 起，DSH profile `desktop`）**：只接线 `Jlink-MCP` 与 `it6721-control` 两个 server。
> `Jlink-Commander` 与 `Jlink-Live-Monitor` 已**退役**：`jlink-mcp` v1.2.0 把两者整棵树并入
> `jlink-mcp/scripts/_backend/`（保持互为同级），因此这两个目录**可以删除**，无需再单独安装。
> 接线配置见 `dsh-bundles/jlink-mcp/cordis.patch.yml`。


### 统一入口层 `jlink-mcp`（推荐日常使用）

`jlink-mcp` 是**统一入口**：单一 stdio server（注册名 `Jlink-MCP`），16 个工具覆盖写/控制/读波形/真转守卫/路由/RTT/SystemView 指引，替代同时启用前两个 server（39 → 16 工具，描述字符约 6000 → 2231）。它**不复制底层实现**，通过 `sys.path` import 两个现有 server 模块。

- **前置**：`jlink-commander/` 与 `jlink-live-monitor/` 必须与 `jlink-mcp/` 同级装在 `~/.workbuddy/skills/`（不同级时设 `JLINK_COMMANDER_SKILL_DIR` / `JLINK_LIVE_MONITOR_SKILL_DIR`）。
- **安装**：复制 `jlink-mcp/` 到 skills 目录 → 改 `examples/jlink-mcp.mcp.json` 里 launcher 绝对路径 → 只注册 `Jlink-MCP` 一个 server（**不要与前两个 server 同时启用**，探针独占冲突；前两个保留作回滚）。
- **用途二分**：写 / CPU 控制 / 内核操作 / DWARF 静态 → `cmd_*`；纯数据监控与读取（尤其高频波形）→ `hss_*`。拿不准时调 `jlink_route(task="…")` 自动选通道。
- **能力边界**：HSS 只读波形且独占探针（商用需 SEGGER SDK 许可）；RTT/SystemView 数据流需目标固件插桩，`rtt`/`sv` 工具只做评估/指引，不伪造数据。真转只认 Hall + 用户现场，不认 `omega/theta/appState`。

以下两个 skill 配套使用，有明确分工，安装时有额外约束（`jlink-mcp` 依赖二者）：

### 分工（一个原子层，一个编排层）
- **`jlink-commander`（原子层）**：烧录、NoHalt 读 RAM、同会话写 RAM、DWARF 地址解析、持久会话、故障寄存器解码等**原子工具**，注册名 `Jlink-Commander`，工具前缀 `mcp__Jlink-Commander__jlink_*`。
- **`jlink-live-monitor`（编排层）**：在线监控的**状态机 + 防错守卫 + 带字段名的时间序列**，注册名 `Jlink-Live-Monitor`，工具前缀 `mcp__Jlink-Live-Monitor__monitor_*`。它**不复制、不重实现** commander 的代码。

### 目录必须同级（关键）

> **v1.2.0 起 `jlink-mcp` 已自包含**（两个后端并入 `_backend/`）；本节只适用于仍单独使用这两个 skill 的场景。
`jlink-live-monitor/scripts/live_monitor/bridge.py` 默认用 `../jlink-commander/scripts` 定位依赖。因此两个目录在 `~/.workbuddy/skills/` 下**必须同级**：

```
~/.workbuddy/skills/
├── jlink-commander/        ← 先装
└── jlink-live-monitor/     ← 后装，复用前者
```

若不同级，设环境变量 `JLINK_COMMANDER_SKILL_DIR` 指向 `jlink-commander/scripts` 的绝对路径。

### 跨机器安装步骤
1. `git clone https://github.com/BreezeKitte/Skill_MCP_MagicBox.git`
2. 把 `jlink-commander/` 和 `jlink-live-monitor/` **两个目录一起**复制到 `~/.workbuddy/skills/`（保持同级）。
3. 复制连接器中配置模板并改成**本机 launcher 绝对路径**：
   - `jlink-commander/examples/jlink-commander.mcp.json` → `~/.workbuddy/Jlink-Commander.json`
   - `jlink-live-monitor/examples/jlink-live-monitor.mcp.json` → `~/.workbuddy/Jlink-Live-Monitor.json`
   - Windows 用 `.bat`、Linux/macOS 用 `.sh`；如需列入中央 `~/.workbuddy/mcp.json` 请手动同步。
4. 完全重启 WorkBuddy → 连接器管理页 → 自定义连接器 → 分别 **Trust** `Jlink-Commander` 与 `Jlink-Live-Monitor`。
5. 先跑 `jlink_selftest`（ commander ）与 `monitor_selftest`（ live-monitor，9/9 ）确认环境，再上真机。
6. 台架动作前用 `jlink_hw_status` 或 `it6721-control` 确认供电；live-monitor 只在 `power_confirmed=true` 时启动，不碰电源。

### 离线依赖的真实结论（重要）
- `jlink-commander` 的第三方依赖是 `pywinpty`（持久会话伪终端，ABI 绑定）与 `pyelftools`（DWARF 解析）。`scripts/jlink_commander/bootstrap.py` 的 `ensure_deps()` 用 **`pip install --no-index --find-links vendor --target .deps`**（pip 不可用时回退直接解压 wheel），把依赖装进 skill 目录内的 `.deps/py3XX/`，不联网、不装系统 Python、不需管理员权限。
- **它无法脱离 `vendor/*.whl` 离线自举**：`vendor/` 没有 wheel 时，`ensure_deps()` 直接返回 `ok=false` + 「vendor/ 下没有 wheel，无法离线自举」。因此本仓库**有意随 `jlink-commander/vendor/` 提交了 4 个 wheel**（`pyelftools-0.33-py3-none-any` + `pywinpty-3.1.2` 的 cp310/cp312/cp313 win_amd64），换机后开箱即用。`.gitignore` 排除的是运行时生成的 `.deps/`，不是 `vendor/`。
- 若你手动剔除了 vendor wheel，则**首次使用必须先从原 skill 目录把 `vendor/` 整个复制回来，或联网执行 `pip install pyelftools pywinpty`**；否则持久会话（`jlink_session_*`）与 DWARF 解析（`jlink_dwarf_resolve`、`dwarf_layout.py`）不可用，但 `selftest`、`jlink_hw_status` 等纯标准库工具仍可工作。
- `jlink-live-monitor` 自身无 `vendor/`，它的第三方依赖复用 `jlink-commander` 的 `vendor/` 与 `bootstrap`，同样遵循上述结论。核心逻辑只用标准库，`selftest` 不依赖上述模块也能跑。

### 验证
无真机全量测试报告见 [`jlink-live-monitor/tests/TEST_REPORT_20261120.md`](jlink-live-monitor/tests/TEST_REPORT_20261120.md)（编译/离线自举/MCP 协议/工具真数据/状态机守卫/边界/跨 skill 集成，**41/41 PASS**；机器可核验结果在 `tests/test_results.json`）。复现：`cd jlink-live-monitor/tests && python test_all.py`。

---

## GitHub 访问（Windows 受限环境下必须走系统 SSH）

git 自带的 MSYS `ssh.exe` 在受限环境（沙箱/受限令牌）里会直接失败，换写法无效：

```
fatal error - couldn't create signal pipe, Win32 error 5
fatal: Could not read from remote repository.
```

`https://` 走 schannel 则报 `SEC_E_NO_CREDENTIALS (0x8009030e)`。
系统 OpenSSH（`C:\Windows\System32\OpenSSH\ssh.exe`）是好的，`ssh -T git@github.com` 正常返回
`Hi <user>! You've successfully authenticated`。可用写法：

```powershell
# 单次
git -c core.sshCommand="C:/Windows/System32/OpenSSH/ssh.exe" fetch origin

# 永久（当前用户）
git config --global core.sshCommand "C:/Windows/System32/OpenSSH/ssh.exe"
```

判据：`git fetch` 后 `git status -sb` 不再显示 `behind`，且 `ls-remote` 能列出 `refs/heads/main`。
若 git 的 MSYS 进程在沙箱内建不了管道，只能提权执行，不要反复换写法重试。
## 版本与迭代约定（多项目独立管理）

为了让多个项目在**同一个仓库**里各自独立演进，采用以下约定：

- **命名空间标签**：每个项目的版本标签格式为 `<项目名>/vX.Y.Z`
  （例如 `it6721-control/v1.0.0`）。这样各项目可独立打 tag，互不覆盖。
- **MCP / Skill 注册名必须唯一、可辨识**（重要）：每个新增的 Skill + MCP，其 MCP `serverInfo.name`
  与连接器 key（即 `~/.workbuddy/mcp.json` 里的键，以及 `examples/*.mcp.json` 的键）**必须使用一个
  与其他 MCP 不重名、人类一眼能分辨的名字**，不允许多个 MCP 共用一个泛化名字（否则在连接器列表里
  无法区分）。命名建议：`项目功能 + 实现方式` 的清晰组合，例如本仓库的 `it6721-control`、
  `Jlink-Commander`。Skill 目录名可保持 kebab-case（如 `jlink-commander`），但暴露在系统里的 MCP
  注册名要足够独特。改动 serverInfo.name 属**破坏性变更**，须在 CHANGELOG 标注并提醒重新 Trust。
- **每个项目自带 `CHANGELOG.md`**，只记录该项目的变更；仓库级变动（如新增项目、改索引）才动 root 提交。
- **分支**：`main` = 稳定基线，`dev` = 日常迭代（可针对某项目开 `dev-<项目名>` 分支）。
- **提交规范**：conventional commits（`feat:` / `fix:` / `docs:` / `chore:`），提交信息建议带项目名前缀，如 `feat(it6721-control): ...`。
- **更新某个项目的工作流**：
  1. 在 `dev`（或 `dev-<项目名>`）改动该项目；
  2. 本地跑自检（见各项目 README 的"冒烟自检"）；
  3. 规范提交 → `git tag <项目名>/vX.Y.Z` → 推分支与 tag；
  4. 稳定后合入 `main`，并把 `scripts/` 重新同步到 `~/.workbuddy/skills/<项目名>/`。

---

## 许可证

[MIT](LICENSE) © 2026 BreezeKitte

仓库级 LICENSE 覆盖整体；每个源码文件头另带 SPDX 标识：

```text
# Copyright (c) 2026 BreezeKitte
# SPDX-License-Identifier: MIT
```

源码被单独复制、分发时，许可声明随文件一起走，符合 MIT 要求。

---

## 路线图

- [x] **jlink-commander**：已将 J-Link Commander 实战技巧（NoHalt 采样 / 同会话写读 B20 / DWARF 地址重算 R6 / 禁 GDB）封装为 `jlink-commander/` 子项目（Skill + Python MCP，现有 `jlink-commander/v1.4.0`，28 个工具）。MCP 注册名 `Jlink-Commander`，并提供跨平台启动器、自动探测 J-Link/Python、vendor 离线自举，便于分享。本机另有一个第三方 npm 包 `jlink-mcp@0.8.0` 仅作通用 Commander 封装，与本 skill 互补、不冲突。
- [x] **jlink-live-monitor**：新增在线监控编排层（R10 状态机 + g 后禁 connect/halt 守卫 + DWARF 字段名时间序列 + 真转判据守卫），复用 commander、不复制代码，8 个工具，无真机全量测试 41/41 PASS（见专项说明）。MCP 注册名 `Jlink-Live-Monitor`。
- [x] **MCP 注册名唯一化约定**：已写入上方「版本与迭代约定」，新增 Skill/MCP 必须暴露不重名、可辨识的注册名，避免系统里多个 MCP 同名无法区分。
- [ ] 工具声明名去重：当前 `it6721-control` 暴露为 `mcp__it6721-control__it6721_*`，服务名与工具前缀重复 `it6721`；如需更短名字可机械去掉工具声明前缀。
- [ ] 真机写指令级实测文档（判通硬指标达成后的端到端范例）。