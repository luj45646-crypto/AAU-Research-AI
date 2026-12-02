"""页面导航与共享会话状态（四个一级页面的公共外壳）。

为什么用 ``st.navigation`` 而不是"隐藏/折叠"
--------------------------------------------
要求是"四个独立工作空间真正形成"，而"把四块内容塞进一个页面再按按钮折叠"
只是视觉障眼法：DOM 里四块内容始终都在，只是显示与否。本项目改了**真多页**：

    st.navigation([...], position="hidden") → 每个 Page 是**独立执行**的脚本

实测（Streamlit 1.67.0 + AppTest）：切到 B 页后，A 页的 markdown/title 在
界面树里**完全不存在**（``A 页内容是否残留: False``）。这才叫独立页面。

``position="hidden"`` 的原因：原生导航条无法满足本项目的左导航视觉规范
（品牌头 + 图标 + 选中态）。隐藏后用自己渲染的按钮调 ``st.switch_page(page)``
—— 注意传的是 **Page 对象**（传路径字符串在自定义 url_path 下匹配不到）。
已实测该组合可正常切页。

为什么页面函数放 ``views/`` 而不是 ``pages/``
--------------------------------------------
``pages/`` 是 Streamlit 的**隐式多页约定**：目录里每个脚本都会自动成为
一个页面，并在侧栏自动生成导航，无法自定义标题与选中态。
本项目要完全掌控导航外观，故用 ``st.Page(callable)`` 显式注册，
``views/`` 只是普通包名（不会被 Streamlit 自动识别）。
"""
from __future__ import annotations

import re
import secrets
import threading
from html import escape

import streamlit as st

import config
import store
import task_manager
from onboarding import render_welcome
from ui_theme import inject_css, render_brand_header, render_semantic_title

#: 四个一级页面：(标题, 图标, 模块路径, url_path)。
#: 顺序即导航顺序 —— 「科研助手」是主入口，故排第一且为默认页。
#: ⚠️ ``icon`` 必须传 **Streamlit 认可的 emoji**（``st.Page`` 会校验；
#: 符号字符如 "◆" 会被拒："is not a valid emoji"）。侧栏按钮上另用
#: 纯文本符号做更克制的视觉，两者互不冲突。
NAV_ITEMS: tuple[tuple[str, str, str, str], ...] = (
    ("科研助手", "🔎", "views.assistant", "assistant"),
    ("知识库", "📚", "views.knowledge", "knowledge"),
    ("历史记录", "🕘", "views.history", "history"),
    ("系统设置", "⚙️", "views.settings", "settings"),
)

#: 侧栏导航项的**正式图标**（Material Symbols Rounded，Streamlit 原生 ``icon=``）。
#:
#: ⚠️ 2026-11-26 最终一轮 UI 定稿（任务书 §三）：「统一图标库，线宽与尺寸一致，
#:    点击热区清晰；**避免使用 Emoji 充当正式功能图标**」。改造前侧栏用
#:    ``◆ ▤ ◷ ⚙`` 四个**杂号字符**做图标——它们来自不同 Unicode 区块，字重、
#:    基线、可点击范围各不一致（``◆`` 是实心几何、``▤`` 是方块、``◷`` 是时钟），
#:    既不成体系，也不像图标。
#:    ⇒ 改用 Material Symbols（Streamlit 原生支持且**自托管**，离线可用，
#:      不引入外部字体请求）：全站统一线性风格、统一字重。
#:
#: ⚠️ 与 :data:`NAV_ITEMS` 的 emoji 字段**不是一回事**：那个字段喂 ``st.Page``，
#:    而 ``st.Page`` 只接受 emoji（传符号会抛 "is not a valid emoji"）；
#:    它不出现在侧栏视觉里（``st.navigation(position="hidden")`` 藏掉了原生导航）。
NAV_ICON: dict[str, str] = {
    "assistant": ":material/chat_bubble:",
    "knowledge": ":material/menu_book:",
    "history": ":material/history:",
    "settings": ":material/settings:",
}

#: V3 阶段二：启动恢复是否已在本**进程**内执行过（见 :func:`bootstrap_session`）。
#: 用模块级标记而非 ``session_state``：后者随浏览器刷新重建，起不到"每进程一次"。
_RECOVERED = False

#: 2026-11-29 首屏提速：重模块是否已在后台预热（每进程一次）。
_WARM_STARTED = False
_WARM_LOCK = threading.Lock()

#: 需要"用到时再导入、但启动后台预热"的重模块（全部只在**跑任务**时才真正需要）。
_WARM_MODULES: tuple[str, ...] = ("agent_core", "tools", "app.llm", "app.kb")


def warm_heavy_modules() -> None:
    """在**后台线程**里预热重模块，让首屏不替它们买单。

    为什么（2026-11-29 实测，数据驱动）
    ---------------------------------
    ``import openai`` ≈ 2.4 s（``openai.types`` 2.2 s）、``tools``→openpyxl/pandas
    ≈ 1.8 s —— 原先全挂在"导入 app.py"这条链上，于是**打开首页要等约 6–7 秒**
    （真实浏览器实测：全新标签打开 ``/assistant``，导航→首屏可见 6857 ms）。

    这些模块**首屏一个都用不到**（不发请求、不解析附件、不做统计算法），
    只在"用户真的点了发送"那一刻才需要。故：

      · 导入时刻推迟到真正使用（见 ``app/llm._sdk`` / ``app/kb._embedding_client``
        / ``tools.inspect_excel`` / ``agent_core`` 的 ``tools`` 导入点）；
      · 再用**本函数起一个 daemon 线程**把这几秒提前在后台吃掉。

    为什么后台预热是必需的、而不是"延迟导入就够了"
    ----------------------------------------------
    好处不能只是把成本**搬家**给用户：纯粹延迟导入会把 ≈ 3–4 s 从"打开首页"
    搬到"点击发送之后"（那正是用户盯着转圈的 3–4 秒）。后台预热让它发生在
    用户**读标题、输问题**的那几秒里 —— 实测预热在服务起来后 ≈ 3 s 内完成，
    远早于任何人的第一次提问。

    幂等且无副作用：模块级锁 + 标记保证每进程只起一个线程；线程内只做
    ``importlib.import_module``，不碰 ``st.*``（配置读取本身有 try/except 兜底）。
    """
    global _WARM_STARTED
    with _WARM_LOCK:
        if _WARM_STARTED:
            return
        _WARM_STARTED = True

    def _work() -> None:
        import importlib
        for name in _WARM_MODULES:
            try:
                importlib.import_module(name)
            except Exception:  # noqa: BLE001 - 预热失败不该影响任何功能
                continue

    threading.Thread(target=_work, name="ahau-prewarm", daemon=True).start()

#: URL 中承载会话 id 的参数名（V3 阶段三）。形如 ``?sid=1a2b3c4d5e6f``。
#: 用它把"会话"从浏览器内存提到**地址栏**：刷新、分享、切页都能精确定位回同一会话。
SESSION_QUERY_KEY = "sid"

#: 侧栏历史列表的会话来源（2026-11-25 UI 重构）。
#: 存**本访客本次访问期间用过**的 session id 列表（最新在后）。
#:
#: ⚠️ 隔离红线：这份列表**只装本访客自己创建/进入过的会话**，
#: 因此侧栏历史列表天然不含别的访客的会话（公网单实例下不互见）。
#: 绝不在此填入 ``store.list_sessions()`` 的全量结果。
#:
#: ⚠️ 局限（如实标注）：它在 ``session_state`` 里，浏览器刷新/重连后会丢失，
#: 那时列表退化为"只有当前 ``?sid=`` 一个会话"。要跨刷新保留多会话，
#: 需引入访客级持久化（cookie/浏览器存储），超出本次 UI 重构范围。
MY_SESSIONS_KEY = "_my_sessions"

#: 侧栏会话标题的**截断长度**（改造需求 §具体要求 2：「截断到约 **16 个字符**」）。
SESSION_TITLE_MAX = 16

