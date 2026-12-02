"""历史持久化层：SQLite 轻量多表，保存会话 / 任务 / 消息 / 执行轨迹与事件。

设计说明（本地优先主线）：
- 使用 Python 标准库 sqlite3，**不引入任何第三方依赖**；
- 不建 users 表——本系统是单机部署，没有真实多用户，建用户表反而会在答辩时被追问。
  多用户在文档中明确列为"未实现"，不假装支持；
- 数据库文件默认落在 data/history.db，可被 .env 的 DB_PATH 覆盖；
- 六段内容、依据、Guard 报告以 JSON 文本存储，读取时反序列化。

分层（V3，需求第五.1）
----------------------
    Conversation (sessions)  一次持续对话
        └── Task (tasks)          一次 Agent 执行任务（**带 status 状态机**）
              ├── Message (messages)      用户/AI/规划/工具/系统 消息
              └── TaskEvent (task_events) 执行过程事件（阶段/步骤/正文快照）

⚠️ **只有本模块能读写这些表**。后台工作线程（``task_worker``）与 UI 线程都
通过本模块的函数访问数据库——**没有任何一方直接操作 ``st.session_state``**，
这是"任务状态来源唯一"的实现方式。

对外接口（常用）
----------------
    init_db()                     建表 + 增量迁移（幂等）
    ensure_session(title)         取最近会话，没有就新建，返回 session_id
    new_session(title)            强制新建会话
    save_task(...)                一次性写入一条完整任务（兼容旧口径）
    get_task(task_id)             取任务详情（含轨迹）
    create_task(...)              V3：建 pending 任务行（先落库再执行）
    set_task_status(...)          V3：唯一的任务状态写入口
    touch_task(...)               V3：心跳 + 进度快照
    finish_task(...)              V3：结果回填 + 置 completed
    append_event / list_events    V3：执行过程事件
    append_message / list_messages V3：消息（按 role 分型）
    latest_body_snapshot(task_id) V3：刷新后恢复"流到哪了"
    delete_session / clear_all / stats
"""
from __future__ import annotations

import json
import os
import shutil
import sqlite3
import threading
import uuid
from datetime import datetime
from pathlib import Path

import config
import identity

# 历史库落点：用户数据目录（经 config.py 解析），不再用相对路径。
# 相对路径在以快捷方式启动时基准目录会变（可能变成 C:\Windows\System32），
# 分发给他人后会导致"读不到旧记录"或"无权限写入"。
LEGACY_DB_PATH = Path("data") / "history.db"


def _migrate_legacy_db(target: Path) -> None:
    """把旧版项目内 data/history.db 一次性搬到用户目录。

    仅在「用户目录还没有库」且「项目目录有旧库」时执行，
    避免覆盖用户在用户目录里已经产生的数据。
    """
    try:
        if target.exists() or not LEGACY_DB_PATH.exists():
            return
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(LEGACY_DB_PATH, target)
    except OSError:
        # 迁移失败不应阻断启动：大不了就是历史记录为空
        pass


_migrate_legacy_db(config.db_file())

#: ⚠️ **仅供参考的默认路径快照**（导入那一刻的值）。**不要**用它当实际路径：
#: 会话级数据隔离下 ``config.db_file()`` 是随会话变的（``config.set_data_scope``），
#: 而这个常量在 import 时就定死了 —— 用它会让所有会话读写同一个库（串扰）。
#: 真实的取路径入口是 :func:`db_path`，它在每次调用时重新求值。
DEFAULT_DB_PATH = config.db_file()

_SCHEMA = """
CREATE TABLE IF NOT EXISTS sessions (
    id          TEXT PRIMARY KEY,
    title       TEXT NOT NULL,
    created_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS tasks (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id    TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
    user_input    TEXT NOT NULL,
    channel       TEXT,
    raw           TEXT,
    sections_json TEXT,
    evidence_json TEXT,
    guard_json    TEXT,
    credibility_json TEXT,
    protocol_json TEXT,
    attachments_json TEXT,
    created_at    TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS steps (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id     INTEGER NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
    idx         INTEGER NOT NULL,
    description TEXT,
    tool        TEXT,
    status      TEXT,
    detail      TEXT
);

CREATE INDEX IF NOT EXISTS idx_tasks_session ON tasks(session_id, id DESC);
CREATE INDEX IF NOT EXISTS idx_steps_task ON steps(task_id, idx);

-- ==================== V3 增量：会话/任务/事件四层分离 ====================
-- 设计要点（详见 docs/V3核心体验升级审计报告.md）：
--   · tasks 增 status/error/started_at/finished_at/updated_at —— **状态来源唯一**；
--     旧行没有 status ⇒ 读时归一为 'completed'（它们本来只在成功路径写入）。
--   · messages：一条消息一行，role 区分 user/assistant/plan/tool/system。
--     **不再把执行日志混成普通 AI 回复**（需求第五.3）。
--   · task_events：任务执行过程事件（阶段/步骤/正文快照），供刷新后恢复进度。
--     ⚠️ 正文按**节流**落库（见 task_manager.append_event），不逐字符写。
--   ⚠️ 对 tasks 的索引**不在此处建**：status 列由后续 ALTER 补出，
--     在补列之前建索引会报 "no such column: status"。见 :func:`init_db`。
CREATE TABLE IF NOT EXISTS messages (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id  TEXT NOT NULL,
    task_id     INTEGER,
    role        TEXT NOT NULL,
    content     TEXT,
    meta_json   TEXT,
    created_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS task_events (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id      INTEGER NOT NULL,
    seq          INTEGER NOT NULL,
    kind         TEXT NOT NULL,
    payload_json TEXT,
    created_at   TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_messages_session ON messages(session_id, id);
CREATE INDEX IF NOT EXISTS idx_events_task ON task_events(task_id, seq);

-- ==================== 阶段 2 增量：持久化 Port 的两张表 ====================
-- 为什么现在就建：阶段 2 的 Port 接口要能用真实表验证（越权读取、幂等写入），
-- 否则"接口冻结"只是纸面承诺。两张表都**只增不改**，旧库升级后立即可用。
--
-- kb_files：用户上传的**原件**元信息（字节在 BlobStore，不在库里）。
--   · sha256 + UNIQUE(owner_id, sha256)：内容哈希为唯键 ⇒ 同内容复用、
--     同名不同内容并存（对应 Q1 裁决）。
--   · blob_key：指向 BlobStore 的键，形如 kb/{owner}/{sha256[:32]}.{ext}。
--   · indexed_at/index_version/embed_model：记录"这份原件被哪个索引消费过"，
--     供阶段 4 判断"工作副本与权威副本指纹是否一致"。
--
-- skills：Skill 第一版（阶段 2B 使用，此处先建表以免再开一次迁移）。
--   · enabled DEFAULT 0：**新建即关闭** —— 用户手动开启前不进提示词。
--   · has_scripts：R1 要求"存在 scripts/ 目录即拒载"，故必须有字段可判。
CREATE TABLE IF NOT EXISTS kb_files (
    id            TEXT PRIMARY KEY,
    owner_id      TEXT NOT NULL,
    name          TEXT,
    sha256        TEXT,
    size          INTEGER,
    mime          TEXT,
    blob_key      TEXT NOT NULL,
    indexed_at    TEXT,
    index_version INTEGER,
    embed_model   TEXT,
    created_at    TEXT,
    UNIQUE(owner_id, sha256)
);

CREATE TABLE IF NOT EXISTS skills (
    id            TEXT PRIMARY KEY,
    owner_id      TEXT NOT NULL,
    name          TEXT,
    version       TEXT,
    source        TEXT,
    enabled       INTEGER DEFAULT 0,
    description   TEXT,
    triggers_json TEXT,
    body_text     TEXT,
    has_scripts   INTEGER DEFAULT 0,
    -- 阶段 2b：工具使用**声明**（JSON 数组；只进提示词文本，不产生任何执行权限）
    tools_json    TEXT,
    -- 阶段 2b：内容指纹，用于目录导入的重复识别（**不是签名**，不防篡改）
    content_hash  TEXT,
    -- 阶段 2b：导入来源标识（如 `skills/<目录名>`），便于界面显示"从哪来"
    origin        TEXT,
    created_at    TEXT,
    updated_at    TEXT,
    UNIQUE(owner_id, name)
);

-- MCP Server 注册表（阶段 3D）：**连接配置与授权的唯一权威来源**。
--   · enabled DEFAULT 0：Server 级授权，**新建即关闭**（与 skills、app.mcp.servers
--     的"默认拒绝"同一口径）；用户显式启用前不参与任何连接与调用。
--   · allow_tools_json：工具级白名单（**远端原始名**），空数组 = 一个都不授权。
--     Server 授权**不**自动代替工具授权（见 app.mcp.servers.McpServerConfig）。
--   · ⚠️ **凭据不落本表**：headers 的**值**存配置存储（见 app.mcp.secrets），
--     这里只留 header_names_json 与 has_secrets，供界面显示"配了哪几个头"。
--     理由：本项目无加密凭据存储，凭据一律走既有 config 口径（明文用户目录 +
--     界面掩码），**不为赶进度在数据库里多开一处明文落地的面**。
--   · last_sync_at / last_ok / last_error：最近一次同步的**如实**结果，
--     供界面显示"上次同步"与失败原因（不粉饰、不冒充已探活）。
CREATE TABLE IF NOT EXISTS mcp_servers (
    id                TEXT PRIMARY KEY,
    owner_id          TEXT NOT NULL,
    name              TEXT NOT NULL,
    url               TEXT,
    transport         TEXT,
    command           TEXT,
    args_json         TEXT,
    enabled           INTEGER NOT NULL DEFAULT 0,
    allow_tools_json  TEXT,
    header_names_json TEXT,
    has_secrets       INTEGER NOT NULL DEFAULT 0,
    connect_timeout   REAL,
    read_timeout      REAL,
    created_at        TEXT,
    updated_at        TEXT,
    last_sync_at      TEXT,
    last_ok           INTEGER,
    last_error        TEXT,
    UNIQUE(owner_id, name)
);

-- MCP 授权审计（阶段 3D 交付项）：授权/撤销/启停/删除一律留痕，
-- 便于事后核对"谁在什么时候授权了哪个工具、什么时候被撤销"。
-- ⚠️ detail_json 只记**工具名与开关**，绝不记凭据（headers 值从不进这里）。
CREATE TABLE IF NOT EXISTS mcp_audit (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    owner_id    TEXT NOT NULL,
    server_id   TEXT,
    server_name TEXT,
    action      TEXT NOT NULL,
    detail_json TEXT,
    created_at  TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_kb_files_owner ON kb_files(owner_id, created_at);
CREATE INDEX IF NOT EXISTS idx_skills_owner ON skills(owner_id, enabled);
CREATE INDEX IF NOT EXISTS idx_mcp_servers_owner ON mcp_servers(owner_id, name);
CREATE INDEX IF NOT EXISTS idx_mcp_audit_owner ON mcp_audit(owner_id, id DESC);
"""

