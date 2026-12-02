"""统一配置层：本项目所有"可配置项"的唯一读取入口。

为什么需要它
------------
改造前，配置读取散落在四个文件里（``app/llm.py``、``app/kb.py``、
``store.py``、``protocol_review.py``），每处各自 ``load_dotenv()`` 再
``os.getenv``。开发期这样没问题，但要把程序分发给别人（打包成 exe 或
绿色版文件夹）就有两个硬伤：

1. **没有填写入口**：使用者拿不到 ``.env``，也没有界面可以填密钥。
2. **相对路径会跑偏**：``Path("data") / "history.db"`` 这类相对路径，
   在以快捷方式启动时基准目录可能变成 ``C:\\Windows\\System32``，
   导致在别人机器上直接写不进去、报错退出。

本模块一次性解决这两个问题：配置集中读取，路径集中解析。

配置优先级（高 → 低）
--------------------
1. 真实环境变量（``os.environ``）—— 便于临时覆盖与自动化测试
2. 用户目录外置配置文件 ``%APPDATA%/AHAUResearch/config.json``
3. 项目根目录 ``.env`` —— 保留给开发期使用，不随分发包一起发出去
4. 内置默认值

路径策略
--------
用户数据（数据库、向量索引）一律落在**用户目录**，不落在程序目录：

- Windows：``%APPDATA%/AHAUResearch``
- 其他系统：``~/.config/AHAUResearch``

可用环境变量 ``AHAU_CONFIG_DIR`` 覆盖（测试用临时目录靠它注入，
从而不污染真实用户目录）。

依赖：仅标准库（json/os/pathlib），不引入 platformdirs 等第三方包。
"""
from __future__ import annotations

import json
import os
import threading
from pathlib import Path

# ---------------------------------------------------------------- 基本常量

APP_NAME = "AHAUResearch"

#: **面向用户的英文产品名**（唯一来源 · 2026-12-01 第 63 轮 · 任务书 §问题二）。
#:
#: ⚠️ 与 ``APP_NAME`` **刻意分开**，两者用途完全不同，不要互相替代：
#:   · ``APP_NAME``  是**目录/路径标识**（``%APPDATA%/AHAUResearch``、``~/.config/…``）。
#:     改它等于把用户的历史会话、知识库索引、配置一起"搬家" ⇒ **永远不动**；
#:   · ``APP_NAME_EN`` 是**写给人看的名字**：页面标题、侧栏品牌头、首页大标题、
#:     导出报告的抬头与文件名、系统提示词里的自我介绍。
#:     要换品牌拼写，**只改这一处**，界面与提示词会一起跟着变。
APP_NAME_EN = "AAU Research AI"

#: 视为"未填写"的占位符。模板文件里的提示语命中这些词时，一律当没配。
_PLACEHOLDERS = ("在这里", "待实测", "粘贴", "your_", "xxx", "<", ">")

#: 配置文件文件名（放在配置目录下）
CONFIG_FILENAME = "config.json"


# ---------------------------------------------------------------- 路径解析

#: 会话级数据隔离的开关（Secrets / 环境变量 / config.json 任一即可）。
#:
#: **默认关闭**：本地开发是"单人单实例"，开着它只会把已有的历史/索引藏到子目录里，
#: 看起来像"数据丢了"。**公网共享实例必须打开**，见 :func:`set_data_scope`。
ENV_SESSION_ISOLATION = "AHAU_SESSION_ISOLATION"

#: 会话数据子目录名（位于配置目录之下，与"非隔离"的文件天然分家）。
SESSION_DIR_NAME = "sessions"


def session_isolation_enabled() -> bool:
    """是否启用**会话级数据隔离**（公网共享实例的必需项）。

    取值口径：``get(ENV_SESSION_ISOLATION)`` 命中 ``1/true/yes/on`` 即开。
    走 :func:`get` ⇒ 环境变量 / config.json / ``.env`` / Streamlit Secrets 四源同一口径。
    """
    return get(ENV_SESSION_ISOLATION).strip().lower() in ("1", "true", "yes", "on")


