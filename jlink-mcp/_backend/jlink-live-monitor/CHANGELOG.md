# CHANGELOG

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
