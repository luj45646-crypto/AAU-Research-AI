"""部署适配层（阶段 5）：启动时该检查什么、出问题该怎么解释、给谁看。

为什么单独一层
--------------
"能不能在这个环境跑""缺哪项配置""用户看到这句话该做什么"——这些判断与业务
无关，却同时被启动流程、设置页、健康检查三处需要。散进 ``app.py`` / ``ui_*``
会变成各写一半的 if/else（三处三种说法，用户与排障者都不知道该信哪个）。
集中在这里，才可能**被测试逐条钉住**。

三条原则（改动本模块时不要破坏）
--------------------------------
1. **不猜、不编**：拿不到的事实写 ``unknown``，绝不写成"正常"。
   把未知说成正常，是排障里最贵的一种谎。
2. **不含凭据**：本模块任何返回值/文本都可以直接进界面与日志 —— 只出现
   键名、路径、状态码，**不出现**任何密钥值。
3. **不替用户做决定**：守卫只回答"能不能跑、为什么不能"；允许的例外一律
   要求**显式开关**（见 :data:`persistence.ENV_ALLOW_VOLATILE` /
   :data:`persistence.ENV_ALLOW_LOCAL`）。

与"阶段 4 持久化"的分工
-----------------------
``persistence`` 负责**拒绝**（不达标就抛），本模块负责**解释**（把拒绝翻译成
人能照着做的几句话）与**体检**（不抛异常，只如实报告）。两者都不含业务逻辑。
"""

from __future__ import annotations

import os
import platform
import sys
import time
import uuid
from pathlib import Path
from typing import Any

import config
import persistence

# 维度状态：界面按这四种上色，**不要**再加"大概没问题"这种中间态。
OK = "ok"
WARN = "warn"
ERROR = "error"
UNKNOWN = "unknown"

#: 体检项的严重度（用于 :func:`verify_production_config` 的返回值）。
LEVEL_BLOCKER = "blocker"      # 缺了就不该上线
LEVEL_WARNING = "warning"      # 能跑，但当事人必须知情
LEVEL_INFO = "info"

_PROBE_PREFIX = ".ahau-health-"


# =====================================================================
# 运行环境
# =====================================================================
def python_version() -> str:
    """``3.11.9`` 这种短形式（报告与界面都用它，不要带编译细节）。"""
    return f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}"


def platform_label() -> str:
    """``Windows`` / ``Linux`` 这种粗粒度标签。"""
    return platform.system() or (os.name or "unknown")


def deployment_summary() -> dict[str, Any]:
    """部署形态与关键路径（**只读、不抛**，供健康页与报告首屏）。"""
    data_dir = Path(config.data_dir())
    return {
        "environment": persistence.deploy_environment(),
        "is_production": persistence.is_production(),
        "deploy_env_declared": (os.environ.get(persistence.ENV_DEPLOY) or "").strip(),
        "python": python_version(),
        "platform": platform_label(),
        "app_root": str(Path(__file__).resolve().parent),
        "config_dir": str(config.config_dir()),
        "data_dir": str(data_dir),
        "db_path": str(config.db_file()),
        "backend": _safe_backend(),
    }


def _safe_backend() -> str:
    try:
        return persistence.selected_backend()
    except Exception:                                          # noqa: BLE001
        return "invalid"


def ensure_utf8_stdio() -> dict[str, str]:
    """把标准输出/错误切到 UTF-8（**容忍失败**），返回实际生效的编码。

    为什么必须在应用入口做一次：界面与日志文案里有 ``⇒``、``·``、``｜``
    这类字符，而 ``LANG=C`` / ``PYTHONIOENCODING=gbk`` 的下行环境（裸容器里
    很常见）会让 ``print`` 直接抛 ``UnicodeEncodeError`` —— "日志里有个箭头"
    这种小事，能把整条任务带崩（本阶段实测：不设编码跑测试套件即复现）。

    ``errors="replace"`` 是刻意的：控制台流**不该**因为一个画不出来的字符
    而变成异常。本函数不抛异常（拿不到就返回原编码，由调用方知情）。
    """
    result: dict[str, str] = {}
    for name in ("stdout", "stderr"):
        stream = getattr(sys, name, None)
        result[name] = str(getattr(stream, "encoding", "") or "")
        try:
            if hasattr(stream, "reconfigure"):
                stream.reconfigure(encoding="utf-8", errors="replace")
                result[name] = "utf-8"
        except (OSError, ValueError, AttributeError):
            continue
    return result