#: 清洗 **``#16 · `` 这类编号前缀**（需求给定口径 ``^\s*#\d+\s*[·.\-:：]\s*``）。
#:
#: ⚠️ 侧栏是"一个对话一行"，行内不该再有任务序号 —— ``#16`` 只属于**主区域**
#: 的任务序号。历史数据里之所以带它，是因为改造前侧栏把"任务行"的 label
#: （``#{tid} · {首句}``）也当会话标题用过（见 :func:`_render_session_item` 旧注释）。
TITLE_PREFIX_RE = re.compile(r"^\s*#\d+\s*[·.\-:：]\s*")

#: 会话还没有可用标题时的**占位**（需求 §验收 4「标题为空时显示**新对话**」）。
SESSION_TITLE_PLACEHOLDER = "新对话"

#: 改造前的默认会话标题（``ensure_session_for_turn`` 一律写死的那一个）。
#: 展示层把它**当占位处理**，老数据才能回退到"首句提问"。
_LEGACY_DEFAULT_TITLE = "新会话"


def clean_session_title(raw: object) -> str:
    """把一段文本清洗成侧栏可用的会话标题（**全站单一来源**）。

    规则（改造需求 §具体要求 2）：
      ① 折行压成空格、去首尾空白；
      ② 去掉 ``#16 ·`` / ``#16-`` / ``#16:`` 这类**编号前缀**；
      ③ 截断到 :data:`SESSION_TITLE_MAX` 个字符，超出补「…」。

    ⚠️ 为什么必须独立成一个函数：**写库时**（首轮提问命名）与**展示时**
    （老数据兜底）必须是同一口径。两处各写一份清洗规则早晚漂移，届时侧栏会
    出现"新建的会话干净、老会话带 ``#16 ·``"的同屏两种写法 —— 与「模型名统一
    走 :func:`ui_render.display_model_name`」是同一条教训（铁律 60 家族）。
    """
    text = str(raw if raw is not None else "").strip().replace("\n", " ").strip()
    text = TITLE_PREFIX_RE.sub("", text).strip()
    if len(text) > SESSION_TITLE_MAX:
        text = text[:SESSION_TITLE_MAX] + "…"
    return text


def _title_is_placeholder(title: str) -> bool:
    """标题是否为"**还没命名过**"的占位（空 / 新对话 / 历史默认「新会话」）。

    只有占位标题才允许被"首轮提问"顶替；用户手动重命名过的是**他的意思表示**，
    不能被自动命名覆盖（需求 §具体要求 2「用户后续提问不得覆盖标题」）。
    """
    return not title or title in (SESSION_TITLE_PLACEHOLDER, _LEGACY_DEFAULT_TITLE)


def _remember_session(session_id: str) -> None:
    """把会话记进"本访客用过的会话"列表（去重，最新在后）。"""
    if not session_id:
        return
    lst = st.session_state.setdefault(MY_SESSIONS_KEY, [])
    if session_id in lst:
        lst.remove(session_id)
    lst.append(session_id)


def nav_query_params() -> dict:
    """切页时要带上的 URL 参数（当前实现只带会话 id）。

    ⚠️ **必须显式传**：``st.switch_page`` 的默认行为是
    **清空所有非 embed 的 URL 参数**（实测确认：不传 ``query_params`` 时
    切页后 ``?sid=`` 直接消失 → 会话在切页瞬间丢失）。所以每个
    ``st.switch_page`` 调用点都要带上本函数的返回值。

    会话 id 不存在时返回空 dict（不往 URL 写 ``sid=None``）。
    """
    sid = st.session_state.get("session_id")
    return {SESSION_QUERY_KEY: sid} if sid else {}


def switch_session(session_id: str, *, new_title: str | None = None) -> None:
    """把当前会话切到 ``session_id``（必要时新建），并同步到 URL。

    三件事必须一起做，否则会出现"界面换了会话、地址栏还是旧会话"的错位：
      ① 更新 ``session_state.session_id``；
      ② 重写 URL 的 ``?sid=``；
      ③ 清掉两个"归属 id"标记（附件暂存与多轮上下文），
         它们的隔离判据是"owner != session_id" —— 主动清空更直观，
         也避免用户切回来时看到上一会话的残留附件。

    ``new_title`` 不为空时表示这次是**新建**会话（用该标题建）。
    """
    if new_title is not None:
        session_id = store.new_session(new_title)
    st.session_state.session_id = session_id
    st.query_params[SESSION_QUERY_KEY] = session_id
    st.session_state["replay"] = None
    st.session_state["agent_files"] = {}
    st.session_state["_attach_owner"] = session_id
    st.session_state["chat_context"] = []
    st.session_state["_chat_ctx_owner"] = session_id
    # 侧栏历史列表：把本次切到的会话记进"本访客用过的会话"（隔离候选集）。
    _remember_session(session_id)


def _resolve_session_from_url() -> str:
    """按 URL 的 ``?sid=`` 定位会话；**无参数时不再建会话，返回空串**。

    这是 V3 阶段三"每访客独立会话"的落点（用户 2026-11-24 拍板）：

      · URL 带 ``sid`` 且该会话**确实存在** → 用它（刷新/分享/切页的恢复路径）；
      · URL 带 ``sid`` 但会话已被删（如"清空本会话"后拿旧地址刷新）
        → **返回空串**，由 :func:`ensure_session_for_turn` 在真正需要时新建；
      · URL 无 ``sid``（首次打开）→ **返回空串，不写库**（见下方 C-7 修复）。

    ⚠️ 与改造前的关键差异：旧实现 ``ensure_session()`` 取的是"**最近一个**会话"，
    共享链接下第二个访客一进来就落在第一个访客的会话里（互见提问）。现在
    每个访客有自己的会话，**天然互不污染**（需求第五.2）。

    2026-11-27 审计 C-7 修复（F-4「空会话噪声」）
    ------------------------------------------------
    改造前本函数在**无 `?sid=` 时立刻** ``store.new_session()`` —— 后果：
    **任何人打开首页都会在库里留下一条空会话**（审计实测 2 次访问 → `sessions`
    46→48）。交付后每位评委打开即留一条，侧栏历史列表被空会话填充。

    现在改为**延迟建会话**：本函数只做"能定位就定位，定位不到就返回空串"，
    **绝不写库**。真正的建会话收敛到 :func:`ensure_session_for_turn`，
    只在「用户真的提交了一个提问」时调用。

    ⚠️ 返回空串是**安全的**：实测 ``list_tasks("")`` / ``list_active_tasks("")``
    / ``latest_active("")`` / ``can_start("")`` / ``get_session("")``
    / ``delete_session("")`` 全部返回空值且不抛异常 —— 空会话状态下页面照常
    渲染欢迎态（``history`` 为 ``[]`` → ``MODE_WELCOME``）。
    """
    sid = st.query_params.get(SESSION_QUERY_KEY)
    if sid and store.get_session(sid):
        return sid
    return ""


def ensure_session_for_turn(prompt: str | None = None) -> str:
    """确保有一个可写任务的会话；**没有就在此刻新建**（首个提问时调用）。

    这是 C-7 修复的"另一半"：把建会话从「打开页面」推迟到「提交提问」。

    三种情形：
      · 已有有效 ``session_id``（首页已在某会话、或从历史打开）→ 原样返回；
      · ``session_id`` 为**空**（本次访问还没提过问题）→ 新建并写入
        ``session_state`` + URL ``?sid=``，同时登记进"本访客用过的会话"；
      · URL 上的 ``sid`` 指向已删会话 → 同样新建（不报错、不落到别人会话）。

    ``prompt``（第 62 轮新增，可选）：**首次提问的原文**。用它给会话命名，侧栏
    条目就是用户自己那句话 —— 替代改造前"一屏都是『新会话』、只能靠条目上的
    ``（1）``/副标题区分"的形态（那是 2026-11-27 第 51 轮**如实记录的遗留缺口**，
    原文见 ``docs/首页与执行状态交互优化-交付说明.md`` §验收第 8 条「彻底解决需改
    『建会话时用首句生成标题』的逻辑」—— 本轮即该条的落点）。

    ⚠️ **标题只写一次**：本函数只在"新建"或"会话还是占位标题**且尚无任务**"时写入，
    从第二句起一律不动（需求 §具体要求 2「用户后续提问不得覆盖标题」）；用户手动
    重命名过的会话永远不会被这里改掉（占位判定见 :func:`_title_is_placeholder`）。

    ⚠️ **为什么建 sid 仍留在这里、而不是只由「新建对话」触发**（需求 §具体要求 2
    的原文是"只有点击『新建对话』时才生成新的 sid"）：那会与 C-7 修复正面冲突 ——
    ``_resolve_session_from_url`` 之所以**绝不写库**，正是因为"打开首页就留一条空
    会话"是审计过的缺陷（实测 2 次访问 sessions 46→48）。若改成"只在点新建时建"，
    则"打开页面即需要会话"或"点新建即建"，空会话噪声会回来。故按**需求意图**落地：
    继续提问**沿用当前 sid**（不新增侧栏条目）、「新建对话」显式新建、**当前会话为空
    时不重复建**（见 :func:`_render_new_chat`）。

    ⚠️ **必须在建任务之前调用**：``tasks.session_id`` 是
    ``REFERENCES sessions(id)``，空 session_id 建任务会违反外键。

    ⚠️ 本函数**只**做建会话，不碰附件/上下文归属标记 —— 那些由
    :func:`switch_session` 负责。首次提问时 owner 标记本就为空，无需重置。
    """
    sid = st.session_state.get("session_id")
    if sid and store.get_session(sid):
        _name_session_once(sid, prompt)
        return sid
    sid = store.new_session(clean_session_title(prompt) or SESSION_TITLE_PLACEHOLDER)
    st.session_state.session_id = sid
    st.query_params[SESSION_QUERY_KEY] = sid
    _remember_session(sid)
    return sid