#: V3 对 tasks 的增量列（列名 → DDL）。可回滚：只增列，不改既有列。
_V3_TASK_COLUMNS: tuple[tuple[str, str], ...] = (
    ("status", "ALTER TABLE tasks ADD COLUMN status TEXT"),
    ("error", "ALTER TABLE tasks ADD COLUMN error TEXT"),
    ("started_at", "ALTER TABLE tasks ADD COLUMN started_at TEXT"),
    ("finished_at", "ALTER TABLE tasks ADD COLUMN finished_at TEXT"),
    ("updated_at", "ALTER TABLE tasks ADD COLUMN updated_at TEXT"),
    ("progress_json", "ALTER TABLE tasks ADD COLUMN progress_json TEXT"),
    ("plan_json", "ALTER TABLE tasks ADD COLUMN plan_json TEXT"),
    # V3 阶段二追加：检索摘要（是否调用 / 模式 / 命中数 / 判据原因）。
    # ⚠️ 为什么必须持久化：改造后结果由**工作线程**收尾落库，界面回来时只能
    # 从库里读——若不存它，结果区的"知识库：命中 N 条"会整块丢失
    #（改造前它在渲染栈内存里，随手就能取，后台化后取不到了）。
    ("retrieval_json", "ALTER TABLE tasks ADD COLUMN retrieval_json TEXT"),
    # F 块追加：统计图**规格**（不是 SVG 字符串）。
    # ⚠️ 为什么存规格而不是图：与 ``protocol`` 存结构字典、渲染层再排版同构
    # ——库里留的是"算出来的数字"，图由 ``app.chart_svg`` 在渲染时重画。
    # 这样历史回看看到的图与数据永远同源，且不必把几百行 XML 反复写库。
    ("charts_json", "ALTER TABLE tasks ADD COLUMN charts_json TEXT"),
    # F 块追加：报告导出**产物清单**（save_report 生成的文件名/格式/字节数）。
    # ⚠️ **刻意只存文件名与大小、不存绝对路径** —— 路径可能含用户名等本地信息，
    # 落进库再显示到界面等于泄漏；渲染时按 ``data_dir()/reports/<name>`` 重建。
    ("reports_json", "ALTER TABLE tasks ADD COLUMN reports_json TEXT"),
)

#: 阶段 2 对**存量表**的增量列：``(表名, 列名, DDL)``。可回滚：只增列。
#:
#: 为什么 owner_id 可空而不是 NOT NULL：SQLite 的 ``ADD COLUMN`` 加 NOT NULL
#: 必须带默认值，而"给旧行编一个默认归属"是**语义上的谎**（那些行属于谁，
#: 只有读的时候才知道该怎么归一）。故留 NULL，读侧经
#: ``identity.normalize_owner()`` 归一 —— 旧数据不会因为缺归属而集体消失。
_STAGE2_OWNER_COLUMNS: tuple[tuple[str, str, str], ...] = tuple(
    (table, "owner_id", f"ALTER TABLE {table} ADD COLUMN owner_id TEXT")
    for table in ("sessions", "tasks", "messages", "task_events")
)

#: 阶段 2b 对 ``skills`` 表的增量列。同样**只增列**（可回滚）：
#:   · ``tools_json``  —— 工具使用声明（进提示词文本，**不授予任何执行权限**）；
#:   · ``content_hash``—— 目录导入的重复识别指纹（**不是签名**）；
#:   · ``origin``      —— 导入来源标识，供界面显示"从哪来"。
#: 之所以单独一张元组而不是塞进 owner 列：owner 列对**所有**存量表生效，
#: 而这三列只属于 skills（放到 owner 循环里会去 ALTER 别的表，直接报错）。
_STAGE2_SKILL_COLUMNS: tuple[tuple[str, str], ...] = (
    ("tools_json", "ALTER TABLE skills ADD COLUMN tools_json TEXT"),
    ("content_hash", "ALTER TABLE skills ADD COLUMN content_hash TEXT"),
    ("origin", "ALTER TABLE skills ADD COLUMN origin TEXT"),
)


def db_path() -> Path:
    """数据库文件路径（可在配置中用 DB_PATH 覆盖）。

    ⚠️ 每次调用都**重新求值** ``config.db_file()``（2026-12-02 公网部署）：
       会话级数据隔离靠"同一函数在不同会话返回不同目录"实现，因此这里**不能**
       用导入期算好的 ``DEFAULT_DB_PATH`` —— 那会让第 2 个浏览器会话打开第 1 个
       会话的库，跨会话串扰。``config.db_file()`` 内部有目录缓存，开销可忽略。
    """
    raw = config.get("DB_PATH")
    return Path(raw) if raw else config.db_file()


def _external_connection():
    """外部（云端）后端 ⇒ 返回 Port 适配连接；本地后端 ⇒ 返回 None。

    延迟导入 `persistence`：本模块与 `persistence` 互相引用（后者在工厂里才
    `import store`），模块顶层互相 import 会成环。
    """
    import persistence as _persistence          # 延迟导入：见 docstring
    if not _persistence.uses_external_backend():
        return None
    from app.cloud.ports import PortConnection  # 延迟导入：本机不必装 psycopg

    return PortConnection(_persistence.get_state_store())