#: 当前**线程**的数据作用域（会话键）；``None`` = 不隔离，用老路径。
#:
#: ⚠️ 为什么用 ``threading.local()`` 而不是进程级全局：
#:    Streamlit 给**每个浏览器会话**分配独立的脚本执行线程（rerun 也在同一线程上），
#:    所以"线程"正好等价于"一次浏览器会话"。用进程级全局会让后开的会话把先开的
#:    会话的作用域顶掉 —— 那正是要防的串扰。
#: ⚠️ 线程局部**不会**自动传给 ``threading.Thread`` 新开的线程（后台任务线程、
#:    流式泵线程都是），故这些位置必须在**开线程时捕获、在线程内重设**
#:    （见 ``task_worker.submit`` / ``app.llm`` 里的用法）。
_SCOPE_LOCAL = threading.local()

#: 作用域变化时要通知的订阅者（``app.kb`` 用它重绑索引路径）。
_SCOPE_LISTENERS: list = []


def on_scope_change(callback) -> None:
    """注册"作用域变化"回调（供 :mod:`app.kb` 重绑模块级路径常量）。

    为什么要回调机制而不是让本模块直接调用 ``app.kb``：``app.kb`` 反过来要
    ``import config``，本模块顶部再 import 它就成环了。订阅式可避免循环依赖，
    且 **没有 app.kb 的应用（如纯配置工具）不受影响**。
    """
    if callback not in _SCOPE_LISTENERS:
        _SCOPE_LISTENERS.append(callback)


def set_data_scope(key: str | None) -> str | None:
    """设置**当前线程**的数据作用域，返回生效后的值。

    ``key`` 为空 ⇒ 清除作用域，回到"全实例共用一份数据"的老行为
    （本地开发路径**逐字不变**，这是整套改动能安心落地的前提）。

    设了作用域后，:func:`config_dir` 及其派生的 ``data_dir`` / ``db_file`` /
    ``index_dir`` / ``config_file`` **全部**落到 ``<配置目录>/sessions/<key>/``。
    由于全项目的数据路径都由这几个函数派生（``store.db_path``、
    ``persistence``、``app.kb``、``seed``、``backup``、``app/originals`` …），
    隔离点**只有这一处**，不需要到处改调用方。

    ⚠️ **每次调用都会通知订阅者，即使值没变**：模块级路径常量（``app.kb.INDEX_DIR``）
       是**进程内唯一定义**，而"谁先 import 它"取决于线程调度 —— 可能被**别的会话**
       的线程先 import 并绑到**它的**目录上。此时本会话再来设置（值与本线程上次
       相同）若被"值没变就跳过"的优化挡掉，就再也修不正了。订阅者因此必须自己做
       "路径没变就立刻返回"的幂等短路（见 ``app.kb.rebind_paths``），**通知则一律发**。
    """
    key = (key or "").strip() or None
    _SCOPE_LOCAL.key = key
    for callback in list(_SCOPE_LISTENERS):
        try:
            callback()
        except Exception:      # 订阅者是"尽力而为"的辅助同步，不能拖垮主流程
            pass
    return key


def data_scope() -> str | None:
    """返回当前线程的数据作用域（``None`` = 未隔离）。

    ⚠️ 也是一个**读取入口**，供开线程时捕获：``scope = config.data_scope()``。
    """
    return getattr(_SCOPE_LOCAL, "key", None)


def _base_config_dir() -> Path:
    """配置目录的**基准**位置（不含会话作用域）。"""
    override = os.environ.get("AHAU_CONFIG_DIR", "").strip()
    if override:
        return Path(override)
    appdata = os.environ.get("APPDATA", "").strip()
    if appdata:
        return Path(appdata) / APP_NAME
    return Path.home() / ".config" / APP_NAME


def config_dir() -> Path:
    """返回配置与数据目录（用户目录下，可用 AHAU_CONFIG_DIR 覆盖）。

    启用会话作用域时（:func:`set_data_scope`）返回基准目录下的会话子目录，
    使**同一进程内的不同浏览器会话互不可见**（公网共享实例的必需行为）。
    """
    base = _base_config_dir()
    scope = data_scope()
    if not scope:
        return base
    return base / SESSION_DIR_NAME / scope


def config_file() -> Path:
    """外置配置文件路径。"""
    return config_dir() / CONFIG_FILENAME


def data_dir() -> Path:
    """用户数据目录（数据库、索引等），首次调用时确保存在。

    走 :func:`ensure_dir`（进程内只 mkdir 一次）—— 本函数在渲染热路径上
    被反复调用（索引路径、库路径、种子路径都从它派生）。
    """
    return ensure_dir(config_dir() / "data")