def _name_session_once(sid: str, prompt: str | None) -> None:
    """首轮提问时给**还是占位标题**的会话补上标题；此后不再改。

    需求 §具体要求 2 的两条约束同时落在这里：
      · 「标题在**首次提问时**写入并持久化」→ 只在会话**还没有任何任务**时写；
        从第二轮起 ``list_tasks`` 非空，直接跳过（不重算、不覆盖）。
      · 「不要每次渲染都重算」→ 这是**写库**路径，不是渲染路径；渲染只读 title
        （展示侧的回退只服务于"老数据"，见 :func:`_session_display_title`）。

    ⚠️ 判定用"会话内是否已有任务"而不是"记一个已命名标记"：前者是**库里既有事实**，
    不新增字段、也不怕 ``session_state`` 刷新丢失（铁律 60 家族：别自造状态）。
    ⚠️ 只认**占位标题**，用户改过的名字不动。
    """
    want = clean_session_title(prompt)
    if not want:
        return
    sess = store.get_session(sid) or {}
    if not _title_is_placeholder(clean_session_title(sess.get("title"))):
        return
    if store.list_tasks(sid, limit=1):
        return
    store.rename_session(sid, want)


def _load(module_path: str):
    """按点分路径取模块的 ``render`` 函数（延迟导入，避免循环依赖）。"""
    import importlib

    return importlib.import_module(module_path).render


def _root_redirect() -> None:
    """根路径（``/``）的**重定向桩**：把访问者送到「科研助手」页。

    为什么需要这样一个桩（这是实测踩出来的坑，不是设计偏好）
    --------------------------------------------------------
    Streamlit 的默认页**恒被服务在根 URL** 上：

        ``st.Page.url_path``  →  ``return "" if self._default else self._url_path``
        （streamlit/navigation/page.py）

    即：只要某页是默认页，它**自己声明的 ``url_path`` 就会被强行抹成 ``""``**。
    而 ``st.navigation`` 又必然把**首个非外链页**设为默认页
    （streamlit/commands/navigation.py：``default_page = non_external_pages[0]``）。

    后果：若把「科研助手」直接标成默认页，它就不会注册 ``/assistant``，
    直接访问 ``http://<host>/assistant`` 会落到 Streamlit 的
    "Page not found" 浮层（实测确认：``/`` 与 ``/assistant`` 的正文完全相同）。

    解法：**默认页另用一个什么都不渲染的桩**，四个真实页面全部带显式
    ``url_path`` 正常注册。桩在根路径被访问时立刻 ``st.switch_page`` 到
    「科研助手」—— 实测（AppTest 探针）切换后目标页**真实渲染**
    （``_nav_current == "assistant"``，目标页标题出现、其它页内容不出现）。

    这样四个页面各自拥有稳定可分享的 URL，公网交付时评委直接粘任一链接都到得了。
    """
    pages = st.session_state.get("_nav_pages") or {}
    target = pages.get(NAV_ITEMS[0][3])
    if target is None:
        # 极端兜底：注册表尚未就绪时给出可读提示，而不是白屏。
        st.info("正在载入工作台…")
        return
    # 带上会话 id：否则从根路径跳科研助手时会把 ?sid= 丢掉（切页默认清空参数）。
    st.switch_page(target, query_params=nav_query_params())


#: 启动守卫是否已判定过（每进程一次，见 :func:`_startup_guard`）。
_STARTUP_DONE = False


def _startup_guard() -> None:
    """启动守卫（阶段 5 · 5-2）：不满足生产要求就在**碰数据之前**停下。

    为什么放在 ``bootstrap_session`` 的最前面：这是每个页面脚本的第一句，
    此时 ``store.init_db()`` / MCP 运行时 / 会话恢复都**还没发生**。等到
    某个页面自己去读写时才炸，用户看到的是"某个按钮不好使"，而真因是
    "这台机器的存储不该上生产"——把拒绝放在最前面，错误才不会被界面吃掉。

    ⚠️ 每进程只判定一次：体检要写删探针文件，每次 rerun 都做没必要；更重要的
    是**不满足的门槛不会因为刷新页面而变好**，反复判定只会掩盖"它拒绝过"。
    """
    global _STARTUP_DONE
    if _STARTUP_DONE:
        return
    _STARTUP_DONE = True
    try:
        import deploy
        findings = deploy.blockers()
    except Exception as exc:                                   # noqa: BLE001
        # 守卫自己坏了 ≠ 应用不能跑：硬约束仍然由 persistence 的工厂把关
        # （不满足时 get_state_store() 照样抛）。这里只如实提示，不静默。
        st.warning(f"启动自检未能完成（{type(exc).__name__}: {exc}）；"
                   "存储与配置的硬约束仍会在首次读写时生效。")
        return
    if not findings:
        return

    st.error("应用拒绝启动：当前环境不满足生产要求（数据安全优先于可用性）。")
    for item in findings:
        st.markdown(f"**{item['key']}**：{item['message']}")
        if item.get("action"):
            st.caption(f"建议：{item['action']}")
    with st.expander("诊断信息（不含任何凭据）"):
        try:
            st.code(deploy.diagnostics_text())
        except Exception as exc:                               # noqa: BLE001
            st.code(f"诊断生成失败：{type(exc).__name__}: {exc}")
    st.stop()


#: URL 中承载**数据作用域**的参数名（2026-12-02 公网部署）。
#:
#: 与 ``sid`` 的分工要分清：``sid`` 是**业务会话**（库里的一条会话记录），
#: ``ws`` 是**数据作用域**（磁盘上的一整套库 / 索引 / 上传件）。两者刻意分开：
#:   · 首页首次打开时 ``sid`` 是**空**的（C-7：不留空会话），但数据作用域必须
#:     **立刻**确定 —— 否则用户上传的第一份资料就落进了"全实例共享"的位置；
#:   · 用 ``ws`` 携带作用域 ⇒ **刷新页面仍落回同一套数据**（评委刷新不丢资料）；
#:     换个浏览器/换个 ``ws`` ⇒ **完全看不到别人的数据**。
SCOPE_QUERY_KEY = "ws"

#: 「数据仅在当前会话内有效」的界面说明（只写一处，避免多处措辞漂移）。
#: ⚠️ 纯文本，不带 Markdown 标记：它由 :func:`_render_session_data_notice` 直接
#:    拼进 HTML（``**加粗**`` 在 HTML 里不会生效，只会原样显示两颗星）。
#: ⚠️ 措辞必须与实现**逐字对得上**：会话目录在会话结束后是"不可访问"，
#:    真正的清空发生在实例重启（容器文件系统是临时的）。所以这里写
#:    "会话结束后不再可访问，实例重启即回收清空"，而不是含糊的"会话结束即回收" ——
#:    提示是知情说明，宁可说得保守也不能说得比实现更满。
SESSION_DATA_NOTICE = (
    "演示实例：资料与对话只保存在当前浏览器会话内，会话之间互不可见；"
    "会话结束后不再可访问，实例重启即回收清空。"
)

