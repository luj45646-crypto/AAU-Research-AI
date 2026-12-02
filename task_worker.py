"""后台任务执行器：把 Agent 执行搬离 Streamlit 渲染栈。

为什么是"线程 + 轮询"而不是别的（选型理由，需求第四.2 要求解释）
-----------------------------------------------------------------
1. **必须离开渲染栈**：``st.switch_page`` 的本质是"中断当前脚本、跑另一页
   脚本"。任务只要还跑在渲染栈里，切页就必然把它丢掉。要根治只能换执行体。
2. **为什么是线程而不是进程**：附件是 ``{文件名: 字节}`` 的内存对象，
   跨进程要序列化（大 PDF 会很痛）且要处理进程生命周期与僵尸进程。
   单机单实例部署下，**线程足够**，实现与调试成本低一个量级。
3. **为什么不用 Celery/Redis**：它们解决的是"分布式、多机、跨进程重启也不丢"。
   本项目是单机单实例，SQLite 已经能持久化任务与事件；
   引入它们要额外常驻服务，属于"没有明确价值的复杂基础设施"（纪律第 3 条）。
4. **为什么用 ``st.fragment(run_every=)`` 轮询**：它是 Streamlit 1.67 原生能力，
   **零新依赖**，且只重跑局部片段——不重跑整页、不破坏滚动位置。
   比"前端定时器 JS"可靠（任务书明确禁止脆弱的定时器方案）。

⚠️ 与 Streamlit 的线程安全边界（**本文件最重要的一条**）
--------------------------------------------------------
**工作线程绝不 import / 访问 ``st.session_state``。**
Streamlit 官方明确：``session_state`` 只能在脚本运行的线程里访问，
跨线程访问会静默串到别的会话或直接抛异常。

因此本模块的约定是：
    工作线程 —— 只调 ``store`` / ``task_manager``（纯 SQLite），
                并在调用**用户回调**时明确声明"我可能不在主线程"；
    UI 线程  —— 只读 SQLite 拿状态，自己渲染。

任务期间需要往界面推的东西（阶段、步骤、正文增量）**全部走 SQLite**
（``task_events`` 表），由 UI 侧轮询读取。这就是"状态来源唯一"。
"""
from __future__ import annotations

import inspect
import threading
import time
import traceback

import config
import store
import task_manager
from app import output_filter, timing

#: 正文事件的最小写入间隔（秒）。**不逐字符写库**（需求第四.4 明确要求）。
#:
#: ⚠️ 2026-11-26 最终阶段优化：**0.8 → 0.2**。
#: 原值实测证明会让用户观感变成「一段一段冒」——生产库 6 个任务的
#: 平均刷新间隔实测 798–816ms（≈1.24 次/秒），恰好落在人眼能分辨
#: "批量出现"的区间。根因是它和前端轮询（原 1.0s）**串联**，两者都是瓶颈。
#:
#: 之所以原先是 0.8：因为当时每次写的是**全量快照**，
#: 逐 chunk 写会让库体积按 O(n²) 膨胀（见 `_EventWriter.body` 的说明）。
#: 本次同时引入**增量快照模式**（`_BODY_DELTA_MODE`），单条 payload 只带
#: 新增的那一小段，因此可以安全地把间隔压到 0.2s。
#: 200ms 的取法：低于人眼对"连续追加"的分辨阈，又不至于把写库频率抬到
#: 逐 chunk 的量级（0.2s ≈ 一次 8 秒回答写 40 次，而非 400 次）。
#:
#: ⚠️ 2026-11-28 第 58 轮（用户反馈「一段一段，看起来很割裂」）**0.2 → 0.12**：
#: 根因经**真实模型实测**定性（见 ``_faoscratch/r58_status/r58_real_stream.py``）：
#: 用户每帧看到的"一段" ≈ ``(读侧轮询间隔 / 写侧落库间隔) × 单条字数`` ——
#: 即**问题不在"多久更新一次"，而在读/写两侧的周期比值**。
#:   · 改造前 写 0.20s / 读 0.25s ⇒ 比值 1.25，但写侧单条偏大（中位 30 字）；
#:   · 矩阵扫掠（``r58_sweep.py``：写侧 4 档 × 读侧 6 档全交叉，含真实节流器）
#:     实测**每帧可见新增行数**：写 0.20/读 0.25 = **0.58 行** → 写 0.12/读 0.15
#:     = **0.35 行**（-40%），同时最大停顿由 250–300ms 降到 **150ms**。
#:   · ⚠️ 反直觉但已实测：**只改写侧、不改读侧是净负收益** ——
#:     写 0.12 / 读 0.25 反而恶化到 **0.69 行**（单帧跨 2 个批次）。
#:     故本参数与 ``views/assistant.py`` 的 ``_POLL_SECONDS`` **必须成对调整**。
#:   · 真实模型侧复核（一次真实调用）：单条落库中位 **24 字（0.47 行）、最大 33 字**，
#:     **"≥2 行" 占比 0%** ⇒ 粒度已稳定在半行以内。
#: 代价：一次 8 秒回答落库次数约 40 → 67 次。增量模式下库体积仍是 O(n)
#: （单条只带新增片段），可忽略。
_BODY_INTERVAL = 0.12

#: 正文事件的**最小新增字符数**：即使没到时间间隔，攒够这些字符也写一次。
#: 防止"模型吐字很慢 + 间隔刚好错开"导致长时间不落盘。
#: ⚠️ 2026-11-26：400 → 60。原值是按"全量快照"设的（攒够 400 字少写几次）；
#: 改增量后单条成本很低，60 字既能让稀疏吐字也及时可见，又不会太碎。
#:
#: ⚠️ 2026-11-28 第 58 轮 **60 → 24**（与 ``_BODY_INTERVAL`` 同批下调）：
#: 60 字本意是"别太碎"，但真实模型实测吐字约 174 字/秒 ⇒ 60 字只要 0.34s，
#: **字符门槛长期先于时间门槛触发**，于是"一次落库"的量固定偏大（旧参数下实测
#: 单条中位 30 字，是同批时间里本该写的 1.7 倍）。降到 24 后两条门槛才真正协同：
#: 时间到（0.12s）或攒够 24 字（≈0.14s），取先到者 ⇒ 单条稳定在 18–24 字
#: （约半行），配合读侧 0.15s 形成"连续小幅追加"而非"批量跳跃"。
_BODY_MIN_CHARS = 24

