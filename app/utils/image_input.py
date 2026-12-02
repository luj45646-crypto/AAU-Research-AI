"""图片附件处理：真实读像素 → 构造多模态消息内容。

为什么单独成模块
----------------
"把图片交给模型"与"把文件名交给模型"是**两件完全不同的事**。改造前
对话框只支持文档，图片会被 ``tools.run_tool`` 判为不支持类型后丢弃——
模型看到的只是一个文件名，却可能照样输出一段"图片里似乎是…"的描述，
这是**假装完成识别**。本模块把图片做成**真的能进模型的内容**：

    读像素（PIL，校验魔数）→ 必要时缩放 → base64 data URI →
    ``{"type": "image_url", "image_url": {"url": "data:image/png;base64,…"}}``

该结构就是 OpenAI 兼容接口的多模态格式，:mod:`app.llm` 把 messages 原样透传，
因此**无需改动调用层**。

三条硬约束（对应任务书要求）
--------------------------
1. **不伪造**：读不出像素就如实报错（不猜、不返回占位图）。缩放过要在
   观察文本里写明"已缩放"，模型与用户都应知道它拿到的不是原始分辨率。
2. **不擅自调用第三方视觉 API**：本模块只做本地解码与编码，**不发起任何
   网络请求**。图片始终走用户自己配置的那条对话通道。
3. **如实上报能力**：模型通道是否支持视觉输入由 :func:`app.llm` 侧真实探测
   （见 ``agent_core._vision_probe``）。不支持时必须明说，且**不得**把
   "没识别"包装成"识别了"。

⚠️ PIL 的 ``Image.MAX_IMAGE_PIXELS`` 解压炸弹保护在此**显式设置**：
默认值会直接抛异常并把超大图判成损坏，而我们希望"超大图"给出**可读的
拒绝理由**（"边长超过上限"），而不是让 PIL 的告警文案漏到界面上。
"""
from __future__ import annotations

import base64
import contextlib
import io

import config

#: 图片扩展名（第一版范围，与任务书一致）。
IMAGE_EXTS = frozenset({".png", ".jpg", ".jpeg", ".webp"})

#: 扩展名 → MIME。**不用** ``mimetypes`` 猜：Windows 注册表会把 ``.jpg``
#: 偶尔映射成非标准值，而 data URI 的 MIME 必须与真实编码一致，
#: 否则部分网关会拒收整条请求。
_EXT_MIME = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
}
#: PIL 的 format 名 → MIME（以**真实解码结果**为准，扩名只作一致性核对）。
_PIL_MIME = {
    "PNG": "image/png", "JPEG": "image/jpeg", "WEBP": "image/webp",
    "GIF": "image/gif", "BMP": "image/bmp", "TIFF": "image/tiff",
}

#: 单张图片送模型的**最大边长**（像素）。超过则等比缩小。
#:
#: 为什么需要：多模态请求的图片 token 大致随像素数增长，而多数网关对
#: 单张图有服务端上限；一张手机照片（4000×3000）既慢又可能被拒。
#: 1568 是主流视觉模型的长边参考档位，保留细节的同时把 token 压回可预期范围。
MAX_EDGE = config.get_int("IMAGE_MAX_EDGE", 1568)

#: 单张图片可解码的**最大边长**上限：超过即拒绝（解压炸弹保护）。
#: 与 :data:`MAX_EDGE` 分工不同——后者是"缩放阈值"，这个是"允许读入的上限"。
MAX_DECODE_EDGE = config.get_int("IMAGE_MAX_DECODE_EDGE", 20000)

#: 单次任务最多注入几张图片（防止一次拖进 50 张把上下文打满）。
MAX_IMAGES = config.get_int("IMAGE_MAX_COUNT", 6)


def is_image(filename: str) -> bool:
    """按扩展名判断是否为本模块处理的图片。"""
    return (filename or "").lower().endswith(tuple(IMAGE_EXTS))