def _connect():
    """返回一个"连接"。

    本地后端 ⇒ 真实 ``sqlite3.Connection``，行为与改造前**逐字一致**；
    外部后端 ⇒ :class:`app.cloud.ports.PortConnection`（把 ``StateStore`` 伪装成
    sqlite3 连接），使本模块 26 处调用点**一行不改**也能落到云数据库。

    ⚠️ 为什么在这里单点分派、而不是逐处改写调用点：单点可回滚，且本地路径
    完全不被触碰 —— 本地那 58 套测试的通过与否**不受本改动影响**（这是能安心
    改主库的唯一前提）。
    """
    external = _external_connection()
    if external is not None:
        return external
    path = db_path()
    # ⚠️ 2026-11-29 性能：原来是每次 ``path.parent.mkdir(exist_ok=True)``，
    # 而 Windows 上一次 mkdir ≈ **300 µs**（Defender 实时扫描），`_connect()`
    # 又在**每个** store 函数里 ⇒ 每次切页白烧 3 ms 上下。
    # 改走 ``config.ensure_dir``（进程内同一路径只建一次）。
    # 兜底：万一运行期目录被删，下面捕获"打不开库"后**真的**建一次再重连，
    # 所以"确保存在"的语义没有丢，只是不再反复确认。
    try:
        config.ensure_dir(path.parent)
    except OSError:
        pass
    # ⚠️ 不用 WAL：备份/分享机制（``kb`` 的备份、``share.py``）按**整份文件拷贝**
    # 处理数据库，WAL 模式下会漏掉尚未 checkpoint 的已提交事务 → 备份"看起来成功
    # 但少了最近几条"。改用 busy_timeout：后台线程与 UI 线程并发写时**等锁**而非
    # 立刻报 "database is locked"。这在"每会话单任务 + 全局最多一个 worker 写"的
    # 负载下已足够，且保持单文件语义（备份/恢复行为与改造前一致）。
    try:
        conn = sqlite3.connect(path, timeout=10.0)
    except sqlite3.OperationalError:
        # 目录在运行期被删掉（ensure_dir 记忆化后不会再建）⇒ 这里真建一次再连。
        path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(path, timeout=10.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 10000")
    return conn


def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _now_iso() -> str:
    """带毫秒的时间戳（供 task_events 排序与"心跳新鲜度"判断）。"""
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]


def _dumps(value) -> str | None:
    if value is None:
        return None
    return json.dumps(value, ensure_ascii=False)


def _loads(text: str | None):
    if not text:
        return None
    try:
        return json.loads(text)
    except (TypeError, ValueError):
        return None


# ==================== 阶段 4：归属（owner）隔离 ====================
#
# 阶段 2 就给 sessions / tasks / messages / task_events 补了 ``owner_id`` 列
# （只增列，旧行为 NULL），但**读写两侧一直没用它** —— 列躺在库里，谁也没往里写、
# 谁也没按它过滤。阶段 4 的跨 owner 用例一把就抓了出来：换一个归属仍然能列出并
# 读到全部会话（`tests/stage4_persistence_test.py` 第 5 节）。本段把这条列真正
# 用起来。三条口径**必须在一处实现**，否则迟早漂移：
#
#   ① **写入一律盖章**：新增行的归属由服务端填当前归属
#      （``identity.require_owner()``），调用方**没有参数**能指定别人的归属 ——
#      与 ``persistence`` 的 ``insert_owned()`` 同一口径：归属不是"记得加个参数"，
#      而是接口形状（传不进来，就写不错）。
#   ② **读取一律过滤**：所有 SELECT / UPDATE / DELETE 都带归属条件；别人的行
#      **当作不存在**（返回 None / 空列表 / 不命中任何行），而不是"存在但不许看"
#      —— 后者等于向调用方确认了"别人有这么一条"。
#   ③ **旧行不丢**：阶段 2 之前写入的行 ``owner_id`` 为 NULL。按
#      :func:`identity.normalize_owner` 的口径，NULL 归一为**当前归属**，故过滤
#      条件写成 ``(owner_id IS NULL OR owner_id = ?)``。若图省事只写
#      ``owner_id = ?``，用户升级后历史记录会**集体消失** —— 那是数据丢失，
#      不是隔离生效（见 identity.normalize_owner 的注释）。
#
# ⚠️ 写一侧刻意区分两种"没写成"：
#   · **行不存在** —— 正常竞态（任务刚被删、会话刚被清空）⇒ 静默返回，
#     与改造前"UPDATE 不命中任何行"的行为一致；
#   · **行存在但不属于我** —— 调用方的 bug 或越权尝试（拿着别人的 id 来写）
#     ⇒ 抛 ``PermissionError``。静默成功或静默失败都会把这个 bug 藏起来，
#     而它正是本阶段要堵的那类问题。

def _write_owner() -> str:
    """写入路径的归属取值入口（**无参数**：归属只能由服务端决定）。"""
    return identity.require_owner()


def _owner_where(alias: str = "") -> tuple[str, str]:
    """读路径的归属过滤片段与其绑定值（**唯一来源**，别在别处再拼一遍）。

    Args:
        alias: 表别名（如多表查询里的 ``"s"``），留空则用裸列名。
    """
    prefix = f"{alias}." if alias else ""
    return (f"({prefix}owner_id IS NULL OR {prefix}owner_id = ?)",
            identity.get_owner_id())


def _row_owner(conn: sqlite3.Connection, table: str, key: str, value) -> str | None:
    """按主键读一行的归属；行不存在返回 ``None``。

    ⚠️ ``table`` / ``key`` 只允许传**本模块里写死的字面量**（调用点即常量），
    不接受任何外部输入，故此处拼 SQL 无注入面。
    """
    row = conn.execute(
        f"SELECT owner_id FROM {table} WHERE {key} = ?", (value,)).fetchone()
    return None if row is None else identity.normalize_owner(row["owner_id"])


def _ensure_writable(conn: sqlite3.Connection, table: str, key: str, value,
                     what: str) -> bool:
    """写入前的归属校验。

    Returns:
        ``True`` = 可以写；``False`` = 目标行**不存在**（调用方按"没这行"处理）。

    Raises:
        PermissionError: 行存在但不属于当前归属（拒绝跨归属写入）。
    """
    owner = _row_owner(conn, table, key, value)
    if owner is None:
        return False
    current = identity.get_owner_id()
    if owner != current:
        raise PermissionError(
            f"{what}不属于当前归属（记录归属 {owner!r}，当前 {current!r}）：拒绝写入")
    return True


def _db_identity() -> tuple[str, int, int] | None:
    """当前历史库的**身份**：``(绝对路径, 文件号, schema cookie)``；读不到则 ``None``。

    ⚠️ 为什么是"路径 + 文件号"而不是"只有路径"（这是实测踩出来的）
    ------------------------------------------------------------
    库文件被**删掉重建**是本项目的既有写法（例如
    ``tests/v3_phase3_state_test.py:_reset_db()``：``_TMP_DB.unlink()`` 之后
    再 ``store.init_db()``，注释里明确写了"只删库文件并重建表，不需要 reload"）。
    只按路径记忆的话这一步会被跳过 ⇒ 库文件根本没建 ⇒ 后续 ``INSERT`` 报
    ``no such table``（本轮改造中就真踩了一次，由 ``v3_phase3_state_test`` 抓出）。

    ⚠️ 为什么"文件不存在"必须返回 ``None``、不能拿 ``0`` 当占位
    -------------------------------------------------------------
    用 ``0`` 占位会在**同一个键**上先后表示"文件不存在"和"已建好表"这两种
    完全不同的状态：首次运行（文件不存在）记下 ``(path, 0)``，之后某次
    ``unlink()`` 又回到 ``(path, 0)`` ⇒ 命中缓存 ⇒ 跳过建表 ⇒ 照样炸。
    所以"文件不存在"**一律不参与记忆化**（返回 ``None``），建完表后再取一次
    真实身份入册。

    ⚠️ 为什么"删掉重建"不会误命中（两重保险，实测取证）
    ------------------------------------------------
    第一重：NTFS 给新文件分配**新的**文件号。做了 300 轮"同路径建库 → 取号 →
    删库"，300 个号互不相同、与上一轮零重复（``_faoscratch/perf/r60_ino_reuse.py``）。
    但"文件号不会被复用"只是**采样结论、不是形式证明**，而且本机实测证明 stat 里
    **没有第二个可用分量**能兜底（第 60 轮风险 2 取证）：
      · ``st_birthtime_ns`` 在 Python 3.11.9（本机）**不存在**，3.12+ 才有；
      · ``st_ctime_ns`` 在**删除重建后纹丝不动** —— NTFS"文件系统隧道"会让同目录
        同名文件在短时间内的重建**继承原创建时间**（``r60_stat_identity.py`` 实测）。
    第二重（真正的兜底）：身份里带上 **schema cookie**（见 :func:`_schema_cookie`）。
    它是**库文件内容派生**的：重建出来的空库 cookie 回到 ``0``，**即使文件号真被
    复用，身份也照样对不上** ⇒ 记忆化失效 ⇒ 重建表。于是"文件号复用"从
    "赌它不复用"变成"就算复用也不会错"。

    ⚠️ 另外：这里用 ``os.path.abspath`` 而**不是** ``Path.resolve()`` —— 只需要
    "同一个文件的字符串键"，而 Windows 上 ``resolve()`` 会走文件系统做真实
    路径规范化（实测数百 µs），``abspath()`` 是纯字符串运算（≈ 1 µs）。
    """
    path = db_path()
    try:
        st_ = path.stat()
    except OSError:
        return None
    return (
        os.path.abspath(str(path)),
        int(getattr(st_, "st_ino", 0) or 0),
        _schema_cookie(path),
    )