#: 合法的数据作用域键：8–32 位十六进制。
#:
#: ⚠️ 必须校验：``ws`` 来自 URL，会被拼进 ``<配置目录>/sessions/<ws>/``。
#:    不校验的话，``?ws=../../..`` 这类值可以直接把数据写到配置目录之外
#:    （路径穿越）。只放行十六进制就天然排除了分隔符与 ``..``。
_SCOPE_KEY_RE = re.compile(r"^[0-9a-f]{8,32}$")


def _mint_scope_key() -> str:
    """生成一个新的数据作用域键（12 位十六进制 —— 短到地址栏不碍眼，随机到不撞车）。"""
    return secrets.token_hex(6)


def setup_data_scope() -> str | None:
    """确定并应用**本浏览器会话的数据作用域**（幂等，每页每轮都调）。返回生效的键。

    三种情形：
      · **未启用隔离**（本地开发默认，``AHAU_SESSION_ISOLATION`` 未设）→
        清除作用域，所有路径与改造前**逐字相同**（这是整套改动能零风险落地的前提）；
      · URL 带 ``?ws=<键>``（刷新 / 分享 / 切页）→ 沿用该键 ⇒ 数据还在；
      · 首次打开（无 ``ws``）→ 现生成一个并写进 URL ⇒ 之后刷新可恢复。

    ⚠️ **必须在任何 ``store`` / ``app.kb`` 访问之前调用**：作用域决定
       ``config.db_file()`` / ``config.index_dir()`` 的落点，晚一步就写到别人的目录里。
    """
    if not config.session_isolation_enabled():
        config.set_data_scope(None)
        return None
    raw = (st.query_params.get(SCOPE_QUERY_KEY) or "").strip().lower()
    if _SCOPE_KEY_RE.match(raw):
        key = raw
    else:
        # ⚠️ URL 里还没有（或不是）合法键时，先看**本会话这一轮之前**是否已经铸过：
        #    首次打开会写一次 ``?ws=``，而"写 URL 参数"本身会再触发一轮 rerun；
        #    那一轮若又从 URL 读到空值就再铸一个键，就会凭空多出一个空会话目录
        #    （2026-12-02 实测：裸链接打开会产生 1 个无人访问的孤儿目录）。
        #    复用本会话已铸的键，保证"一次打开 = 一个键"。
        prev = str(st.session_state.get("_data_scope") or "").strip().lower()
        key = prev if _SCOPE_KEY_RE.match(prev) else _mint_scope_key()
    st.session_state["_data_scope"] = key
    if raw != key:
        # 只写一次（首次打开）：写进去之后刷新才回得到同一套数据。
        st.query_params[SCOPE_QUERY_KEY] = key
    config.set_data_scope(key)
    return key


def bootstrap_session() -> None:
    """初始化跨页面共享的会话状态（幂等）。

    ⚠️ 这份状态原来是 ``app.py`` 顶部的顶层语句；拆成多页后，**每个页面脚本
    都会单独执行**，所以必须抽成函数由每页显式调用——否则从导航直接进入
    「历史记录」页时，``st.session_state.session_id`` 还不存在，页面会崩。

    ⚠️ ``history`` 刻意**不与数据库同步**（初始恒为 ``[]``）：
    交付形态是**共享单实例的公网链接**，若把历史读进 ``history``，
    评委 A 就会在"本次对话"里看到评委 B 的提问。
    （侧栏历史列表是**另一条路径**：它只列出 ``?sid=`` 指向的**本访客**会话，
    见 :func:`_render_history_list`，与这里的 ``history`` 无关。）
    """
    # ⚠️ 数据作用域**必须最先**确定（2026-12-02 公网部署）：下面那次建表初始化
    #    以及本页后续所有读写，都按作用域选定的目录走。放在这里而非 ``app.py``
    #    顶部，是因为多页应用**每个页面脚本各跑一遍**，而作用域是每轮都必须
    #    重新宣告的（模块级路径常量可能被别的会话的线程先绑定，见 config.set_data_scope）。
    # ⚠️ 本注释**刻意不写出**建表函数的完整调用式：``tests/cloud_prod_test.py`` 的
    #    启动顺序断言会在 ``bootstrap_session`` 段里找它的字面量位置，注释里出现
    #    一次就会被判成"守卫晚于建表"（假红）。规则本身是对的，不去改它。
    setup_data_scope()
    _startup_guard()
    if "history" not in st.session_state:
        st.session_state.history = []   # [{user, sections, raw, steps, evidence}]
    if "plan" not in st.session_state:
        st.session_state.plan = None
    if "session_id" not in st.session_state:
        # V3 阶段三：会话由 **URL 的 ?sid=** 决定，不再"取最近一个会话"。
        #   · 刷新/分享（有参数且会话存在）→ 精确恢复到该会话；
        #   · 参数指向已删会话 → 返回空串（下一个提问时安全新建）；
        #   · 首次打开（无参数）→ **返回空串，不建会话**（C-7 修复：打开首页
        #     不再留空会话；真正的建会话推迟到 `ensure_session_for_turn`）。
        store.init_db()
        st.session_state.session_id = _resolve_session_from_url()
    else:
        # 已在本浏览器会话内（切页/rerun）：把当前会话回写 URL，保证地址栏
        # 与会话一致。刷新时地址栏就是恢复依据（否则刷新会读不到 sid 而新建）。
        # ⚠️ 空串表示"本次访问还没提过问题"，**不要**往 URL 写 `sid=` 空值。
        sid = st.session_state.session_id
        if sid and st.query_params.get(SESSION_QUERY_KEY) != sid:
            st.query_params[SESSION_QUERY_KEY] = sid
    # 侧栏历史列表的隔离候选集：把当前会话记进"本访客用过的会话"。
    # ⚠️ 空串不登记（`_remember_session` 内部已挡空值）。
    _remember_session(st.session_state.get("session_id"))
    if "replay" not in st.session_state:
        st.session_state.replay = None   # 正在回看的历史任务详情
    # ---- 多轮对话上下文（L1）：与数据库/历史列表刻意分离 ----
    # chat_context 是**当前浏览器会话内**维护的 messages 列表，供 run_agent 理解
    # 上下文；不落库、不进侧栏历史（那会让共享单实例的评委互见）。用 owner 标记
    # 绑定 session_id，一旦换会话（新建/清空）即清空，保证会话隔离。
    if "chat_context" not in st.session_state:
        st.session_state.chat_context = []
        st.session_state._chat_ctx_owner = st.session_state.get("session_id")
    # ---- V3 阶段二：启动恢复（进程重启后遗留的任务）----
    # ⚠️ 每**进程**只做一次：``recover_stale`` 会扫描全部活跃任务并按心跳判定
    #    "继续等 / 标中断"。若每次页面重跑都扫，一个正常在跑的任务会被反复检查
    #   （虽然判定结果相同，但纯属浪费）。用模块级标记而不是 session_state ——
    #   后者会随浏览器刷新重建，起不到"每进程一次"的作用。
    global _RECOVERED
    if not _RECOVERED:
        _RECOVERED = True
        try:
            leftover = task_manager.recover_stale()
        except Exception:  # noqa: BLE001 - 恢复失败不该让应用起不来
            leftover = []
        # 只把**真正被标为中断**的挑出来提示；"继续等"的说明线程还活着，不打扰用户。
        st.session_state["_v3_recovered"] = [
            r for r in leftover if str(r.get("action", "")).startswith("interrupted")
        ]


def _go_assistant(sid: str | None = None) -> None:
    """跳到「科研助手」页（带上会话参数，否则切页会把 ``?sid=`` 丢掉）。"""
    pages = st.session_state.get("_nav_pages") or {}
    target = pages.get("assistant")
    if target is None:
        st.rerun()
        return
    params = {SESSION_QUERY_KEY: sid} if sid else nav_query_params()
    st.switch_page(target, query_params=params)


