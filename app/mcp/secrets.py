"""MCP Server **凭据**（``headers`` 的值）的读写边界（阶段 3D）。

为什么单独一个模块、而不是直接写进数据库
----------------------------------------
任务书 §5 的两条要求同时成立才有解：

  · 「密钥读取、保存、更新**遵循项目当前的安全配置模式**」；
  · 「**禁止临时明文落库**来赶进度……不得自行引入第二套基础设施」。

本项目**当前没有**加密凭据存储：模型通道的 ``LLM_API_KEY`` /
``EMBEDDING_API_KEY`` 就是明文躺在 ``config.config_file()``（用户目录下的
``config.json``），界面上只回显掩码。故本模块**复用同一套机制**
（``config.set_values`` / ``config.get`` / ``config.clear_values``），
把凭据存在配置存储里，**不**写进 SQLite —— 即不为了赶进度在数据库里
再开一处明文落地的面，也不自建钥匙串/加密层。

已知限制（**如实标注，不粉饰**）
-------------------------------
凭据明文落盘，与 ``LLM_API_KEY`` **同级**：能读到该文件的人就能读到凭据。
换成 OS 钥匙串（``keyring``）是**一个文件内可完成的替换**（本模块的
``load`` / ``save`` / ``clear`` 就是全部接触面），但那属**新增第三方依赖**，
《阶段0-B》D3 已裁决"阶段 1–3 零新增依赖"，故推迟到阶段 4 的凭据收口。

本模块不提供任何"打印凭据"的路径：``names_only()`` 只回表头名，
``masked()`` 一律给掩码 —— 日志、异常、测试快照都取不到原值。
"""

from __future__ import annotations

import json
import os
import re

import config
from app.mcp.errors import McpConfigError

#: 凭据在配置存储里的键前缀（每个 Server 一个键，值是 headers 的 JSON 对象）。
_KEY_PREFIX = "MCP_SERVER_SECRETS::"

#: 需要掩码的头名（小写**子串**匹配）。与 ``McpServerConfig._SENSITIVE`` 同源，
#: 但刻意在此**再列一份**：两份落在不同层（一份在纯数据结构、一份在存储边界），
#: 任何一份被删掉都会让掩码失效，重复在这里是"失效可见"而非冗余。
_SENSITIVE = ("authorization", "cookie", "token", "key", "secret", "password")

#: 表头名允许的字符（HTTP token 的子集）。非法名**拒绝**而非清洗。
_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9\-_.]*$")


class SecretError(McpConfigError):
    """凭据内容不合法（结构 / 表头名 / 值的类型不对）。

    为什么继承 :class:`McpConfigError` 而**不是** ``ValueError``：
    这仍然是"用户配置填错了"，与 ``McpServerConfig.validate()`` 抛的是同一类。
    若这里另起一支，界面就得记住"表头名有空格是 SecretError（ValueError）、
    表头值是数字是 McpConfigError"—— 同一个表单的两个字段报两种异常类型，
    调用方一定会漏掉一种。**配置类错误从存储边界出去只有一种类型。**
    """


def secret_key(server_id: str) -> str:
    """该 Server 的凭据在配置存储里的键。

    ⚠️ 键里带 ``server_id``（UUID），**不带** Server 名 —— 名字可改，
    改一次名字就把凭据丢在旧键下（"改了名就用不了"这种最难查的错）。
    """
    sid = (server_id or "").strip()
    if not sid:
        raise SecretError("server_id 不能为空（凭据键必须有稳定标识）")
    return f"{_KEY_PREFIX}{sid}"


def is_sensitive(name: str) -> bool:
    """该表头名是否属敏感头（决定要不要掩码）。"""
    low = str(name or "").lower()
    return any(token in low for token in _SENSITIVE)


def validate_headers(headers) -> dict[str, str]:
    """校验并规范化 headers；不合法即抛 :class:`SecretError`（**不做静默清洗**）。"""
    if headers is None:
        return {}
    if not isinstance(headers, dict):
        raise SecretError("headers 必须是「表头名 → 值」的映射")
    out: dict[str, str] = {}
    for raw_name, raw_value in headers.items():
        name = str(raw_name or "").strip()
        if not _NAME_RE.match(name):
            raise SecretError(f"表头名不合法：{raw_name!r}")
        if not isinstance(raw_value, str):
            raise SecretError(f"表头 {name!r} 的值必须是字符串")
        if not raw_value:
            continue                      # 空值 = 不配这个头（不是"配了空串"）
        out[name] = raw_value
    return out