def _schema_cookie(path: Path) -> int:
    """读 SQLite 库文件头部偏移 40..43 的 4 字节**大端** schema cookie。

    ⚠️ 为什么不直接连库查 ``sqlite_master``：那要开连接、``PRAGMA`` 也走库，
    实测比读 4 个字节贵一个量级。schema cookie 是 SQLite 自己维护的"schema 变更
    计数器"：**建表/改表会变，普通写数据不变** —— 正好当"这个库文件里到底有没有
    我们建的表"的**库内凭据**。

    实测（``_faoscratch/perf/r60_db_identity_cost.py``）：
        文件不存在 → 0 ；空库 → 0 ；建表后 → 2 ；写 20 行数据后 → 2 ；
        幂等重跑建表脚本 → 2 ；**删掉重建 → 回到 0**。

    ⚠️ 读不到（不存在 / 权限 / 并发独占）一律记 ``0``（与"空库"同值）⇒ 记忆化
    必然失效 ⇒ 老老实实重建表。**失败方向是"多干一次活"，绝不是"跳过建表"。**
    """
    try:
        with path.open("rb") as fh:
            fh.seek(40)
            raw = fh.read(4)
    except OSError:
        return 0
    return int.from_bytes(raw, "big") if len(raw) == 4 else 0


#: 已在本**进程**内建过表的库身份（见 :func:`_db_identity`）。
_INITED: set[tuple[str, int, int]] = set()

#: 建表互斥（并发说明见 :func:`init_db`）。
_INIT_LOCK = threading.Lock()

#: 云端后端的建表记忆化开关。
#:
#: 为什么云端不能沿用 `_INITED` 那套「库身份」缓存：库身份来自**本地文件**的
#: inode + schema cookie，云端根本没有这个文件 ⇒ 身份恒为 None ⇒ 每次 `init_db()`
#: 都会重跑一遍建表脚本与 ALTER 探测。而 `init_db()` 是 24 个对外函数的第一行，
#: 每页要调 5–15 次 ⇒ 云端会白烧几十轮 SQL，全部走网络。
#: 建表脚本本身是幂等的，进程内只需成功跑过一次即可（表结构在同一进程生命周期内
#: 不会被别的东西改），故用进程级布尔记忆化。
_CLOUD_INITED = False


def init_db() -> None:
    """建表（幂等）。每次启动调用一次即可。

    ⚠️ 2026-11-29 性能（实测数据驱动）：本函数是**每个对外函数的第一行**
    （``new_session`` / ``list_tasks`` / ``stats`` / ``clear_all`` … 共 24 处），
    用来保证"独立调用时也能用"。但每执行一遍 ``executescript(_SCHEMA)`` +
    ``PRAGMA table_info`` + ``CREATE INDEX IF NOT EXISTS`` 实测 **4.17 ms**，
    而一页渲染要调 5–15 次 store 函数 ⇒ **每次切页 20–60 ms 纯属重复劳动**。

    故按 :func:`_db_identity` 记忆化：同一个库文件（未被删除/重建）只建一次表，
    其后入口处只剩一次 ``stat`` + 一次 4 字节文件头读（合计 ≈ 360 µs，实测见
    ``r60_db_identity_cost.py``；省掉一次连接 + 一遍建表脚本）。这多付的 0.22 ms
    是给"库身份内容派生"交的保险费，换来"文件号就算被复用也不会错"（见
    :func:`_schema_cookie`）。
    **对外语义不变** —— 仍然保证"调用本函数后表一定存在"，只是不再反复确认
    已经确认过的事实；库文件若被删除/重建，身份变化 ⇒ 自动重新建表
    （取证见 :func:`_db_identity`）。

    兼容已有旧库：若 tasks 表缺少后续新增的列，按需 ALTER TABLE 补上，
    避免升级后旧数据库直接报错。

    V3 增量迁移（**可回滚：只增列/只建新表，不改既有列、不删数据**）：
      · ``_V3_TABLES`` 建 messages / task_events 两张新表；
      · ``_V3_TASK_COLUMNS`` 给 tasks 补 status/error/时间戳等状态列。
    旧库升级后立刻可用：旧任务行 ``status`` 为 NULL，读取侧归一为 ``completed``
    （它们本来就只在成功路径写入），因此**不会出现"旧记录显示成未完成"**。
    """
    # ⚠️ 双重检查加锁：Streamlit 每个浏览器标签是一个**独立 ScriptRunner 线程**，
    # 本轮新增的 ``ui_nav.warm_heavy_modules()`` 又起了后台 daemon 线程 ⇒ 多线程会
    # 同时走到这里。少了这把锁，两个线程会各自 executescript 一遍（幂等，但会互相
    # 等库锁，Windows 上偶发 "database is locked"）。**只在慢路径加锁**：命中记忆化
    # 时一次都不进临界区，性能分毫不动。
    global _CLOUD_INITED
    external = _external_connection() is not None
    if external and _CLOUD_INITED:
        return
    key = _db_identity()
    if key is not None and key in _INITED:
        return
    with _INIT_LOCK:
        if external and _CLOUD_INITED:
            return
        key = _db_identity()
        if key is not None and key in _INITED:
            return
        with _connect() as conn:
            conn.executescript(_SCHEMA)
            existing = {row["name"] for row in conn.execute("PRAGMA table_info(tasks)")}
            for column, ddl in (
                ("credibility_json", "ALTER TABLE tasks ADD COLUMN credibility_json TEXT"),
                ("protocol_json", "ALTER TABLE tasks ADD COLUMN protocol_json TEXT"),
                # 附件元信息（名称/类型/大小）。**只存元信息，不存文件字节**：
                # 临时附件是"仅本次任务"的，把二进制写进历史库会让库体积失控，
                # 也与"临时文件与长期知识库严格区分"的口径相悖。
                ("attachments_json", "ALTER TABLE tasks ADD COLUMN attachments_json TEXT"),
                *_V3_TASK_COLUMNS,
            ):
                if column not in existing:
                    conn.execute(ddl)
            # 阶段 2：存量表补 owner_id（逐表确认，缺才加，重复调用幂等）。
            # ⚠️ 表名来自 _STAGE2_OWNER_COLUMNS 这一常量元组，不是外部输入，
            #    故此处用 f-string 拼 PRAGMA 无注入面。
            for _table, _column, _ddl in _STAGE2_OWNER_COLUMNS:
                _cols = {row["name"] for row in
                         conn.execute(f"PRAGMA table_info({_table})")}
                if _column not in _cols:
                    conn.execute(_ddl)
            # 阶段 2b：skills 补工具声明 / 内容指纹 / 来源列（缺才加，幂等）。
            _skill_cols = {row["name"] for row in
                           conn.execute("PRAGMA table_info(skills)")}
            for _column, _ddl in _STAGE2_SKILL_COLUMNS:
                if _column not in _skill_cols:
                    conn.execute(_ddl)
            # 补列之后才建 status 索引（顺序敏感，见 _SCHEMA 中的说明）。
            conn.execute("CREATE INDEX IF NOT EXISTS idx_tasks_status "
                         "ON tasks(status, id DESC)")
        # 建表完毕后**重新**取一次身份再入册：此刻文件一定存在，拿到的才是真实
        # 文件号与 schema cookie（首次运行时进来的身份是 None，不能拿它当"已建表"
        # 的凭据，见 _db_identity）。
        ident = _db_identity()
        if ident is not None:
            _INITED.add(ident)
        if external:
            _CLOUD_INITED = True


# ---------------- 会话 ----------------

def new_session(title: str = "新会话") -> str:
    """新建会话，返回 session_id。

    归属**由服务端盖章**（见本模块"归属隔离"段①）—— 调用方没有参数能建一条
    记在别人名下的会话。
    """
    init_db()   # 独立调用时也能用：不依赖调用方先建表
    sid = uuid.uuid4().hex[:12]
    with _connect() as conn:
        conn.execute(
            "INSERT INTO sessions (id, title, created_at, owner_id) VALUES (?, ?, ?, ?)",
            (sid, title or "新会话", _now(), _write_owner()),
        )
    return sid


