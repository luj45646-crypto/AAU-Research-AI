"""嵌入调用：分批 + TPM 限速 + 受控重试（阶段五A 首次真实 Embedding 前的安全改造）。

为什么必须有这一层
------------------
改造前 ``app.kb.embed_texts`` 把**整份资料的全部文本块一次性提交**：
seed-mat-001 是 212 块 / 约 13 万字符、保守估算 3.2–4.6 万 token 打进**一个**请求。
这带来三个具体问题：

1. **撞 TPM 上限**：硅基流动 L0 账户每分钟 40000 token，而单请求最保守估算
   就是 4.6 万（116%），直接 429；失败之后 OpenAI SDK 还会**隐式重试**，
   等于在"已经超限"的时刻继续加压。
2. **失败粒度太粗**：任何一个块触发服务端校验失败，整份资料白跑，
   调用方也拿不到"第几批发出的问题"。
3. **不可观察**：一次调用失败只抛一个异常，看不出重试了几次、等了多久。

本模块分别解决这三点：**分批提交**、**按 token 预算限速**、
**关掉 SDK 隐式重试并改为有限、可观察的受控重试**。

三条不变量（不可违反）
----------------------
1. **顺序**：返回的向量行序与传入文本顺序**逐行对应**。分批只是切段，
   合并时按批序拼接，最后再校验总行数 —— 任何一步对不上都拒绝返回。
2. **全有或全无**：任何一批最终失败，整个函数抛异常、**不返回数组**。
   调用方（``kb.build_index``）拿不到数组就不会写索引，
   所以"只写入一部分文本块"在结构上不可能发生。
3. **不无限等待、不无限重试**：每次等待与总等待都有上限，重试有次数上限，
   超了立即抛错。宁可失败，也不把错误掩盖成"跑得很慢"。

token 估算为什么故意偏大
------------------------
真实分词需要 tokenizer（本项目刻意不引入 transformers/tiktoken）。
这里用字符法：CJK 按 1 字 ≈ 1 token，拉丁按 3 字 ≈ 1 token（真实约 4），
再整体乘 1.15 上界余量，每块再加固定开销。

**高估是有意为之**：低估会让我们以为还能发、实际超限；高估的代价只是跑慢一点。
这与"不确定时必须选保守策略"是同一条要求。

账户额度的预留
--------------
**2026-11-21 起**预算 :data:`DEFAULT_TPM_BUDGET` = 40000（账户实际值，取满）。
背景：硅基流动嵌入模型当期免费，额度不按 token 计费，"卡得死"已无必要。
即便如此仍有"估算本身已偏大"与"失败重试也计入窗口"两道保守措施，
真实占用会低于 40000。

（历史：原值 25000，即 L0 账户 40000 的 62.5%，为同账户其他程序与估算误差
预留 37.5%。若日后计费恢复，设环境变量 ``EMBED_TPM_BUDGET=25000`` 即可回退。）

失败重试为什么要重复计入窗口
----------------------------
429 表示服务端没有处理，5xx/超时则**可能已经处理过**。无法区分时按最坏情况
记账：失败的那次也吃掉预算。代价是失败后限速更严，收益是"绝不因为重试而超限"。
"""
from __future__ import annotations

import math
import time
from collections import deque

import numpy as np

# ---------------------------------------------------------------- 默认参数

#: 每批最多提交的文本块数（分批的唯一"硬"上限，来自任务书要求）。
DEFAULT_BATCH_SIZE = 40

#: 每分钟 token 预算。**2026-11-21 起取账户实际值 40000**。
#:
#: 背景变更（用户明确，2026-11-21）：硅基流动（SiliconFlow）的嵌入模型
#: **当前免费**，额度不按 token 计费，故"卡得死、慢一点无所谓"的保守策略
#: 已无必要 —— 免费期应**跑满**，把导入时间降下来。原值 25000 是"为 L0
#: 账户 40000 预留空间"的保守取值，现直接取满。
#:
#: ⚠️ **恢复路径**：若日后嵌入改为计费（或换到限额更低的账户），
#: 只需设环境变量 / 用户 ``config.json`` 的 ``EMBED_TPM_BUDGET``（如
#: ``25000``），无需改代码 —— 该值经 :func:`app.kb.embed_settings` 读取。
DEFAULT_TPM_BUDGET = 40000