def db_file() -> Path:
    """历史记录数据库文件路径。"""
    return data_dir() / "history.db"


def index_dir() -> Path:
    """知识库向量索引目录。"""
    return data_dir() / "index"


#: 项目根目录（进程内不变）；见 :func:`project_root`。
_PROJECT_ROOT: Path | None = None

#: 本进程内已确认创建过的目录；见 :func:`ensure_dir`。
_MADE_DIRS: set[str] = set()


def project_root() -> Path:
    """本项目根目录（本文件所在目录）。

    ⚠️ 2026-11-29 性能（实测）：``Path(__file__).resolve()`` **564 µs/次**
    （Windows 上 ``resolve()`` 会做真实路径规范化，走文件系统）。而
    ``_dotenv_values()`` 每次调用都要根目录 ⇒ 记忆化到进程级 —— 本文件的
    路径在进程生命周期内不可能变化。
    """
    global _PROJECT_ROOT
    if _PROJECT_ROOT is None:
        _PROJECT_ROOT = Path(__file__).resolve().parent
    return _PROJECT_ROOT


def ensure_dir(path: Path) -> Path:
    """确保目录存在并返回它（**进程内同一路径只 mkdir 一次**）。

    ⚠️ 2026-11-29 性能（实测）：``Path.mkdir(parents=True, exist_ok=True)``
    单次 ≈ **300 µs**（Defender 实时扫描下的 CreateDirectory + stat），而
    ``data_dir()`` / ``store._connect()`` 正好在**每次页面渲染、每次 store 调用**
    的路径上（一页 10+ 次）⇒ 每次切页白烧 3–5 ms。

    语义仍然是"确保存在"（这正是 ``data_dir()`` 文档里的承诺），只是不再对
    已经建好的目录反复 mkdir。运行期删掉该目录的用法在既有代码里不存在；
    ``store._connect`` 另有失败兜底（见该处注释），故不会出现"库打不开"。
    """
    key = str(path)
    if key not in _MADE_DIRS:
        path.mkdir(parents=True, exist_ok=True)
        _MADE_DIRS.add(key)
    return path


# ---------------------------------------------------------------- 文件读缓存
#
# ⚠️ 2026-11-29 性能（实测数据驱动，不是"顺手加个缓存"）
# ----------------------------------------------------------
# ``config.get()`` 每次调用都会走一遍 ``load_file_config()``（读 config.json +
# ``json.loads``），实测 **0.42 ms/次**；而**一次页面渲染会调它 20–98 次**
# （``store.db_path()``、``app.llm.active_model()``、侧栏、知识库状态… 全在调）
# ⇒ 每次切页白烧 10–40 ms，单页首次渲染更多。``_dotenv_values()`` 同理
# （1.2 ms/次，只在配置项落空时才走）。
#
# 缓存键 = **文件指纹 (mtime_ns, size, ino)**，不是 TTL。理由与 ``ui_kb`` 同口径：
# 配置改完必须**立刻**生效（向导保存 / 手改 .env / ``set_values``）。
#
# ⚠️ 2026-11-29 补强（第 60 轮风险 1）：**只靠 (mtime_ns, size) 有一条窄缝** ——
#    同一时钟 tick 内两次写入、且字节长度相同（如把某键值 ``m1`` 改成 ``m2``）时
#    指纹完全不变，"写完 mtime 立刻变"这个前提不成立 ⇒ 同进程读到旧值。
#    两道一起上（缺一不可）：
#      1. **写侧主动失效**：``save_file_config`` / ``clear_values`` 落盘后立刻调
#         :func:`_forget_file_cache`，不再把正确性押在"时间会前进"上；
#      2. **指纹加 ``st_ino``**：外部程序"删掉重建"同长度文件（编辑器常见写盘
#         方式）时文件号会变 ⇒ 指纹失效。实测 NTFS 删建**必换文件号**
#         （``_faoscratch/perf/r60_stat_identity.py``），此项**零成本**（本就已
#         拿到那个 ``stat``）。
#    ⚠️ 注意 ``st_ctime_ns`` / ``st_birthtime_ns`` 在这里**都不能用**：实测本机
#    （Python 3.11.9）无 ``st_birthtime_ns``；而 ``st_ctime_ns`` 因 NTFS"文件系统
#    隧道"（同名文件短时间内删建会继承原创建时间）在**删除重建后纹丝不动**。
#
# ⚠️ 只做**读**侧的复用，键名与读写路径一字未动（Key 存取机制不变）。

