"""AAU Research AI · Python 工具服务（第一阶段）。"""

# ⚠️ 产品名**只有一个来源**（``config.APP_NAME_EN``，2026-12-01 第 63 轮）：健康
#    检查接口回给调用方的 ``service`` 字段、``/docs`` 里的标题与 README 的样例
#    响应都引用它。这里刻意不写字面量 —— 换品牌拼写只改 ``config.py`` 一处。
from config import APP_NAME_EN

__version__ = "0.1.0"
__service__ = f"{APP_NAME_EN} Tools"