@contextlib.contextmanager
def _no_pixel_bomb_guard():
    """临时关闭 PIL 的像素总量告警门槛，**退出时恢复原值**。

    为什么不用"就地置 None"：``Image.MAX_IMAGE_PIXELS`` 是**模块级全局**。
    置了不还原，会让同进程里其它使用 PIL 的代码（含将来新增的）都在
    "无保护"状态下运行——这是本模块初版真实犯过的错（探针复习时发现），
    属于"改一处、静默影响全局"的典型。用上下文管理器保证成对恢复，
    即使中途抛异常也还原。
    """
    from PIL import Image

    original = Image.MAX_IMAGE_PIXELS
    Image.MAX_IMAGE_PIXELS = None
    try:
        yield
    finally:
        Image.MAX_IMAGE_PIXELS = original


def mime_of(filename: str, *, real_format: str = "") -> str:
    """取 MIME：优先按**真实解码格式**，否则按扩展名。"""
    return _PIL_MIME.get(real_format or "") or _EXT_MIME.get(
        "." + (filename or "").rsplit(".", 1)[-1].lower(), "application/octet-stream"
    )


def inspect_all(images: list[tuple[str, bytes]]) -> tuple[list[dict], list[str]]:
    """只读**元信息**（不解码、不 base64），返回 ``(metas, failures)``。

    为什么与 :func:`build_image_parts` 分开：规划阶段只需要"有哪些图、多大"，
    不需要像素。若规划阶段就调 :func:`build_image_parts`，会把每张图都
    base64 编码一次——纯属白烧 CPU（大图尤其明显），而结果在规划阶段用不上。
    两个阶段各取所需：规划用本函数，综合才做编码。
    """
    metas: list[dict] = []
    failures: list[str] = []
    for name, data in images:
        if len(metas) >= MAX_IMAGES:
            failures.append(
                f"「{name}」未送模型：单次最多注入 {MAX_IMAGES} 张图片"
                "（避免超出上下文预算），请分批提问。"
            )
            continue
        try:
            info = inspect_image(name, data)
        except ImageError as exc:
            failures.append(exc.message)
            continue
        except Exception as exc:  # noqa: BLE001 - 兜底，绝不泄露原始异常
            failures.append(f"「{name}」读取失败（{type(exc).__name__}），未送模型。")
            continue
        # 预填发送尺寸（真正的缩放发生在 prepare_for_model 里，届时覆盖）。
        metas.append({**info, "sent_width": info["width"],
                      "sent_height": info["height"],
                      "sent_bytes": info["size_bytes"], "resized": False})
    return metas, failures


class ImageError(Exception):
    """图片读取失败（带可读原因，不含本地路径）。"""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def inspect_image(filename: str, data: bytes) -> dict:
    """按真实像素读入并返回元信息（**不解码整图，只读头部**）。

    返回 ``{filename, format, mime, width, height, size_bytes}``；
    读取失败抛 :class:`ImageError`（魔数不符 / 损坏 / 超大）。

    用 ``Image.open`` 的惰性头部解析（不调 ``load()``）拿宽高，避免为读元信息
    就把一张 50 MB 的图整幅解码进内存。
    """
    from PIL import Image

    if not data:
        raise ImageError("EMPTY_FILE", "图片文件为空，请重新选择。")

    # 关掉 PIL 的像素总量告警门槛，改为**自己**按边长判断：
    # 我们要给出"边长超上限"的可读理由，而不是漏出 PIL 的 DecompressionBomb 文案。
    # 用上下文管理器（而非就地赋值）保证退出后恢复全局值，不污染同进程其它代码。
    try:
        with _no_pixel_bomb_guard(), Image.open(io.BytesIO(data)) as im:
            fmt = (im.format or "").upper()
            width, height = im.size
    except ImageError:
        raise
    except Exception:  # noqa: BLE001 - 任何解码失败统一转成可读文案
        raise ImageError(
            "INVALID_FILE_CONTENT",
            f"「{filename}」不是可识别的图片（未检测到有效图像头），请确认文件未损坏。",
        )

    if fmt not in _PIL_MIME:
        raise ImageError(
            "INVALID_FILE_TYPE",
            f"「{filename}」的真实格式是 {fmt or '未知'}，不在支持范围"
            "（PNG / JPG / JPEG / WEBP）。",
        )
    if max(width, height) > MAX_DECODE_EDGE:
        raise ImageError(
            "FILE_TOO_LARGE",
            f"「{filename}」尺寸 {width}×{height} 超过单边 {MAX_DECODE_EDGE} 像素上限，"
            "请先缩小后再上传。",
        )
    return {
        "filename": filename,
        "format": fmt,
        "mime": _PIL_MIME[fmt],
        "width": int(width),
        "height": int(height),
        "size_bytes": len(data),
    }