#: 限速窗口长度（秒）。
DEFAULT_WINDOW_SECONDS = 60.0

#: 单个批次的**最大重试次数**（即最多发出 1 + 3 = 4 次请求）。
DEFAULT_MAX_RETRIES = 3

#: 单个批次累计等待上限（秒）。超过一个限速窗口就没必要再等了。
DEFAULT_MAX_WAIT_PER_BATCH = 70.0

#: 整次调用的累计等待上限（秒）。防止"每批都刚好在上限内"叠成无限等待。
#:
#: **2026-11-21 起 180 → 900**（用户明确：免费期不卡那么死）。原 180 秒是为
#: "单份资料"设计的；实测导入大批量时（如 596 块 / 单份 185 块的大 PDF）
#: 会**在第 7 批左右触顶整批作废**，重跑要再等一遍。免费期把上限放宽到 900 秒
#: （15 分钟），单份超大资料也能在一次调用内跑完。
#:
#: ⚠️ 这是**「入库」路径**的耐心值。**「临时处理」路径**（对话框粘贴、要秒级出结果）
#: 不走这个值，而是走 :data:`QUICK_TOTAL_WAIT` —— 超时如实报错并建议
#: 「改用知识库入库」，绝不卡住对话。
#:
#: ⚠️ 恢复路径：设 ``EMBED_TOTAL_WAIT``（秒）即可覆盖，无需改代码。
DEFAULT_TOTAL_WAIT = 900.0

#: **「临时处理」路径的累计等待上限（秒）**。刻意远小于 :data:`DEFAULT_TOTAL_WAIT`：
#: 对话框粘贴的资料，用户要的是"马上出结果"，而不是"稳稳等到天荒地老"。
#: 超过这个时间就**如实失败**（把原因说清楚 + 指路知识库入库），
#: 而不是让对话卡在那里 —— 这正是"两条路径分开"的核心：
#: **入库可慢但可靠；临时要快，宁可失败。**
QUICK_TOTAL_WAIT = 60.0

#: 单批 token 估算超过「预算 × 本比例」时再切一刀（token 维度的二次分批）。
SPLIT_RATIO = 0.8

#: 拉丁字符的"每 token 字符数"。真实 BGE-M3 英文约 4，这里取 3（估得更保守）。
LATIN_CHARS_PER_TOKEN = 3.0

#: 估算的整体上界系数与每块固定开销（消息打包、特殊 token 等）。
ESTIMATE_MARGIN = 1.15
ESTIMATE_OVERHEAD = 4

#: 429 未给 Retry-After 时的退避基数（秒），按次数指数增长。
RATE_LIMIT_BACKOFF = 2.0
#: 超时 / 5xx 的退避基数（秒）。
ERROR_BACKOFF = 1.5

#: 单次等待上限：再长就该报错，而不是干等。
MAX_SINGLE_WAIT = 65.0

#: 最近一次嵌入运行的逐批状态（诊断用，**绝不含 API Key、也不存正文**）。
LAST_EMBED_RUN: dict | None = None


# ---------------------------------------------------------------- 异常类型


class EmbedBatchError(RuntimeError):
    """嵌入调用失败（分批 / 限速 / 重试链路的统一异常出口）。"""


class EmbedConfigError(EmbedBatchError):
    """配置或输入**不可能**在限速预算内满足 —— 重试没有意义，必须改配置。"""


class EmbedResponseError(EmbedBatchError):
    """服务返回的向量数量或维度不对 —— 数据不可信，**拒绝交给索引写入**。"""


class EmbedRateLimitError(EmbedBatchError):
    """限速相关失败：等待超过上限，或重试次数用尽。"""


# ---------------------------------------------------------------- token 估算


