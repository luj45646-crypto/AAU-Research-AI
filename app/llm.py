"""模型通道：统一封装 OpenAI 兼容接口（学校平台优先，备用通道可切换）。

设计原则：
- base_url / api_key / model **不硬编码**，统一经 config.py 读取；
  读取优先级：真实环境变量 > 用户配置目录 config.json > 项目 .env > 默认值。
  这样分发给他人时，对方可在界面里自行填写自己的通道与密钥；
- 本模块**不挑平台**：只要兼容 OpenAI 的 /v1/chat/completions 即可，
  学校平台、DeepSeek、智谱、硅基流动等都能直接接。
- 主通道失败时自动切换到备用通道（若已配置）；
- 单次调用带超时与重试，避免演示现场卡死。
"""
from __future__ import annotations

import hashlib
import queue
import threading
import time
from dataclasses import dataclass

import config
from app import timing


def _prompt_chars(messages: list[dict]) -> int:
    """输入规模（字符数）。**只为打点**：输入越大预填充越久，
    "首字慢"必须先分清是"思维链长"还是"输入太大"。"""
    total = 0
    for m in messages or []:
        c = m.get("content")
        if isinstance(c, str):
            total += len(c)
        elif isinstance(c, list):
            for part in c:
                if isinstance(part, dict):
                    total += len(str(part.get("text") or ""))
        total += len(str(m.get("role") or ""))
    return total


def _sdk():
    """延迟导入 OpenAI SDK，返回 ``(OpenAI, Timeout)``。

    ⚠️ 为什么**必须**延迟（2026-11-29 首屏提速，实测数据驱动）：
    ``import openai`` 冷启动 ≈ **2.4 s**（其中 ``openai.types`` 独占 2.2 s），
    而**首屏渲染 / 页面切换 / 看历史记录一次请求都不发** —— 它只在真正要调
    模型时才需要（本文件仅两处构造 client：非流式与流式）。
    原先放模块顶层，等于把 2.4 s 强加给每一次冷启动。

    语义**逐字不变**：仍然是官方 SDK、仍然 ``max_retries=0``（见各调用点注释），
    只是把导入时刻从"导入本模块"推迟到"第一次构造客户端"。
    """
    from openai import OpenAI, Timeout  # noqa: PLC0415 - 刻意延迟，勿上提

    return OpenAI, Timeout

#: 单次 HTTP 请求超时（秒）。**可经 config.py 的 ``LLM_TIMEOUT`` 覆盖**。
#:
#: ⚠️ 60 → 180 → **300**（两次上调都源于真实运行暴露的缺陷）：
#: 本项目模型是**推理模型**，思维链与正文**共用输出预算**，且综合阶段 prompt
#: 含约 12000 字符原文证据（≥6000 prompt token）。
#: - 60s：实测综合调用直接 ``Request timed out``，异常上抛 → 整个 ``run_agent`` 崩溃；
#: - 180s：仍不够 —— 实测 mat-002 连续两轮在综合阶段超时（其中一轮账面 544s，
#:   因 SDK 隐式重试，见下行 ``max_retries=0`` 说明）；
#: - **同参数流式调用实测仅 55.9s**（思维链 8068 / 正文 9043 完整）——
#:   说明**瓶颈在"非流式要等整个思维链生成完才返回"**，而非模型本身慢。
#:   故超时须给足非流式的这一等待窗口。这类耗时不是"通道故障"，
#:   而是"任务本身较重"，仍可经配置调小。
DEFAULT_TIMEOUT = config.get_float("LLM_TIMEOUT", 300.0)
DEFAULT_MAX_RETRIES = 2

#: ---- 流式请求专用超时（与 ``DEFAULT_TIMEOUT`` 的**语义完全不同**）----
#:
#: ⚠️ 为什么必须区分开（2026-11-25 真实运行暴露，任务 #11 全程 471 秒）：
#: ``LLM_TIMEOUT=300`` 是**非流式**语义（"整个响应最多等 300 秒"）。把它套到
#: **流式**请求上会出事 —— 流式的读超时是「**两个数据块之间的最大间隔**」，
#: 一旦通道侧中断（连接半开、未发结束帧），客户端会**死等满 300 秒**才报错。
#:
#: 实测证据（任务 #11，`task_events` 逐条时间戳）：
#:   14:33:19.203  body 1407 字 ← 流式正文吐到这里**突然中断**
#:   （静默 362.872 秒，界面只剩静态"正在生成结果"）
#:   14:39:22.075  body 2515 字 ← 非流式兜底重取成功、整体替换
#: 分解：**300（死等读超时）+ 62.87（非流式兜底）= 362.87 秒**，与实测精确吻合。
#: 其中 300 秒是**纯无效等待**：连接早已断，只是在等超时表跑完。
#:
#: 关键认知：流式**只要有块在到达就不会超时** —— 推理模型的思维链走
#: ``delta.reasoning_content``，同样算数据块（实测首字前 38 秒内有持续思维链块）。
#: 因此这个读超时可以远小于 300：**连续 N 秒一个块都没有 = 通道确实已断**。
#:
#: 取值权衡：120 秒留足"长思维链 + 通道抖动"的余量（实测同参流式全程仅 55.9 秒，
#: 首字前最长实测 38 秒），同时把无效等待从 300 秒压到 120 秒（**省 180 秒**）。
#: 判"通道已死"宁可保守：调小会误杀仍在思考的慢通道，调大则回到"看着像卡死"。
STREAM_READ_TIMEOUT = config.get_float("LLM_STREAM_READ_TIMEOUT", 120.0)
#: 流式的连接/写入/取池超时（与读超时分开：连接握手不该占 120 秒）。
STREAM_CONNECT_TIMEOUT = config.get_float("LLM_STREAM_CONNECT_TIMEOUT", 30.0)


