"""带错误码的异常 —— 跨模块共享的**值类型**，不隶属于任何实现模块。

为什么单独成模块（架构审查 2026-12-12 P2-b）：

* ``DebugError`` 原先定义在 ``debugsession.py``（调试会话运行时），而
  ``debugstore.py``（断点/配置持久化）也要用它报 ``debug-rev-conflict`` ——
  于是持久化层反向 ``import`` 会话层，两者成环（靠函数内延迟导入掩盖）。
* 异常类型是**词汇**，不是实现：谁都要能构造、谁都不该依赖别人的运行时。

2026-12-12 第二轮（P2-a 附带）：``ElabError``（"可预期的用户错误"）从
``config.py`` 搬到这里，理由同上——数据层（``packio`` / ``market``）只需要
"能抛一个用户可读错误"，不该为此依赖整棵配置树。

★ 搬家后 ``debugsession.DebugError`` / ``config.ElabError`` / ``pkg.PackError``
  仍是同名引用（``from .errors import`` 的兼容导出），既有
  ``except ElabError`` / ``assertRaises`` 全部不受影响。
"""

from __future__ import annotations


class ElabError(RuntimeError):
    """elab 的可预期错误（用户可修复），CLI 捕获后打印为 human 消息。"""


class DebugError(RuntimeError):
    """带错误码的调试异常（HTTP 层据此映射 §6.3 错误码表）。"""

    def __init__(self, code: str, message: str, hint: str = ""):
        super().__init__(message)
        self.code = code
        self.message = message
        self.hint = hint

    def as_dict(self) -> dict:
        d = {"code": self.code, "message": self.message}
        if self.hint:
            d["hint"] = self.hint
        return d