def load(server_id: str) -> dict[str, str]:
    """读取该 Server 的凭据；读不到/坏数据一律返回空字典（**不抛异常**）。

    为什么坏数据不抛：凭据读不出来只该表现为"这台连不上"，
    不该让整个设置页或一次任务直接崩。调用方拿到空字典后，
    连接自然失败并把原因如实报到界面上。
    """
    try:
        raw = config.get(secret_key(server_id), "")
    except Exception:                                          # noqa: BLE001
        return {}
    if not raw:
        return {}
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    try:
        return validate_headers(data)
    except SecretError:
        return {}


def save(server_id: str, headers) -> None:
    """保存凭据（**空字典 = 清掉**，不留空壳键）。

    ⚠️ ``env=False`` 是**安全决定**，不是省事：``config.set_values`` 默认会把值
    同步进 ``os.environ``（项目对 ``LLM_API_KEY`` 就是这么做的，为了让已导入的
    模块立刻看到新值）。但 ``os.environ`` 会被**子进程原样继承** ——
    本项目的 PDF / OCR 工具链会派生子进程，那样 MCP 凭据就被交给了每一个
    被派生的进程，且它在崩溃转储与进程查看器里都远比配置文件显眼。
    凭据只落配置文件，读取侧照样"改完立即生效"（``config.get`` 每次都读文件）。
    """
    clean = validate_headers(headers)
    key = secret_key(server_id)
    if not clean:
        clear(server_id)
        return
    config.set_values({key: json.dumps(clean, ensure_ascii=False, sort_keys=True)},
                      env=False)


def clear(server_id: str) -> None:
    """删除该 Server 的凭据（删 Server 时必须调用，避免残留）。

    两道一起上（缺一不可）：

    1. 从配置文件里删掉这个键；
    2. **额外**主动 ``os.environ.pop`` 一次 —— 兜底"历史遗留"：早期版本
       （或用户手工 ``set``）可能把这个键放进过环境变量，而 ``config.get``
       **环境变量优先**，只删文件的话它在**本进程内**仍然读得出来。
       删凭据这种事不能因为"理论上不该在环境里"就少做一步。
    """
    key = secret_key(server_id)
    try:
        config.clear_values([key], env=False)
    except Exception:                                          # noqa: BLE001
        pass
    os.environ.pop(key, None)


def names_only(server_id: str) -> tuple[str, ...]:
    """只回**表头名**（供界面显示"配了哪几个头"）—— 值一个都不出。"""
    return tuple(sorted(load(server_id)))


def masked(server_id: str) -> dict[str, str]:
    """供展示的安全副本：敏感头给掩码，非敏感头原样（与 3A 口径一致）。"""
    return {name: ("***" if is_sensitive(name) else value)
            for name, value in sorted(load(server_id).items())}


def redact_text(text: str, server_id: str = "") -> str:
    """把文本里可能出现的凭据值换成掩码（用于异常文本/日志上报的兜底）。

    为什么需要它：即便我们从不主动打印凭据，**远端**也可能把收到的
    ``Authorization`` 回显进错误信息里。这里是最后一道"值不出现在文本里"
    的兜底 —— 调用点仍应优先避免把凭据传进任何文本路径。
    """
    out = str(text or "")
    if not server_id:
        return out
    for value in load(server_id).values():
        if len(value) >= 6:            # 太短的值replace会误伤普通文本
            out = out.replace(value, "***")
    return out


def all_secret_values() -> tuple[str, ...]:
    """配置存储里**全部** Server 的凭据值（只用于替换，任何界面路径都不该调它）。

    阶段 5（5-5）新增：错误文本的产生点常常**不知道**自己在替哪台 Server
    干活（异常可能在任何一次握手前抛出），而任务书 §9 要求"不记录
    Authorization Header"。有了它，脱敏就能挂在**一个漏斗**上
    （``errors.error_text``），而不是指望每个调用点都记得带上 ``server_id``。
    """
    try:
        values = config.load_file_config()
    except Exception:                                          # noqa: BLE001
        return ()
    found: list[str] = []
    for key, raw in (values or {}).items():
        if not str(key).startswith(_KEY_PREFIX):
            continue
        try:
            data = json.loads(raw)
        except (TypeError, ValueError):
            continue
        if isinstance(data, dict):
            found.extend(str(v) for v in data.values() if isinstance(v, str))
    return tuple(found)


def redact_any(text: str) -> str:
    """:func:`redact_text` 的"不知道是哪台"版本：拿全量凭据值做替换。

    ⚠️ 失败方向刻意选"**修不了就原样返回**"还是"**一律掩掉**"？
    这里选前者，但只在**读配置本身失败**时才会发生（``all_secret_values``
    已吞掉所有异常并返回空元组）—— 因为把"读不到凭据"变成"把整段错误文本
    打码"，会让真正的故障原因（比如库坏了）从界面上消失，那是另一种粉饰。
    """
    out = str(text or "")
    if not out:
        return out
    for value in all_secret_values():
        if len(value) >= 6:            # 太短的值替换会误伤普通文本
            out = out.replace(value, "***")
    return out