def _stream_timeout(overall: float | None = None):
    """流式请求的**细粒度**超时对象。

    为什么不用一个 float：单一 float 会把"连接/写入/读块间隔"全绑成同一个值，
    而它们的合理量级差一个数量级（连接 30s vs 读块间隔 120s）。
    ``overall`` 传入时取**较小者**作为读超时 —— 尊重用户显式调小的配置，
    但**绝不允许**把读超时放大回 300（那正是本次要修的缺陷）。
    """
    read = STREAM_READ_TIMEOUT
    if overall:
        read = min(float(overall), STREAM_READ_TIMEOUT)
    _, Timeout = _sdk()
    return Timeout(connect=STREAM_CONNECT_TIMEOUT, read=read,
                   write=STREAM_CONNECT_TIMEOUT, pool=STREAM_CONNECT_TIMEOUT)

#: ---- 非流式请求专用超时（与流式**同源**，但读窗口语义不同）----
#:
#: ⚠️ 为什么非流式也必须拆开（2026-12-02 线上故障诊断确认的缺陷）：
#: 本函数出现之前，``chat()`` 把 ``timeout``（默认 300.0 的**裸 float**）直接交给
#: ``OpenAI(...)``。SDK/httpx 对单个 float 的处理是**同时赋给四类超时**
#: （connect / read / write / pool）—— 已实测：
#:   ``Timeout(300.0) -> connect=300.0 read=300.0 write=300.0 pool=300.0``
#: 于是**连接**超时也成了 300 秒。只要 TCP 握手被静默丢弃（网关丢包、跨境链路
#: 被切断、白名单只放行特定源地址），客户端就会死等满 300 秒才报错，而这段时间
#: 界面只显示"正在思考中"—— 用户只能判定为"卡死"。
#:
#: 实测证据（本地"接受连接、永不回包"的静默通道，复现的是真实故障形态）：
#:   · 非流式 传入 12s  → 实际等待 13.8s（⇒ 没有独立的连接上限）
#:   · 非流式 **不传**  → **75 秒仍未返回**（生产默认 300，即最长挂 5 分钟）
#:   · 流式   传入 12s  → 实际等待 12.0s（⇒ 早就有 30s 连接上限）
#: 即：流式那条路在 2026-11-25 已按 `_stream_timeout` 修好，**非流式漏修了**。
#: 而 ``chat()`` 才是**第一个被调用的**通道（``plan`` 规划阶段走它，见
#: ``agent_core`` 的 ``_call_stable``），所以线上"简单问答卡死"首先卡在这里。
#:
#: 口径（与流式的差异必须显式，不能混用）：
#:   · ``connect``：固定取 ``STREAM_CONNECT_TIMEOUT``（30s）—— 握手不该等 5 分钟；
#:   · ``read``：**保持**传入的 ``overall``（默认 300s）—— 非流式要等"整个响应
#:     生成完"才返回（见上方 ``DEFAULT_TIMEOUT`` 的 60→180→300 三次上调记录），
#:     综合阶段的原始证据 prompt 大、思维链长，把读窗口一并压小会把**正常调用**
#:     误杀成超时。故这里只压连接，不压读。
#:   · 传入值比 30 小（有人显式调小时）取传入值，尊重显式配置。
def _sync_timeout(overall: float | None = None):
    """非流式请求的**细粒度**超时对象（连接短、读窗口长）。"""
    _, Timeout = _sdk()
    try:
        total = float(overall) if overall else float(DEFAULT_TIMEOUT)
    except (TypeError, ValueError):
        total = float(DEFAULT_TIMEOUT)
    return Timeout(connect=min(STREAM_CONNECT_TIMEOUT, total),
                   read=total,
                   write=STREAM_CONNECT_TIMEOUT,
                   pool=STREAM_CONNECT_TIMEOUT)


#: ---- 空正文（思维链吃光输出预算）重试的**目标上限** ----
#:
#: ⚠️ 原实现把"空回复重试"的封顶写死为 ``8000``（2026-11-20 真实复现推翻其正确性）：
#: 用与生产逐字一致的 synth messages（约 14687 字符）实测三次：
#:   ``max_tokens=6000`` → finish=length，思维链 10745 字符，正文 5603 字符（被截断）
#:   ``max_tokens=8000`` → finish=length，思维链 21344 字符，**正文 0 字符**
#:   ``max_tokens=16000`` → finish=**stop**，思维链 8068 字符，正文 9043 字符（完整）
#: 即 **8000 恰好是一个"思维链更长、正文必空"的坏档位**，而重试逻辑又把
#: ``min(max_tokens*2, 8000)`` 当作上限 —— 于是"为拿到正文而重试"必然落进
#: 同一个坏值，重试注定失败，最终抛出 ``模型返回空正文``，用户拿不到结论。
#: 修正：封顶**可配置**并显著抬高；重试目标改为"比当前更大且不低于下限"，
#: 从根上避免"重试到已知坏值"。``max_tokens`` 只是上限，不会因为调大就多花 token。
EMPTY_RETRY_CEILING = config.get_int("LLM_EMPTY_RETRY_MAX_TOKENS", 32000)
#: 空正文重试时的**起步预算**（低于此值一律抬到此值，避免落到坏档位）。
EMPTY_RETRY_FLOOR = config.get_int("LLM_EMPTY_RETRY_MIN_TOKENS", 16000)


def _escalated_tokens(max_tokens: int | None) -> int | None:
    """算"空正文重试"应使用的更大预算；无法给出更大值时返回 ``None``。"""
    if max_tokens is None:
        return None
    target = max(int(max_tokens) * 2, EMPTY_RETRY_FLOOR)
    target = min(target, EMPTY_RETRY_CEILING)
    return target if target > max_tokens else None

#: ---- 请求记账钩子（供 Agent 的**统一请求预算**使用）----
#:
#: 为什么放在 llm 层而不是调用方：一次 ``chat()`` 可能发出**多个** HTTP 请求
#: ——通道内重试（``DEFAULT_MAX_RETRIES``）、空回复加大预算重试、备用通道切换。
#: 若只在调用方计"逻辑调用次数"，实际请求数会被低报（实测最坏 1 次逻辑调用
#: 可对应 4 个请求）。任务书要求"规划/分块/综合/重试**统一计数**"，
#: 因此必须在**每个请求真正发出之前**回调，由上层统一记账与限流。
#:
#: 约定：``_ATTEMPT_HOOK`` **抛异常即中止本次请求**（用于硬上限熔断）；
#: ``_USAGE_HOOK`` 只做记账，任何异常都被吞掉，绝不影响返回路径。
_ATTEMPT_HOOK = None
_USAGE_HOOK = None

