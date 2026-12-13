"""elab-MCP：把驾驶舱的 HTTP ICD 收成意图级 MCP 工具（stdio 传输）。

入口：``python -m elab_mcp.server``（PYTHONPATH 指向 ``services/``）；
Windows 便捷入口：仓库根的 ``elab-mcp.cmd``。

★ 这里**刻意不做** ``from .server import ...`` 再导出：包初始化时先把 ``server``
拉进 ``sys.modules``，会让 ``python -m elab_mcp.server`` 触发
``RuntimeWarning: found in sys.modules ... may result in unpredictable behaviour``，
而且 stderr 上多一行噪声（宿主日志里全是它）。要拿常量就直接
``from elab_mcp.server import SERVER_NAME`` —— 显式、无副作用。
"""

__all__: list[str] = []