# =====================================================================
# 生产配置校验（**结构化**，不是一段话）
# =====================================================================
def verify_production_config() -> list[dict[str, str]]:
    """逐项体检"这台机器够不够格当生产用"。

    返回 ``[{"level", "key", "message", "action"}]``；``level`` 为
    ``blocker`` 的项**必须**在上线前解决。本函数**不抛异常**（体检失败也是结论），
    也**不打印值**（只出现"已配置/未配置"）。
    """
    findings: list[dict[str, str]] = []

    def add(level: str, key: str, message: str, action: str = "") -> None:
        findings.append({"level": level, "key": key,
                         "message": message, "action": action})

    production = persistence.is_production()
    declared = (os.environ.get(persistence.ENV_DEPLOY) or "").strip()
    if persistence.in_container() and not declared:
        add(LEVEL_WARNING, "deploy_env_undeclared",
            "运行在容器里但未声明 AHAU_DEPLOY_ENV；已按「生产」对待"
            "（宁可多拦，不可静默丢数据）。",
            f"确认部署形态后显式设置 {persistence.ENV_DEPLOY}=production 或 development。")

    # ---- 存储（两条互不替代的拦截，见 persistence 的注释）----
    env_info = persistence.storage_environment()
    if not env_info.get("allowed", True):
        add(LEVEL_BLOCKER, "storage",
            str(env_info.get("message") or "存储不满足生产要求"),
            "改用持久卷或已批准的外部存储；演练可显式设 "
            f"{persistence.ENV_ALLOW_LOCAL}=1 / {persistence.ENV_ALLOW_VOLATILE}=1。")
    if "local" == env_info.get("backend") and production:
        add(LEVEL_BLOCKER, "external_storage_missing",
            "生产环境仍在使用本地后端：外部数据库与对象存储**尚未接入**"
            "（阻塞《阶段4》报告 §H.4 的 D-1/D-2 裁决）。",
            "裁决供应商并实现 StateStore/BlobStore 的云端实现后，才能上生产。")

    # ---- 模型凭据 ----
    try:
        missing = list(config.missing_llm_keys())
    except Exception:                                          # noqa: BLE001
        missing = ["<无法读取配置>"]
    if missing:
        add(LEVEL_BLOCKER if production else LEVEL_WARNING, "llm_keys",
            "模型通道凭据缺失：" + "、".join(missing) + "（应用能启动，但任何任务都会失败）。",
            "在 Streamlit Secrets 或设置页填入这三项。")

    # ---- 数据目录可写（容器最常见的故障是"目录存在但只读挂载"）----
    probe = probe_writable(Path(config.data_dir()))
    if not probe["ok"]:
        add(LEVEL_BLOCKER, "data_dir_writable",
            f"数据目录不可写：{probe['detail']}",
            "检查挂载权限；Streamlit Cloud 上请确认目录在容器可写路径内。")

    # ---- 凭据存储（D-4 未裁决 ⇒ 如实登记，不假装修好）----
    add(LEVEL_INFO, "credential_at_rest",
        "MCP 凭据与模型密钥仍以明文存放于 config.json（阻塞《阶段4》§F.5 的 D-4）。",
        "裁决 D-4 后接入加密收口；在此之前不要在多租户环境复用同一份配置文件。")

    return findings


def blockers(findings: list[dict[str, str]] | None = None) -> list[dict[str, str]]:
    """只挑 ``blocker``（启动守卫用）。"""
    items = findings if findings is not None else verify_production_config()
    return [f for f in items if f.get("level") == LEVEL_BLOCKER]


# =====================================================================
# 健康检查（五个维度，口径见任务书 §9）
# =====================================================================
def probe_writable(path: Path) -> dict[str, Any]:
    """写→读→删一个 0 字节探针，确认目录**真的**可写。

    为什么不只 ``os.access``：某些挂载类型（只读 bind mount、部分网络卷）
    上 ``os.access`` 会给错答案；而"写一个字节再删掉"是任何文件系统的共同语言。
    """
    target = path / f"{_PROBE_PREFIX}{uuid.uuid4().hex[:12]}"
    t0 = time.perf_counter()
    try:
        path.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"")
        ok = target.read_bytes() == b""
    except OSError as exc:
        return {"ok": False, "ms": _ms(t0),
                "detail": f"{type(exc).__name__}: {exc}"}
    finally:
        try:
            target.unlink()
        except OSError:
            pass
    return {"ok": bool(ok), "ms": _ms(t0),
            "detail": "" if ok else "写入后回读内容不一致"}