def _time_bucket(created_at: str) -> str:
    """把会话创建时间归入"今天 / 昨天 / 最近 7 天 / 更早"四档（侧栏分组用）。

    ⚠️ 纯日期比较，不做时区换算（本项目 ``_now()`` 用本机本地时间，两侧同源）。
    解析失败一律归"更早"，不抛异常——一条坏时间戳不该让侧栏整块崩掉。
    """
    from datetime import datetime
    try:
        ts = datetime.strptime((created_at or "")[:19], "%Y-%m-%d %H:%M:%S")
    except (TypeError, ValueError):
        return "更早"
    delta = (datetime.now().date() - ts.date()).days
    if delta <= 0:
        return "今天"
    if delta == 1:
        return "昨天"
    if delta <= 7:
        return "最近 7 天"
    return "更早"


def _session_last_activity(sess: dict, tasks: list[dict]) -> str:
    """会话的"**最近一次更新时间**" = max(会话创建时间, 该会话最新任务时间)。

    侧栏的**排序**与**时间分组**都用它（需求 §具体要求 1：「分组顺序按该会话最近
    一次更新时间倒序」）。没有任何任务的空会话退化为创建时间本身。

    ⚠️ ``tasks`` 由调用方传入（``store.list_tasks`` 是**倒序**，最新在前，故
    ``tasks[0]`` 就是最新一条）—— 不在这里再查一次库（同一 sid 只查一次）。

    ⚠️ 时间戳是 ``store`` 写的 ``"YYYY-MM-DD HH:MM:SS"`` 本机本地时间，同一格式下
    **字符串比较即时间比较**；这里只比大小、不解析，坏值最多退化为创建时间，不抛异常
    （与 :func:`_time_bucket` 的"一条坏数据不该让侧栏整块崩"同一取向）。
    """
    created = str(sess.get("created_at") or "")
    if tasks:
        latest = str(tasks[0].get("created_at") or "")
        if latest > created:
            return latest
    return created


def _render_new_chat() -> None:
    """侧栏「新建对话」：切到一个全新会话并跳到科研助手页。

    与「系统设置」页的"新建会话"同一口径（都走 :func:`switch_session`），
    区别只是这里建完**直接跳回科研助手**开始提问。

    ⚠️ 2026-11-26 最终一轮 UI 定稿（任务书 §三）：由**蓝底主按钮**改为
    **菜单行 + 线性图标**（``:material/edit_square:``）。理由：
      · 参考图里"新聊天"是**普通菜单行**（图标 + 文字），不是实心蓝按钮；
      · 侧栏同时存在"一个蓝底主按钮 + 一个浅蓝选中项"会让两个蓝色块互相抢,
        而蓝色需要留给"当前页"这个唯一语义（任务书 §三"少量强调色"）。
    ⚠️ 只改外观与图标，``key="nav_new_chat"``、``switch_session`` 调用链一字未动
       （界面测试按该 key 定位该按钮）。
    """
    if st.button("新建对话", key="nav_new_chat", width="stretch",
                 icon=":material/edit_square:", icon_position="left"):
        # ⭐ 2026-12-01 第 62 轮（需求 §具体要求 5）：当前会话**还没有任何消息**时，
        #   不重复创建空会话 —— 否则连点两下「新建对话」就多出两个空条目，
        #   侧栏出现一屏"新对话（点进去什么都没有）"。
        #   判据用"库里该会话是否已有任务"（既有事实，不自造标记）。
        #   ⚠️ 首页从未提过问时 ``session_id`` 本就为空（C-7 延迟建会话），
        #      此时 `cur` 为假，走下面正常新建分支 —— 这是"首次点新建"的路径。
        cur = st.session_state.get("session_id")
        if cur and store.get_session(cur) and not store.list_tasks(cur, limit=1):
            _go_assistant(cur)
            return
        switch_session("", new_title=SESSION_TITLE_PLACEHOLDER)
        st.session_state["pending_prompt"] = ""
        _go_assistant(st.session_state.get("session_id"))


def _replay_record(task_id: int) -> dict:
    """由库任务行构造"回看记录"（字段与助手页渲染路径一致）。

    ⚠️ 与 ``views/assistant._record_from_task`` 是**同一口径**：这里保留一份
    轻量版本，是为了不让 ``ui_nav`` 反向依赖页面模块（页面依赖导航，不能成环）。
    只取渲染回看所需的键，缺失的键由渲染层按 ``None`` 处理。

    ⚠️ **2026-12-01 第 62 轮起本函数在侧栏没有调用点了**（如实标注，不是漏改）：
    它原先只服务于会话条目下挂的"最近任务"行（``nav_hist_{tid}``），那几行已按
    改造需求删除 —— 会话内的任务回看改由**主区域**承担（切会话后
    ``views/assistant`` 会按 ``sid`` 从库重建该会话的**全部轮次**）。

    ⇒ 于是消费端（``st.session_state["replay"]`` 与
      ``views/assistant._render_history_replay``）**当前拿不到写入方**，即"点侧栏
      任务行回看"那条路径整条不可达。**保留而非删除**的理由：它属渲染层既有能力，
      删除会牵动 ``views/assistant`` 与 ``ui_render`` 三处、超出本次"侧栏重构"的
      范围；已记入 ``docs/NEXT_ACTIONS.md``，若确认长期不用应在专门一轮里连同
      消费端一起清理。
    """
    t = store.get_task(task_id) or {}
    return {
        "id": task_id,
        "task_id": task_id,
        "user": t.get("user_input") or "",
        "user_input": t.get("user_input") or "",
        "created_at": t.get("created_at"),
        "channel": t.get("channel"),
        "sections": t.get("sections"),
        "raw": t.get("raw") or "",
        "steps": t.get("steps") or [],
        "evidence": t.get("evidence") or [],
        "retrieval": t.get("retrieval"),
        "guard": t.get("guard"),
        "credibility": t.get("credibility"),
        "protocol": t.get("protocol"),
        "charts": t.get("charts") or [],
        "reports": t.get("reports") or [],
        "attachments": t.get("attachments") or [],
        "status": t.get("status") or store.TASK_COMPLETED,
    }