#: 正文事件改用**增量快照**（只写本次新增片段，而非"至今为止的全文"）。
#:
#: 为什么要改：旧实现每次 `append_event` 都带**全量正文**，于是
#: 「写库次数 × 平均正文长度」≈ O(n²) —— 一次 2000 字回答写 40 条，
#: 库体积约 4 万字符；若把间隔压到 0.2s（写 40 次以上）成本会继续放大。
#: 改增量后，单条只带几百字符，总成本回到 O(n)，与输出量成正比。
#:
#: 兼容性：读侧（`store.latest_body_snapshot`）**同时支持两种格式** ——
#: 带 `delta` 键的按增量拼接，不带 `delta` 的（改造前的历史数据）
#: 视为全量快照。故**旧任务记录仍能正确恢复**，无需数据迁移。
_BODY_DELTA_MODE = True

# ---- 思维链（``reasoning_content``）事件 -------------------------------------
#:
#: **为什么要有这一路（本轮「白屏」专项的根治）**
#: -------------------------------------------
#: 本通道是推理模型：``plan`` / ``loop`` 这些**非正文阶段**动辄只产思维链、不产
#: ``content``（原生 function calling 时 ``content`` 更是整段为空）。基线实测
#: （``_faoscratch/probe_e2e_timing.py``）：
#:   · 用例 B：``T2``（首个正文 token）= **97.0 秒**，其中 ``plan`` 12.9s +
#:     ``loop`` 47.5s 全程**界面一个字都没有**；
#:   · 用例 C：``T2`` = **62.0 秒**，同样整段空转。
#: 用户看到的"点完发送 → 空白等待 → 整段文字突然出现"，指的就是这段。
#:
#: 修法：把 ``reasoning_content`` 单独成一路（``on_thinking`` → ``think`` 事件），
#: **只进"思考中"面板**，永不进正文 —— 于是等待期间界面有真进度（字数在涨，
#: 内容是真的），且正文通道不被污染（回答仍只由 ``content`` 组成）。
#:
#: ⚠️ 与正文的关键区别：
#:   1. **不过 ``output_filter``**：思维链本来就该是内部语言，它不进正文即可，
#:      不需要（也不应该）按正文的"去元话语"规则清洗 —— 洗了反而看不出真实进度。
#:   2. **节流更宽**（0.35s / 80 字）：思维链每秒可产上百字，按正文的 0.12s 节流
#:      会让 SQLite 写入成为热点（走的是后台线程，别和正文抢）。
#:   3. **读侧按"最后一个思维链会话"取**（见 ``store.fold_body_events`` 调用点）：
#:      多次 LLM 调用之间思维链会**清零重来**，拼接时以"新片段不以旧文本为前缀"
#:      为界，界面因此不会把上一轮的思考粘到这一轮后面。
_THINK_INTERVAL = 0.35
_THINK_MIN_CHARS = 80

#: 流式取消检查的**节流间隔**（每 N 个增量查一次"是否已取消"）。
#: ``on_delta`` 是高频回调，逐次查 SQLite 会成热点；取值参考：推理模型在
#: 综合阶段通常产生几十~上百个增量块，故 20 意味着"一次综合期间查库几次"，
#: 取消响应延迟最坏约 20 个增量（实测远小于 1 秒），可接受。
_CANCEL_CHECK_EVERY = 20

#: 全局工作线程表：{task_id: Thread}。仅用于"防止同一任务被启动两次"，
#: 不是任务状态的来源（状态来源永远是数据库）。
_THREADS: dict[int, threading.Thread] = {}
_LOCK = threading.Lock()


def is_running(task_id: int) -> bool:
    """该任务当前是否有活跃工作线程（进程内判断）。"""
    with _LOCK:
        t = _THREADS.get(task_id)
    return bool(t and t.is_alive())


def _register(task_id: int, thread: threading.Thread) -> None:
    with _LOCK:
        _THREADS[task_id] = thread


def _alive_count() -> int:
    with _LOCK:
        return sum(1 for t in _THREADS.values() if t.is_alive())


# ---------------------------------------------------------------------------
# 事件记录（工作线程侧）—— 只写数据库
# ---------------------------------------------------------------------------

