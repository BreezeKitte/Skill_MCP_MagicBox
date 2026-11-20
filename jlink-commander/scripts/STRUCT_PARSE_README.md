# DWARF 结构体解析工具 — 实现说明

> 工程：`Breeze_FOC_S32K144`　目录：`tools/`　日期：2026-11-20
> 原则：**只读工程源码 + 在 tools/ 下新增文件；不改 foc/board/app 源码；不上电、不使用 J-Link。**

---

## 1. 背景与目标

用户反复因**手算 struct 字段 offset** 出错（3 次）导致误判，要求把这项能力脚本化："一次性犯错，不要次次犯错"。

目标：从 Keil `.axf` 的 DWARF 调试信息**自动**提取结构成员 offset，生成带字段名的内存解析脚本，并配好防呆自检。

---

## 2. 实现清单（对照要求）

| 要求 | 实现情况 |
|---|---|
| `dwarf_layout.py`：axf + 结构名 → name/type/offset/size 的 JSON | 已完成。支持 typedef、嵌套结构、数组、枚举、位域；`--flat` 展开嵌套，`--cache` 生成多结构缓存 |
| `parse_memory.py`：hex/文件 + 结构名 + 基址 → 字段表格 | 已完成。按 DWARF 布局解码 float/int/uint/enum/array/位域；`--json` 输出结构化结果 |
| buffer 长度校验 | 已完成：整体长度 + 逐字段边界两层，明确报出缺多少字节 |
| `foc_layout.json`：5 个常用结构缓存，带生成时间与 axf sha256 | 已完成，sha256 实测匹配 |
| `README.md`：用法示例，含 J-Link mem 读回解析 | 已完成 |
| 禁止硬编码字段 offset | 已满足。所有 offset 唯一来源是 `DW_AT_data_member_location`；JSON 缓存中的数字均为 DWARF 导出值 |
| 自检：越界明确报错 + 非法 float 警告 | 已完成（见第 6 节） |
| 实测验证 s_foc 布局 | 已完成：39 个字段，字段名与出现顺序和 `foc/foc_control.h` 完全一致 |
| 幂等 | 已完成：重新从 axf 提取的结果与缓存逐结构相等 |
| MCP 封装评估 | 已给出方案，未修改 `~/.workbuddy/mcp.json`（见第 8 节） |

---

## 3. 探测到的工具环境

| 工具 | 探测结果 | 采用 |
|---|---|---|
| `python3` | 3.13.14 | 是 |
| `pyelftools` | 0.33，`import elftools` 成功 | **是，主方案** |
| `arm-none-eabi-readelf` | 未作为主方案 | 否 |
| `llvm-readelf` | 未作为主方案 | 否 |
| Keil 自带 readelf/dwarfdump | 无需依赖（pyelftools 可完整读取） | 否 |
| axf | ELF32 / little-endian / **DWARF v4**，`.debug_info` 54388 字节 | 是 |
| Keil UV4 | `C:/Keil_v5/UV4/UV4.exe`（本工具不调用） | 否 |

实测 axf 的 DWARF 中，结构均以 `DW_TAG_typedef` 形式出现，多个编译单元有重复 typedef；脚本按"尺寸最大、成员最多"选取最完整定义。

---

## 4. 核心设计

1. **offset 唯一来源**：成员 DIE 的 `DW_AT_data_member_location`。pyelftools 返回整数或 exprloc，统一经 `_const_from_expr()` 解析（含 ULEB128 兜底）。代码里没有任何字段 offset 常量。
2. **typedef 链穿透**：`typedef → volatile/const → base struct`，记录 `typedef_name` 作为显示类型名；`DW_AT_byte_size` 决定字段宽度。
3. **类型规范化**：把 DWARF 基础类型编码（注意 pyelftools 的 `DW_AT_encoding` 是整数，需经 `ENUM_DW_ATE` **反查**）映射为 `float / int / uint / enum / pointer / array / struct / union / bits`，并记录枚举值表、数组元素类型。
4. **嵌套展开**：`flatten()` 递归展开嵌套结构，生成 `pid_speed.kp` 这类带路径、带绝对 offset 的字段列表；`FOC_Controller` 展开后共 104 个字段。
5. **缓存防呆**：`foc_layout.json` 记录 axf 的 sha256、大小、DWARF 版本和生成时间。`parse_memory.py --axf` 模式下若发现 sha256 不匹配，直接拒绝解析并提示重新生成缓存。