def ensure_session(title: str = "默认会话") -> str:
    """返回**本归属**最近一个会话；一个都没有时新建。"""
    init_db()
    scope, owner = _owner_where()
    with _connect() as conn:
        row = conn.execute(
            f"SELECT id FROM sessions WHERE {scope} "
            f"ORDER BY created_at DESC, rowid DESC LIMIT 1",
            (owner,),
        ).fetchone()
    return row["id"] if row else new_session(title)


def list_sessions() -> list[dict]:
    """列出**本归属**的全部会话及其任务数（供侧栏历史列表）。

    ⚠️ 任务数子查询**也必须**带归属条件，否则别人的任务会被算进我的会话计数
    （阶段 4 前的真实缺陷：任务数只是一个数字，泄漏得无声无息）。
    """
    init_db()
    scope, owner = _owner_where("s")
    task_scope, _ = _owner_where("t")
    with _connect() as conn:
        rows = conn.execute(
            f"""SELECT s.id, s.title, s.created_at,
                      (SELECT COUNT(*) FROM tasks t
                        WHERE t.session_id = s.id AND {task_scope}) AS task_count
               FROM sessions s
               WHERE {scope}
               ORDER BY s.created_at DESC, s.rowid DESC""",
            (owner, owner),           # 顺序 = SQL 里 ? 出现的顺序（子查询在前）
        ).fetchall()
    return [dict(r) for r in rows]


def get_session(session_id: str) -> dict | None:
    """取单个会话（不存在**或不属于本归属**返回 ``None``）。

    V3 阶段三新增：会话 id 现在会写进 URL（``?sid=``），刷新时据它恢复。
    但 URL 可能指向一个**已被删除**的会话（用户点了"清空本会话"后又用
    历史地址刷新），因此必须能校验"这个 id 还在不在"，而不是直接信任它。
    ⚠️ 阶段 4："还在不在"的口径里包含**归属**——拿别人的 sid 刷新，与拿到一个
    不存在的 sid 应当是同一种结果（``None``），否则 URL 变成一个探测别人会话的
    探针。

    ⚠️ 2026-11-25（阶段 5 · P5-1）**新增 ``task_count`` 列**，口径与
    :func:`list_sessions` **完全一致**（同一个子查询写法）。
    为什么必须加：历史记录页的会话下拉原先直接调 ``list_sessions()``
    全量列出 → 公网多访客下会**跨访客泄漏**（评委 A 的会话出现在评委 B 的
    下拉里）。改法是把候选集换成"本访客用过的会话 id"，逐个用本函数取回；
    而本函数原先只回 ``id/title/created_at``，标签里要用的 ``task_count``
    会取不到。故在此补齐，使"按 id 取单个会话"与"列全部会话"返回**同构**，
    调用方换用哪个都不必分叉。
    """
    init_db()
    scope, owner = _owner_where("s")
    task_scope, _ = _owner_where("t")
    with _connect() as conn:
        row = conn.execute(
            f"""SELECT s.id, s.title, s.created_at,
                      (SELECT COUNT(*) FROM tasks t
                        WHERE t.session_id = s.id AND {task_scope}) AS task_count
               FROM sessions s
               WHERE s.id = ? AND {scope}""",
            (owner, session_id, owner),
        ).fetchone()
    return dict(row) if row else None


def rename_session(session_id: str, title: str) -> bool:
    """重命名会话标题（供侧栏历史列表的"重命名"操作）。

    空标题视为**不修改**（返回 ``False``）——避免用户误清标题后列表里出现
    一条没有名字的会话。会话不存在**或不属于本归属**也返回 ``False``
    （不静默新建、不跨界改名）。
    只更新 ``title`` 一列，**不触碰** ``created_at`` / 任务数据。
    """
    new_title = (title or "").strip()
    if not new_title:
        return False
    init_db()
    scope, owner = _owner_where()
    with _connect() as conn:
        cur = conn.execute(
            f"UPDATE sessions SET title = ? WHERE id = ? AND {scope}",
            (new_title, session_id, owner),
        )
    return cur.rowcount > 0


# ---------------- 任务 ----------------

def save_task(
    session_id: str,
    user_input: str,
    *,
    channel: str | None = None,
    raw: str | None = None,
    sections: dict | None = None,
    evidence: list | None = None,
    guard_report: dict | None = None,
    steps: list | None = None,
    credibility: dict | None = None,
    protocol: dict | None = None,
    attachments: list | None = None,
) -> int:
    """写入一次完整任务及其执行轨迹，返回 task_id。

    steps 接受 agent_core.Step 对象列表或等价的 dict 列表。
    protocol 为方案预审结果（含 review / summary / caveats），可为 None。
    attachments 为本次任务用到的**附件元信息**（名称/类型/大小，
    **不含文件字节**）；None 表示本次没有附件。

    ⚠️ 本函数是**兼容保留的旧口径入口**（一次写入一条已完成任务）。
    V3 起走 :mod:`task_manager`：先 ``create_task`` 建 pending 行，
    执行中写 ``task_events``，结束时 ``finish_task`` 回填结果。两者共用同一张表。
    阶段 4：行归属由服务端盖章；会话行存在但不属于本归属时抛 ``PermissionError``
    （不允许把任务挂到别人的会话下 —— 那正是"跨 owner 混合"）。
    """
    init_db()
    with _connect() as conn:
        _ensure_writable(conn, "sessions", "id", session_id, "会话")
        cur = conn.execute(
            """INSERT INTO tasks
               (session_id, user_input, channel, raw, sections_json,
                evidence_json, guard_json, credibility_json, protocol_json,
                attachments_json, created_at, status, finished_at, updated_at,
                owner_id)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'completed', ?, ?, ?)""",
            (
                session_id, user_input, channel, raw,
                _dumps(sections), _dumps(evidence), _dumps(guard_report),
                _dumps(credibility), _dumps(protocol), _dumps(attachments),
                _now(), _now(), _now(), _write_owner(),
            ),
        )
        task_id = int(cur.lastrowid)
        if steps:
            _insert_steps(conn, task_id, steps)
    return task_id


def _insert_steps(conn: sqlite3.Connection, task_id: int, steps: list) -> None:
    """写入执行轨迹（接受 ``Step`` 对象或等价 dict）。"""
    rows = []
    for s in steps:
        d = s if isinstance(s, dict) else {
            "index": getattr(s, "index", 0),
            "description": getattr(s, "description", ""),
            "tool": getattr(s, "tool", ""),
            "status": getattr(s, "status", ""),
            "detail": getattr(s, "detail", ""),
        }
        rows.append((
            task_id, int(d.get("index") or 0), d.get("description") or "",
            d.get("tool") or "", d.get("status") or "", d.get("detail") or "",
        ))
    conn.executemany(
        """INSERT INTO steps (task_id, idx, description, tool, status, detail)
           VALUES (?, ?, ?, ?, ?, ?)""",
        rows,
    )


def list_tasks(session_id: str, limit: int = 50) -> list[dict]:
    """列出某会话内的任务摘要（倒序，最新在前）。

    V3 阶段三：补 ``status`` 与 ``error`` 字段。重建对话时要用它区分
    "已完成（渲染结果）"与"未完成（渲染状态提示）"——否则刷新后
    失败/中断的任务会被当成正常结果渲染，与原话"不要把任务执行日志
    全部混成普通 AI 回复"相悖。

    ⚠️ 阶段 4：只列**本归属**的任务。会话 id 可能来自 URL（``?sid=``），
    不校验归属就等于"知道一个 sid 就能读到别人会话里的全部提问"。
    """
    init_db()
    scope, owner = _owner_where("tasks")
    with _connect() as conn:
        rows = conn.execute(
            f"""SELECT id, user_input, channel, created_at, status, error,
                      (SELECT COUNT(*) FROM steps st WHERE st.task_id = tasks.id) AS step_count
               FROM tasks WHERE session_id = ? AND {scope} ORDER BY id DESC LIMIT ?""",
            (session_id, owner, limit),
        ).fetchall()
    out = []
    for r in rows:
        t = dict(r)
        # 旧库行没有 status（V3 前只在成功路径写入）→ 归一为已完成，
        # 与 get_task / get_task_status 保持同一口径。
        if not t.get("status"):
            t["status"] = TASK_COMPLETED
        out.append(t)
    return out