class _EventWriter:
    """把执行过程中的阶段/步骤/正文**节流**写入 ``task_events``。

    节流的必要性：流式输出每秒可能产生几十个增量，逐个写库会让
    SQLite 成为瓶颈（并让库文件迅速膨胀）。这里按时间 + 字符数双阈值写入。

    V3 阶段三：同时把**任务规划**与**工具执行**作为 ``plan`` / ``tool``
    两类消息写入 ``messages`` —— 这样"执行日志"与"AI 回复"在数据层就分开，
    不会再被混成普通 AI 回复（需求第五.3）。这两类都是**低频**事件
    （一次任务各 1 条 / 3~5 条），无需节流。
    """

    def __init__(self, task_id: int, session_id: str | None = None):
        self.task_id = task_id
        self.session_id = session_id
        self._last_body_at = 0.0
        #: 思维链节流的两个游标（见 ``_THINK_INTERVAL`` / :meth:`think`）。
        self._last_think_at = 0.0
        self._think_text = ""
        #: 首次事件落库是否已打过点（T1b）。只打一次，避免每条正文增量都走锁。
        self._t1_done = False
        #: 上次**已落库**的完整正文。增量模式靠它求"本次新增片段"，
        #: 也靠它判断"这次是追加还是换内容"（见 :meth:`body` 的前缀判据）。
        self._body_text = ""
        self._steps = 0
        self._phase = ""
        #: 已跑完步骤的**完整载荷**（V3 阶段四 #323）。失败/取消收尾时要把它
        #: 落进 ``steps`` 表 —— 只留计数是不够的，"已完成部分工作"要能逐条列出。
        self.step_items: list[dict] = []

    def _note_first_event(self) -> None:
        """里程碑 ``T1b``：**第一条事件真的落库**的时刻。

        口径说明：``T1``（在 :func:`_run` 里打在 ``task_manager.start`` 之后）是
        界面**最早**能渲染的信号（任务状态变 ``running`` → 出现"正在执行"）；
        ``T1b`` 是紧随其后的第一条 ``phase`` 事件（用户第一次看到**具体**阶段名）。
        两者相差几十毫秒，分开记录才能回答"到底哪一段在空转"。

        ⚠️ 只打一次：``body()`` 每秒被调几十次，重复打点会让锁成为热点。
        """
        if self._t1_done:
            return
        self._t1_done = True
        timing.mark(self.task_id, "T1b_first_event")

    # ---- 阶段 ----
    def phase(self, phase: str, sub: str = "") -> None:
        if phase == self._phase:
            return
        self._phase = phase
        store.append_event(self.task_id, "phase",
                           {"phase": phase, "sub": sub})
        self._note_first_event()
        task_manager.store.touch_task(
            self.task_id, {"phase": phase, "steps": self._steps})
        # 阶段是低频事件（一次任务 3~5 次），可安全写库

    # ---- 步骤 ----
    def step(self, step) -> None:
        self._steps += 1
        payload = {
            "idx": getattr(step, "index", self._steps),
            "description": getattr(step, "description", ""),
            "tool": getattr(step, "tool", ""),
            "status": getattr(step, "status", ""),
            "detail": getattr(step, "detail", ""),
        }
        # 收进内存，供失败/取消时把"已完成的部分工作"整体落库（#323）。
        self.step_items.append(payload)
        store.append_event(self.task_id, "step", payload)
        self._note_first_event()
        # 工具执行消息（分型；与"AI 回复"分开，不混成一段正文）。
        if self.session_id:
            store.append_message(
                self.session_id, store.ROLE_TOOL,
                payload["description"] or payload["tool"] or "执行步骤",
                task_id=self.task_id,
                meta={"kind": "step", "idx": payload["idx"],
                      "tool": payload["tool"], "status": payload["status"]},
            )
        task_manager.store.touch_task(
            self.task_id, {"phase": self._phase, "steps": self._steps})

    # ---- 正文（节流 + 增量）----
    def body(self, text: str, *, force: bool = False) -> None:
        """写入正文增量（节流后）。

        两种模式（由 ``_BODY_DELTA_MODE`` 决定）：

        - **增量模式**（当前）：payload 带 ``{"delta": 新增片段}`` —— 只存增量，
          库体积与输出量成正比（O(n)）。读侧按序拼接还原全文。
        - **全量模式**（改造前）：payload 带 ``{"text": 至今全文}`` —— 每次全量，
          库体积随次数×长度增长（O(n²)）。

        ``force=True``（收尾强制落盘）在两种模式下都绕过节流；增量模式下它会
        把**尚未落库的尾巴**补写一条，保证最终全文完整、不丢字。

        **追加 / 替换的判定（增量模式的关键）**：``text`` 参数始终是**累积全文**
        （调用方传完整 buffer），只有它**以"上次已落库的全文"为前缀**时才按
        "追加"处理（落 ``text`` 去掉前缀后的那一段）；否则说明正文被**换了内容**
        （收尾改用最终正文、流式兜底改写等），此时等价于 :meth:`replace_body`，
        必须整体作废重来。详见下方注释里那次真实回归。

        🚫 **本方法禁止"整段一次性返回"**（2026-12-02 立规矩）：
        它被调用时**必须**把"新增的那一段"立刻写进库，不能攒着等最后一起写。
        "空白等待 → 整段文字突然出现"这个用户原症状，根因之一就是中间层把正文
        攒起来了。守这条规矩的测试是 ``tests/stream_latency_test.py``：
        它断言 running 期间正文**已经可读**、``body`` 事件是多条增量、
        且首条增量**短于**最终正文。改动本方法前先跑它。

        ⚠️ 节流判据用「距上次落库新增了多少字」而不是「text 总长」：
        增量模式下必须自己记住上次落库的全文，才能求出增量片段。

        ⭐ 2026-12-02 第 69 轮（v2 §附 2）：**正文后置过滤**。
        提示词已经禁止"内部决策进正文"，但真实对话仍然漏了（用户看到的原话：
        「不需要再调工具：这是统计方法类知识问题…」）。这里在**落库前**再清一道，
        于是"界面显示的 / 刷新恢复的 / 导出报告里的 / 核查用的"正文全部同源。

        ⚠️ 改写 ``text`` 必须发生在**前缀判定与节流之前**：本方法后面所有
        bookkeeping（``_body_text`` 游标）都基于 ``text``，若"落库的已清洗、
        收到的未清洗"，两者永远不构成前缀关系 ⇒ 每次调用都走 :meth:`replace_body`
        整体重写（正文被反复刷库，流式观感直接坏掉）。
        ``clean_lead`` 只剥开头且幂等，故"增长中的文本"清洗后仍保持前缀关系。

        ⚠️ 开头**判不出**会不会长成禁用开头时（``output_filter.undecided``）
        **先不落库**：否则用户会先看到"不需要再调工具："再看到它消失 ——
        闪一下就等于泄露。``force=True``（收尾）不再等待，清洗后直接落库。
        """
        if not force and output_filter.undecided(text):
            return
        text = output_filter.clean_lead(text)
        now = time.time()
        # ⚠️ 边界保护（增量模式）：**追加的前提是"新文本确实以上次已落库文本为前缀"**。
        # 不满足就是换了内容，必须按"作废重来"处理。
        #
        # 这一条是 2026-11-26 改造中**真实踩到的回归**（不是假设）：
        # ``finish_body`` 用最终正文 ``result.raw`` 调本方法，而当流式产出
        # 与最终正文**不是同一个内容**时（例：流式吐 ``段1。段2。…``，最终正文
        # 是六段结构），旧的全量模式天然是"覆盖"，增量模式却会把最终正文的
        # 第 N 字之后**接在半截流式文本后面** —— 表现为正文开头是废稿、
        # 六段只认出四段（``v3_phase3_state_test`` 实测 len=213 含段数=4）。
        #
        # 判据用**内容前缀**而不是仅比长度：长度变长也可能是"换了更长的一份"，
        # 仅比长度抓不到（``段1。段2。`` → 更长的六段正文就属这种）。
        # 代价是每次一次字符串比较（正文几 KB，可忽略）。
        if _BODY_DELTA_MODE and not text.startswith(self._body_text):
            self.replace_body(text)
            return
        n = len(self._body_text)
        if not force:
            grew = len(text) - n
            if (now - self._last_body_at) < _BODY_INTERVAL and \
                    grew < _BODY_MIN_CHARS:
                return
        # 本次要落库的片段 = text[上次游标:]
        piece = text[n:]
        self._last_body_at = now
        self._body_text = text
        if _BODY_DELTA_MODE:
            # 增量模式：只在确有新增时写（避免空片段刷库）
            if not piece:
                return
            store.append_event(self.task_id, "body", {"delta": piece})
        else:
            store.append_event(self.task_id, "body", {"text": text})
        # 首个正文片段落库 = T2（TTFT 的**写侧**口径，读侧再加 ≤1 个轮询周期）。
        timing.mark(self.task_id, timing.T2, chars=len(piece))
        self._note_first_event()

    def replace_body(self, text: str) -> None:
        """**作废重来**：丢弃之前所有已落库的增量，以 ``text`` 为新的全文起点。

        用途：``on_replace`` —— 流式产出不可用时，``run_agent`` 会用非流式兜底
        重取一份**完整正文**并要求整体替换已显示内容。

        ⚠️ 增量模式下这是**必须单独表达**的操作：若直接复用 :meth:`body`，
        读侧会把新正文**追加**在旧的半截回答后面，用户看到的是"两份内容拼在一起"
        —— 这比不替换更糟。故写一条带 ``reset`` 标记的事件，
        读侧（``store.latest_body_snapshot``）见到它即清空累积缓冲。
        """
        # ⭐ 第 69 轮：替换也要过滤（否则"兜底重取一份完整正文"会把禁句重新写回来）。
        text = output_filter.clean_lead(text)
        self._last_body_at = time.time()
        self._body_text = text
        if not text:
            # 空正文：也要让读侧清空（否则会留着已作废的旧内容显示）。
            if _BODY_DELTA_MODE:
                store.append_event(self.task_id, "body", {"reset": True})
            return
        if _BODY_DELTA_MODE:
            store.append_event(self.task_id, "body",
                               {"delta": text, "reset": True})
        else:
            store.append_event(self.task_id, "body", {"text": text})
        # 整体替换同样是"正文到达界面"（且它一定≥首块），故也记 T2（first-wins）。
        timing.mark(self.task_id, timing.T2, chars=len(text), via="replace")
        self._note_first_event()

    # ---- 思维链（思考中面板，绝不进正文）----
    def think(self, text: str) -> None:
        """写入**思维链增量**（``reasoning_content``）—— 只喂养"思考中"面板。

        ⚠️ **这一路永远不能进正文**。它和 :meth:`body` 是两条独立的通道：

        ==================== ====================== ======================
        维度                  正文 ``body``           思维链 ``think``
        ==================== ====================== ======================
        数据来源              ``content``            ``reasoning_content``
        是否过 ``output_filter``  是（三层防线之一）      否（见下）
        节流                  0.12s / 24 字           0.35s / 80 字
        是否参与 ``finish_body``/核查/导出  是             否
        ==================== ====================== ======================

        为什么本方法**不做** ``output_filter`` 清洗：
        ``output_filter`` 的规则是"删掉不该出现在**正文**里的元话语/决策话术"。
        思维链的本质就是内部语言（"我该不该调工具""用户想要什么"），把它们
        洗掉等于把思考面板清空 —— 那正好又变回白屏。**只要它没进正文，
        就不算泄露**；而它确实进不了正文：正文只由 ``body()`` 写。

        ``text`` 是**单次 LLM 调用的累积思维链**（调用方传完整 buffer）。
        多次调用之间 buffer 清零，故以"新文本是否以上次文本为前缀"为界：
        - 是前缀 → 落增量片段 ``text[len(self._think_text):]``；
        - 不是前缀 → 说明换了新的一次调用，把这段**整体**作为新片段追加。
        读侧（``store.fold_body_events``）按序拼接，界面因此能连续看到
        "第一次思考 → 第二次思考"，而不会错位。
        """
        text = str(text or "")
        if not text:
            return
        now = time.time()
        prev = self._think_text
        piece = text[len(prev):] if text.startswith(prev) else text
        if not piece:
            return
        if (now - self._last_think_at) < _THINK_INTERVAL and \
                len(piece) < _THINK_MIN_CHARS:
            return
        self._last_think_at = now
        self._think_text = text
        store.append_event(self.task_id, "think", {"delta": piece})
        # 思维链也是"界面有东西可看"，故也参与 T1b（首条事件落库）。
        self._note_first_event()

    # ---- 规划 ----
    def plan(self, plan) -> None:
        if not plan:
            return
        items = list(plan)
        store.append_event(self.task_id, "plan", {"plan": items})
        # 任务规划消息（分型；**不与正文混写**，界面据此单独渲染"规划"块）。
        if self.session_id:
            titles = [str(getattr(p, "description", None) or p) for p in items]
            store.append_message(
                self.session_id, store.ROLE_PLAN,
                "；".join(titles)[:2000] or f"共 {len(items)} 步",
                task_id=self.task_id,
                meta={"kind": "plan", "steps": len(items)},
            )

    # ---- 收尾 ----
    def finish_body(self, text: str) -> None:
        """最后一版正文**强制写入**（不受节流影响，保证结果完整）。"""
        if text:
            self.body(text, force=True)
        # T3 = 正文结束（最后一个字已可读）。**在这里打点而不是调用点**：
        # 失败/取消路径不会走到这里，于是"没有 T3"本身就说明"正文没跑完"。
        timing.mark(self.task_id, timing.T3, chars=len(text or ""))