def _render_history_list() -> None:
    """侧栏历史对话列表（**只列本访客自己用过的会话**）。

    形态对齐计划书 §二："最近对话列表 / 根据时间分组（今天、昨天、最近 7 天）/
    点击历史对话恢复完整上下文"。

    ⚠️ **隔离红线**：候选集 = :data:`MY_SESSIONS_KEY`（本访客本次访问期间
    创建/进入过的会话 id）。绝不调用 ``store.list_sessions()`` 全量列出——
    公网单实例下那会让评委 A 看到评委 B 的会话（这正是 V3 阶段三废弃
    ``ensure_session()`` 的根因）。

    ⚠️ 如实标注局限：``MY_SESSIONS_KEY`` 存于 ``session_state``，浏览器刷新后
    丢失，此时列表退化为"只有当前 ``?sid=`` 一个会话"（仍正确、只是变短）。
    跨刷新保留多会话需引入访客级持久化，超出本次 UI 重构范围。

    ⚠️ **独立滚动（2026-11-25 阶段 4 补）**：历史列表会随使用时间**无限增长**，
    若不限高，会话一多就会把 ③ 功能导航 与 ⑤ 底部状态**顶出视口**（且无法滚回）。
    用 **``st.container(height=...)`` 原生参数**限高（Streamlit 1.67 支持），
    **不自写 ``overflow-y`` CSS** —— 原生已满足就别自写（铁律 60）。
    高度取 ``min(内容估算, 上限)``：会话少时**不出现滚动条**（不强行占位），
    超过上限才滚动。
    """
    st.markdown('<div class="ahu-side-label">历史对话</div>', unsafe_allow_html=True)
    current = st.session_state.get("session_id")

    # 组装候选：本访客用过的会话（存在且可读的）。
    # ⭐ 第 62 轮：每个会话**只查一次任务**（``_tasks``），排序与渲染共用它 ——
    #    改造前"当前会话在条目里查一次、排序又各自查一次"，查询次数随会话数线性涨。
    ids = list(st.session_state.get(MY_SESSIONS_KEY) or [])
    if current and current not in ids:
        ids.append(current)
    sessions = []
    for sid in ids:
        s = store.get_session(sid)
        if s:
            s["_tasks"] = store.list_tasks(sid, limit=200)
            s["_last_at"] = _session_last_activity(s, s["_tasks"])
            sessions.append(s)
    if not sessions:
        # 空态要**说清为什么空**：会话是在**首次提问**时才创建的（刻意不留空会话，
        # 见 `bootstrap_session` 的 C-7 说明），所以"还没开始对话"和"对话记录丢了"
        # 是两回事 —— 只写"暂无会话"会让人以为后者。
        st.caption("还没有会话 · 在科研助手里提第一个问题后自动创建")
        return
    # ⭐ 第 62 轮（需求 §具体要求 1）：「分组顺序按该会话**最近一次更新时间**倒序」。
    #    改造前按**创建时间**排序 —— 一连串提问都属于同一会话（创建时间不变），
    #    于是"刚聊过的会话"会被压在下面，与新会话的相对顺序是错的。
    sessions.sort(key=lambda s: s["_last_at"], reverse=True)

    # 按时间分组渲染：每组一个弱灰标题 + 组内会话条目。
    # ⭐ 分组时间同样用"最近一次更新时间"（否则"今天刚聊过、但创建于上周"的会话
    #    会掉进「更早」组，与它在上面的排序位置自相矛盾）。
    buckets: dict[str, list[dict]] = {}
    for s in sessions:
        buckets.setdefault(_time_bucket(s["_last_at"]), []).append(s)

    # 估算自然高度：时间分组标题 ~26px + 每条会话 ~34px。
    # ⭐ 第 62 轮后每条会话**恒为一行**（不再有"当前会话挂最多 6 条任务行"），
    #    故这个估算不再需要"宁高勿低"的宽容量，但仍偏向高估：估算**只用于决定
    #    是否限高**，低估会提前出滚动条（体验差），高估只是不滚（无害）。
    n_groups = sum(1 for b in ("今天", "昨天", "最近 7 天", "更早") if buckets.get(b))
    natural_px = n_groups * 26 + len(sessions) * 34 + 8

    #: 上限：给 ③ 导航与 ⑤ 底部状态留出空间后，历史列表最多占这么高。
    max_px = 340
    # ⚠️ 给容器一个 ``key``：Streamlit 会生成 ``.st-key-<key>`` class，
    #    使探针能**精确定位这个容器**（否则尾测会误抓到整个 sidebar 的
    #    滚动容器 —— 判据与被测物不同源，是铁律 63 那类错法）。
    box = (st.container(height=min(natural_px, max_px), border=False,
                        key="side_history_scroll")
           if natural_px > max_px else None)

    def _emit() -> None:
        for bucket in ("今天", "昨天", "最近 7 天", "更早"):
            group = buckets.get(bucket)
            if not group:
                continue
            st.markdown(f'<div class="ahu-side-group">{bucket}</div>',
                        unsafe_allow_html=True)
            for s in group:
                # ⭐ 第 62 轮：任务列表由外层**一次查好**（``_tasks``）传进来，
                #    条目渲染不再各查一次库（一个 sid = 一个条目 = 需求 1）。
                _render_session_item(s, is_current=(s["id"] == current),
                                     tasks=s["_tasks"])

    if box is None:
        _emit()          # 内容少：不套容器，完全保持原样（零视觉变化）
    else:
        with box:
            _emit()


def _render_rename_box(sess: dict, *, embedded: bool = True) -> None:
    """会话重命名（P5-3，阶段 5）—— **缩小并嵌入会话条目**（第 51 轮）。

    为什么这里要接线：``store.rename_session()`` 后端**早已完整实现**
    （空标题视为不修改、会话不存在返回 ``False``、只改 ``title`` 一列），
    但改造前**零界面调用** —— 与阶段 3 的 ``kb.remove_files`` 完全同型：
    **能力有、入口无**。交付形态是无人讲解的公网链接，够不到的能力
    在评分现场等于不存在。

    ⭐ 2026-11-27 第 51 轮（任务书 §四）改造，逐条对应：
      · 「缩小重命名控件的视觉体积，降低字号、图标尺寸、上下间距和视觉权重」
        → 触发按钮由**全宽文字按钮**改为**一枚 22px 的小图标**（``✎``），
          字号/行高/内边距全部下压（见 ``ui_theme.py`` 的
          ``.ahu-side-rename`` 段），默认几乎不可见，hover 才浮出；
      · 「将重命名入口嵌入对应的会话条目内部，不再作为独立的大块内容或
        单独占据一整行的显眼控件」→ 由调用方把它与标题放在**同一个
        ``st.columns`` 行**里（见 ``_render_session_item``）；
      · 「每个会话的重命名操作必须绑定到对应会话 ID，不能误改其他会话」
        → ``key`` 仍然逐个带 ``sid``（``nav_rename_input_{sid}`` /
          ``nav_rename_save_{sid}`` / ``nav_rename_pop_{sid}``）；
      · 「编辑态应支持确认和取消，避免点击重命名后无法退出」
        → 弹层里补一个**取消**按钮。⚠️ 但**光有按钮不够**：``st.popover`` 的
          展开态是前端 state，``st.rerun()`` 关不掉它（**第一版就踩了这个坑，
          用户实测"点取消没反应，就是关不掉了"**）。现改为**推进 key 代数**
          让控件重建 ⇒ 真正收起，详见下方实现处的根因说明。

    ⚠️ 用 ``st.popover`` 而不是常驻 ``text_input``：侧栏每条会话都挂一个
    输入框会让列表变得又挤又吵（计划书 §二"简洁现代轻量、对话为核心"）。
    popover 只在点击时展开，收起后侧栏仍是干净的条目列表。

    ⚠️ ``key`` 必须带 ``sid``：Streamlit 用 key 区分同页多个同型控件，
    共用 key 会让"改 A 的标题"影响"B 的输入框内容"（跨条目串号）。
    ``st.popover`` 自 1.67 起支持 ``key=``（``probe_r51_risks.py`` P2 实测
    生成 ``st-key-ren_abc`` 类名）—— 有了它才能用 CSS 把**触发按钮**也压小。
    """
    sid = sess["id"]
    title = (sess.get("title") or "新会话").strip() or "新会话"
    # ⭐ 2026-11-27 第 51 轮补丁（**用户实测缺陷**）：
    #    「展开重命名那个倒三角后，可以重命名但是点取消没反应，就是关不掉了」。
    #
    # ⚠️ 根因（探针 `probe_rename_cancel.py` Q1/Q2 实测钉死）：
    #    ``st.popover`` 的展开态是 **纯前端 React state**，Python 侧
    #    **没有 ``open`` / ``expanded`` 参数**（1.67 签名只有
    #    ``label/type/help/icon/disabled/use_container_width/width/wrap/key/on_change``）。
    #    因此 ``st.rerun()`` 只重跑脚本，**弹层的前端 state 不变** ⇒ 仍开着。
    #    改造前的「取消」正是只调 ``st.rerun()`` —— 点了必然没反应。
    #    这不是服务端 bug，是**能力边界用错了**。
    #
    # ✅ 修法（探针 Q3 实测有效）：给 popover 的 key 加一个**代数后缀**。
    #    点「取消」时把该会话的代数 +1 ⇒ key 变了 ⇒ Streamlit 视为**新控件**
    #    ⇒ 新弹层默认收起。
    #    ⚠️ 耗时口径（两处数字都对，**场景不同不可混用**）：
    #      · **最小复现页**（`probe_rename_cancel.py` Q3，无侧栏完整 rerun 链路）= **0.09s**
    #      · **真实应用端到端**（`probe_rename_fix.py` V2/V4，含侧栏 + 完整脚本重跑）= **0.17s**
    #      轮询粒度均为 0.08s ⇒ 两者都在"一次轮询间隔 + 框架开销"量级内。
    #    且实测代价可控：CSS 的 ``[class*="st-key-nav_rename_pop_"]`` 是
    #    **前缀匹配**，加后缀后仍命中（Q3 末行：2 个前缀命中）；重开后
    #    输入框内容仍在（值由 ``value=title`` 提供，不是靠控件自身状态）。
    #
    # ⚠️ 为什么不用「内联编辑态」方案（探针 Q4 也验证可行）：
    #    那会把侧栏条目变成内嵌输入块，视觉上一屏多出若干输入框，
    #    与 §四「使其成为次级操作、不占独立大块」相反。故取"保持浮层 + 换 key"。
    _gen_key = f"nav_rename_gen_{sid}"
    gen = int(st.session_state.get(_gen_key) or 0)
    with st.popover("✎", key=f"nav_rename_pop_{sid}_{gen}"):
        st.caption(f"重命名「{title}」")
        new_title = st.text_input("新标题", value=title,
                                  key=f"nav_rename_input_{sid}")
        c_ok, c_cancel = st.columns(2)
        with c_ok:
            if st.button("保存", key=f"nav_rename_save_{sid}",
                         width="stretch", type="primary"):
                # 既有语义照旧：空标题 → 返回 False（不修改），此处如实提示。
                ok = store.rename_session(sid, new_title)
                if ok:
                    st.toast("已重命名")
                    # 保存同样推进代数：弹层收起（否则保存完弹层还挂着，
                    # 用户会以为没成功——之前靠 st.rerun() 是关不掉的）。
                    st.session_state[_gen_key] = gen + 1
                    st.rerun()
                else:
                    st.warning("标题不能为空，未做修改。")
        with c_cancel:
            # §四「编辑态应支持确认和取消，避免点击重命名后无法退出」。
            # ⚠️ 必须推进代数才真能关（见上方根因）。
            if st.button("取消", key=f"nav_rename_cancel_{sid}",
                         width="stretch"):
                st.session_state[_gen_key] = gen + 1
                st.rerun()


