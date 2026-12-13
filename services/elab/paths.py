"""elab.paths —— 路径字符串的**纯函数叶子**（正斜杠约定）。

为什么单独成模块（架构审查 2026-12-12，P2-a 附带）：
``to_fwd`` / ``to_os_path`` 是"输出什么形式的路径"这种词汇级约定，原先住在
``config.py``（配置树 + 主机层 + 芯片层），于是**任何要格式化路径的模块都被
迫依赖整个配置层**。抽成叶子后，``packio`` / ``market`` 这类数据层可以只依赖
"词汇"，不依赖配置实现——``config ↔ pkg`` 这条受控倒置就不会顺带把市场层
也卷进环里。

本模块不 import 任何 elab 模块（门禁见 ``tests/test_kernel_layers.py``）。
``config.to_fwd`` / ``config.to_os_path`` 仍是同名引用（兼容导出），
既有 ``from .config import to_fwd`` 的调用点无需改动。
"""

from __future__ import annotations

import os


def to_fwd(p) -> str:
    """统一为正斜杠字符串（cmake 参数用）。"""
    s = str(p)
    return s.replace("\\", "/")


def to_os_path(p) -> str:
    """转为当前系统原生的路径字符串（PATH 用）。"""
    return os.path.normpath(str(p))