def get_task(task_id: int) -> dict | None:
    """取任务详情，含六段、依据、Guard 报告与执行轨迹。

    阶段 4：任务不存在**或不属于本归属**一律返回 ``None``（"当作不存在"）。
    轨迹（``steps``）无归属列，但它只按 ``task_id`` 取 —— 任务那一行已经过归属
    校验，跑不到这里就说明不是我的任务，故无需再过滤一次（子行不可能比父行"属于
    别人"）。
    """
    init_db()
    scope, owner = _owner_where("tasks")
    with _connect() as conn:
        row = conn.execute(
            f"SELECT * FROM tasks WHERE id = ? AND {scope}", (task_id, owner)
        ).fetchone()
        if row is None:
            return None
        step_rows = conn.execute(
            "SELECT idx, description, tool, status, detail FROM steps "
            "WHERE task_id = ? ORDER BY idx",
            (task_id,),
        ).fetchall()
    task = dict(row)
    task["sections"] = _loads(task.pop("sections_json", None))
    task["evidence"] = _loads(task.pop("evidence_json", None))
    # ⚠️ 键名统一为 ``guard``：库里的列叫 ``guard_json``，反序列化后原实现落在
    # ``guard_report``，而界面（render_secondary / status_panel_html）与导出读的是
    # ``guard`` —— 两者不一致会让**历史回看时 ResearchGuard 核查报告与右栏
    # "审查状态"整块消失**（本次会话的记录有 `guard`，从库里读出来的没有）。
    # 这里同时保留 ``guard_report`` 作为兼容别名，避免其它调用方受影响。
    task["guard"] = _loads(task.pop("guard_json", None))
    task["guard_report"] = task["guard"]
    task["credibility"] = _loads(task.pop("credibility_json", None))
    task["protocol"] = _loads(task.pop("protocol_json", None))
    # F 块：统计图**规格**（真实数字，非 SVG）；旧记录没有该列 → None。
    task["charts"] = _loads(task.pop("charts_json", None)) or []
    # F 块：报告导出产物清单（save_report）；旧记录没有该列 → 空列表。
    task["reports"] = _loads(task.pop("reports_json", None)) or []
    # V3 阶段二：检索摘要（改造后结果由工作线程落库，界面只能从库里读）。
    task["retrieval"] = _loads(task.pop("retrieval_json", None)) or {}
    # 附件元信息（旧记录没有这一列 → ``_loads(None)`` 返回 None，不报错）。
    task["attachments"] = _loads(task.pop("attachments_json", None)) or []
    # V3：任务规划（供历史回看重建步骤分组）与进度快照。
    task["plan"] = _loads(task.pop("plan_json", None))
    task["progress"] = _loads(task.pop("progress_json", None)) or {}
    # V3：状态归一（旧行无 status → completed，见 get_task_status 同款理由）。
    if not task.get("status"):
        task["status"] = TASK_COMPLETED
    task["steps"] = [dict(r) for r in step_rows]
    return task


# ---------------- 维护 ----------------

def delete_session(session_id: str) -> None:
    """删除会话及其全部任务与轨迹（外键级联）。

    阶段 4：只删**本归属**的会话。别人的会话或本就不存在的 id ⇒ 静默不动
    （与 :func:`get_session` 的"当作不存在"同一口径）。这里刻意**不抛异常**：
    界面上的"清空本会话"是幂等动作，用户连点两次、或两个标签页同时点，
    不该看到 PermissionError。

    ⚠️ 授权单位是**会话**：会话归属已校验通过，则它的子树（任务/消息/事件/轨迹）
    一并删除 —— 否则会留下"读不到也删不掉"的孤儿行。
    **跨归属写入在写入侧就被拒**（见 `_ensure_writable`），故子树里不会真有
    别人的数据。
    """
    init_db()
    with _connect() as conn:
        owner = _row_owner(conn, "sessions", "id", session_id)
        if owner is None or owner != identity.get_owner_id():
            return                              # 不存在，或不是我的 ⇒ 没什么可删
        conn.execute("DELETE FROM steps WHERE task_id IN "
                     "(SELECT id FROM tasks WHERE session_id = ?)", (session_id,))
        conn.execute("DELETE FROM task_events WHERE task_id IN "
                     "(SELECT id FROM tasks WHERE session_id = ?)", (session_id,))
        conn.execute("DELETE FROM messages WHERE session_id = ?", (session_id,))
        conn.execute("DELETE FROM tasks WHERE session_id = ?", (session_id,))
        conn.execute("DELETE FROM sessions WHERE id = ?", (session_id,))


def clear_all() -> None:
    """清空**本归属**的全部历史（保留表结构）。

    ⚠️ 阶段 4：**不能**再"清全库" —— 那会顺手删掉别的归属的数据（跨归属的
    破坏性操作，且不可逆）。`steps` 没有归属列，用"本归属的任务 id"圈定。
    """
    init_db()
    scope, owner = _owner_where()
    task_scope, _ = _owner_where()
    with _connect() as conn:
        conn.execute(f"DELETE FROM task_events WHERE {scope}", (owner,))
        conn.execute(f"DELETE FROM messages WHERE {scope}", (owner,))
        conn.execute("DELETE FROM steps WHERE task_id IN "
                     f"(SELECT id FROM tasks WHERE {task_scope})", (owner,))
        conn.execute(f"DELETE FROM tasks WHERE {scope}", (owner,))
        conn.execute(f"DELETE FROM sessions WHERE {scope}", (owner,))


def stats() -> dict:
    """返回**本归属**的历史统计（供界面状态区展示）。

    阶段 4：数字必须只算本归属的行 —— 否则设置页会把别人的数据量展示给我
    （"有多少人用了这套系统"这种元信息也是泄漏）。
    """
    init_db()
    scope, owner = _owner_where()
    task_scope, _ = _owner_where()
    with _connect() as conn:
        s = conn.execute(
            f"SELECT COUNT(*) FROM sessions WHERE {scope}", (owner,)).fetchone()[0]
        t = conn.execute(
            f"SELECT COUNT(*) FROM tasks WHERE {scope}", (owner,)).fetchone()[0]
        st_ = conn.execute(
            "SELECT COUNT(*) FROM steps WHERE task_id IN "
            f"(SELECT id FROM tasks WHERE {task_scope})", (owner,)).fetchone()[0]
        msg = conn.execute(
            f"SELECT COUNT(*) FROM messages WHERE {scope}", (owner,)).fetchone()[0]
        ev = conn.execute(
            f"SELECT COUNT(*) FROM task_events WHERE {scope}", (owner,)).fetchone()[0]
    return {"sessions": s, "tasks": t, "steps": st_,
            "messages": msg, "events": ev}


# ==================== V3：任务状态机 / 消息 / 事件 ====================
#
# 分层（需求第五.1）：Conversation(sessions) → Task(tasks) → Message/Event。
# ⚠️ 本段所有函数**只读写 SQLite**，绝不触碰 ``st.session_state``：
# 后台工作线程在另一条线程里调用它们，Streamlit 的 session_state 跨线程访问
# 是官方明确禁止的（会静默串会话）。UI 线程通过本段函数**读**状态。
# ====================================================================

#: 任务状态机（需求第四.3）。
TASK_PENDING = "pending"        # 等待执行（已建行，未开跑）
TASK_RUNNING = "running"        # 正在执行
TASK_COMPLETED = "completed"    # 执行完成
TASK_FAILED = "failed"          # 执行失败
TASK_CANCELLED = "cancelled"    # 用户主动取消
TASK_INTERRUPTED = "interrupted"  # 应用重启/异常退出，**无法确定是否完成**（不自动重跑）

#: 消息角色（需求第五.3）。
ROLE_USER = "user"
ROLE_ASSISTANT = "assistant"
ROLE_PLAN = "plan"
ROLE_TOOL = "tool"
ROLE_SYSTEM = "system"