---

## 5. 怎么用（详见 README.md）

```bash
# 查看布局
python3 dwarf_layout.py ../build/gd3000_2sh/Breeze_FOC_S32K144.axf FOC_Controller

# 展开嵌套
python3 dwarf_layout.py ../build/gd3000_2sh/Breeze_FOC_S32K144.axf FOC_Controller --flat

# 更新缓存（axf 重新编译后必做）
python3 dwarf_layout.py ../build/gd3000_2sh/Breeze_FOC_S32K144.axf \
  --cache FOC_Controller foc_observer_state_t foc_startup_state_t \
          foc_control_state_t FocApp_Cmd_t -o foc_layout.json

# 解析 J-Link mem 读回
python3 parse_memory.py s_foc_mem.txt FOC_Controller --base 0x20000364

# 自检
python3 parse_memory.py --selftest --axf ../build/gd3000_2sh/Breeze_FOC_S32K144.axf
```

读回 `s_foc` 的基址 `0x20000364` 来自 axf 符号表，README 给出了可直接复制的提取命令。符号 size 与 DWARF byte_size 逐一吻合，可交叉校验。

---

## 6. 自检机制（三层，全部实测）

1. **整体长度**：`len(buf) < byte_size` → 明确报错并指出缺多少字节、建议读取长度。
   ```
   解析失败: 内存长度不足：FOC_Controller 的 DWARF byte_size = 388 字节，但只读回 100 字节，缺少 288 字节。
   请增大 J-Link 读取长度（例如 mem 读取长度设为 388），否则后半段字段会被误读。
   ```
2. **逐字段边界**：任一字段 `offset+size > len(buf)` → 列出字段名、offset、size、缺口字节数（`validate()`）。
3. **非法 float**：NaN / Inf / `|v| > 1e6` → 警告（实测往 `t_elapsed` 写 NaN 当场报出）：
   ```
   ! t_elapsed = nan : 非法 float: NaN（offset 错 / 未初始化 / 非 float 区）
   ```

另提供 `--selftest`：从 DWARF 动态找到第一个 float 字段，写入 1234.5 后回读比对，再用半长 buffer 验证必须被拒绝——测试本身也不硬编码 offset。

---

## 7. 实测验证记录

| 验证项 | 结果 |
|---|---|
| `FOC_Controller` 布局 | 388 字节，39 个直接字段，offset `0,4,8,...,384` |
| **s_foc 字段顺序 vs 源码** | **39 个字段，顺序问题中 0 项，与 `foc_control.h` 完全一致** |
| 嵌套展开 | 104 个扁平字段，如 `pid_speed.kp @100`、`pid_iq.kp @180` |
| 枚举 | `FOC_State` 值表从 DWARF 读出；`state=0` 显示为 `FOC_STATE_INIT(0)` |
| 5 个结构 | `foc_observer_state_t` 108/27、`foc_startup_state_t` 44/10、`foc_control_state_t` 72/14、`FocApp_Cmd_t` 80/31 |
| 符号表交叉校验 | `s_foc 0x20000364 size=388`、`g_foc_cmd 0x20000180 size=80` 等，与 DWARF byte_size 一致 |
| 幂等 | 重新提取 vs 缓存：`True` |
| sha256 防呆 | 篡改 axf 一字节后解析被拒（退出码 3） |
| 短 buffer | 388 字节结构只读 100 字节 → 明确拒绝 |
| NaN 警告 | 注入 NaN 后当场报出 |
| 文件输入 | J-Link 风格 `0xADDR: xx xx ...` 正确提取 388 字节，`--base` 地址正确 |
| 缓存模式 | 不传 `--axf` 时默认读 `foc_layout.json`，解析正常 |