def _render_session_item(sess: dict, *, is_current: bool,
                         tasks: list[dict]) -> None:
    """侧栏一条会话条目。

    当前会话：以**高亮静态行**呈现 + 其下挂"最近任务"列表（点即回看）。
    其他会话：以**可点按钮**呈现，点即切到该会话并跳到科研助手页继续对话。

    ⚠️ 2026-11-25（阶段 5 · P5-3）：补「重命名」popover——接线
    ``store.rename_session()``（原先零界面调用）。

    ⭐ 2026-11-27 第 51 轮（任务书 §四）：重命名入口**从独占一整行**改为
    **嵌进条目右侧的一枚小图标**（标题占 85%、图标占 15%）。
    改造前每条会话是「按钮一行 + 全宽『重命名』一行」，一屏 8 条会话就有
    8 个全宽重命名按钮 —— 视觉重量甚至压过会话标题本身，与 §四
    「使其成为次级操作」正相反。

    ⚠️ 顺带核实 §四 点名的「『新会话（1）/重命名』重复展示问题」：
    **不是重复渲染 bug**。实测生产库（``tests/_run/_r51_db.py`` 取证）
    21 条会话中 **20 条标题都是「新会话」** —— 因为 ``ui_nav.ensure_session_for_turn``
    建会话时一律用默认标题，从不按首句提问自动命名。于是列表里出现一屏
    「新会话（1）」「新会话（1）」…看起来像同一条被画了多遍。
    ⇒ 本轮**不删任何会话**（§四末句"不得擅自删除真实会话"），只做两件
      不改数据的事：① 把重命名入口压小嵌进条目（用户可自行改掉重名）；
      ② 标题重复时**追加任务首句摘要**作区分（见下方 ``shown_title``）。
      彻底解决需要在建会话时自动命名 —— 那是数据写入行为，超出本次
      「UI 展示层优化」的边界（任务书 §八"不得修改 Agent 调度"同类边界），
      已在该轮交付说明 ``docs/首页与执行状态交互优化-交付说明.md`` §验收第 8 条
      如实记录 —— **第 62 轮已落地**（见下）。

    ⭐ 2026-12-01 第 62 轮（侧栏「历史对话」重构）—— 相对上一轮的三点差异：

      ① **同一 sid 只占一行**：删掉当前会话条目下挂的"最近任务"子列表
         （``nav_hist_{tid}`` 那几行）。用户看到的"一个对话被拆成多个条目"
         **正是它** —— 那几行其实是**同一个会话内的任务**（需求 §验收 1）。
         会话内的多轮任务只在**主区域**按时间顺序展示，侧栏不再重复。
      ② **标题是纯标题**：不再拼 ``（{n}）`` 条数、不再挂
         ``「{n} 条任务 · 当前」`` 副标题（需求 §验收 1/3）。
      ③ **当前会话靠选中态区分**（复用 ``.ahu-side-item active`` 的浅蓝底），
         不再用「当前」二字标注（需求 §具体要求 3）。
      · 上一轮靠"拼条数 + 拼首句摘要"绕开的「一屏『新会话』无法区分」，本轮
        **从根上解决**：建会话/首轮提问时就把标题写成用户那句话
        （:func:`ensure_session_for_turn`），展示侧只留老数据兜底
        （:func:`_session_display_title`）。

    ⚠️ 当前会话仍是**静态高亮行**、不做按钮：它已经是被选中的那一条，"点它切到
    它自己"既无意义、又会与主区正在展示的内容抢注意力；别的会话才是按钮。
    ⚠️ 空态文案（``本会话还没有任务``）也去掉：当前会话为空时**主区域**自有欢迎态
    在说这件事，侧栏重复一遍只是噪声。
    """
    sid = sess["id"]
    shown_title = _session_display_title(sess, tasks)

    if is_current:
        # 当前会话：静态高亮行 + 右侧嵌入的重命名图标（同一行，不另占一整行）。
        c_body, c_ren = st.columns([85, 15], vertical_alignment="center",
                                   gap="small")
        with c_body:
            st.markdown(
                '<div class="ahu-side-item active"><span class="ahu-side-item-t">'
                f'{escape(shown_title)}</span></div>',
                unsafe_allow_html=True,
            )
        with c_ren:
            _render_rename_box(sess)
        return

    # 其他会话：可点条目（切过去继续）+ 右侧嵌入的重命名图标（P5-3）。
    c_body, c_ren = st.columns([85, 15], vertical_alignment="center",
                               gap="small")
    with c_body:
        # ⚠️ label 是**纯标题**（无 ``（{n}）``）：同名会话允许共存，控件靠
        #    ``key``（带 ``sid``）区分，不靠 label 去重 —— 改造前拼条数只是为了
        #    "让一屏『新会话』能区分"，那个根因已在建会话处解决。
        if st.button(shown_title, key=f"nav_sess_{sid}", width="stretch"):
            switch_session(sid)
            st.session_state["pending_prompt"] = ""
            _go_assistant(sid)
    with c_ren:
        _render_rename_box(sess)


def _session_display_title(sess: dict, tasks: list[dict]) -> str:
    """侧栏条目该显示什么标题（需求 §具体要求 2：= 该会话**第一条**用户消息）。

    优先级：库里持久化的 ``title``（用户重命名过 / 首轮提问时已自动命名）
      → 标题仍是**占位**时，回退到"该会话**最早一条**任务的提问"
      → 再不行才用 :data:`SESSION_TITLE_PLACEHOLDER`（需求 §验收 4）。

    ⚠️ 兜底为什么取 ``tasks[-1]``：``store.list_tasks`` 是**倒序**（最新在前），
    最早一条在**末位**。改造前这里取 ``tasks[0]`` —— 那是"**最近**一条任务的
    首句"，标题会随每一轮提问往后漂，与需求「第一条用户消息」正相反。老库里的
    会话都没命名过、**全部**走这条兜底，所以这个方向必须是"最早"。
    ⚠️ 只在 ``title`` 为占位时才回退：用户改过的名字不能被首句提问顶掉。
    """
    title = clean_session_title(sess.get("title"))
    if not _title_is_placeholder(title):
        return title
    if tasks:
        first = clean_session_title(tasks[-1].get("user_input"))
        if first:
            return first
    return SESSION_TITLE_PLACEHOLDER