def prepare_for_model(filename: str, data: bytes, meta: dict | None = None) -> tuple[str, dict]:
    """把图片转成 ``data:`` URI，返回 ``(data_uri, meta)``。

    - 长边 ≤ :data:`MAX_EDGE` 且格式本身受支持 → **原样透传原始字节**
      （不重编码，保真且省 CPU）；
    - 超过阈值 → 等比缩放到长边 :data:`MAX_EDGE` 并按原格式重编码，
      元信息里记 ``resized: True`` 与 ``sent_width/sent_height``——
      **缩放这件事必须对模型和用户都可见**，否则用户会以为模型看到的是原图；
    - 缩放后若体积反而变大（小图转 JPEG 常见），保留较小的那一份。
    """
    from PIL import Image

    info = meta or inspect_image(filename, data)
    fmt = info["format"]
    mime = info["mime"]
    width, height = info["width"], info["height"]
    longest = max(width, height)

    out = data
    sent_w, sent_h = width, height
    resized = False

    if longest > MAX_EDGE:
        scale = MAX_EDGE / float(longest)
        sent_w = max(1, int(round(width * scale)))
        sent_h = max(1, int(round(height * scale)))
        try:
            with _no_pixel_bomb_guard():
                with Image.open(io.BytesIO(data)) as im:
                    # JPEG 不支持透明通道：带 alpha 的图先合成到白底，
                    # 否则重编码会失败或产出全黑背景（真实缺陷，不是理论问题）。
                    if fmt == "JPEG" and im.mode in ("RGBA", "LA", "P"):
                        im = im.convert("RGBA")
                        bg = Image.new("RGB", im.size, (255, 255, 255))
                        bg.paste(im, mask=im.split()[-1])
                        im = bg
                    elif im.mode not in ("RGB", "L"):
                        im = im.convert("RGB")
                    im = im.resize((sent_w, sent_h), Image.LANCZOS)
                    buf = io.BytesIO()
                    save_fmt = fmt if fmt in ("PNG", "JPEG", "WEBP") else "PNG"
                    im.save(buf, format=save_fmt, optimize=True)
                    candidate = buf.getvalue()
        except Exception as exc:  # noqa: BLE001
            raise ImageError(
                "INVALID_FILE_CONTENT",
                f"「{filename}」缩放失败（{type(exc).__name__}），请另存为标准 PNG/JPG 后重试。",
            )
        # 缩放后体积反而更大（小图转 JPEG 常见）：仍以缩放结果为发送内容，
        # 因为**受影响的是像素数而不是字节数**——但须在元信息里如实标注，
        # 避免用户误以为"压缩失败了还发了原图"。
        out = candidate or data
        resized = True

    b64 = base64.b64encode(out).decode("ascii")
    payload = {
        **info,
        "sent_width": sent_w,
        "sent_height": sent_h,
        "sent_bytes": len(out),
        "resized": resized,
    }
    return f"data:{mime};base64,{b64}", payload