def _is_wide(ch: str) -> bool:
    """是否为"一字约一 token"的宽字符（CJK、假名、全角符号等）。"""
    o = ord(ch)
    return (0x2E80 <= o <= 0x9FFF or 0xAC00 <= o <= 0xD7AF
            or 0xF900 <= o <= 0xFAFF or 0xFE30 <= o <= 0xFE4F
            or 0xFF00 <= o <= 0xFFEF or 0x3000 <= o <= 0x303F)


def estimate_tokens(text: str) -> int:
    """保守估算一段文本的 token 数（**只高不低**，见模块说明）。"""
    text = text or ""
    wide = 0
    for ch in text:
        if _is_wide(ch):
            wide += 1
    narrow = len(text) - wide
    raw = wide + narrow / LATIN_CHARS_PER_TOKEN
    return max(1, int(math.ceil(raw * ESTIMATE_MARGIN)) + ESTIMATE_OVERHEAD)


def estimate_tokens_of(texts: list[str]) -> list[int]:
    """对一批文本逐个估算（一次算完，避免分批与限速各算一遍）。"""
    return [estimate_tokens(t) for t in texts]


# ---------------------------------------------------------------- 分批规划


def plan_batches(texts: list[str], *, batch_size: int | None = None,
                 token_budget: int | None = None,
                 token_counts: list[int] | None = None) -> list[list[int]]:
    """把文本切成批次，返回**下标**批次（保序、连续、每批非空）。

    两段式：

    1. 先按块数切，每批 ≤ ``batch_size``（默认 40）—— 这是硬上限；
    2. 再把"token 估算超过 ``预算 × SPLIT_RATIO``"的批按 token 再切。

    为什么需要第 2 步：40 块只是**块数**上限，并不保证 token 数在预算内。
    若某个块本身很长（bge-m3 单条上限 8192 token），一批 40 块可能远超 25000。
    这时若不切就直接发，要么撞限速、要么永远等不到窗口 —— 都不是我们想要的。

    单个块自己就超过整个预算时**不在这里报错**（仍让它单独成批），
    由 :meth:`TokenWindow.acquire` 在真正发送前给出明确错误 ——
    这样"能发但吃满预算"与"根本发不出去"两种情形有不同的报错点。
    """
    bs = int(batch_size if batch_size is not None else DEFAULT_BATCH_SIZE)
    if bs < 1:
        raise EmbedConfigError(f"批大小必须 ≥ 1，当前为 {bs}")
    budget = int(token_budget if token_budget is not None else DEFAULT_TPM_BUDGET)
    if budget < 1:
        raise EmbedConfigError(f"TPM 预算必须 ≥ 1，当前为 {budget}")
    counts = token_counts if token_counts is not None else estimate_tokens_of(texts)
    if len(counts) != len(texts):
        raise EmbedConfigError("token 估算长度与文本数量不一致")

    limit = max(1, int(budget * SPLIT_RATIO))
    out: list[list[int]] = []
    for start in range(0, len(texts), bs):
        group = list(range(start, min(start + bs, len(texts))))
        out.extend(_split_group_by_tokens(counts, group, limit))
    return out


def _split_group_by_tokens(counts: list[int], group: list[int],
                           limit: int) -> list[list[int]]:
    """把一组下标按 token 估算再切成若干段（保序、连续）。"""
    out: list[list[int]] = []
    cur: list[int] = []
    cur_tokens = 0
    for i in group:
        t = counts[i]
        if cur and cur_tokens + t > limit:
            out.append(cur)
            cur, cur_tokens = [], 0
        cur.append(i)
        cur_tokens += t
    if cur:
        out.append(cur)
    return out


# ---------------------------------------------------------------- 限速窗口


