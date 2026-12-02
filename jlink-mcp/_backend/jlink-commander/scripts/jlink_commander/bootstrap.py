#!/usr/bin/env python3
# Copyright (c) 2026 BreezeKitte
# SPDX-License-Identifier: MIT

"""离线依赖自举 —— 让本 skill 换台电脑、换个 Python 也能直接用。

===========================================================================
要解决的问题
===========================================================================
本 skill 有两个第三方依赖：
    pywinpty   持久会话所需的伪终端（C 扩展，版本/架构相关）
    pyelftools DWARF 解析（纯 Python）

如果把这两个留给使用者自己 `pip install`，那就等于"只能在我这台机器上用"。
所以把 wheel 一起放进 `vendor/`，在 MCP 启动时自动装进 skill 目录内的
`.deps/`（**不污染系统 Python、不需要管理员权限、不需要联网**），
再把 `.deps` 插到 `sys.path` 最前面。

===========================================================================
两条安装通道（按可靠性排序）
===========================================================================
1. `pip install --no-index --find-links vendor --target .deps`
   pip 自己按 PEP 425 标签匹配当前解释器/平台，最稳。
2. 直接解压 wheel（wheel 就是 zip）
   pip 不可用/被限制时的兜底；自己按 `cp3XX` / `abi3` / `none-any` 标签
   挑选匹配当前 Python 的那个 wheel，避免把多个版本的 winpty/ 解到同一目录。

===========================================================================
不做什么
===========================================================================
· 不写注册表、不装到系统 site-packages、不改 PATH。
· 不在 import 阶段抛异常：装不上只是让持久会话不可用，其它 jlink_* 工具
  （不依赖 pywinpty）仍应正常工作。
"""

import glob
import os
import sys
import zipfile

# skill 根目录：scripts/jlink_commander/bootstrap.py → 上溯三级
#   .../jlink-commander/scripts/jlink_commander/bootstrap.py
#       ↑1 scripts/jlink_commander  ↑2 scripts  ↑3 jlink-commander
_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
# 按解释器版本分目录：pywinpty 的 .pyd 是 ABI 绑定的（cp310/cp311/...），
# 同一台机器上换 Python 版本时必须各装各的，否则会互相覆盖成坏包。
_DEPS = os.path.join(_ROOT, ".deps", "py%d%d" % sys.version_info[:2])
_VENDOR = os.path.join(_ROOT, "vendor")

# dist 名 -> 顶层 import 名
_PKGS = (("pywinpty", "winpty"), ("pyelftools", "elftools"))


def _ensure_path():
    if os.path.isdir(_DEPS) and _DEPS not in sys.path:
        sys.path.insert(0, _DEPS)


def _missing():
    out = []
    for dist, mod in _PKGS:
        try:
            __import__(mod)
        except Exception:
            out.append(dist)
    return out


def _py_tag():
    return "cp%d%d" % (sys.version_info.major, sys.version_info.minor)


def _pick_wheel(dist):
    """在 vendor/ 里挑一个与当前解释器匹配的 wheel。"""
    cands = sorted(glob.glob(os.path.join(_VENDOR, dist + "-*.whl")))
    if not cands:
        return None
    tag = _py_tag()
    for c in cands:                      # 精确版本标签优先
        if tag in os.path.basename(c):
            return c
    for c in cands:                      # 再退 abi3 / 纯 Python
        b = os.path.basename(c)
        if "abi3" in b or "none-any" in b:
            return c
    return None


def _install_via_pip(dists):
    import subprocess
    cmd = [sys.executable, "-m", "pip", "install", "--no-index",
           "--find-links", _VENDOR, "--target", _DEPS, "--upgrade",
           "--disable-pip-version-check", "--no-warn-script-location", "--quiet"]
    res = []
    for d in dists:
        try:
            p = subprocess.run(cmd + [d], capture_output=True, text=True, timeout=240)
            res.append({"pkg": d, "via": "pip", "rc": p.returncode,
                        "err": (p.stderr or "").strip()[-400:]})
        except Exception as exc:  # noqa: BLE001
            res.append({"pkg": d, "via": "pip", "rc": -1, "err": str(exc)})
    return res


def _install_via_unzip(dists):
    res = []
    for d in dists:
        w = _pick_wheel(d)
        if not w:
            res.append({"pkg": d, "via": "unzip", "rc": -1,
                        "err": "vendor/ 里没有与 %s 匹配的 wheel（需要 %s 或 abi3/none-any）"
                               % (_py_tag(), _py_tag())})
            continue
        try:
            os.makedirs(_DEPS, exist_ok=True)
            with zipfile.ZipFile(w) as z:
                z.extractall(_DEPS)
            res.append({"pkg": d, "via": "unzip", "rc": 0,
                        "err": "", "wheel": os.path.basename(w)})
        except Exception as exc:  # noqa: BLE001
            res.append({"pkg": d, "via": "unzip", "rc": -1, "err": str(exc)})
    return res


def ensure_deps(verbose=False):
    """确保依赖可用。返回报告字典（永不抛异常）。"""
    report = {"deps_dir": _DEPS, "vendor": _VENDOR,
              "python": "%d.%d.%d" % sys.version_info[:3],
              "actions": [], "still_missing": []}
    _ensure_path()
    missing = _missing()
    report["missing_at_start"] = missing
    if not missing:
        report["ok"] = True
        return report
    if not os.path.isdir(_VENDOR) or not glob.glob(os.path.join(_VENDOR, "*.whl")):
        report["ok"] = False
        report["error"] = "vendor/ 下没有 wheel，无法离线自举"
        report["still_missing"] = missing
        return report

    report["actions"] += _install_via_pip(missing)
    # pip 没搞定的，用解压兜底
    _ensure_path()
    left = [d for d, mod in _PKGS
            if d in missing and _import_fails(mod)]
    if left:
        report["actions"] += _install_via_unzip(left)

    _ensure_path()
    try:
        import importlib
        importlib.invalidate_caches()
    except Exception:
        pass
    report["still_missing"] = _missing()
    report["ok"] = not report["still_missing"]
    return report


def _import_fails(modname):
    try:
        __import__(modname)
        return False
    except Exception:
        return True


if __name__ == "__main__":
    import json
    print(json.dumps(ensure_deps(verbose=True), ensure_ascii=False, indent=2))