def create_task(session_id: str, user_input: str,
                *, attachments: list | None = None,
                status: str = TASK_PENDING) -> int:
    """创建任务行（**先落库再执行**，这样"提交过就有痕"）。

    与 :func:`save_task` 的区别：这里只写"开始"这一事实（问题 + 附件元信息 +
    status），结果列留空，等 :func:`finish_task` 回填。
    阶段 4：归属由服务端盖章；会话存在但不属于本归属时抛 ``PermissionError``
    （拒绝把任务挂到别人的会话下）。
    """
    init_db()
    with _connect() as conn:
        _ensure_writable(conn, "sessions", "id", session_id, "会话")
        cur = conn.execute(
            """INSERT INTO tasks
               (session_id, user_input, status, attachments_json,
                created_at, started_at, updated_at, owner_id)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            (session_id, user_input, status, _dumps(attachments),
             _now(), _now(), _now(), _write_owner()),
        )
        return int(cur.lastrowid)


def set_task_status(task_id: int, status: str, *,
                    error: str | None = None) -> None:
    """更新任务状态（**唯一的状态写入口**，保证"状态来源唯一"）。

    阶段 4：任务不存在（刚被删）静默返回；任务属于别人则抛 ``PermissionError``
    —— 后者是"拿着别人的 id 来写"，不能当作没发生。
    """
    init_db()
    scope, owner = _owner_where()
    with _connect() as conn:
        if not _ensure_writable(conn, "tasks", "id", task_id, "任务"):
            return
        conn.execute(
            f"UPDATE tasks SET status = ?, error = COALESCE(?, error), "
            f"updated_at = ? WHERE id = ? AND {scope}",
            (status, error, _now(), task_id, owner),
        )


def save_failed_progress(task_id: int, *, steps: list | None = None,
                         raw: str | None = None) -> None:
    """把**失败任务已经跑完的部分成果**落库（V3 阶段四 · #323）。

    为什么需要它（真实缺口，不是设计冗余）
    ------------------------------------
    改造前失败路径只写 ``status`` 与 ``error``：``steps`` 表**一行不写**、
    已经流出来的正文也只躺在 ``task_events`` 里。后果是任务书 §六.4 要求的
    「**是否已经完成部分工作 · 是否保留中间结果**」**根本无从回答** ——
    界面拿到一条失败任务，看到的只有一句错误原因，前面跑成的几步全部消失。
    （实测生产库：失败/中断任务 ``steps`` 计数恒为 0。）

    语义边界（**不越界**）
    -------------------
    - 只写 ``steps`` 与 ``raw`` 两列，**不动** ``status`` —— 状态仍由
      :func:`set_task_status` 单独设置，保持"状态来源唯一"。
    - ``steps`` 非 ``None`` 时才替换该任务的轨迹（同 :func:`finish_task` 口径：
      先删后插，避免重复调用叠加出行）。
    - ``raw`` 非空时才写；空串不覆盖（避免把空快照当成果写进去）。
    - 全程只做 UPDATE/INSERT，**不删任何任务行**（铁律：不误删已生成内容）。
    - 阶段 4：任务不存在（刚被删）静默返回；不属于本归属则抛 ``PermissionError``。
    """
    init_db()
    scope, owner = _owner_where()
    with _connect() as conn:
        if not _ensure_writable(conn, "tasks", "id", task_id, "任务"):
            return
        if raw:
            conn.execute(
                f"UPDATE tasks SET raw = COALESCE(?, raw), updated_at = ? "
                f"WHERE id = ? AND {scope}",
                (raw, _now(), task_id, owner),
            )
        if steps is not None:
            conn.execute("DELETE FROM steps WHERE task_id = ?", (task_id,))
            if steps:
                _insert_steps(conn, task_id, steps)
            conn.execute(f"UPDATE tasks SET updated_at = ? WHERE id = ? AND {scope}",
                         (_now(), task_id, owner))


def touch_task(task_id: int, progress: dict | None = None) -> None:
    """心跳：刷新 ``updated_at``（用于判断"运行中的任务是否还活着"）。

    progress 不为 None 时同时更新进度快照（阶段 + 已完成步数）。

    阶段 4：任务不存在（刚被删）静默返回；不属于本归属则抛 ``PermissionError``。
    """
    init_db()
    scope, owner = _owner_where()
    with _connect() as conn:
        if not _ensure_writable(conn, "tasks", "id", task_id, "任务"):
            return
        if progress is None:
            conn.execute(f"UPDATE tasks SET updated_at = ? WHERE id = ? AND {scope}",
                         (_now(), task_id, owner))
        else:
            conn.execute(
                f"UPDATE tasks SET updated_at = ?, progress_json = ? "
                f"WHERE id = ? AND {scope}",
                (_now(), _dumps(progress), task_id, owner),
            )


def finish_task(task_id: int, *, channel: str | None = None,
                raw: str | None = None, sections: dict | None = None,
                evidence: list | None = None, guard_report: dict | None = None,
                credibility: dict | None = None, protocol: dict | None = None,
                retrieval: dict | None = None, charts: list | None = None,
                reports: list | None = None,
                plan: list | None = None, steps: list | None = None) -> None:
    """任务收尾：回填结果并把状态置 ``completed``。

    ⚠️ **只更新显式传入的字段**（未传的保持原值，用 ``COALESCE`` 实现）。
    这一点是本函数的正确性关键：收尾分两步调用 ——
        ① ``save_guard()`` 回填审查类结果（依据/Guard/可信度/预审/统计图）；
        ② ``finish()`` 回填六段正文与规划。
    若这里对每列都写 ``= ?``，第 ② 步会把第 ① 步刚写的审查结果**清成 NULL**
    （实测踩到：任务完成后依据与可信度整块消失）。
    ``COALESCE(?, 列名)`` 的语义是"给了新值就用新值，没给就保留原值"。

    ``charts`` 为 F 块的统计图**规格**列表（真实数字，非 SVG），可为 None。
    ``reports`` 为 F 块报告导出的**产物清单**（文件名 / 格式 / 字节数），可为 None。

    ⚠️ 阶段 4：任务不存在（刚被删）静默返回；不属于本归属则抛 ``PermissionError``
    —— 收尾会把结果写进"六段正文"，是这个模块里**最不能写错行**的一条路径。
    """
    init_db()
    scope, owner = _owner_where()
    with _connect() as conn:
        if not _ensure_writable(conn, "tasks", "id", task_id, "任务"):
            return
        conn.execute(
            f"""UPDATE tasks SET
                   channel        = COALESCE(?, channel),
                   raw            = COALESCE(?, raw),
                   sections_json  = COALESCE(?, sections_json),
                   evidence_json  = COALESCE(?, evidence_json),
                   guard_json     = COALESCE(?, guard_json),
                   credibility_json = COALESCE(?, credibility_json),
                   protocol_json  = COALESCE(?, protocol_json),
                   retrieval_json = COALESCE(?, retrieval_json),
                   charts_json    = COALESCE(?, charts_json),
                   reports_json   = COALESCE(?, reports_json),
                   plan_json      = COALESCE(?, plan_json),
                   status = ?, finished_at = ?, updated_at = ?
               WHERE id = ? AND {scope}""",
            (channel, raw, _dumps(sections), _dumps(evidence),
             _dumps(guard_report), _dumps(credibility), _dumps(protocol),
             _dumps(retrieval), _dumps(charts), _dumps(reports), _dumps(plan),
             TASK_COMPLETED, _now(), _now(),
             task_id, owner),
        )
        if steps is not None:
            conn.execute("DELETE FROM steps WHERE task_id = ?", (task_id,))
            if steps:
                _insert_steps(conn, task_id, steps)


def get_task_status(task_id: int) -> dict | None:
    """查任务状态摘要（供 UI 轮询；**不返回大字段**，避免每轮读回六段全文）。

    阶段 4：不属于本归属的任务与不存在的任务同一种结果（``None``）——
    任务 id 是自增整数，不校验归属的话它就是一个"猜别人的 id"的探测面。
    """
    init_db()
    scope, owner = _owner_where("tasks")
    with _connect() as conn:
        row = conn.execute(
            f"""SELECT id, session_id, user_input, status, error, channel,
                      created_at, started_at, finished_at, updated_at,
                      progress_json,
                      (SELECT COUNT(*) FROM steps st WHERE st.task_id = tasks.id)
                          AS step_count
               FROM tasks WHERE id = ? AND {scope}""",
            (task_id, owner),
        ).fetchone()
    if row is None:
        return None
    task = dict(row)
    task["progress"] = _loads(task.pop("progress_json", None)) or {}
    # 旧库的任务行没有 status（V3 之前只在成功路径写入）→ 归一为已完成，
    # 否则历史列表会把所有旧记录显示成"未知/未完成"。
    if not task.get("status"):
        task["status"] = TASK_COMPLETED
    return task


def list_active_tasks(session_id: str | None = None) -> list[dict]:
    """列出**本归属**仍在执行中的任务（供启动恢复与侧栏提示）。

    阶段 4：启动恢复若把别人的 running 任务列出来，界面会显示"某个我正在跑的任务"
    却点不开、也停不掉（因为读取被归属挡住）—— 故过滤必须在服务端做。
    """
    init_db()
    scope, owner = _owner_where()
    with _connect() as conn:
        sql = ("SELECT id, session_id, user_input, status, created_at, updated_at "
               f"FROM tasks WHERE status IN (?, ?) AND {scope}")
        # ⚠️ 参数顺序必须与 SQL 里 ``?`` 的出现顺序一致：归属片段在
        # ``status IN (?, ?)`` **之后**、可选的 ``session_id`` **之前**。
        # （这里是动态拼 SQL，最容易错的一处；写成"最后 append owner"会让
        # owner 与 session_id 互串 —— 实测直接顶红 4 条既有套件。）
        args: list = [TASK_RUNNING, TASK_PENDING, owner]
        if session_id:
            sql += " AND session_id = ?"
            args.append(session_id)
        sql += " ORDER BY id DESC"
        rows = conn.execute(sql, args).fetchall()
    return [dict(r) for r in rows]


def append_message(session_id: str, role: str, content: str, *,
                   task_id: int | None = None,
                   meta: dict | None = None) -> int:
    """追加一条消息（role 区分 user/assistant/plan/tool/system）。

    阶段 4：归属由服务端盖章。会话行**存在但不属于本归属**时抛
    ``PermissionError``（不允许往别人的会话里插消息）；会话行不存在时保持原行为
    （``messages`` 表没有外键约束，历史调用点依赖这一点）。
    """
    init_db()
    with _connect() as conn:
        _ensure_writable(conn, "sessions", "id", session_id, "会话")
        cur = conn.execute(
            """INSERT INTO messages (session_id, task_id, role, content,
                                     meta_json, created_at, owner_id)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (session_id, task_id, role, content, _dumps(meta), _now(),
             _write_owner()),
        )
        return int(cur.lastrowid)