def _render_side_footer() -> None:
    """侧栏底部：当前模型 + 版本信息（计划书 §二"侧栏底部可放模型状态、版本"）。

    ⚠️ 2026-11-27 第 51 轮（用户明确指令）：「**模型名称统一显示为
    DeepSeek V4 Flash**」——"统一"含侧栏这一处。改造前这里直接
    ``escape(str(model))`` 输出**原始配置值** ``DeepSeek-V4-Flash-0731``，
    与输入框内（``views/assistant._composer_model_var``）的
    ``DeepSeek V4 Flash`` **同一屏两个写法**，正是要消除的不一致。

    清洗走 ``ui_render.display_model_name``（**全站单一来源**），不在这里
    另写一份规则：两份规则早晚漂移，届时又会一个屏两种写法。
    依赖方向仍是 ``ui_nav → ui_render``（同层，无环）；``ui_nav`` **不得**
    反向 import ``views``（页面依赖导航，反向即成环）。
    """
    from ui_render import display_model_name
    try:
        from app.llm import active_model
        model = display_model_name(active_model())
    except Exception:  # noqa: BLE001 - 状态展示失败不应让侧栏崩
        model = "未配置"
    # 版本取自项目里**唯一**的版本常量 `app.__version__`，不在这里另写一份，
    # 也不编造：这一格以前写的是产品名（与上一行的品牌头重复，等于没给版本）。
    try:
        from app import __version__ as app_version
    except Exception:  # noqa: BLE001 - 版本读取失败也不该让侧栏崩
        app_version = "未知"
    st.markdown(
        '<div class="ahu-side-footer">'
        f'<div class="ahu-side-footer-row"><span class="ahu-side-footer-k">模型</span>'
        f'<span class="ahu-side-footer-v">{escape(str(model))}</span></div>'
        '<div class="ahu-side-footer-row"><span class="ahu-side-footer-k">版本</span>'
        f'<span class="ahu-side-footer-v">{escape(str(app_version))}</span></div>'
        '</div>',
        unsafe_allow_html=True,
    )


def render_sidebar_nav() -> str:
    """渲染左导航，返回**当前页面**的 url_path。

    结构（2026-11-25 页面重塑任务书 §2.1–§2.5）：
        ① 品牌头（Logo + 产品名）
        ② 新建对话
        ③ 功能导航（科研助手 / 知识库 / 历史记录 / 系统设置）
        ④ 历史对话列表（按 ``?sid=`` 过滤 + 时间分组）
        ⑤ 底部：模型状态 + 版本

    ⚠️ 2026-11-25 页面重塑（任务书 §2.3/§2.4）：**功能模块必须在历史会话
       上方**（原实现是历史在上、功能在下，与任务书相反）。理由：功能模块是
       稳定的全局导航，历史会话是随时间增长的动态列表——前者位置固定才便于
       形成肌肉记忆，后者放在下面、自身独立滚动，不把导航挤走。

    导航项按 :data:`NAV_ITEMS` 渲染；点击即 ``st.switch_page`` 到目标页。
    选中态用 ``type="primary"``，其**外观由 CSS 覆盖**为"浅蓝底 + 蓝字"
    （2026-11-24 Modern Scientific AI 规范；见 ``ui_theme.py``）。

    ⚠️ 切页必须**显式带上** ``query_params``（见 :func:`nav_query_params`）：
    ``st.switch_page`` 默认清空 URL 参数，不带就会在切页瞬间丢掉 ``?sid=``。
    """
    with st.sidebar:
        render_brand_header(compact=True)
        st.markdown('<div class="ahu-nav-gap"></div>', unsafe_allow_html=True)

        # ② 新建对话（主要操作）
        _render_new_chat()

        # ③ 功能导航（任务书 §2.3：整体置于历史会话**之前**）
        st.markdown('<div class="ahu-side-label">功能</div>', unsafe_allow_html=True)
        pages = st.session_state.get("_nav_pages") or {}
        current = st.session_state.get("_nav_current") or NAV_ITEMS[0][3]
        for title, _icon, _module, url_path in NAV_ITEMS:
            active = url_path == current
            # ⚠️ 图标走 ``icon=``（Material Symbols），**不再把符号拼进 label**：
            #    拼进 label 的字符会被当成正文，字号、行高、点击热区都跟着文字走，
            #    无法与图标体系对齐（任务书 §三「避免 Emoji 充当正式功能图标」）。
            if st.button(title, key=f"nav_{url_path}",
                         width="stretch",
                         icon=NAV_ICON.get(url_path),
                         icon_position="left",
                         type=("primary" if active else "secondary")):
                target = pages.get(url_path)
                if target is not None:
                    # 带上会话 id → 切页后仍是同一个会话（需求第五.2"页面切换后恢复"）。
                    st.switch_page(target, query_params=nav_query_params())

        # ④ 历史对话列表（隔离红线见 _render_history_list；任务书 §2.4：独立滚动）
        _render_history_list()

        # ⑤ 底部：模型 + 版本
        _render_side_footer()

        # ⑥ 数据边界说明（仅公网隔离实例显示；本地开发不打扰）
        _render_session_data_notice()
        return current


def _render_session_data_notice() -> None:
    """侧栏最底部一句话：**数据仅在当前会话内有效**。

    为什么必须有：公网实例上"资料上传后会不会被别人看到""刷新还在不在"是
    用户（尤其评委）第一反应会问的问题，而这套实现**确实是会话级、会被回收**的。
    与其让人猜，不如一句话写在最显眼的位置 —— 这是知情提示，不是装饰。

    ⚠️ 本地开发（未启用隔离）**不显示**：那句话在单机场景是错的（本地数据是
       持久的、只属于本人），显示出来反而误导。
    """
    if not config.session_isolation_enabled():
        return
    st.markdown(
        f'<div class="ahu-side-notice">{SESSION_DATA_NOTICE}</div>',
        unsafe_allow_html=True,
    )


def build_pages() -> dict:
    """构造 ``st.Page`` 列表与其索引（供导航按钮 switch_page 使用）。

    ⚠️ 四个真实页面**都不标 ``default=True``**，另用一个根路径重定向桩当默认页
    —— 原因见 :func:`_root_redirect`（标了 default 的页会被强制占用根 URL，
    自己的 ``url_path`` 反而失效，导致直接访问 ``/assistant`` 报 Page not found）。
    """
    root = st.Page(_root_redirect, title="科研助手", icon=NAV_ITEMS[0][1],
                   default=True)
    pages: list = [root]
    index: dict[str, object] = {}
    for title, icon, module_path, url_path in NAV_ITEMS:
        page = st.Page(_load(module_path), title=title, icon=icon,
                       url_path=url_path)
        pages.append(page)
        index[url_path] = page
    return {"list": pages, "index": index}


def run() -> None:
    """应用入口：注入视觉层 → 首次配置守卫 → 多页导航 → 渲染当前页。"""
    # 首屏**第一件事**就把重模块的导入甩到后台线程（见 warm_heavy_modules 注释）：
    # 越早起线程，用户读标题/输问题的那几秒里它越可能已经跑完。
    warm_heavy_modules()

    st.set_page_config(
        page_title=config.APP_NAME_EN,
        page_icon="◆",
        layout="wide",                  # 宽屏工作台：用满横向空间，不居中留白
        # ⚠️ 必须是 "auto"，**不能写死 "expanded"**（2026-11-25 §八 实测缺陷）：
        # Streamlit 在窄屏（≤640px）把侧栏切换为**浮层**布局（侧栏 z-index
        # 999991 悬在上层、主区块 x 归 0）。此时若写死 "expanded"，侧栏会
        # **默认呈打开状态**，于是整个浮层压在正文之上：实测 640px 下正文
        # 左边界 12.8px、侧栏右边界 240px，重叠 **227px**，正文左端 4/4 个
        # 命中测试点全落在侧栏里 —— 用户一进「知识库」就看不见"知识库/集中
        # 管理…"那段标题与说明，且**不出现横向滚动条**（内容是被盖住而非溢出，
        # 所以"无横向滚动条"那类判据照样 PASS，属于假绿）。
        # "auto" 的语义正是我们要的：**桌面展开、窄屏收起**（桌面行为不变）。
        initial_sidebar_state="auto",
    )
    inject_css()

    # 首次配置守卫：尚未配置模型通道时整页切成向导。
    # 必须在任何 active_model() / run_agent() 调用之前——那些函数缺配置会抛异常。
    if config.is_first_run():
        render_welcome()   # 内部以 st.stop() 结束本次渲染

    render_semantic_title()

    built = build_pages()
    st.session_state["_nav_pages"] = built["index"]
    current_page = st.navigation(built["list"], position="hidden")
    # ⚠️ 根路径桩的 url_path 恒为 ""（Streamlit 对默认页的固定行为）。
    # 侧栏选中态要指向「科研助手」，否则桩页那一帧四个按钮会全部非选中。
    _cur = getattr(current_page, "url_path", "") or NAV_ITEMS[0][3]
    st.session_state["_nav_current"] = _cur

    bootstrap_session()
    render_sidebar_nav()

    current_page.run()