# ---------------------------------------------------------------------------
# 后台执行
# ---------------------------------------------------------------------------

def submit(task_id: int, *, session_id: str, prompt: str,
           files: dict[str, bytes] | None = None,
           auto_ingest: bool = False,
           history: list[dict] | None = None,
           run_agent_fn=None,
           finalize_fn=None,
           on_done=None) -> bool:
    """启动后台执行。返回是否**真的启动了新线程**。

    ``run_agent_fn`` 允许注入（测试用替身），默认从 ``agent_core`` 取。

    ``finalize_fn(result)`` 在**工作线程里**、模型跑完之后被调用，返回一个
    dict 用于回填审查类结果（依据 / Guard / 可信度 / 方案预审）。
    默认实现用 :func:`_default_finalize`（纯数据，无 Streamlit 依赖）。
    之所以做成可注入：这些是**科研审查口径**（业务逻辑），不属于任务机制——
    将来口径调整时只换这个函数，任务机制不动。

    ``on_done(task_id, result, error)`` 在**工作线程里**被调用——
    因此它**绝对不能**碰 ``st.session_state``（见模块头注释）。

    ⚠️ **防重复启动**：同一 task_id 已有活跃线程时直接返回 False，
    保证"按钮连点"不会启动两次模型调用（需求第四.3 第 10 条）。
    """
    if is_running(task_id):
        return False

    # T0 = 点击发送。**在启动线程之前**打点（这条路径就是"用户按下发送"到
    # "线程真的开跑"的全部开销 —— 含建线程、以及调用方在 submit 之前做的事）。
    timing.begin(task_id)
    timing.mark(task_id, timing.T0, prompt_chars=len(prompt or ""),
                files=len(files or {}), history=len(history or []))

    thread = threading.Thread(
        target=_run,
        name=f"ahau-task-{task_id}",
        kwargs=dict(task_id=task_id, session_id=session_id, prompt=prompt,
                    files=dict(files or {}), auto_ingest=auto_ingest,
                    history=list(history or []),
                    run_agent_fn=run_agent_fn, finalize_fn=finalize_fn,
                    on_done=on_done,
                    # ⚠️ 2026-12-02 公网部署：**在开线程这一刻**捕获数据作用域，
                    #    由工作线程自己重设（见 _run）。``threading.local`` 不会
                    #    跨线程传递 —— 不捕获的话，工作线程会读写**非隔离**的那套
                    #    路径，于是"某个会话提的问题、写的库"跑到全实例共享的位置上，
                    #    正是要防的串扰。
                    scope=config.data_scope()),
        daemon=True,   # 进程退出时不阻塞关闭；遗留任务由 recover_stale 处理
    )
    _register(task_id, thread)
    thread.start()
    return True