def health() -> dict[str, Any]:
    """五维体检：应用启动 / 配置完整 / 数据库可用 / 对象存储可用 / MCP 状态。

    ⚠️ **不联网**：MCP 维度只读库里的登记与上次同步结论，不主动连任何 Server。
    为什么：健康检查会被页面反复调用，若每次都去连远端，就等于「用户每刷新
    一次页面就往对方服务器打一串连接」——那是骚扰，不是体检。
    """
    t0 = time.perf_counter()
    dims = {
        "app": _dim_app(),
        "config": _dim_config(),
        "database": _dim_database(),
        "object_store": _dim_object_store(),
        "mcp": _dim_mcp(),
    }
    worst = OK
    for item in dims.values():
        if item["status"] == ERROR:
            worst = ERROR
            break
        if item["status"] == WARN and worst == OK:
            worst = WARN
        if item["status"] == UNKNOWN and worst == OK:
            worst = UNKNOWN
    return {"status": worst, "ms": _ms(t0), "dimensions": dims,
            "summary": deployment_summary()}


def _dim(status: str, detail: str, **extra: Any) -> dict[str, Any]:
    # ⚠️ 全部维度说明都过一遍脱敏（阶段 5 · 5-5）：这些文字会被**贴进聊天窗口
    # 交给维护者**，而它们的来源是异常原文（数据库 DSN、对端回显的表头……）。
    # 收在这一处的意义与 errors.error_text 相同：只要有一个维度忘了脱敏，
    # 前面所有维度做对了也没用。
    return {"status": status, "detail": _redact(detail), **extra}


def _redact(text: str) -> str:
    """脱敏单一实现：``app.mcp.secrets.redact_any``（拿全量凭据值做替换）。

    延迟导入同 ``errors._redacted`` 的取舍：本模块在**应用入口**被导入，
    不该为此拉起 MCP 那一串模块；失败方向是"原样返回"（读不到凭据不该把
    真正的故障原因一起打码，那是另一种粉饰）。
    """
    try:
        from app.mcp.secrets import redact_any
        return redact_any(text)
    except Exception:                                          # noqa: BLE001
        return text


def _dim_app() -> dict[str, Any]:
    t0 = time.perf_counter()
    try:
        import store
        store.init_db()
    except Exception as exc:                                   # noqa: BLE001
        return _dim(ERROR, f"启动自检失败：{type(exc).__name__}: {exc}",
                    ms=_ms(t0))
    return _dim(OK, "应用可启动（模块导入与库初始化均通过）", ms=_ms(t0))


def _dim_config() -> dict[str, Any]:
    try:
        missing = list(config.missing_llm_keys())
    except Exception as exc:                                   # noqa: BLE001
        return _dim(UNKNOWN, f"配置读取失败：{type(exc).__name__}: {exc}")
    if missing:
        return _dim(WARN, "模型凭据缺失：" + "、".join(missing), missing=missing)
    return _dim(OK, "模型凭据齐全")


def _dim_database() -> dict[str, Any]:
    t0 = time.perf_counter()
    try:
        import store
        stats = store.stats()
    except Exception as exc:                                   # noqa: BLE001
        return _dim(ERROR, f"数据库不可用：{type(exc).__name__}: {exc}", ms=_ms(t0))
    env = persistence.storage_environment()
    status = OK if env.get("allowed", True) else ERROR
    detail = (f"后端 {env.get('backend')}；会话 {stats.get('sessions', 0)} / "
              f"任务 {stats.get('tasks', 0)}")
    if not env.get("allowed", True):
        detail += "；存储不满足生产要求（见 verify_production_config）"
    return _dim(status, detail, ms=_ms(t0), stats=stats,
                backend=env.get("backend"))


def _dim_object_store() -> dict[str, Any]:
    t0 = time.perf_counter()
    try:
        blob = persistence.get_blob_store()
        root = Path(getattr(blob, "root", Path(config.data_dir()) / "blobs"))
    except Exception as exc:                                   # noqa: BLE001
        return _dim(ERROR, f"对象存储不可用：{type(exc).__name__}: {exc}", ms=_ms(t0))
    probe = probe_writable(root)
    if not probe["ok"]:
        return _dim(ERROR, f"对象存储目录不可写（{root}）：{probe['detail']}",
                    ms=_ms(t0), root=str(root))
    return _dim(OK, f"对象存储可写（{root}）", ms=_ms(t0), root=str(root))