def list_messages(session_id: str, limit: int = 500) -> list[dict]:
    """列出会话内消息（正序，供页面重建对话）。

    阶段 4：只列**本归属**的消息 —— 会话 id 会进 URL，不按归属过滤等于
    "知道 sid 就能读到别人的整段对话"。
    """
    init_db()
    scope, owner = _owner_where()
    with _connect() as conn:
        rows = conn.execute(
            f"""SELECT id, session_id, task_id, role, content, meta_json, created_at
               FROM messages WHERE session_id = ? AND {scope} ORDER BY id LIMIT ?""",
            (session_id, owner, limit),
        ).fetchall()
    out = []
    for r in rows:
        m = dict(r)
        m["meta"] = _loads(m.pop("meta_json", None)) or {}
        out.append(m)
    return out


def append_event(task_id: int, kind: str, payload: dict | None = None) -> int:
    """追加一条任务事件（阶段切换 / 步骤完成 / 正文快照 / 失败原因）。

    ⚠️ 调用方（``task_manager``）负责**节流**：正文类事件不逐字符写。
    seq 由本函数自动取当前最大值 +1，保证同一任务内单调递增。
    阶段 4：归属由服务端盖章；任务行存在但不属于本归属时抛 ``PermissionError``
    （事件里带的是正文快照，写错行的后果与 :func:`finish_task` 同级）。
    """
    init_db()
    scope, owner = _owner_where()
    with _connect() as conn:
        _ensure_writable(conn, "tasks", "id", task_id, "任务")
        row = conn.execute(
            f"SELECT COALESCE(MAX(seq), 0) AS s FROM task_events "
            f"WHERE task_id = ? AND {scope}",
            (task_id, owner),
        ).fetchone()
        seq = int(row["s"]) + 1
        cur = conn.execute(
            """INSERT INTO task_events (task_id, seq, kind, payload_json,
                                        created_at, owner_id)
               VALUES (?, ?, ?, ?, ?, ?)""",
            (task_id, seq, kind, _dumps(payload), _now_iso(), _write_owner()),
        )
        return int(cur.lastrowid)


def list_events(task_id: int, kinds: tuple[str, ...] | None = None) -> list[dict]:
    """列出任务事件（正序）。可按 kind 过滤（如只要 ``phase``/``step``）。

    阶段 4：只列**本归属**的事件（正文快照按增量折叠，读错一行就等于读到
    别人的正文片段）。
    """
    init_db()
    scope, owner = _owner_where()
    with _connect() as conn:
        if kinds:
            marks = ",".join("?" * len(kinds))
            rows = conn.execute(
                f"""SELECT seq, kind, payload_json, created_at FROM task_events
                    WHERE task_id = ? AND {scope} AND kind IN ({marks}) ORDER BY seq""",
                (task_id, owner, *kinds),
            ).fetchall()
        else:
            rows = conn.execute(
                f"""SELECT seq, kind, payload_json, created_at FROM task_events
                   WHERE task_id = ? AND {scope} ORDER BY seq""",
                (task_id, owner),
            ).fetchall()
    out = []
    for r in rows:
        e = dict(r)
        e["payload"] = _loads(e.pop("payload_json", None)) or {}
        out.append(e)
    return out


def fold_body_events(events) -> str:
    """把一串 ``body`` 事件**折叠**成当前完整正文（**纯函数**，不查库）。

    为什么需要它（2026-11-26 最终阶段优化）
    --------------------------------------
    改造前 ``body`` 事件每次都带**全量正文**（``{"text": 至今全文}``），
    所以"取最后一条"就等于"取全文"。但那样写库成本是 O(n²)
    （写库次数 × 正文长度），导致无法把节流间隔压下来 —— 用户观感就是
    "一段一段冒"。改造后事件改带**增量**（``{"delta": 新增片段}``），
    于是"最后一条"只剩最后一个片段，**必须按序拼接**才能还原全文。

    三种载荷（同一函数兼容新旧，**无需数据迁移**）
    ----------------------------------------------
      · ``{"delta": X}``              追加 X（当前格式）
      · ``{"delta": X, "reset": True}`` **作废重来**：先清空再放 X
        （``on_replace`` 用：流式失败兜底重取全文后整体替换）
      · ``{"text": Y}``               整体覆盖为 Y（改造前的历史数据）

    ⚠️ **单一来源**：读侧有三处消费者（本模块 ``latest_body_snapshot``、
    ``task_worker`` 的部分成果保留、``failure`` 的已流出字数），
    一律调本函数。若各处自己写一套拼接口径，迟早会漂移成一个格式对、
    一个格式错 —— 那样表现为"界面正文正常但失败面板说 0 字"这类
    只在异常路径暴露的隐性缺陷。
    """
    buf: list[str] = []
    for ev in events or []:
        if not isinstance(ev, dict):
            continue
        # 容许两种入参形态：``list_events`` 的 ``payload``（已反序列化 dict），
        # 或裸 ``payload_json``（字符串）。
        data = ev.get("payload")
        if not isinstance(data, dict):
            raw = ev.get("payload_json")
            data = _loads(raw) if isinstance(raw, str) else None
        if not isinstance(data, dict):
            continue
        delta = data.get("delta")
        if isinstance(delta, str):
            if data.get("reset"):
                buf = [delta]
            else:
                buf.append(delta)
        elif isinstance(data.get("text"), str):
            # 旧格式（全量快照）：直接以它为新起点，忽略此前累积。
            buf = [data["text"]]
        elif data.get("reset"):
            buf = []
    return "".join(buf)


def latest_body_snapshot(task_id: int) -> str:
    """取该任务**当前完整正文**（供刷新后恢复"当时流到哪了"）。

    ⚠️ 不能只读最后一条：``body`` 事件自 2026-11-26 起是**增量**格式
    （见 :func:`fold_body_events`），必须按 ``seq`` 升序折叠全部事件。
    ``idx_events_task ON task_events(task_id, seq)`` 正好支撑这个顺序扫描，
    单个任务的事件数在几十条量级（0.2s 节流），开销可忽略。
    阶段 4：只折叠**本归属**的事件（与 :func:`list_events` 同一口径）。
    """
    init_db()
    scope, owner = _owner_where()
    with _connect() as conn:
        rows = conn.execute(
            f"""SELECT payload_json FROM task_events
               WHERE task_id = ? AND {scope} AND kind = 'body' ORDER BY seq""",
            (task_id, owner),
        ).fetchall()
    return fold_body_events([{"payload_json": r["payload_json"]} for r in rows])


def session_ids_with_tasks() -> list[str]:
    """**本归属**有任务记录的会话 id（倒序，供侧栏历史列表与多会话测试）。

    阶段 4：不按归属过滤的话，这个方法等于"列出所有人用过的会话 id"
    （历史记录页的候选集正是它）。
    """
    init_db()
    scope, owner = _owner_where()
    with _connect() as conn:
        rows = conn.execute(
            f"SELECT DISTINCT session_id FROM tasks WHERE {scope} "
            f"ORDER BY id DESC", (owner,)).fetchall()
    return [r["session_id"] for r in rows]