def _default_finalize(result, *, prompt: str = "", task_id: int | None = None) -> dict:
    """默认收尾：汇总依据 + Guard 核查 + 可信度 + 方案预审 + 统计图规格 + 报告导出。

    ⚠️ 只 import **无 UI 依赖**的模块（``guard`` / ``credibility`` / ``task_result``
    / ``ui_export``）。绝不在工作线程里 import ``ui_render``／``views``
    （它们顶部 import streamlit）。

    ``prompt`` / ``task_id`` 可选：默认实现需要它们来构造报告记录与文件名；
    测试替身与外部探针按旧签名 ``_default_finalize(result)`` 调用时，
    二者取默认值（不导出报告，因为默认下没有 ``save_report`` 登记）。
    """
    from dataclasses import asdict

    from guard import guard
    from credibility import assess as assess_credibility
    from task_result import (charts_of, cite_of, collect_evidence, plan_of,
                             protocol_of, reports_requested)

    tool_results = list(getattr(result, "tool_results", None) or [])
    evidence = collect_evidence(tool_results)
    evidence_saved = ([{**e, "citation": cite_of(e)} for e in evidence]
                      if evidence else [])

    merged = ({"success": True, "results": tool_results} if tool_results else None)
    # ⚠️ 这两步都在**正文已经可读之后**才跑（任务书 §二 要求"正文必须先于后处理"）。
    #    打点分列，才能证明它们**没有**挡住首字（T3 一定早于这两段的结束）。
    with timing.span(timing.thread_key(), "post.guard") as _g:
        report = guard(getattr(result, "raw", "") or "",
                       evidence=evidence, tool_result=merged)
        _g["chars"] = len(getattr(result, "raw", "") or "")
    with timing.span(timing.thread_key(), "post.credibility"):
        cred = assess_credibility(evidence=evidence,
                                  guard_report=report.to_dict(),
                                  tool_results=tool_results,
                                  answer=getattr(result, "raw", "") or "")
    charts = charts_of(tool_results)

    # ---- F 块：报告导出（save_report）----
    # ⚠️ 落盘**在这里**而不是 `_exec_step`：六段结论此刻才齐（见 save_report
    # 分支的说明）。用**完整记录**导出，得到的才是"有结论的报告"而非半成品。
    reports: list[dict] = []
    if reports_requested(tool_results):
        try:
            from ui_export import save_report_files

            record = {
                "user_input": prompt,
                "channel": getattr(result, "channel", None),
                "raw": getattr(result, "raw", "") or "",
                "sections": getattr(result, "sections", None),
                "steps": [asdict(s) for s in (getattr(result, "steps", None) or [])],
                "plan": plan_of(result),
                "evidence": evidence_saved,
                "retrieval": getattr(result, "retrieval", None),
                "guard": report.to_dict(),
                "credibility": cred.to_dict(),
                "protocol": protocol_of(tool_results),
                "charts": charts,
                "status": "completed",
            }
            with timing.span(timing.thread_key(), "post.export"):
                reports = save_report_files(record, task_id=task_id)
        except Exception as exc:  # noqa: BLE001 - 导出失败不该让任务失败
            reports = [{"format": "*", "name": None, "size": 0,
                        "error": f"{type(exc).__name__}: {str(exc)[:80]}"}]

    return {
        "evidence": evidence_saved,
        "guard_report": report.to_dict(),
        "credibility": cred.to_dict(),
        "protocol": protocol_of(tool_results),
        "charts": charts,
        "reports": reports,
    }