---

## 8. MCP 封装建议（方案，未实施）

**可行性：高。** 核心逻辑已是纯 Python 库函数，封装只需一层薄适配：
- `dwarf_layout.DwarfLayout(axf).layout(name)` / `flatten(layout)`
- `parse_memory.parse(layout, buf, base)` / `value_warning(...)`

### 建议 tool：`parse_struct`

| 参数 | 类型 | 说明 |
|---|---|---|
| `struct_name` | string（必填） | 如 `FOC_Controller` |
| `hex_data` / `mem_file` | string（二选一） | 内存 hex 或 J-Link dump 文件 |
| `axf_path` / `layout_path` | string（二选一） | axf 路径或缓存路径 |
| `base` | string（可选） | 起始地址，如 `0x20000364` |

输出：结构化字段表（path/offset/size/type/kind/value/display/warning）+ warnings 列表；错误以 MCP 结构化错误返回 `ParseError` 信息。

### 实现骨架

```python
from mcp.server.fastmcp import FastMCP
from dwarf_layout import DwarfLayout, flatten
import parse_memory

mcp = FastMCP("dwarf-struct")

@mcp.tool()
def parse_struct(struct_name: str, hex_data: str = "", mem_file: str = "",
                 axf_path: str = "", layout_path: str = "", base: str = "") -> dict:
    # 1) 取布局（axf 直取或读缓存；有 axf 时校验 sha256）
    # 2) decode_hex_text / read_input 读 buffer
    # 3) parse_memory.parse() 返回字段表
    # 4) 捕获 ParseError -> MCP 错误
    ...
```

### 缓存策略

以 axf 的 sha256 为 key 缓存布局；MCP server 启动时校验 `foc_layout.json` 的 sha256，避免每次全量扫 DWARF，也避免 axf 更新后布局过期。

### 关于"attach 流程脚本化"

用户原话包含"包括 attach 的流程"。建议后续再加一个 `read_struct` tool：先通过 J-Link（命令行 `JLinkExe` 或已授权的 J-Link MCP connector）按符号表地址读 mem，再调用 `parse_struct`。**本次严格按"不上电、不碰硬件"边界，未实现 attach 部分。**

### 部署注意

需要修改 `~/.workbuddy/mcp.json` 增加 server 条目——**本次未修改该文件**，须经用户明确同意后再做。server 工作目录建议设为工程 `tools/`，否则相对路径失效。

---

## 9. 遗留限制

- 仅支持本工程的小端 32 位 ARM / DWARF v4；大端或 64 位目标需调整解码宽度。
- `FOC_State` 在 DWARF 中 `byte_size=1`（编译器按最小宽度编码），C ABI 实际按 4 字节对齐；本工程枚举值 0~4，按 1 字节读取结果正确。
- 多 CU 重复 typedef 取最完整定义（经验证与源码一致）。
- 位域按 DWARF v4 的 `DW_AT_bit_offset`（从存储单元最高位起算）解析；当前工程结构未使用位域。
- `parse_memory.py` 从文本提取所有两字节 hex token；若 dump 中混有大量非内存 hex 文本需先清理。
- 本工具为离线工具，不 attach J-Link、不上电、不修改任何 FOC 源码。

---

## 10. 产出文件

- `tools/dwarf_layout.py`（DWARF 布局提取，含缓存生成）
- `tools/parse_memory.py`（内存 hex 解析，含三层自检）
- `tools/foc_layout.json`（5 结构缓存，带生成时间与 axf sha256）
- `tools/README.md`（用法示例，含 J-Link mem 读回流程）
- `tools/DWARF解析工具_说明.md`（本文件）
