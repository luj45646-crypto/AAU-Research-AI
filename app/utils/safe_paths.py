"""本地路径拼接的安全边界（阶段 2A′）。

为什么单独一个模块，而不是塞进 `app/utils/file_validation.py`：
那个模块为了 `UploadFile` 依赖 ``fastapi``（本项目的运行主线上并不用它，
是早期 HTTP 层的遗留）。持久化层（``persistence.py``）只需要"把 key 变成
一个**必定落在根目录内**的路径"这一件事，不该因为一个字符串工具函数
把 fastapi 拖进 import 链。

不变式（本模块只保证这一条）：
    ``safe_join(root, *parts)`` 返回的路径，其 ``resolve()`` **必定**在
    ``root.resolve()`` 之内。任一分段越界即 ``ValueError``（fail closed）。

覆盖的逃逸方式：
    · ``..`` 段（含 ``a/../../b`` 这种藏在中间的）；
    · 绝对路径（``/etc/passwd``、``\\server\\share\\x``、``C:\\x``）；
    · 盘符冒号（``C:x``，Windows 上会被解释成"相对 C 盘"）；
    · NUL 字节（``open()`` 会静默截断，属于 C 层历史坑）；
    · 符号链接指到根目录外（靠最终 ``resolve()`` 归属判定兜住）。
"""

from __future__ import annotations

from pathlib import Path, PureWindowsPath

#: 路径分隔符统一按两种都认（Windows 上 ``/`` 也合法，反之不成立）。
_SEPARATORS = ("\\", "/")


def split_safe_segments(part: str) -> list[str]:
    """把一个 key/相对路径切成安全分段；任一分段非法即 ``ValueError``。"""
    text = str(part)
    if "\x00" in text:
        raise ValueError("路径含 NUL 字节")
    # 统一斜杠后再判绝对路径：Windows 的 `\srv\share` 与 `/srv/share` 都要拦。
    normalized = text
    for sep in _SEPARATORS:
        normalized = normalized.replace(sep, "/")
    if normalized.startswith("/"):
        raise ValueError(f"不允许绝对路径：{text!r}")
    if PureWindowsPath(text).drive:
        # 拦 `C:\x`、`C:x`、`\\srv\share`（后者的 drive 是 `\\srv\share`）
        raise ValueError(f"不允许盘符或 UNC 路径：{text!r}")
    segments = [seg for seg in normalized.split("/") if seg not in ("", ".")]
    if any(seg == ".." for seg in segments):
        raise ValueError(f"不允许 `..` 路径段：{text!r}")
    return segments


def safe_join(root: str | Path, *parts: str) -> Path:
    """把若干 key/相对路径拼到 ``root`` 下，越界即 ``ValueError``。

    ``parts`` 可以是 ``("kb", "ws-local", "abc.pdf")``，也可以是
    ``("kb/ws-local/abc.pdf",)`` —— 两种写法等价，都会逐段校验。
    """
    root_path = Path(root)
    segments: list[str] = []
    for part in parts:
        segments.extend(split_safe_segments(part))
    if not segments:
        raise ValueError("路径为空")

    joined = root_path.joinpath(*segments)
    # 归属判定用 resolve()：它会把符号链接展开，于是"根目录内有一个指向外面的
    # 链接"这种逃逸也能抓住。3.11 起 resolve() 默认 non-strict，不存在的路径不抛。
    try:
        root_real = root_path.resolve()
        target_real = joined.resolve()
    except OSError as exc:  # pragma: no cover - 仅在极端文件系统错误下触发
        raise ValueError(f"路径解析失败：{exc}") from exc
    if not target_real.is_relative_to(root_real):
        raise ValueError(f"路径越出根目录：{joined} 不在 {root_path} 之内")
    return joined