#: ---- 最后一次调用的 finish_reason（供上层识别"被 max_tokens 截断"）----
#:
#: 为什么需要：本项目的模型是**推理模型**，思维链也计入 ``max_tokens``。
#: 实测一篇综述的综合调用在 ``max_tokens=6000`` 下 ``completion_tokens=6000``、
#: 其中 **5077 是思维链**，正文只剩 1836 字符就被截断（``finish_reason='length'``）。
#: 而按六段标记判完整性的 :func:`parser.is_complete` 只看"六段名是否都出现"——
#: 截断的回答**六段是齐的**，于是被静默接受，用户看到的是半截结论却毫无提示。
#: 这是典型的"静默少给"。因此把 ``finish_reason`` 暴露出来，由调用方决定重试或如实标注。
_LAST_FINISH_REASON = ""


#: ---- 最后一次调用的 tool_calls（供上层做**原生工具调用**）----
#:
#: 为什么用模块级变量而不是改 `chat()` 的返回值：`chat()` 的二元组契约
#: ``(正文, 通道标签)`` 被既有测试与调用方按位置解包（``tests/eval_test.py``、
#: ``agent_core._call_stable`` 等），改成三元组会**逐字破坏**它们。
#: 因此沿用本模块已确立的两条先例（``_LAST_FINISH_REASON`` 同样是"出参式"暴露）：
#: ``chat()`` 照旧返回二元组，工具调用经 ``last_tool_calls()`` 读取。
_LAST_TOOL_CALLS: list = []


def last_tool_calls() -> list:
    """返回最近一次调用返回的 ``tool_calls``（无则空列表）。

    与 :func:`last_finish_reason` 同一模式：**出参**不改既有返回值契约。
    注意它只反映**最近一次**调用，调用方须在 ``chat()`` 之后立即取用
    （``_call_stable`` 的"截断重试"会覆盖它 —— 这是正确的，重试后的结果才算数）。
    """
    return _LAST_TOOL_CALLS


def _set_tool_calls(calls) -> None:
    global _LAST_TOOL_CALLS
    _LAST_TOOL_CALLS = list(calls or [])


class _FcFunction:
    """与 SDK ``tool_calls[].function`` **同构**的轻量对象（两个必需字段）。"""

    __slots__ = ("name", "arguments")

    def __init__(self, name: str = "", arguments: str = "") -> None:
        self.name = name
        self.arguments = arguments


class _ToolCall:
    """与 SDK ``tool_calls[]`` **同构**的轻量对象（流式分片拼接后的产物）。

    ⚠️ 为什么必须是**对象**而不是 dict（2026-12-01 第 65 轮 · 真实缺陷 P0）：
    流式路径原先直接把分片累加用的 dict（``{"id","name","arguments"}``）塞进
    ``_LAST_TOOL_CALLS``，而 ``parser.parse_tool_calls`` / ``serialize_tool_calls``
    是按**对象**取 ``.function.name`` 的 —— dict 取不到，于是"首轮动作"被
    **静默丢弃**：既不执行工具、也没有正文，用户看到的正是
    「本次回答没有产出正文内容」（``_faoscratch/rc65/real_repro.py`` 真实复现：
    ``http_attempts=1``、``raw_len=0``、``steps=0``）。

    这里构造与 ``chat()`` 所返回对象**逐字段同构**的轻量对象，使两条路径在
    ``_LAST_TOOL_CALLS`` 里**只有一种形态**（单一形态原则：两处各存一份结构，
    迟早漂移）。``parser.tool_call_parts`` 仍同时兼容两种形态，作为第二道防线。
    """

    __slots__ = ("id", "type", "function")

    def __init__(self, id: str = "", name: str = "", arguments: str = "") -> None:
        self.id = id
        self.type = "function"
        self.function = _FcFunction(name, arguments)


def serialize_tool_calls(calls) -> list[dict]:
    """把 ``tool_calls`` 序列化为**可回传给 API 的 plain dict**。

    为什么需要单独一个函数：原生工具调用是**有状态协议** —— 模型这一轮返回
    `tool_calls` 后，下一轮必须把「assistant 带着同一批 tool_calls」+
    「每个调用一条 ``role="tool"`` 的结果」原样回传，通道才认得上下文。
    而 SDK 返回的是对象、消息体要的是 dict，**字段名必须逐字对应**
    （``id`` / ``type`` / ``function.name`` / ``function.arguments``），
    漏一个或拼错一个，通道会直接报 400（而不是静默降级）—— 所以这里集中一处，
    避免调用方各拼一份。

    ⚠️ 字段读取统一交给 :func:`parser.tool_call_parts`（**兼容对象与 dict**）：
    改造前此处只认对象，于是流式路径的 dict 会被序列化成
    ``function.name=""`` 的空壳 —— 回传过去就是 400。
    """
    from parser import tool_call_parts  # noqa: PLC0415 - 延迟导入，避免与解析层成环

    out: list[dict] = []
    for c in (calls or []):
        call_id, name, args = tool_call_parts(c)
        out.append({
            "id": call_id,
            "type": "function",
            "function": {"name": name, "arguments": args},
        })
    return out


def last_tool_calls_raw() -> list[dict]:
    """返回最近一次调用的 ``tool_calls`` 的**可回传序列化形式**（无则空列表）。

    与 :func:`last_tool_calls` 的区别：那个给**解析用**（要的是对象），
    这个给**回传用**（要的是 dict）。分两个函数是刻意的：混用会让
    "想解析却拿到 dict" 这类错误只在运行时暴露。
    """
    return serialize_tool_calls(_LAST_TOOL_CALLS)


def last_finish_reason() -> str:
    """返回最近一次模型调用的 ``finish_reason``（``stop`` / ``length`` / ``""``）。"""
    return _LAST_FINISH_REASON


def _set_finish(reason) -> None:
    global _LAST_FINISH_REASON
    _LAST_FINISH_REASON = str(reason or "")