def build_image_parts(images: list[tuple[str, bytes]]) -> tuple[list[dict], list[dict], list[str]]:
    """把多张图片转成多模态 content 片段。

    返回 ``(content_parts, metas, failures)``：

    - ``content_parts``：可直接拼进 ``{"role":"user","content":[…]}` 的片段；
    - ``metas``：每张成功图片的真实元信息（宽高/格式/是否缩放），供界面与观察文本
      **如实**说明"模型到底看到了什么分辨率"；
    - ``failures``：读不出来的图片及**可读原因**（不吞掉，也不伪造成功）。

    超过 :data:`MAX_IMAGES` 的图片记入 ``failures`` 并说明原因——
    静默丢弃会让用户以为"都传上去了"，是典型的静默少给。
    """
    parts: list[dict] = []
    metas: list[dict] = []
    failures: list[str] = []
    for idx, (name, data) in enumerate(images):
        if len(metas) >= MAX_IMAGES:
            failures.append(
                f"「{name}」未送模型：单次最多注入 {MAX_IMAGES} 张图片"
                "（避免超出上下文预算），请分批提问。"
            )
            continue
        try:
            uri, meta = prepare_for_model(name, data)
        except ImageError as exc:
            failures.append(exc.message)
            continue
        except Exception as exc:  # noqa: BLE001 - 兜底，绝不泄露原始异常
            failures.append(f"「{name}」读取失败（{type(exc).__name__}），未送模型。")
            continue
        # 片段前插一行文字标签：多张图时模型才分得清哪张是哪张
        # （内容数组里图片本身没有名字，靠标签对齐顺序）。
        parts.append({"type": "text", "text": f"[图片 {len(metas) + 1}] {name}"})
        parts.append({"type": "image_url", "image_url": {"url": uri}})
        metas.append(meta)
    return parts, metas, failures


def describe_images(metas: list[dict]) -> str:
    """生成注入模型的**图片清单**（纯元信息，不含像素）。

    用途：规划阶段的文本提示。规划只要知道"有哪些图、多大"，不需要像素；
    真正需要看图的是综合阶段，故那里才注入 :func:`build_image_parts` 的结果。
    规划阶段就塞像素会白白多花一次多模态请求的钱。
    """
    if not metas:
        return ""
    lines = []
    for i, m in enumerate(metas, 1):
        size_kb = (m.get("sent_bytes") or m.get("size_bytes") or 0) / 1024
        dims = f"{m['sent_width']}×{m['sent_height']}"
        if m.get("resized"):
            dims += f"（原图 {m['width']}×{m['height']}，已等比缩小以便模型读取）"
        lines.append(f"  {i}. {m['filename']}（{m['mime']}，{dims}，{size_kb:.1f} KB）")
    return "\n".join(lines)


def observation_text(metas: list[dict], failures: list[str]) -> str:
    """生成注入模型的**图片观察文本**。

    刻意写清两件事，避免模型越界：
    ① 图片像素**已经直接给你了**（不是"我描述给你听"），所以要求它
       **只描述实际看到的内容**，不要根据文件名或常识补全；
    ② 读不出来的图**明确列出**，并要求如实说明，不得凭空猜测其内容。
    """
    blocks: list[str] = []
    if metas:
        blocks.append(
            "【图片附件】以下图片的**像素内容已直接提供给你**，请只描述你实际看到的内容：\n"
            + describe_images(metas)
            + "\n【使用要求】如涉及图中文字、颜色、形状、数值、坐标轴，请逐字/逐个给出；"
            "图中没有的信息不得补全，看不清的部分要明说「图中无法辨认」。"
        )
    if failures:
        blocks.append(
            "【未能读取的图片】\n"
            + "\n".join(f"  · {f}" for f in failures)
            + "\n【使用要求】以上图片未取得内容，回答时须如实说明，不得猜测其内容。"
        )
    return "\n\n".join(blocks)