class TokenWindow:
    """滑动窗口 token 预算。

    窗口内"已发出"的 token 累计值（含失败重试的那几次）超过预算时，
    ``acquire`` 会**等到最早的记录滑出窗口**再放行。

    两条硬约束：

    - 单次 ``acquire`` 的累计等待不得超过 ``max_wait``；
    - 单个批次若本身就超过整个预算，直接 :class:`EmbedConfigError`
      （等一辈子也放不下，等待只会把错误掩盖成卡死）。

    ``sleep`` / ``clock`` 可注入 —— 测试用假时钟推进，无需真的等 60 秒。
    """

    def __init__(self, budget: int, *, window: float = DEFAULT_WINDOW_SECONDS,
                 max_wait: float = DEFAULT_MAX_WAIT_PER_BATCH,
                 sleep=None, clock=None):
        if budget < 1:
            raise EmbedConfigError(f"TPM 预算必须 ≥ 1，当前为 {budget}")
        self.budget = int(budget)
        self.window = float(window)
        self.max_wait = float(max_wait)
        self._sleep = sleep or time.sleep
        self._clock = clock or time.monotonic
        self._events: deque[tuple[float, int]] = deque()
        self._used = 0
        self.total_waits = 0
        self.total_wait_seconds = 0.0

    # ---- 只读视图 ----
    @property
    def used(self) -> int:
        """当前窗口内已记账的 token 数（未按时间清理，读之前先 ``_purge``）。"""
        self._purge(self._clock())
        return self._used

    def sleep(self, seconds: float) -> None:
        """等待指定秒数（走注入的 sleep，便于测试零耗时推进假时钟）。"""
        if seconds > 0:
            self._sleep(seconds)

    def snapshot(self) -> dict:
        return {"budget": self.budget, "window": self.window,
                "used_in_window": self.used, "waits": self.total_waits,
                "wait_seconds": round(self.total_wait_seconds, 3)}

    # ---- 内部 ----
    def _purge(self, now: float) -> None:
        cutoff = now - self.window
        while self._events and self._events[0][0] <= cutoff:
            _, tok = self._events.popleft()
            self._used -= tok

    def _record(self, now: float, tokens: int) -> None:
        self._events.append((now, tokens))
        self._used += tokens

    def acquire(self, tokens: int) -> float:
        """申请 ``tokens`` 的额度，必要时等待。返回本次累计等待秒数。

        拿到额度后**立即记账**（而不是等请求成功再记）：失败重试的那一次
        也已经占用了窗口 —— 宁可多算，不可少算。
        """
        tokens = max(0, int(tokens))
        if tokens > self.budget:
            raise EmbedConfigError(
                f"单批需要 {tokens} token，超过每分钟预算 {self.budget}："
                "这一批永远无法在限速内发出。请调小 Embedding 批大小 "
                "（EMBED_BATCH_SIZE），或调高 EMBED_TPM_BUDGET 后重试。"
            )
        waited = 0.0
        while True:
            now = self._clock()
            self._purge(now)
            if self._used + tokens <= self.budget:
                self._record(now, tokens)
                self.total_waits += 1 if waited > 0 else 0
                self.total_wait_seconds += waited
                return waited
            # 需要等最早那条记录滑出窗口
            need = self._events[0][0] + self.window - now + 0.05
            if need <= 0:
                need = 0.05
            if need > MAX_SINGLE_WAIT:
                need = MAX_SINGLE_WAIT
            if waited + need > self.max_wait:
                raise EmbedRateLimitError(
                    f"已达到限速等待上限（单批 {self.max_wait:.0f} 秒）："
                    f"窗口内已用 {self._used} / 预算 {self.budget} token，"
                    f"本批还需 {tokens} token。已停止发送，不做无限等待。"
                )
            self._sleep(need)
            waited += need


# ---------------------------------------------------------------- 重试判定


def _status_of(exc: BaseException) -> int | None:
    """取出 HTTP 状态码（拿不到返回 None）。"""
    code = getattr(exc, "status_code", None)
    if isinstance(code, int):
        return code
    resp = getattr(exc, "response", None)
    code = getattr(resp, "status_code", None)
    return code if isinstance(code, int) else None