def set_budget_hooks(attempt_hook=None, usage_hook=None) -> None:
    """安装/卸载记账钩子（传 None 即卸载）。供 ``agent_core`` 在单次任务内使用。"""
    global _ATTEMPT_HOOK, _USAGE_HOOK
    _ATTEMPT_HOOK = attempt_hook
    _USAGE_HOOK = usage_hook


def _note_attempt() -> None:
    """请求发出前的回调；钩子抛异常时**直接向外传播**（熔断，不发请求）。"""
    hook = _ATTEMPT_HOOK
    if hook is not None:
        hook()


def _note_usage(resp) -> None:
    """记录服务端返回的 token 用量；缺失或异常一律静默跳过。"""
    hook = _USAGE_HOOK
    if hook is None or resp is None:
        return
    try:
        usage = getattr(resp, "usage", None)
        if usage is None:
            return
        hook(getattr(usage, "prompt_tokens", None),
             getattr(usage, "completion_tokens", None))
    except Exception:  # noqa: BLE001 - 记账绝不影响主流程
        pass


#: ---- 用户取消探针（V3 阶段四补齐：让**非流式阻塞调用**也可被中断）----
#:
#: 为什么需要它（2026-11-25 真实运行暴露的第二个缺陷）：
#: 流式路径靠 ``on_delta`` 高频回调里的 ``_gate()`` 实现"点停止立刻停"；
#: 但**非流式调用期间没有任何回调** —— 1407 字后通道中断 → 死等读超时 300s
#: → 再走非流式兜底 62.87s，整段 **362.87 秒**里用户点「停止执行」按不动。
#: 用户据此判定"卡死"并关掉页面（任务其实在后台跑完了）。
#:
#: 语义与 ``_ATTEMPT_HOOK`` 的区别：那个是**发出前**的熔断点（超预算就不发）；
#: 这个是**等待中**的中止点（已发出、还没回，用户不想等了）。
#:
#: ⚠️ **为什么用线程局部而不是模块级全局**（与 ``_ATTEMPT_HOOK`` 的关键差异）：
#: 本项目**允许多任务并发**（每个访客一条工作线程）。若用模块级单例，
#: B 任务安装会覆盖 A 任务的探针、B 结束时的清理会把 A 的探针一起清掉 ——
#: 结果是"A 点了停止却停不下来"（正是本次要修的病症）。
#: 而探针的**安装点与使用点天然同线程**（都在 ``task_worker`` 的工作线程里），
#: 故线程局部既精确又零共享状态；跨线程误用时取不到探针 → 回退到"直接调用"，
#: 与改造前行为逐字一致（安全降级，不会误杀）。
#:
#: ⚠️ **能力边界（如实，不隐瞒）**：探针只能让**界面/任务立刻停下**，
#: 不能真正掐断一个已发出的 HTTP 请求（Python 无法安全 kill 阻塞线程）。
#: 故"点停止后立刻响应"= 任务立即收尾；那一次在途请求会在后台自然结束并照常
#: 消耗 token（与 V3 阶段四已记录的约束同源，不是本次新增的局限）。
_CANCEL_LOCAL = threading.local()


def _cancel_probe():
    """返回当前线程已安装的取消探针（未安装则 ``None``）。"""
    return getattr(_CANCEL_LOCAL, "probe", None)


def set_cancel_probe(probe=None) -> None:
    """安装/卸载**当前线程**的用户取消探针（传 None 即卸载）。

    probe 是一个**无参可调用**，已取消时应抛 ``TaskCancelled``（控制流中止信号）。
    刻意不 import ``agent_core``（避免循环依赖）：异常类型由 probe 自己带出，
    本模块只负责在等待间隙调用它、并让异常原样穿透。
    """
    _CANCEL_LOCAL.probe = probe


def _interruptible(fn, *, interval: float = 0.5):
    """执行阻塞调用 ``fn()``，期间以 ``interval`` 为周期轮询取消探针。

    - **未装探针时**直接调用 ``fn()``，零线程、零轮询（既有行为逐字不变）；
    - 装了探针：把 ``fn()`` 放到一次性守护线程，本线程只做「等一小段 → 查探针」，
      探针抛出即**立刻**离开等待并向上抛（这就是"点停止能立刻响应"的落点）。
    - ``fn()`` 自身的异常**原样重抛**（不包装），保持调用方既有的错误处理路径。

    ⚠️ 为什么必须把 ``fn`` 隔离在线程里：非流式 SDK 调用是**整体阻塞**的，
    中间没有任何回调可以插入检查点（这正是缺陷所在）。轮询替代不了"打断"，
    但足以让**调用方**不再被绑住 —— 被放弃的线程只跑纯 HTTP，
    **不写任何模块全局**（``_set_finish`` / ``_set_tool_calls`` / ``_note_usage``
    都在主线程按返回值调用），故不会污染同进程后续任务的记账与出参。
    """
    probe = _cancel_probe()
    if probe is None:
        return fn()

    box: dict = {}
    done = threading.Event()

    def _worker() -> None:
        try:
            box["value"] = fn()
        except BaseException as exc:  # noqa: BLE001 - 包括取消，原样带回主线程重抛
            box["error"] = exc
        finally:
            done.set()      # 置位即"已有结果"，本线程不再轮询探针

    threading.Thread(target=_worker, daemon=True).start()
    while not done.wait(interval):
        probe()             # 命中即抛（TaskCancelled / BudgetExhausted），立即穿透
    if "error" in box:
        raise box["error"]
    return box["value"]


#: 流式迭代时，"还没等到下一块"的轮询周期（秒）。
_ITER_POLL = 0.5


