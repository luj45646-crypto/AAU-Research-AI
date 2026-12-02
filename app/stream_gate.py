"""首轮请求的「流式闸门」：把**正文**边生成边放行，把**内部协议**扣下。

为什么需要它（第 60 轮取证结论）
--------------------------------
简单问答（模型直接作答、不调工具）走的是「首轮回复**就是**最终答案」那条分支
（无观察 ⇒ ``need_synth=False`` ⇒ ``raw = 首轮回复``）。而首轮请求此前是
**非流式**的 —— 于是整条链路上一次流式调用都没有，正文只能在收尾时一次性
落库。用户先干等（界面只有「正在思考中」），然后「一次性出现一大段文字」。
生产库的客观证据：4 个「你是谁」任务的 body 事件恰好是 **1 块 487–517 字、
0 字/秒**，而同会话走综合路径的任务都是几十块的逐字增长。

把首轮改成流式后立刻出现一个新问题：首轮产出**可能不是答案**，而是
``【下一步】思考：…／行动：kb／输入：…`` 这类内部协议。协议不该给用户看到。
闸门就是解决这个：逐帧判定「现在放还是扣」。

三条硬约束（都是实施时踩过的）
------------------------------
1. **试探期先攒着**：前缀还没攒够 :data:`PROBE_CHARS` 字、也没露出协议特征时
   一个字都不放 —— 实测协议特征几乎都在开头，攒十几个字即可判清，而这段
   延迟只有零点几秒。
2. **一旦放行就不再收回**：放行后若再见到协议特征就撤回，会让用户看到
   「答案闪一下又消失」。真正的回收只由调用方在**确知这不是答案**时显式
   :meth:`discard`（例如随后要跑循环、或要重新综合出一份正文）。
3. **重试 / 非流式兜底必须整体替换**：同一份产出若被重试覆盖，要先把已放行的
   内容整体清掉（:meth:`reset`），否则界面上会变成「两遍答案拼在一起」。

与写侧的对接
------------
``on_delta(chunk)`` 与 ``on_replace(text)`` 的语义与 :mod:`task_worker` 的
``_on_delta`` / ``_on_replace`` 一一对应：前者是**增量**（写侧自己累加），
后者是**整体替换**（写侧按 ``reset`` 事件处理，界面整块清空重画）。
"""
from __future__ import annotations

import parser

#: 试探期长度（字符）。攒够这么多字仍没露出协议特征，就判定为「正文并开始放行」。
#: 取 16 是实测折中：协议标记（``【下一步】``/``思考：``）都在前十几个字内出现，
#: 而 16 个字在推理模型上的等待只有零点几秒，不影响"逐字出现"的观感。
PROBE_CHARS = 16


class AnswerGate:
    """首轮流式闸门：正文放行，内部协议扣下。见模块文档。"""

    def __init__(self, on_delta, on_replace, on_thinking=None) -> None:
        self._on_delta = on_delta
        self._on_replace = on_replace
        #: 思维链回调（``on_thinking(delta)``）。**它不过闸门**：
        #: 思维链本来就不是正文，只该进"思考中"面板（见 :meth:`think`）。
        self._on_thinking = on_thinking
        self._text = ""        # 本轮已收到的全部内容（不论是否放行）
        self._open = False     # 已判定为正文并开始放行
        self._closed = False   # 已判定为协议，本轮不再放行
        self._sunk = False     # 界面上已有本轮的正文（撤回时要整体清空）

    # ---- 状态（供诊断/测试）----
    @property
    def forwarded(self) -> str:
        """本轮已经放到界面上的文本（空串表示一个字都没放）。"""
        return self._text if self._sunk else ""

    @property
    def suppressed(self) -> bool:
        return self._closed

    # ---- 思维链入口（不经闸门）----
    def think(self, delta: str) -> None:
        """思维链增量 → 思考面板。

        为什么**不**做任何裁决：闸门的存在意义是"别把内部协议混进正文"，
        而思维链根本不会进正文（它走独立通道，见 :mod:`app.llm` 的
        ``on_reasoning``）。实测本通道会有 **16 秒只有思维链**的阶段
        （``_faoscratch/probe_stream_shape2.py``：1109 字正文之前先来 2480 字
        思维链），这段若不给界面任何东西就是纯白屏 —— 直接对应
        "点击发送后长时间空白"这条用户抱怨。
        """
        if delta and self._on_thinking is not None:
            self._on_thinking(delta)

    # ---- 流式入口 ----
    def feed(self, delta: str) -> None:
        """收到一段增量。``delta`` 与 ``on_delta`` 的契约一致（增量，不是累计）。"""
        if not delta:
            return
        if self._closed:
            # 已判定是协议：继续攒（供调用方排查），但一个字都不放。
            self._text += delta
            return
        self._text += delta
        if not self._open:
            if parser.looks_like_loop_protocol(self._text):
                self._closed = True
                return
            if len(self._text) < PROBE_CHARS:
                return
            self._open = True
            self._emit(self._text)   # 补发试探期攒下的
            return
        self._emit(delta)

    def restart(self, full_text: str) -> None:
        """非流式兜底：通道没吐出可用增量、改用整段回复 —— 整体替换而非追加。"""
        self.reset()
        self.feed(full_text or "")

    # ---- 调用方在拿到完整回复后显式裁决 ----
    def commit(self) -> None:
        """确知「这份产出就是最终答案」：把试探期扣下的补发出去。"""
        if self._closed or self._open:
            return
        if self._text:
            self._open = True
            self._emit(self._text)

    def discard(self) -> None:
        """确知「这份产出不是答案」（要跑循环 / 要重新综合）：撤回已放行的正文。

        为什么必须撤回而不是留着：随后综合出来的正文是从头开始的，留着会让
        界面上出现「半截计划 + 完整答案」的拼接。
        """
        if self._sunk:
            self._on_replace("")
            self._sunk = False
        self._closed = True
        self._open = False

    def reset(self) -> None:
        """作废本轮，准备接收**另一份**产出（重试用）。已放行的内容整体清空。"""
        if self._sunk:
            self._on_replace("")
            self._sunk = False
        self._text = ""
        self._open = False
        self._closed = False

    # ---- 内部 ----
    def _emit(self, chunk: str) -> None:
        self._on_delta(chunk)
        self._sunk = True
