"""数据归属者（阶段 2）。

一句话：**所有落库的数据都要回答"这是谁的"**，本模块是这个问题在本项目里
唯一的回答入口。

为什么 `get_owner_id()` **不接受任何参数**（这是刻意的设计，不是省事）
------------------------------------------------------------------
D2 第一条禁止越过：客户端传入的 `owner_id` 一律忽略。只要函数签名上留了
参数，就一定会有人（界面层、上传参数、session_state、query_params）顺手
传进来 —— 而"谁能传就能改"等于隔离不存在。这里把入口做成**无参**：
调用方**从类型上就没有**影响返回值的途径。
阶段 4 接 `st.login` 时，改为在本函数内部读取认证态即可，
所有调用点一行都不用动。

关于"工作区归属"这个措辞
--------------------
阶段 2 还没有真实用户身份（`st.login` 在阶段 4）。此时的 `owner_id` 含义是
**这一份工作区（部署实例）的归属**，不是某个人的身份。因此：

  · 界面上只允许出现"工作区归属（未认证）"；
  · **禁止**出现"多用户隔离""安全隔离"这类说法 —— 没有认证就没有隔离，
    把工作区说成用户级隔离属于虚假承诺；
  · 跨 owner 的读取守卫按"两个人格 A/B"来测，验证的是**取值口径正确**，
    不声称已实现真实用户隔离。
"""

from __future__ import annotations

#: 未认证工作区的归属标识。**不是**用户 ID。
#:
#: 之所以用固定常量而不是随机 ID：本阶段是单工作区部署，随机化只会让
#: "同一台机器重装后数据归属变了"这种假故障出现；等阶段 4 有了真实身份，
#: 老数据的归属会通过 :func:`normalize_owner` 归一（见其注释）。
WORKSPACE_OWNER = "ws-local"

#: 界面展示文案（唯一来源，避免各页面各写一套说法）。
WORKSPACE_LABEL = "工作区归属（未认证）"


def get_owner_id() -> str:
    """当前数据的归属者。**无参数**，调用方无法影响返回值。"""
    return WORKSPACE_OWNER


def is_authenticated() -> bool:
    """是否已通过真实身份认证。阶段 2 恒为 ``False``。

    它的用途是**如实告知**：界面据此显示"未认证"，而不是拿它做权限判断
    （权限判断在阶段 4 的 `permissions.py`）。
    """
    return False


def owner_label() -> str:
    """界面上显示归属时用这句；不要自己拼接措辞。"""
    return WORKSPACE_LABEL


def normalize_owner(value: str | None) -> str:
    """把库里的 ``owner_id`` 归一成当前归属。

    为什么需要它：阶段 2 的 `owner_id` 是**新增列**，历史行读出来是 ``NULL``
    （见 `store.py` 的只增列迁移）。若不归一，这些行会变成"谁的都不是"，
    在新代码的 `WHERE owner_id = ?` 下**集体消失** —— 那是用户数据丢失，
    不是"隔离生效"。故读侧一律经此归一。
    """
    text = (value or "").strip() if isinstance(value, str) else ""
    return text or WORKSPACE_OWNER


def assert_owner(owner: str | None) -> str:
    """**写入路径的归属校验**：只接受与当前归属一致的值，否则抛 ``PermissionError``。

    为什么需要它（而不是直接调 :func:`get_owner_id`）：
    写入 API 常常要"把这一行记在谁名下"，这个值一旦允许从外部（表单、
    ``st.session_state``、``query_params``、MCP 参数）传进来，隔离就被架空了。
    本函数是那道显式闸门：**外部值必须与当前归属逐字相等**，否则明确拒绝，
    而不是"悄悄改成我的"（后者会掩盖调用方的 bug，也掩盖越权尝试）。

    阶段 2 只有工作区归属（恒为 :data:`WORKSPACE_OWNER`）；阶段 4 接入真实
    认证后，本函数的判断口径不变，只是 :func:`get_owner_id` 会返回登录用户。
    """
    text = (owner or "").strip() if isinstance(owner, str) else ""
    if not text:
        raise PermissionError("写入必须显式指定 owner_id（不允许以空归属写入）")
    current = get_owner_id()
    if text != current:
        raise PermissionError(
            f"owner_id 与当前归属不一致：收到 {text!r}，当前 {current!r}"
            "（归属只能由服务端决定，不接受外部覆盖）"
        )
    return text


def require_owner() -> str:
    """写入路径取值入口：**无参数**，返回当前归属（等价于 ``get_owner_id()``）。

    之所以单独给一个名字：让"写入要归属"这件事在调用点**显式可见**
    （``owner = identity.require_owner()``），而不是让每个写入点各写一遍
    ``get_owner_id()`` —— 后者看起来像"随便取了个值"，读代码的人不会意识到
    那是权限边界。
    """
    return get_owner_id()