def _iter_interruptible(stream, *, interval: float = _ITER_POLL):
    """把**流式迭代**也变成可中断的：逐块产出，等待期间轮询取消探针。

    为什么流式也缺这个（2026-11-25 补齐）：流式**不是**每时每刻都有块到达 ——
    首字前要等模型出第一个 token，通道断了则要等满读超时（现为 120 秒）。
    这两段里**没有任何回调**，``on_delta`` 里的 ``_gate()`` 自然也无从触发。
    故与 :func:`_interruptible` 同法：把 ``for chunk in stream`` 挪到工作线程，
    用队列把块递出来，本线程以 ``interval`` 为周期取块，取不到就查一次探针。

    - 未装探针时**原样直接迭代**（零线程零队列，既有行为逐字不变）；
    - 块用完即收尾（哨兵 ``None`` 传递结束）；
    - 工作线程里的异常原样在主线程重抛（保持上层错误处理路径）。
    """
    probe = _cancel_probe()
    if probe is None:
        yield from stream
        return

    q: queue.Queue = queue.Queue()

    def _pump() -> None:
        try:
            for chunk in stream:
                q.put(chunk)
        except BaseException as exc:  # noqa: BLE001 - 含取消，带回主线程重抛
            q.put(exc)
        finally:
            q.put(None)     # 结束哨兵

    threading.Thread(target=_pump, daemon=True).start()
    while True:
        try:
            item = q.get(timeout=interval)
        except queue.Empty:
            probe()     # 一段时间没有任何块 = 要么还在思考，要么通道已死；查一次
            continue
        if item is None:
            return
        if isinstance(item, BaseException):
            raise item
        yield item


@dataclass
class LLMConfig:
    base_url: str
    api_key: str
    model: str
    label: str = "primary"


def _load_config(prefix: str, label: str) -> LLMConfig | None:
    """读取一路通道配置；三项缺任一即视为未配置。

    配置来源统一走 config.py（环境变量 > 用户配置文件 > 项目 .env），
    本模块不再自行读取 .env，避免"分发包里没有 .env 就彻底没得填"。
    """
    base = config.get(f"{prefix}_BASE_URL")
    key = config.get(f"{prefix}_API_KEY")
    model = config.get(f"{prefix}_MODEL")
    # 缺项或仍是占位符（如"在这里粘贴你的Key"）→ 视为未配置
    if not (base and key and model):
        return None
    if config.is_placeholder(base) or config.is_placeholder(key) or config.is_placeholder(model):
        return None
    return LLMConfig(base_url=base, api_key=key, model=model, label=label)


def load_configs() -> list[LLMConfig]:
    """返回按优先级排列的可用通道：主通道在前，备用在后。"""
    configs: list[LLMConfig] = []
    primary = _load_config("LLM", "primary")
    if primary:
        configs.append(primary)
    backup = _load_config("LLM_BACKUP", "backup")
    if backup:
        configs.append(backup)
    if not configs:
        raise RuntimeError(
            "尚未配置模型通道。请在界面侧栏「配置」中填写："
            "接口地址、API Key、模型名（三项）。"
        )
    return configs


#: ---- 客户端复用（2026-12-02 首条回答提速）----
#:
#: 缺陷：``chat()`` / ``stream_chat()`` 原先是**每次调用都 ``OpenAI(...)``**。
#: 构造 SDK 客户端会顺带新建一个 ``httpx.Client`` —— 也就是**新的连接池**，
#: 连一个 TCP 连接都不复用。后果是每个模型请求都要重做一次 TCP + TLS 握手。
#:
#: 本项目一轮问答要发 3~4 次请求（规划 / 检索后轮次 / 综合，失败时再加兜底），
#: 线上是 Streamlit Cloud（海外机房）→ 国内 API（硅基流动）的**跨境链路**，
#: 单次握手按 RTT 计就是 0.3~1 秒，一轮问答白花 1~4 秒，且这部分**完全不可见**
#: （它发生在"正在思考中"之前，用户只会觉得"点了没反应"）。
#:
#: 复用后：每条通道只握手一次，后续请求走同一连接池（含 keep-alive）。
#: ⚠️ 缓存键包含 base_url + 模型 + key 指纹 + 四类超时值 ⇒ 改了配置自动换新客户端，
#:    不会把旧通道的客户端错用到新通道上（多通道 fallback 场景必须如此）。
_CLIENTS: dict[tuple, object] = {}
_CLIENTS_LOCK = threading.Lock()


def _key_fp(api_key: str) -> str:
    """Key 指纹：只用于做缓存键，**不保留明文**（避免任何形式的日志泄漏）。"""
    return hashlib.sha256((api_key or "").encode("utf-8")).hexdigest()[:16]


def _timeout_fp(t) -> tuple:
    """把超时对象摊平成可哈希的四元组。

    ⚠️ 不直接拿 ``httpx.Timeout`` 当字典键：它定义了 ``__eq__`` 却没有
    ``__hash__``，在 Python 3 里是**不可哈希**的，直接当键会抛 TypeError。
    """
    return (getattr(t, "connect", None), getattr(t, "read", None),
            getattr(t, "write", None), getattr(t, "pool", None))


def _client_for(cfg: LLMConfig, timeout_obj):
    """取（或建）该通道 + 该超时档位的 OpenAI 客户端。

    线程安全：Agent 的步骤在后台线程里跑，多个任务可能并发取同一通道。
    建客户端本身很快，整个"查缓存 + 建客户端"放在锁里，避免重复构造。
    """
    OpenAI, _ = _sdk()
    key = (cfg.base_url, cfg.model, _key_fp(cfg.api_key), _timeout_fp(timeout_obj))
    with _CLIENTS_LOCK:
        client = _CLIENTS.get(key)
        if client is None:
            client = OpenAI(base_url=cfg.base_url, api_key=cfg.api_key,
                            timeout=timeout_obj, max_retries=0)
            _CLIENTS[key] = client
        return client


def active_model() -> str:
    """返回当前主通道的模型名（供界面显示）。"""
    return load_configs()[0].model