def _dim_mcp() -> dict[str, Any]:
    try:
        from app.mcp import service
        info = service.overview()
    except Exception as exc:                                   # noqa: BLE001
        return _dim(UNKNOWN, f"MCP 状态读取失败：{type(exc).__name__}: {exc}")
    # 字段名以 ``service.overview()`` 的**实际**返回为准（阶段 5 抓出的缺陷：
    # 早先这里按下不存在的 ``total/enabled/tools`` 取值，于是永远显示
    # "未配置任何 MCP Server" —— 一个把"有 5 台"说成"一台都没有"的健康检查，
    # 比没有健康检查更糟：它让人以为体检通过了）。
    total = len(info.get("servers") or [])
    enabled = int(info.get("enabled_servers") or 0)
    tools = int(info.get("registered_total") or 0)
    failed = [s for s in (info.get("servers") or []) if s.get("last_error")]
    if failed:
        names = "、".join(str(s.get("name") or "?") for s in failed[:3])
        return _dim(WARN, f"已启用 {enabled}/{total}，工具 {tools}；"
                          f"上次同步失败：{names}", overview=info)
    if total == 0:
        return _dim(OK, "未配置任何 MCP Server（功能可用但未启用）", overview=info)
    return _dim(OK, f"已启用 {enabled}/{total}，可用工具 {tools}", overview=info)


# =====================================================================
# 错误分类（用户该看到什么、能做什么）
# =====================================================================
#: 分类表：``(类别, 可重试, 用户该做什么)``。
_ERROR_MAP: tuple[tuple[str, str, bool, str], ...] = (
    ("persistence", "配置或存储不满足要求", False,
     "按提示改用持久存储 / 补齐配置；这是「拒绝启动」，不是网络问题。"),
    ("mcp_timeout", "MCP 调用超时", True,
     "稍后重试；反复超时请让 Server 管理员检查端点负载。"),
    ("mcp_unreachable", "MCP Server 连不上", True,
     "确认地址/网络/防火墙；云端还需确认出网策略。"),
    ("mcp_auth", "MCP 授权被拒", False,
     "到设置页确认该 Server 已启用、该工具已授权，且归属一致。"),
    ("mcp_protocol", "MCP 协议不兼容", False,
     "对端返回的不是本客户端认识的 MCP 响应；请核对协议版本。"),
    ("database", "数据库不可用", True,
     "检查数据目录权限与磁盘空间；云端请确认卷仍挂载。"),
    ("blob", "原件缺失或不可写", False,
     "检查对象存储目录；缺失的原件需要重新上传。"),
    ("permission", "越权操作被拒", False,
     "该数据不属于当前工作区/归属；换正确的归属再试。"),
    ("llm", "模型通道不可用", True,
     "核对模型凭据与额度；主备通道都失败时请稍后重试。"),
)

#: 类型 → 类别（**优先于关键词**）。只写"名字就能定性"的那些异常。
#: 这里刻意用**名字**而不是 import 异常类：本模块在应用入口被导入，
#: 不该为了分类把 MCP/持久化那一串模块都拉起来（且缺一个类不该让整条路径崩）。
_TYPE_CATEGORY: dict[str, str] = {
    "PersistenceConfigError": "persistence",
    "McpTimeoutError": "mcp_timeout",
    # ⚠️ 标准库的 ``socket.timeout`` 在 3.10+ **就是** ``TimeoutError``，而
    #    ``urlopen`` 读超时的文案是英文 "timed out" —— 两样都曾经漏网，见下方关键词。
    "TimeoutError": "mcp_timeout",
    "McpConnectError": "mcp_unreachable",
    "McpTransportError": "mcp_unreachable",
    "McpProtocolError": "mcp_protocol",
    "McpUnsupportedTransport": "mcp_protocol",
    "McpPermissionError": "permission",
    "PermissionError": "permission",
    "FileNotFoundError": "blob",
}