def _retry_after_seconds(exc: BaseException) -> float | None:
    """解析 429 的 ``Retry-After``（只认数字形式；HTTP-date 形式忽略）。

    服务端明确说了等多久就听它的 —— 这是比自己拍退避时间更可靠的信息。
    """
    resp = getattr(exc, "response", None)
    headers = getattr(resp, "headers", None)
    if not headers:
        return None
    raw = None
    for key in ("retry-after", "Retry-After"):
        try:
            raw = headers.get(key)
        except Exception:  # noqa: BLE001 - 假响应对象可能没有 get
            raw = None
        if raw:
            break
    if not raw:
        return None
    try:
        seconds = float(str(raw).strip())
    except (TypeError, ValueError):
        return None          # HTTP-date 形式：不解析，退回自己的退避
    if seconds < 0:
        return None
    return min(seconds, MAX_SINGLE_WAIT)


#: 明确**不重试**的异常类型名（参数/凭据问题，重试只会重复失败）。
def _is_permanent(exc: BaseException) -> bool:
    """是否为"重试也没用"的错误（4xx 里除 429 之外的类）。"""
    code = _status_of(exc)
    if code is None:
        return False
    return 400 <= code < 500 and code != 429


def _is_retryable(exc: BaseException) -> bool:
    """是否属于可有限重试的瞬态错误（429 / 超时 / 连接失败 / 5xx）。"""
    name = type(exc).__name__
    if name in ("RateLimitError", "APITimeoutError", "APIConnectionError"):
        return True
    if name in ("AuthenticationError", "PermissionDeniedError",
                "BadRequestError", "NotFoundError"):
        return False
    code = _status_of(exc)
    if code == 429:
        return True
    if code is not None and code >= 500:
        return True
    return False


def _backoff_seconds(exc: BaseException, attempt: int) -> float:
    """本次重试应等待的秒数（attempt 从 1 开始）。"""
    ra = _retry_after_seconds(exc)
    if ra is not None:
        return ra
    base = (RATE_LIMIT_BACKOFF if type(exc).__name__ == "RateLimitError"
            or _status_of(exc) == 429 else ERROR_BACKOFF)
    return min(base * (2 ** (attempt - 1)), MAX_SINGLE_WAIT)


def _describe_error(exc: BaseException) -> str:
    """给出人话错误说明。**只取类型名与截断后的消息，不含任何凭据。**"""
    code = _status_of(exc)
    head = f"{type(exc).__name__}"
    if code is not None:
        head += f"（HTTP {code}）"
    msg = str(exc).replace("\n", " ").strip()[:160]
    return f"{head}: {msg}" if msg else head


# ---------------------------------------------------------------- 校验


def _as_matrix(vecs) -> np.ndarray:
    """把一批返回值转成 float32 二维矩阵（形状不对就抛）。"""
    arr = np.asarray(vecs, dtype=np.float32)
    if arr.ndim == 1 and arr.size == 0:
        return arr.reshape(0, 0)
    if arr.ndim != 2:
        raise EmbedResponseError(
            f"嵌入服务返回的向量不是二维数组（实际 {arr.ndim} 维，形状 {arr.shape}），"
            "数据不可信，已拒绝写入索引。"
        )
    return arr


def _validate_batch(arr: np.ndarray, expected_n: int, expected_dim: int | None,
                    label: str) -> int:
    """校验单批向量的**数量**与**维度**，返回该批维度。"""
    if int(arr.shape[0]) != int(expected_n):
        raise EmbedResponseError(
            f"{label}：返回向量数量与提交文本数量不符"
            f"（提交 {expected_n} 条 / 返回 {arr.shape[0]} 条）。"
            "若写入索引，行与文本会整体错位，因此已拒绝。"
        )
    dim = int(arr.shape[1])
    if dim <= 0:
        raise EmbedResponseError(f"{label}：返回向量维度为 {dim}，数据不可信。")
    if expected_dim is not None and dim != expected_dim:
        raise EmbedResponseError(
            f"{label}：向量维度与前面批次不一致（前面 {expected_dim} 维 / "
            f"本批 {dim} 维）。分批结果不可拼接，已拒绝写入索引。"
        )
    return dim


# ---------------------------------------------------------------- 主入口