def chat(
    messages: list[dict],
    *,
    temperature: float = 0.2,
    max_tokens: int | None = None,
    timeout: float = DEFAULT_TIMEOUT,
    tools: list[dict] | None = None,
    tool_choice: str | None = None,
    tag: str = "",
) -> tuple[str, str]:
    """调用模型，返回 (回复文本, 实际使用的通道标签)。

    主通道失败（含重试耗尽）后自动尝试备用通道；全部失败则抛出异常。

    tools / tool_choice（C 块）：OpenAI 原生工具调用（Function Calling）透传。
    - 传 ``tools`` 即请求模型**以结构化 tool_calls 形式**选择工具，而非自由文本；
    - 因为**不是所有通道都支持**（尽管本项目主通道经探针实测支持，见
      ``_faoscratch/probe_tools_result.json``），本函数**只做透传、不做能力假设**：
      通道若不认这两个字段，可能报错、也可能静默忽略（返回自由文本）。
      两种情况的区分由调用方负责 —— ``agent_core`` 用"能否解析出动作"来判定，
      并按需回退文本协议（双模，见 ``parser.parse_tool_calls``）。
    - 不传时行为**与改造前逐字一致**（kwargs 里不出现这两个键）。

    工具调用经 :func:`last_tool_calls` 读取（**出参**，不改本函数二元组契约）。
    """
    # 进函数先清空：本函数可能因异常提前返回，若不清，上一次调用残留的
    # tool_calls 会被误读成"本次也调了工具"（铁律 45 同族：状态值语义必须如实）。
    _set_tool_calls(None)
    configs = load_configs()
    last_error: Exception | None = None

    for cfg in configs:
        # ⚠️ ``max_retries=0`` 是关键（2026-11-20 真实运行发现）：
        # SDK 默认会**自己重试 2 次**，而该重试**完全绕过** ``_note_attempt`` 记账钩子 ——
        # 于是"统一请求预算"被低报、硬上限形同虚设（超限请求照发）。
        # 实测 mat-002 的综合阶段：账面只记 2 次 HTTP，实际耗时 544s ≈ 180s 超时 ×3
        # （1 次真实 + SDK 隐式 2 次），而用户按账本核对会以为只发了一次。
        # 本项目**嵌入侧早已修过同一个坑**（``app/kb.py:_embedding_client`` 注释），
        # 对话通道当时漏了 —— 现补齐，重试一律走本函数显式循环（每条都记账）。
        # ⚠️ 非流式也必须用**细粒度**超时（2026-12-02 线上故障修复）：
        # 原先在这里直接传 ``timeout`` 这个裸 float，SDK/httpx 会把它**同时**赋给
        # connect / read / write / pool ⇒ **连接超时也成了 300 秒**。只要 TCP 握手
        # 被静默丢弃（跨境链路、网关丢包、白名单），就在这里死等满 5 分钟，界面全程
        # 只有"正在思考中" —— 线上"简单问答卡死"的第一现场。
        # 详见 ``_sync_timeout`` 注释（含静默通道实测：默认值 75 秒仍未返回）。
        client = _client_for(cfg, _sync_timeout(timeout))
        kwargs = {"model": cfg.model, "messages": messages, "temperature": temperature}
        if max_tokens is not None:
            kwargs["max_tokens"] = max_tokens
        if tools:
            kwargs["tools"] = tools
            kwargs["tool_choice"] = tool_choice or "auto"
        for attempt in range(DEFAULT_MAX_RETRIES + 1):
            try:
                _note_attempt()      # 预算熔断点：超限时在此抛出，请求不会发出
                # 可中断等待（2026-11-25）：非流式调用是整体阻塞的，取消探针
                # 只能在等待间隙查 —— 未装探针时行为与改造前逐字一致。
                with timing.span(timing.thread_key(), "llm", kind=tag or "chat",
                                 model=cfg.model, stream=False,
                                 max_tokens=max_tokens, attempt=attempt,
                                 prompt_chars=_prompt_chars(messages)) as _sp:
                    resp = _interruptible(
                        lambda: client.chat.completions.create(**kwargs))
                    _us = getattr(resp, "usage", None)
                    if _us is not None:
                        _sp["prompt_tokens"] = getattr(_us, "prompt_tokens", None)
                        _sp["completion_tokens"] = getattr(_us, "completion_tokens", None)
                _note_usage(resp)
                message = resp.choices[0].message
                content = message.content or ""
                _set_finish(getattr(resp.choices[0], "finish_reason", ""))
                # ⚠️ tool_calls **必须在判空正文之前取**：原生 FC 调用时
                # 正文通常为空（内容都在 tool_calls 里），若沿用"空正文即失败"
                # 的旧判据，会把一次成功的工具调用误判为"推理 token 耗尽"
                # 而白白重试一次（甚至误切通道）。故有 tool_calls 即视为成功。
                _set_tool_calls(getattr(message, "tool_calls", None))
                if content.strip() or _LAST_TOOL_CALLS:
                    return content, cfg.label
                # 空回复：推理模型可能把 max_tokens 全耗在思考上。
                # 用**明显更大**的预算重试一次（见 ``_escalated_tokens``：
                # 封顶原为写死的 8000，实测该档位思维链更长、正文必空，
                # 重试必然失败；现改为可配置的更高值）。
                bigger = _escalated_tokens(max_tokens)
                if bigger is not None:
                    retry_kwargs = dict(kwargs, max_tokens=bigger)
                    _note_attempt()
                    # 空正文重试 = **额外一次完整请求**，是最贵的浪费之一，
                    # 故单独打一档（kind 带 `.retry` 后缀）便于在报告里认出来。
                    with timing.span(timing.thread_key(), "llm",
                                     kind=(tag or "chat") + ".empty_retry",
                                     model=cfg.model, stream=False,
                                     max_tokens=bigger) as _sp2:
                        resp2 = _interruptible(
                            lambda: client.chat.completions.create(**retry_kwargs))
                        _us2 = getattr(resp2, "usage", None)
                        if _us2 is not None:
                            _sp2["prompt_tokens"] = getattr(_us2, "prompt_tokens", None)
                            _sp2["completion_tokens"] = getattr(_us2, "completion_tokens", None)
                    _note_usage(resp2)
                    message2 = resp2.choices[0].message
                    content2 = message2.content or ""
                    _set_finish(getattr(resp2.choices[0], "finish_reason", ""))
                    _set_tool_calls(getattr(message2, "tool_calls", None))
                    if content2.strip() or _LAST_TOOL_CALLS:
                        return content2, cfg.label
                # 仍为空则视为该通道失败，切下一条
                last_error = RuntimeError("模型返回空正文（疑似推理token耗尽）")
                break
            except Exception as exc:  # noqa: BLE001 - 通道切换需要捕获一切
                last_error = exc
                # ⚠️ 此处原有一句 ``time.sleep(1.5 * (attempt + 1))``（2026-12-02 删除）：
                # 它执行完紧接着就是 ``break``，所以**原地重试从来不会发生**，
                # 那 1.5 秒是纯粹的空白等待 —— 主通道一失败，用户先白挨 1.5 秒
                # 才轮到备用通道，而这段时间界面上什么都不显示。
                # 本项目取向是**快速失败、立即切通道**（连接上限已由
                # ``_sync_timeout`` 收到 30 秒），保留 sleep 只会推迟"给出明确提示"。
                break  # 该通道失败，立即切下一条（不做原地重试）
    raise RuntimeError(f"所有模型通道调用失败：{last_error}")