def _persist_partial(writer: "_EventWriter", task_id: int) -> None:
    """失败 / 取消时**保留已经跑完的部分成果**（V3 阶段四 · #323）。

    背景（真实缺口，见 ``store.save_failed_progress`` docstring）：
    改造前失败路径连 ``steps`` 都不写 —— 界面只能给一句"执行失败"，
    答不出任务书 §六.4 要求的"是否已经完成部分工作 / 是否保留中间结果"。

    落两样东西，都取自**真实事件**（不编造）：
      · ``steps`` —— 已经跑完的步骤（内存里的 ``writer.step_items``）；
      · ``raw``   —— **折叠后**的当前正文（``task_events`` 里的 ``body`` 事件）。

    ⚠️ 绝不让本函数影响收尾：任何异常都吞掉（保留成果是"加分项"，
    不该因为它失败而让任务卡在 running）。
    """
    try:
        steps = list(getattr(writer, "step_items", None) or [])
        # 正文 = 该任务全部 body 事件的**折叠结果**（不是"最后一条"）。
        # ⚠️ body 事件自 2026-11-26 起是增量格式，只取最后一条会只剩一个片段，
        # 导致失败/取消时保留的中间结果几乎为空。折叠口径统一在 store。
        body = store.fold_body_events(store.list_events(task_id, ("body",)))
        store.save_failed_progress(task_id, steps=steps or None, raw=body or None)
        if steps or body:
            store.append_event(
                task_id, "partial",
                {"steps": len(steps), "body_chars": len(body)},
            )
    except Exception:  # noqa: BLE001 - 保留成果失败不得影响收尾
        pass


def _sync_mcp_tools() -> None:
    """把**已授权**的 MCP 工具按库里当前状态登记一遍（阶段 3D 接线点）。

    ⚠️ 为什么必须在**工作线程里、``run_agent`` 之前**做，而不是在设置页做：
    ``run_agent`` 在一次调用里就把工具表快照交给模型，之后再登记模型也看不见
    （要等下一轮）。而"刚在设置页授权完 → 回到助手页提问"是最正常的用法，
    所以这一步必须落在**这一轮真正开始执行**的那一刻。

    ⚠️ 为什么这里只做 ``ensure_synced()``（版本没变就跳过）而不是无条件全量同步：
    无条件同步等于每提一个问题都去连一遍所有已启用的 Server，既慢又吵
    （对端会看到一串无谓连接）。

    ⚠️ 失败**不阻断任务**、也**不记进任务轨迹**，这不是"静默"：
    MCP 是**附加能力**，对端连不上不该让用户的问题跑不了；而失败原因已经
    如实写进 ``mcp_servers.last_ok / last_error``，在设置页的 MCP 分区里
    直接看得到（含具体原因），用户能据此去修。把它塞进任务轨迹反而会让
    "任务失败"与"某个外部服务连不上"混成一条时间线，误导判断。
    """
    try:
        from app.mcp import service       # noqa: PLC0415 - 延迟导入，避免与页面成环
        service.ensure_synced()
    except Exception:                     # noqa: BLE001 - 附加能力不得拖垮主任务
        return