def embed_texts_batched(
    texts: list[str],
    *,
    call_one,
    batch_size: int | None = None,
    token_budget: int | None = None,
    max_retries: int | None = None,
    total_wait: float | None = None,
    window: "TokenWindow | None" = None,
    on_batch=None,
) -> np.ndarray:
    """分批调用嵌入接口，返回 ``shape=(len(texts), dim)`` 的 float32 数组。

    参数
    ----
    - ``call_one``：**单次请求**的发送函数，签名 ``(list[str]) -> array-like``。
      把"怎么发"与"怎么分批/限速/重试"分开，是为了让限速与重试逻辑
      可以完全用假实现测试（零网络、零费用），也让将来换服务商只改这一处。
    - ``batch_size``：每批最多块数，默认 :data:`DEFAULT_BATCH_SIZE`（40）。
    - ``token_budget``：每分钟 token 预算，默认 :data:`DEFAULT_TPM_BUDGET`。
    - ``max_retries``：单批最大重试次数，默认 :data:`DEFAULT_MAX_RETRIES`。
    - ``total_wait``：整次调用累计等待上限，默认 :data:`DEFAULT_TOTAL_WAIT`。
    - ``window``：复用已有 :class:`TokenWindow`（多份资料共用同一账户配额时
      必须复用，否则每份资料各算一份预算，加起来仍会超限）。
    - ``on_batch``：``(info: dict) -> None`` 回调，每批结束后调用一次（含失败）。

    失败语义：**任何一批最终失败即整次失败**，抛 :class:`EmbedBatchError` 子类，
    不返回数组。调用方拿不到数组就不会写索引 —— 不存在"部分写入"。
    """
    global LAST_EMBED_RUN

    texts = list(texts or [])
    if not texts:
        # 空输入不发请求（少数调用方在"没有块"时也会走这里）。
        # 形状保持一维空数组：这是本函数改造前的既有行为，改成一维
        # 会让 `chunk_count`/`entry["chunks"]` 等处的旧判断失配。
        LAST_EMBED_RUN = {"batches": [], "total_chunks": 0, "requests": 0,
                          "failed_batch": None, "ok": True}
        return np.zeros((0,), dtype=np.float32)

    budget = int(token_budget if token_budget is not None else DEFAULT_TPM_BUDGET)
    retries = int(max_retries if max_retries is not None else DEFAULT_MAX_RETRIES)
    if retries < 0:
        raise EmbedConfigError(f"重试次数必须 ≥ 0，当前为 {retries}")
    total_wait_cap = float(
        total_wait if total_wait is not None else DEFAULT_TOTAL_WAIT)

    counts = estimate_tokens_of(texts)
    groups = plan_batches(texts, batch_size=batch_size, token_budget=budget,
                          token_counts=counts)
    win = window if window is not None else TokenWindow(budget)

    collected: list[np.ndarray] = []
    records: list[dict] = []
    expected_dim: int | None = None
    total_waited = 0.0
    requests = 0

    def _finish_ok() -> np.ndarray:
        global LAST_EMBED_RUN
        merged = np.vstack(collected) if collected else np.zeros((0, 0), np.float32)
        # ---- 最终校验：合并后总行数必须与输入逐行对应 ----
        if int(merged.shape[0]) != len(texts):
            raise EmbedResponseError(
                f"合并后向量行数 {merged.shape[0]} 与文本数量 {len(texts)} 不一致，"
                "已拒绝写入索引。"
            )
        LAST_EMBED_RUN = {
            "batches": records, "total_chunks": len(texts),
            "requests": requests, "batches_count": len(groups),
            "batch_size": int(batch_size if batch_size is not None
                              else DEFAULT_BATCH_SIZE),
            "token_budget": budget, "estimated_tokens": int(sum(counts)),
            "dim": expected_dim, "wait_seconds": round(total_waited, 3),
            "failed_batch": None, "ok": True,
        }
        return merged

    def _fail(exc: Exception, batch_no: int) -> None:
        global LAST_EMBED_RUN
        LAST_EMBED_RUN = {
            "batches": records, "total_chunks": len(texts),
            "requests": requests, "batches_count": len(groups),
            "batch_size": int(batch_size if batch_size is not None
                              else DEFAULT_BATCH_SIZE),
            "token_budget": budget, "estimated_tokens": int(sum(counts)),
            "dim": expected_dim, "wait_seconds": round(total_waited, 3),
            "failed_batch": batch_no, "ok": False,
            "error": _describe_error(exc),
        }

    for batch_no, idx in enumerate(groups, 1):
        batch_texts = [texts[i] for i in idx]
        need = sum(counts[i] for i in idx)
        waited = 0.0
        # ---- 限速：先申请额度，再（重试时反复）记账 ----
        try:
            waited = win.acquire(need)
        except EmbedBatchError as exc:
            _fail(exc, batch_no)
            raise
        total_waited += waited
        if total_waited > total_wait_cap:
            exc = EmbedRateLimitError(
                f"整次调用的累计等待已超过上限 {total_wait_cap:.0f} 秒，"
                "已停止（不做无限等待）。可稍后重试，或调小批大小 / 调高预算。"
            )
            _fail(exc, batch_no)
            raise exc

        arr: np.ndarray | None = None
        attempts = 0
        last_exc: Exception | None = None
        while attempts <= retries:
            attempts += 1
            try:
                raw = call_one(batch_texts)
                # 记账紧跟"请求真的发出去了"这一刻：这样后面无论因
                # 形状校验失败还是网络异常退出，都只算一次，不会重复计。
                requests += 1
                arr = _as_matrix(raw)
                expected_dim = _validate_batch(
                    arr, len(batch_texts), expected_dim,
                    f"第 {batch_no}/{len(groups)} 批（{len(batch_texts)} 条）")
                break
            except EmbedResponseError as exc:
                # 数量/维度不符是**数据层面**的拒绝：重试也变不出正确形状。
                _fail(exc, batch_no)
                raise
            except Exception as exc:  # noqa: BLE001 - 统一归类后再决定
                requests += 1
                last_exc = exc
                if _is_permanent(exc) or not _is_retryable(exc):
                    wrapped = EmbedBatchError(
                        f"第 {batch_no}/{len(groups)} 批发送失败（不重试）："
                        f"{_describe_error(exc)}"
                    )
                    _fail(wrapped, batch_no)
                    raise wrapped from exc
                if attempts > retries:
                    break
                delay = _backoff_seconds(exc, attempts)
                # 重试前把本批 token **再记一次账**：失败可能已在服务端生效，
                # 宁可按最坏情况占用窗口，也不让重试把限额撑破。
                try:
                    extra = win.acquire(need)
                except EmbedBatchError as exc2:
                    _fail(exc2, batch_no)
                    raise
                total_waited += extra
                delay = max(0.0, min(delay, MAX_SINGLE_WAIT))
                if total_waited + delay > total_wait_cap:
                    wrapped = EmbedRateLimitError(
                        f"第 {batch_no} 批重试等待将超过累计上限 "
                        f"{total_wait_cap:.0f} 秒，已停止：{_describe_error(exc)}"
                    )
                    _fail(wrapped, batch_no)
                    raise wrapped from exc
                # 退避也走窗口的 sleep，测试里注入假睡眠即可零耗时推进
                win.sleep(delay)
                total_waited += delay

        if arr is None:
            wrapped = EmbedRateLimitError(
                f"第 {batch_no}/{len(groups)} 批重试 {retries} 次后仍失败，已停止："
                f"{_describe_error(last_exc) if last_exc else '未知错误'}"
            )
            _fail(wrapped, batch_no)
            raise wrapped from last_exc

        collected.append(arr)
        record = {
            "batch": batch_no, "chunks": len(batch_texts),
            "estimated_tokens": int(need), "attempts": attempts,
            "wait_seconds": round(waited, 3), "status": "ok",
        }
        records.append(record)
        if on_batch is not None:
            try:
                on_batch(dict(record, total_batches=len(groups),
                              done_chunks=sum(r["chunks"] for r in records),
                              total_chunks=len(texts)))
            except Exception:  # noqa: BLE001 - 回调失败不影响嵌入
                pass

    return _finish_ok()