def stream_chat(
    messages: list[dict],
    *,
    temperature: float = 0.2,
    max_tokens: int | None = None,
    timeout: float = DEFAULT_TIMEOUT,
    on_delta=None,
    on_restart=None,
    on_reasoning=None,
    tools: list[dict] | None = None,
    tool_choice: str | None = None,
    tag: str = "",
) -> tuple[str, str]:
    """流式调用模型，逐增量回调 on_delta(delta_text)，返回 (完整文本, 通道标签)。

    与 chat() 的关键差异（为避免"流到一半才发现是空/坏结果"）：
    - 先累积增量，**只有当本次流式确实产出了非空文本**才算成功；
    - 若某通道流式产出为空，则用更大预算走一次**非流式**调用兜底，
      成功则通过 on_restart(full_text) 通知调用方**整体替换**已显示内容；
    - 某通道彻底失败才切下一条通道；全部失败抛异常。

    ⚠️ **本函数是流式的最后一道关口：只准"来一块、交一块"，不准缓冲**。
    任何"先攒满再一次性回调 on_delta"的写法都会让界面退回"空白等待 → 整段
    突然出现"，那是本轮（2026-12-02）专项修复的原症状，**已被
    ``tests/stream_latency_test.py`` 断言锁住**（首 token 必须远早于全部完成、
    body 必须多条增量落库）。改动本函数时请先看那份测试。

    推理模型适配（**2026-12-02 修订**）：部分模型（如本项目的 DeepSeek-V4-Flash）
    流式的思维链走 `delta.reasoning_content`，正文走 `delta.content`。本函数
    **只把 content 当正文**（→ ``on_delta``）；思维链走**独立回调**
    ``on_reasoning(delta)``，由调用方决定去向（本项目 → "思考中"面板，
    **永不进正文**）。

    为什么必须把思维链单独交出去：实测该通道在规划/循环阶段可以 **20~50 秒
    只产 reasoning、不产 content**（见 ``_faoscratch/probe_e2e_timing.py``）。
    若思维链被丢弃，这段时间界面上**一个字节都没有** —— 用户看到的就是白屏。
    ⚠️ 但思维链**不得**并入 ``on_delta``：那会把内部推理（"我该不该调工具"）
    混进回答，违反"内部决策话术不得进正文"。

    tools / tool_choice（C 块）：与 :func:`chat` 同一套语义（透传、不做能力假设）。
    流式下 tool_calls 是**分片增量** —— `delta.tool_calls[].function.arguments`
    按 index 逐块拼接。本函数负责拼接完成后经 :func:`last_tool_calls` 暴露；
    **只拼接，不解读**（JSON 解析由上层的 ``parser.parse_tool_calls`` 负责）。
    ⚠️ 分片拼接必须按 `index` 归并：模型可能一次返回多个调用，
    且分片**可能交错**（index 0 的 args 与 index 1 的 args 交替到达）。

    on_restart 语义：告知调用方"之前流式显示的内容作废，请用这次传入的全文替换"。
    """
    # 进函数先清空（同 chat：避免上一次调用残留被误读为本次结果）。
    _set_tool_calls(None)
    configs = load_configs()
    last_error: Exception | None = None

    for cfg in configs:
        # ⚠️ ``max_retries=0`` 是关键（2026-11-20 真实运行发现）：
        # SDK 默认会**自己重试 2 次**，而该重试**完全绕过** ``_note_attempt`` 记账钩子 ——
        # 于是"统一请求预算"被低报、硬上限形同虚设（超限请求照发）。
        # 实测 mat-002 的综合阶段：账面只记 2 次 HTTP，实际耗时 544s ≈ 180s 超时 ×3
        # （1 次真实 + SDK 隐式 2 次），而用户按账本核对会以为只发了一次。
        # 本项目**嵌入侧早已修过同一个坑**（``app/kb.py:_embedding_client`` 注释），
        # 对话通道当时漏了 —— 现补齐，重试一律走本函数显式循环（每条都记账）。
        kwargs = {"model": cfg.model, "messages": messages, "temperature": temperature}
        if max_tokens is not None:
            kwargs["max_tokens"] = max_tokens
        if tools:
            kwargs["tools"] = tools
            kwargs["tool_choice"] = tool_choice or "auto"

        # ⚠️ 流式专用**细粒度超时**（2026-11-25 修复，任务 #11 实测驱动）：
        # SDK 把单一 float 当作 ``read`` 超时，而流式的 read 语义是"**块间最大间隔**"。
        # 沿用 ``LLM_TIMEOUT=300`` = 通道断了也要**死等 5 分钟**才报错，
        # 期间界面静止不动、用户只能判定"卡死"（实测白等 300 秒）。
        # 详见 ``_stream_timeout`` 注释（含 300 + 62.87 = 362.87 秒的精确分解）。
        client = _client_for(cfg, _stream_timeout(timeout))
        buffered: list[str] = []
        # 流式 tool_calls 分片累加器：index → {id, name, arguments}。
        # 用 dict 按 index 归并，因为分片可能交错到达（见函数 docstring）。
        tc_acc: dict[int, dict] = {}
        try:
            _note_attempt()      # 预算熔断点：超限时在此抛出，流式请求不会发出
            with timing.span(timing.thread_key(), "llm", kind=tag or "stream",
                             model=cfg.model, stream=True,
                             max_tokens=max_tokens,
                             prompt_chars=_prompt_chars(messages)) as _sp:
                _t_req = time.perf_counter()
                stream = client.chat.completions.create(stream=True, **kwargs)
                finish = ""
                _n_content = 0
                _reason_chars = 0
                _first_content = None
                # 可中断迭代（2026-11-25）：流式在"首字前"与"通道已断"两段都没有块，
                # 期间无任何回调可插检查点 —— 用 _iter_interruptible 补上取消轮询，
                # 使「停止执行」在这两段里也能立刻响应（未装探针时行为逐字不变）。
                for chunk in _iter_interruptible(stream):
                    if not chunk.choices:
                        continue
                    if getattr(chunk.choices[0], "finish_reason", None):
                        finish = chunk.choices[0].finish_reason
                    delta = chunk.choices[0].delta
                    # tool_calls 分片：先累加（与正文互不干扰）
                    for tc in (getattr(delta, "tool_calls", None) or []):
                        idx = getattr(tc, "index", 0) or 0
                        slot = tc_acc.setdefault(idx, {"id": "", "name": "", "arguments": ""})
                        if getattr(tc, "id", None):
                            slot["id"] = tc.id
                        fn = getattr(tc, "function", None)
                        if fn is not None:
                            if getattr(fn, "name", None):
                                slot["name"] = fn.name
                            if getattr(fn, "arguments", None):
                                slot["arguments"] += fn.arguments
                    # 思维链（reasoning_content）单独成路：**它不是正文**，
                    # 绝不进 buffered / 绝不交给 on_delta（否则会破坏"内部决策不
                    # 进正文"这条铁律，见 prompts._CHANNELS）。
                    # 但它必须能被**实时看到** —— 本通道实测会长达 16 秒只有思维链，
                    # 若丢弃则界面纯白屏（这正是"空白等待"的根因）。
                    # 故走独立回调 on_reasoning → 界面"思考中"折叠面板。
                    rc = getattr(delta, "reasoning_content", None) or ""
                    if rc:
                        _reason_chars += len(rc)
                        if on_reasoning is not None:
                            on_reasoning(rc)
                    # 只取正文增量
                    piece = getattr(delta, "content", None) or ""
                    if not piece:
                        continue
                    if _first_content is None:
                        _first_content = round(time.perf_counter() - _t_req, 3)
                    _n_content += 1
                    buffered.append(piece)
                    if on_delta is not None:
                        on_delta(piece)
                _sp["n_content_chunks"] = _n_content
                _sp["reasoning_chars"] = _reason_chars
                _sp["first_content_s"] = _first_content
                _sp["finish"] = finish
            text = "".join(buffered)
            _set_finish(finish)
            # ⚠️ 必须**转成与 chat() 同构的对象**再对外暴露（见 `_ToolCall` 说明）：
            # 直接暴露累加用的 dict 会让 `parser.parse_tool_calls` 解析失败，
            # 首轮动作被静默丢弃 → 空正文（2026-12-01 真实缺陷 P0）。
            _set_tool_calls([
                _ToolCall(
                    id=str(tc_acc[k].get("id") or ""),
                    name=str(tc_acc[k].get("name") or ""),
                    arguments=str(tc_acc[k].get("arguments") or ""),
                )
                for k in sorted(tc_acc)
            ])
            if text.strip() or _LAST_TOOL_CALLS:
                return text, cfg.label
        except Exception as exc:  # noqa: BLE001 - 流式失败同样需要通道回退
            last_error = exc
            # 流已发出部分内容但中途断了：交由下方非流式兜底重取全文，
            # 避免界面停留在半截回答上。
            text = "".join(buffered)
            if not text.strip():
                continue

        # 走到这里说明：流式正文产出为空（推理模型可能把预算全用在思维链上）。
        # 用非流式调用兜底重取完整正文；成功后要求调用方整体替换。
        #
        # ⚠️ 这段是**任务 #11 静默 362.87 秒里的 62.87 秒**（2026-11-25 实测分解）：
        # 流式中断 → 死等读超时 300s → 再走这里的非流式兜底。改造前它同样不可中断
        # （整段阻塞、无任何回调），故「停止执行」在此按不动。现改用
        # :func:`_interruptible`：等待期间轮询取消探针，命中即立刻抛 ``TaskCancelled``
        # 穿透本函数的 ``except Exception``（取消继承 ``BaseException``，刻意如此）
        # → 立即收尾，不再等满。
        try:
            bigger = _escalated_tokens(max_tokens)
            retry_kwargs = dict(kwargs)
            if bigger is not None:
                retry_kwargs["max_tokens"] = bigger
            _note_attempt()
            # 兜底请求**必须也打点**：它是一次完整的额外调用（实测与首轮同量级，
            # 10–20 秒），是"总耗时莫名翻倍"的常见来源，不打点就查不出来。
            with timing.span(timing.thread_key(), "llm",
                             kind=(tag or "stream") + ".empty_fallback",
                             model=cfg.model, stream=False,
                             max_tokens=retry_kwargs.get("max_tokens")) as _sp3:
                resp = _interruptible(
                    lambda: client.chat.completions.create(**retry_kwargs))
                _us3 = getattr(resp, "usage", None)
                if _us3 is not None:
                    _sp3["prompt_tokens"] = getattr(_us3, "prompt_tokens", None)
                    _sp3["completion_tokens"] = getattr(_us3, "completion_tokens", None)
                _sp3["chars"] = len((resp.choices[0].message.content or ""))
            _note_usage(resp)
            message = resp.choices[0].message
            content = message.content or ""
            _set_finish(getattr(resp.choices[0], "finish_reason", ""))
            _set_tool_calls(getattr(message, "tool_calls", None))
            if content.strip() or _LAST_TOOL_CALLS:
                if content.strip() and on_restart is not None:
                    on_restart(content)
                return content, cfg.label
            last_error = RuntimeError("模型流式与非流式均返回空正文")
        except Exception as exc:  # noqa: BLE001
            last_error = exc

    raise RuntimeError(f"所有模型通道调用失败：{last_error}")