#: ``{文件路径: ((mtime_ns, size, ino), 解析结果)}``。
_FILE_CACHE: dict[str, tuple[tuple[int, int, int], dict[str, str]]] = {}


def _file_fingerprint(path: Path) -> tuple[int, int, int] | None:
    """文件指纹 ``(mtime_ns, size, ino)``；不存在/读不到时返回 ``None``。

    ⚠️ 返回 ``None`` 而不是全 ``0`` 是刻意的：调用方用这一个 ``stat``
    同时判"存在"与"是否变化"，**省掉一次 ``Path.exists()``**（实测
    Windows 上 ``exists()`` 与 ``stat()`` 各 ≈ 112–121 µs，都走文件系统）。

    ⚠️ 带 ``st_ino`` 是为了堵"外部程序删掉重建同长度文件"，见 ``_FILE_CACHE``
    的补强说明；它对性能零成本。
    """
    try:
        st_ = path.stat()
        return (st_.st_mtime_ns, st_.st_size, int(getattr(st_, "st_ino", 0) or 0))
    except OSError:
        return None


def _forget_file_cache(path: Path) -> None:
    """让某个文件的读取缓存**立即**失效（写侧主动失效）。

    ⚠️ 必须显式调用、不能只靠指纹：同 tick 等长重写时指纹可以**完全不变**
    （见 ``_FILE_CACHE`` 的补强说明）。**写盘的人比"时间"更清楚缓存该失效了。**
    """
    _FILE_CACHE.pop(str(path), None)


# ---------------------------------------------------------------- .env 兜底

def _dotenv_values() -> dict[str, str]:
    """读取项目根目录的 .env（若存在）。

    这里手写解析而不用 python-dotenv，是为了让本模块保持零依赖，
    同时避免与各处 ``load_dotenv()`` 的导入顺序产生耦合。
    只支持 ``KEY=VALUE`` 这种最基本的形式，够用即可。

    走 :data:`_FILE_CACHE` 指纹缓存（见上方说明）；返回**副本**，
    调用方即便就地修改也不会污染缓存。
    """
    path = project_root() / ".env"
    fp = _file_fingerprint(path)  # 一次 stat：既判存在，又判是否变化
    if fp is None:
        return {}
    hit = _FILE_CACHE.get(str(path))
    if hit is not None and hit[0] == fp:
        return dict(hit[1])
    values: dict[str, str] = {}
    try:
        for raw in path.read_text(encoding="utf-8", errors="replace").splitlines():
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, value = line.partition("=")
            key = key.strip()
            # 去掉可能存在的行内注释与引号
            value = value.strip().strip('"').strip("'")
            if key:
                values[key] = value
    except OSError:
        return {}
    _FILE_CACHE[str(path)] = (fp, dict(values))
    return values


# ---------------------------------------------------------------- Streamlit secrets
#
# 为什么需要这一层（公网交付形态）
# -------------------------------
# 交付形态是「Streamlit Cloud 公网链接、评委自己打开」。云端没有本机的
# ``.env`` 与 ``%APPDATA%/config.json``，若不读 secrets，``is_first_run()``
# 会返回 True，评委点开看到的是**配置向导**而不是首页——第一印象直接崩。
# 因此把 secrets 接进读取链，且**排在最末**：本地开发时 .env 优先命中，
# 云端无 .env 时自然落到 secrets，两侧行为互不干扰。

def _streamlit_secrets_values() -> dict[str, str]:
    """读取 Streamlit secrets（仅在 Streamlit 运行时内可用）。

    ⚠️ 必须用 try/except 全包：``st.secrets`` 在非 Streamlit 运行时
    （如 pytest 直接 import config、命令行脚本）访问会抛异常。
    配置读取是热路径，这里**不允许**因为读不到 secrets 而让调用方崩。

    只支持扁平字符串键（与 ``.env`` / config.json 同口径），
    嵌套结构（如 ``[section]``）不展开——本项目配置项均为顶层键。
    """
    try:
        import streamlit as st
        raw = st.secrets  # 非 Streamlit 运行时此处会抛
    except Exception:  # noqa: BLE001 - 读不到就当没有，绝不让配置层崩
        return {}
    values: dict[str, str] = {}
    try:
        for key in raw.keys():
            value = raw.get(key)
            if isinstance(value, str):
                values[str(key)] = value
    except Exception:  # noqa: BLE001
        return {}
    return values