def classify_error(exc: BaseException | str, *, context: str = "") -> dict[str, Any]:
    """把异常/文本归到一类，并给出"能不能重试、用户该做什么"。

    ⚠️ 如实标注实现方式：**类型优先 + 关键词兜底**（关键词是对文案的启发式
    匹配，不是语义理解）。所以分类只用于**给用户看的方向性建议**，
    绝不用于"决定是否自动重试有副作用的工具调用"——那必须由确定性的错误码
    （如 ``call.py`` 的 ``error_code``）来判。

    ``context`` 只影响**词义有歧义**的那几档（见下面的 ``api key`` 分支）：
    同一句话"MCP 端点回了 401 / invalid api key"在 MCP 场景是**该 Server 的
    授权问题**，在模型通道场景才是"模型凭据不对"。调用方知道上下文，就传
    ``context="mcp"``；不知道就留空，行为与原来一致。
    """
    name = type(exc).__name__ if isinstance(exc, BaseException) else ""
    text = str(exc) if isinstance(exc, BaseException) else str(exc or "")
    probe = f"{name} {text}".lower()

    # ⚠️ 顺序即契约：**先把整张类型表查完，再落到关键词**。
    # 早先是"逐条 if 里类型与关键词并列"，于是 ``PermissionError("归属不一致")``
    # 会先命中关键词那条、被判成 MCP 授权 —— 类型明确的异常被文案启发式翻掉，
    # 这正是 docstring 里承诺不会发生的事（阶段 5 抓到的第二处缺陷）。
    category = _TYPE_CATEGORY.get(name)
    if category is None:
        if "持久" in text:
            category = "persistence"
        elif "超时" in text or "timeout" in probe or "timed out" in probe:
            # ⚠️ 阶段 5 抓到的**第四处**分类缺陷：``socket.timeout`` 的文案是
            #    "timed out"（带空格、无 "timeout" 连写），原先只匹配 "timeout"
            #    与中文"超时"，于是最典型的网络超时被判成"未归类的失败……不要凭
            #    猜测重试" —— 恰好把**最该重试**的那种失败劝成了别重试。
            category = "mcp_timeout"
        elif "无法连接" in text or "拒绝连接" in text:
            category = "mcp_unreachable"
        elif "协议" in text:
            category = "mcp_protocol"
        elif "mcp_auth" in probe or "授权" in text or "归属" in text:
            category = "mcp_auth"
        elif "sqlite" in probe or ".db" in probe or "database" in probe:
            category = "database"
        elif "原件" in text:
            category = "blob"
        elif "越权" in text:
            category = "permission"
        elif "api key" in probe or "401" in probe or "429" in probe or "额度" in text:
            # ⚠️ 歧义档：阶段 5 接入界面时抓到的第三处分类缺陷 —— MCP Server 回
            #    "HTTP 403: invalid api key" 时，原来一律判成"模型通道不可用"，
            #    用户会被指去改模型 Key（改了也没用）。上下文由调用方给。
            category = "mcp_auth" if context == "mcp" else "llm"
        else:
            category = "unknown"

    # ⚠️ ``detail`` 会被贴进界面/日志，故与 error_text 走**同一个**漏斗
    # （见 :func:`_redact`）。先截断再脱敏：截断可能切断凭据值的一个尾巴，
    # 但凭据值通常整体出现（远端回显的是收到的那个头），且这里只求"不泄漏"。
    for key, cause, retryable, action in _ERROR_MAP:
        if key == category:
            return {"category": category, "cause": cause,
                    "retryable": retryable, "action": action,
                    "detail": _redact(text[:400])}
    return {"category": "unknown", "cause": "未归类的失败", "retryable": False,
            "action": "把这段原始信息交给维护者，不要凭猜测重试。",
            "detail": _redact(text[:400])}


# =====================================================================
# 诊断文本（可直接贴给维护者，**不含任何凭据值**）
# =====================================================================
def diagnostics_text() -> str:
    """一份可粘贴的诊断快照：环境、路径、存储、体检结论。"""
    info = deployment_summary()
    env = persistence.storage_environment()
    lines = [
        f"时间：{time.strftime('%Y-%m-%d %H:%M:%S')}",
        f"Python：{info['python']}（{info['platform']}）",
        f"部署形态：{info['environment']}；生产判定：{info['is_production']}"
        f"；声明值：{info['deploy_env_declared'] or '（未声明）'}",
        f"应用根目录：{info['app_root']}",
        f"配置目录：{info['config_dir']}",
        f"数据目录：{info['data_dir']}",
        f"数据库：{info['db_path']}（后端 {info['backend']}）",
        f"存储：{'允许' if env.get('allowed', True) else '拒绝'}"
        f"{'；' + str(env.get('message')) if env.get('message') else ''}",
        "",
        "体检：",
    ]
    report = health()
    for name, item in report["dimensions"].items():
        lines.append(f"  [{item['status']:^7}] {name}: {item['detail']}")
    findings = verify_production_config()
    if findings:
        lines.append("")
        lines.append("生产配置：")
        for f in findings:
            lines.append(f"  [{f['level']}] {f['key']}: {f['message']}")
    return "\n".join(lines)


def _ms(t0: float) -> float:
    return round((time.perf_counter() - t0) * 1000.0, 1)
