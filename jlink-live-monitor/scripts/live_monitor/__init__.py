"""jlink-live-monitor 核心逻辑：状态机、采样、桥接、自检。

设计分层：
  state.py      纯状态机 + 可注入 backend（R10 时序 / NoHalt 守卫）
  sampling.py   纯采样/记录/A-B 逻辑（依赖注入，可单测）
  bridge.py     sys.path 复用 jlink-commander，注入真实实现
  selftest.py   无真机单元测试
"""

__version__ = "0.1.0"