def _run(*, task_id: int, session_id: str, prompt: str,
         files: dict[str, bytes], auto_ingest: bool,
         history: list[dict], run_agent_fn=None, finalize_fn=None,
         on_done=None, scope: str | None = None) -> None:
    """工作线程主体：执行 Agent → 写事件 → **完整收尾（含审查）**。

    ⚠️ 本函数运行在**非 Streamlit 线程**里。
    所有 I/O 只经 ``store`` / ``task_manager``；绝不触碰 session_state。

    ⚠️ ``scope``（2026-12-02 公网部署）：发起方在开线程时捕获的数据作用域。
        **必须在任何 I/O 之前重设**——否则本线程读写的是全实例共享的那套路径
        （库/索引/上传件），会话之间就串了。这也是本函数**第一件事**就是
        ``set_data_scope`` 的原因。
    """
    config.set_data_scope(scope)
    writer = _EventWriter(task_id, session_id)
    result = None
    error: str | None = None
    #: 「本线程是被取消而结束的」标志。取消是**预期的安全中止**：
    #: 不写 error 事件（否则界面渲染成"执行失败"），只在收尾标 TASK_CANCELLED。
    cancelled = False
    task_manager.start(task_id)
    # 把"本线程在给哪个任务干活"登记进 timing 的线程局部变量 —— 之后
    # ``app/llm.py`` / ``agent_core.py`` 这些深层模块不必多接 task_id 参数
    # 就能把耗时记进同一份账本（见 timing.set_thread_key 的说明）。
    timing.set_thread_key(task_id)
    # T1 = 界面第一次出现反馈。口径 = **任务状态变 running 落库的那一刻**
    # （界面轮询到它就会出现"正在执行"），是"链路能保证的最早可渲染信号"。
    timing.mark(task_id, timing.T1, via="task_status")

    # ⭐ 2026-12-01 第 66 轮 BUG-005：**后端也必须校验"必需输入"**。
    #
    # 为什么前端拦了还要在这里拦一次：前端拦的是**界面这条路**，而任务是
    # "先落库、后台线程执行"的形态 —— 旧页面（升级前打开、还没刷新）、
    # 直接调 ``task_worker.submit`` 的脚本、以及任何绕过 UI 的入口都能提交。
    # 一旦漏进来，用户付出的代价是**一次真实的模型调用**，换回一句
    # "没有收到文件"的空回答（E-05 的现场）。
    #
    # ⚠️ 判据与前端**同一份实现**（``input_guard``），不在这里另写一套；
    #   这里只传"措辞"一个来源（前端还额外传入口声明，后端拿不到那个上下文）。
    # ⚠️ 失败要**如实落库**（error 事件 + TASK_FAILED），不能静默 return：
    #   任务书 §一.4「禁止静默失败」，界面也能因此显示"为什么没跑"。
    if run_agent_fn is None:
        # ⚠️ 只在**真实执行路径**校验：``run_agent_fn`` 非空 = 测试替身，
        #   它自带输入，走真实网络/模型的只有这一支。
        import input_guard  # noqa: PLC0415 - 延迟导入：与页面共用同一判据

        _ok_input, _why_input = input_guard.check_task_input(prompt, files)
        if not _ok_input:
            try:
                store.append_event(task_id, "error", {"error": _why_input})
            except Exception:  # noqa: BLE001 - 记错误失败也不能让线程带异常退出
                pass
            task_manager.finish(task_id, error=_why_input, session_id=session_id)
            if on_done is not None:
                try:
                    on_done(task_id, None, _why_input)
                except Exception:  # noqa: BLE001 - 回调失败不影响任务最终状态
                    pass
            return

        from agent_core import run_agent as run_agent_fn  # noqa: PLC0415

    # ---- 取消检查包装：每次回调都看一次"用户是否已取消" ----
    # 协作式取消：不强行杀线程（Python 做不到安全终止阻塞中的调用），
    # 而是在每次回调时检查状态，发现已取消就**立刻抛 TaskCancelled**，
    # 让它在 agent_core 内部逐层穿透、立即停止推进（V3 阶段四"停止执行"）。
    #
    # ⚠️ 为什么是"抛异常穿透"而不是"回调里 return 让上层自己判断"：
    # 上层有多处 `except BaseException` 会把异常降级成"循环正常收尾/综合失败
    # 回退非流式"—— 那样用户点了停止，后台**还会继续跑完并再花一次模型请求**。
    # 因此 agent_core 各处已显式重抛取消（见 `_is_cancel_stop` 守卫）。
    def _cancelled() -> bool:
        return task_manager.is_cancelled(task_id)

    from agent_core import TaskCancelled, release_llm_hooks  # noqa: PLC0415 - 延迟导入避免循环

    def _gate() -> None:
        """回调入口的取消闸门：已取消即抛（穿透 agent_core 各层 till worker）。"""
        if _cancelled():
            raise TaskCancelled()

    def _on_phase(key: str) -> None:
        writer.phase(key)
        _gate()

    def _on_step(step) -> None:
        writer.step(step)
        _gate()

    # ---- 流式缓冲：**每次调用独立的闭包变量** ----
    # ⚠️ 刻意不用模块级变量：多个任务线程并发时会互相覆盖缓冲，
    # 导致 A 任务的正文被拼进 B 任务。（这是并发安全的硬要求。）
    stream_buf: list[str] = []
    # 取消检查节流计数器：``on_delta`` 是**高频**回调（每个字符块一次），
    # 若每次都查库会成为 SQLite 热点。每 ``_CANCEL_CHECK_EVERY`` 个增量查一次
    # ——最坏情况下取消的响应延迟 ≈ 该数量的增量（实测单增量几十毫秒）。
    delta_since_check = 0

    def _on_delta(delta: str) -> None:
        nonlocal delta_since_check
        stream_buf.append(delta)
        writer.body("".join(stream_buf))
        delta_since_check += 1
        if delta_since_check >= _CANCEL_CHECK_EVERY:
            delta_since_check = 0
            _gate()

    def _on_replace(full_text: str) -> None:
        # 流式作废、整体替换（``run_agent`` 在流式不完整时会走这条）
        # ⚠️ 必须走 replace_body（不能用 body）：增量模式下 body 是"追加"语义，
        # 会把新全文接在旧的半截回答后面。见 replace_body 的说明。
        stream_buf.clear()
        stream_buf.append(full_text)
        writer.replace_body(full_text)
        _gate()

    # ---- 思维链缓冲（"思考中"面板的数据源）----
    #: 思维链也有"每次 LLM 调用一份"的语义，故与 ``stream_buf`` 同样做成
    #: **闭包内变量**，并发任务之间不互相污染（同 ``stream_buf`` 的硬要求）。
    think_buf: list[str] = []

    def _on_think(delta: str) -> None:
        """``reasoning_content`` 增量 → ``think`` 事件（**不进正文**）。

        与 :func:`_on_delta` 的差别：
          · 不做取消节流以外的额外动作（思维链更长更碎，节流交给 writer.think）；
          · 掉线/异常一律吞掉：思维链只是"进度可见性"，它出问题**绝不能**
            影响正文与任务结果（``_gate`` 仍会抛取消，那是必须穿透的）。
        """
        think_buf.append(delta)
        writer.think("".join(think_buf))

    # ---- 取消探针：让**非流式阻塞调用**也能被立刻中止（2026-11-25 补）----
    #
    # 上面几个 ``_on_*`` 只在**有回调发生时**才有机会检查取消；而非流式调用
    # （含流式失败后的兜底重取）是**整段阻塞、零回调**的 —— 任务 #11 实测
    # 在 14:33:19 后静默 362.87 秒，此期间用户点「停止执行」按不动。
    # 故把 ``_gate`` 作为**探针**交给 ``app.llm``：它在阻塞等待的间隙轮询，
    # 命中即抛 ``TaskCancelled`` → 立刻离开等待、立即收尾。
    #
    # 边界（如实）：探针让**任务**立刻停，但**掐不断**那个已发出的 HTTP 请求。
    from app import llm as _llm_mod  # noqa: PLC0415 - 延迟导入避免循环

    _llm_mod.set_cancel_probe(_gate)

    # ---- MCP 外部工具接入（阶段 3D）：必须在 run_agent 之前 ----
    _sync_mcp_tools()

    # ⚠️ ``on_thinking`` 是**新增**的可选回调：只在被测函数真的收它时才传。
    # 直接硬传会让历史测试替身（形如 ``def fake(prompt, files, on_step, ...)``）
    # 因为"多了一个未知关键字"而整体 TypeError —— 那是测试替身的问题，
    # 不该让真实执行路径为它让路，故这里按签名探测（而不是 try/except TypeError，
    # 后者会把替身内部的 TypeError 也误判成"不支持"）。
    _run_kwargs = dict(
        files=files,
        on_step=_on_step,
        on_phase=_on_phase,
        on_delta=_on_delta,
        on_replace=_on_replace,
        auto_ingest=auto_ingest,
        history=history,
    )
    try:
        _sig = inspect.signature(run_agent_fn)
    except (TypeError, ValueError):          # 某些内建/包装对象拿不到签名
        _sig = None
    _accepts_think = _sig is not None and (
        "on_thinking" in _sig.parameters
        or any(p.kind is inspect.Parameter.VAR_KEYWORD
               for p in _sig.parameters.values())
    )
    if _accepts_think:
        _run_kwargs["on_thinking"] = _on_think

    try:
        result = run_agent_fn(prompt, **_run_kwargs)
    except BaseException as exc:  # noqa: BLE001 - 线程里必须兜住一切
        # ⚠️ 取消穿透到这里时，``run_agent`` 内的钩子卸载被跳过了 —— 兜底清理，
        # 否则记账钩子残留在 app.llm 全局上，污染同进程后续任务/测试。
        # （``release_llm_hooks`` 同时清掉取消探针，见其文档。）
        release_llm_hooks()
        if _cancelled():
            # 取消是**预期的安全中止**，不是故障：不写 error 事件（那会让界面
            # 把它渲染成"执行失败"），交由下面的收尾分支标 TASK_CANCELLED。
            cancelled = True
        else:
            error = f"{type(exc).__name__}: {exc}"
            try:
                store.append_event(task_id, "error",
                                   {"error": error,
                                    "trace": traceback.format_exc()[-1500:]})
            except Exception:  # noqa: BLE001 - 记错误失败也不能让线程带异常退出
                pass
    else:
        # ⚠️ 这个 ``else`` 必须**属于外层 try**（与 ``except BaseException`` 同级）。
        # 早先这里缩进错位、被挂到内层 ``try: append_event`` 上，后果是
        # **正文末次快照与任务规划都不会写入**——刷新后恢复不出完整结果。
        # ⭐ 2026-12-02 第 69 轮（v2 §附 2）：**先把"内部决策"从正文里清掉，再落库**。
        #    改的是 ``result.raw`` 本身（而不是只清洗 writer 的入参），因为
        #    ``record["raw"]`` 会被导出报告、可信度评估、审查回执一起用 ——
        #    只清界面不清导出，就会出现"界面干净、导出的 Word 里带着禁句"。
        #    ``clean_lead`` 幂等，与 :meth:`_EventWriter.body` 内的清洗叠加无副作用。
        result.raw = output_filter.clean_lead(getattr(result, "raw", "") or "")
        # 末次正文强制落盘（保证刷新/切页后能恢复完整结果）。
        writer.finish_body(result.raw)
        # 任务规划在**结束时**一次性写入：``run_agent`` 没有"规划完成"回调，
        # 规划随 ``AgentResult.plan`` 一起返回，因此这里是唯一正确的落点。
        writer.plan(getattr(result, "plan", None))

    # ---- 收尾：取消优先于成功（用户已经取消，就不该再标成功）----
    try:
        if cancelled or _cancelled():
            # 取消：**保留已跑完的步骤与已流出的正文**（任务书 §六.3
            # "不会误删已经生成的历史内容" + §六.4"是否保留中间结果"）。
            _persist_partial(writer, task_id)
            store.set_task_status(task_id, store.TASK_CANCELLED)
        elif error:
            _persist_partial(writer, task_id)
            task_manager.finish(task_id, error=error, session_id=session_id)
        else:
            # 审查类结果在同一线程里算完再落库 —— 这样**任务一旦收尾，
            # 数据库里就是完整可读的最终态**，不依赖界面是否回来
            #（否则界面没回来，任务会永远卡在 running）。
            finalized = {}
            # ⚠️ 注入的 ``finalize_fn``（测试替身）签名只收 ``result`` ——
            # 故仅在**走默认实现**时补传 prompt / task_id（导出报告需要它们
            # 构造记录与文件名）。这样既有替身契约逐字不变。
            use_default = finalize_fn is None
            fn = finalize_fn or _default_finalize
            # V3 阶段四：科研审查（Guard / 可信度 / 方案预审）是**真实运行**的一段
            # 工作（在收尾里同步跑完再落库），此时如实发"正在进行科研审查"。
            # ⚠️ 顺序说明：它在"生成结果"之后（`run_agent` 已返回、综合已完成），
            # 与任务书列表顺序相反 —— 按"状态须来自真实执行事件"以真实顺序为准。
            # 常量从 agent_core 引用（**不写死字面量**），避免将来改名时两处漂移。
            from agent_core import PHASE_REVIEW  # noqa: PLC0415 - 延迟导入避免循环
            writer.phase(PHASE_REVIEW)
            try:
                if use_default:
                    finalized = fn(result, prompt=prompt, task_id=task_id) or {}
                else:
                    finalized = fn(result) or {}
            except Exception as exc:  # noqa: BLE001 - 审查失败不该让任务失败
                store.append_event(task_id, "warn",
                                   {"warn": f"审查汇总失败：{exc}"})
            task_manager.save_guard(
                task_id,
                evidence=finalized.get("evidence"),
                guard_report=finalized.get("guard_report"),
                credibility=finalized.get("credibility"),
                protocol=finalized.get("protocol"),
                charts=finalized.get("charts"),
                reports=finalized.get("reports"),
            )
            task_manager.finish(task_id, result=result, session_id=session_id)
    except Exception:  # noqa: BLE001
        pass

    # T4 = 全部后处理结束（Guard 核查 / 可信度评级 / 审查回执都已落库）。
    # 打在**所有分支之后**：失败/取消也要有一条，否则"总耗时"会被低估。
    _status = ("cancelled" if cancelled else "failed" if error else "completed")
    timing.mark(task_id, timing.T4, status=_status)
    _tr = timing.finish(task_id)
    if _tr is not None:
        _snap = _tr.snapshot()
        try:
            # 一次性把整份账本写进日志（`[timing] summary` 一行），
            # 供人工/grep 回看；不写库（打点不该污染任务数据）。
            timing._emit({"t": "summary", "task": task_id, "status": _status,
                          **_snap})
        except Exception:  # noqa: BLE001 - 打点绝不影响收尾
            pass
    timing.set_thread_key(None)

    if on_done is not None:
        try:
            on_done(task_id, result, error)
        except Exception:  # noqa: BLE001 - 回调失败不影响任务最终状态
            pass


def wait(task_id: int, timeout: float | None = None) -> None:
    """等待任务线程结束（供测试与收尾使用）。"""
    with _LOCK:
        t = _THREADS.get(task_id)
    if t is not None:
        t.join(timeout)


def active_threads() -> int:
    """当前活跃的工作线程数（供性能与稳定性观测）。"""
    return _alive_count()