# ---------------------------------------------------------------- 配置读写

def load_file_config() -> dict[str, str]:
    """读取外置配置文件，返回扁平字典（文件不存在时返回空字典）。

    ⚠️ 2026-11-29：走 :data:`_FILE_CACHE` 指纹缓存（热路径，一次渲染调几十次）。
    返回**副本** —— ``save_file_config`` 会 ``merged = load_file_config()`` 后
    就地 ``update``，若直接把缓存对象交出去，那份"缓存"就被写脏了。
    """
    path = config_file()
    fp = _file_fingerprint(path)  # 一次 stat：既判存在，又判是否变化
    if fp is None:
        return {}
    hit = _FILE_CACHE.get(str(path))
    if hit is not None and hit[0] == fp:
        return dict(hit[1])
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    if not isinstance(raw, dict):
        return {}
    values = {str(k): str(v) for k, v in raw.items() if v is not None}
    _FILE_CACHE[str(path)] = (fp, dict(values))
    return values


def save_file_config(values: dict[str, str]) -> None:
    """写入外置配置文件（与既有配置合并，不清空未提到的项）。"""
    merged = load_file_config()
    merged.update({str(k): str(v) for k, v in values.items()})
    path = config_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(merged, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    # ⚠️ 写侧主动失效，不能只靠指纹：同 tick 等长重写时指纹可能完全不变。
    _forget_file_cache(path)


def set_values(values: dict[str, str], *, env: bool = True) -> None:
    """供配置向导调用：保存配置并同步到当前进程环境变量。

    同步环境变量这一步很关键——已经导入的模块（如 ``app.llm``）持有可能
    已经被读取过的值，写回 ``os.environ`` 才能让"改完立即生效"成立。

    ``env=False``：**只落文件、不进环境变量**。给凭据类配置用（见
    ``app.mcp.secrets``）：``os.environ`` 会被**子进程原样继承**
    （``subprocess`` 不传 ``env=`` 时即如此），本项目的 PDF / OCR 工具链
    会派生子进程 —— 把 MCP 凭据放进去等于把它交给每一个被派生的进程，
    而且它在崩溃转储、进程查看器里都比配置文件显眼得多。
    读取侧不受影响：``config.get`` 每次都会读文件（指纹缓存，写侧主动失效），
    "改完立即生效"照样成立。
    """
    save_file_config(values)  # 内含写侧缓存失效，见 _forget_file_cache
    if not env:
        return
    for key, value in values.items():
        os.environ[str(key)] = str(value)


def clear_values(keys: list[str], *, env: bool = True) -> None:
    """删除配置项（配置文件与当前进程环境变量同时清理）。

    ``env=False``：只从**文件**里删；环境变量由调用方自行处置
    （凭据路径还会额外主动 ``pop`` 一次做兜底，见 ``app.mcp.secrets.clear``）。
    为什么要留这个口子而不是"顺便也 pop 一下"：写侧与删侧的对称性必须显式 ——
    ``env=False`` 写入的键**从来不在**环境里，删的时候却去 pop，
    会让"这个键到底在不在环境里"变成一件要靠人记的事。
    """
    merged = load_file_config()
    for key in keys:
        merged.pop(key, None)
        if env:
            os.environ.pop(key, None)
    path = config_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(merged, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    # ⚠️ 同上：删配置项后长度可能恰好不变（等长键名），必须显式失效。
    _forget_file_cache(path)


# ---------------------------------------------------------------- 读取接口

def is_placeholder(value: str) -> bool:
    """判断取值是否为模板占位符（占位符等同未配置）。"""
    if not value:
        return True
    lowered = value.strip().lower()
    return any(token in lowered for token in _PLACEHOLDERS)


def get(name: str, default: str = "") -> str:
    """按优先级读取配置项，返回字符串（未配置时返回 default）。

    优先级：进程环境变量 → 外置配置文件 → 项目 .env → Streamlit secrets。

    ⚠️ secrets 排在**最后**是刻意设计：本地开发时 .env 必然先命中，
    云端（无 .env、无 APPDATA 配置）才落到 secrets。这样"同一份代码
    本地与云端都能跑"，且本地行为**逐字不变**（见 tests/config_test.py）。
    """
    env = os.environ.get(name)
    if env is not None and env.strip():
        return env.strip()
    file_value = load_file_config().get(name, "")
    if file_value.strip():
        return file_value.strip()
    dotenv_value = _dotenv_values().get(name, "")
    if dotenv_value.strip():
        return dotenv_value.strip()
    secret_value = _streamlit_secrets_values().get(name, "")
    if secret_value.strip():
        return secret_value.strip()
    return default


def get_int(name: str, default: int) -> int:
    """读取整数配置项，非法值回退 default（不抛异常，避免界面崩溃）。"""
    raw = get(name, "").strip()
    try:
        return int(raw) if raw else default
    except ValueError:
        return default


def get_float(name: str, default: float) -> float:
    """读取浮点配置项，非法值回退 default（不抛异常，避免界面崩溃）。"""
    raw = get(name, "").strip()
    try:
        return float(raw) if raw else default
    except ValueError:
        return default


def require(name: str, hint: str = "") -> str:
    """读取必填配置项，未配置时抛出带指引的异常。"""
    value = get(name, "")
    if is_placeholder(value):
        tail = f"（{hint}）" if hint else ""
        raise RuntimeError(f"配置项 {name} 尚未填写{tail}。请在界面侧栏「配置」中填写。")
    return value


def has(name: str) -> bool:
    """判断某项是否已有效配置（存在且不是占位符）。"""
    return not is_placeholder(get(name, ""))


# ---------------------------------------------------------------- 平台预设

#: 预设平台表。value 三元组为 (base_url, 推荐模型, 是否需要用户自备 Key)
PRESETS: dict[str, dict[str, str]] = {
    "ahau": {
        "label": "安徽农业大学平台",
        "base_url": "https://llmv1.ahau.edu.cn/v1",
        "model": "DeepSeek-V4-Flash-0731",
        "note": "校内直连，需用学校统一身份账号申请 Key",
    },
    "deepseek": {
        "label": "DeepSeek 开放平台",
        "base_url": "https://api.deepseek.com/v1",
        "model": "deepseek-chat",
        "note": "需自行注册并充值",
    },
    "zhipu": {
        "label": "智谱 GLM",
        "base_url": "https://open.bigmodel.cn/api/paas/v4/",
        "model": "glm-4-plus",
        "note": "需自行注册",
    },
    "siliconflow": {
        "label": "硅基流动 SiliconFlow",
        "base_url": "https://api.siliconflow.cn/v1",
        "model": "deepseek-ai/DeepSeek-V3",
        "note": "需自行注册",
    },
    "custom": {
        "label": "自定义（任意 OpenAI 兼容接口）",
        "base_url": "",
        "model": "",
        "note": "填入任何兼容 /v1/chat/completions 的服务地址",
    },
}


def presets() -> dict[str, dict[str, str]]:
    """返回预设平台表副本（供界面渲染，防止调用方误改全局）。"""
    return {k: dict(v) for k, v in PRESETS.items()}


# ---------------------------------------------------------------- 状态判断

#: 判断"模型通道是否可用"所需的配置项
REQUIRED_LLM_KEYS = ("LLM_BASE_URL", "LLM_API_KEY", "LLM_MODEL")


def missing_llm_keys() -> list[str]:
    """返回模型通道中尚未填写的配置项名列表（空列表表示配置完整）。"""
    return [k for k in REQUIRED_LLM_KEYS if not has(k)]


def is_llm_configured() -> bool:
    """模型通道是否已配置完整。"""
    return not missing_llm_keys()


def is_first_run() -> bool:
    """是否尚未完成首次配置（界面据此决定要不要进向导）。"""
    return not is_llm_configured()


def active_summary() -> str:
    """返回当前通道的一句话摘要（供界面标题栏显示）。"""
    if not is_llm_configured():
        return "尚未配置模型通道"
    return f"{get('LLM_MODEL')} @ {get('LLM_BASE_URL')}"
