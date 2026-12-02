"""首次配置向导与配置面板。

为什么单独成文件
----------------
``app.py`` 已是界面主入口（700+ 行）。配置相关的逻辑（平台预设、连接测试、
错误翻译、表单渲染）与主界面流程无关，放在这里能让 app.py 只留一行调用，
也便于单独推理与测试。

两条入口
--------
1. :func:`render_welcome` —— 首次启动、检测到尚未配置时，整个页面切成向导，
   而不是像改造前那样直接抛异常（``active_model()`` 会因缺配置而崩）。
2. :func:`render_config_panel` —— 侧栏常驻入口，随时改配置，改完即时生效。

设计要点
--------
- 平台选择同时覆盖**学校平台**与**任意 OpenAI 兼容平台**：选预设自动带出
  地址与模型名，选"自定义"则三项手填。这解决了"外校的人没有学校账号"
  的问题——对方填自己的 DeepSeek / 智谱 / 硅基流动 Key 一样能跑。
- 提供"测试连接"：真调一次模型，成功才让进主界面。避免填错了还往里走，
  到提问时才报一堆看不懂的错。
- 错误信息翻译成人话（401 → Key 无效、404 → 地址写错、超时 → 网络不通）。
"""
from __future__ import annotations

import time

import streamlit as st

import config

#: 向导里需要落盘的配置项（与 config.REQUIRED_LLM_KEYS 对应）
_LLM_KEYS = ("LLM_BASE_URL", "LLM_API_KEY", "LLM_MODEL")

#: 保存成功提示的停留时长（秒）—— ``st.toast`` 的 ``duration`` 只接受**正整数秒**
#: （源码 ``elements/toast.py``：``isinstance(duration, int) and duration > 0``，
#: 传 1.5 直接抛 ``StreamlitValueError``）。实测可见时长：
#: ``duration=1`` → 1.01s · ``2`` → 2.50s · ``3`` → 3.36s · ``'short'`` → 4.31s。
#: 用户要求"持续 1–1.5 秒"，故取 1（2 已跳 2.5 秒，超区间）。
_SAVE_TOAST_SECS = 1

#: 发完 toast 后**等这么久再切页**。为什么不能省：``st.rerun()`` 会把同一轮脚本
#: 刚入队、尚未 flush 的一次性元素**一起丢掉** —— 实测「toast → 立刻 rerun」
#: 与「success → 立刻 rerun」都**看不到**，而「toast → 等 1.2s → rerun」看得到。
#: 取 1.2（略大于 toast 的 1.01s）是为了让浮层**完整显示完**再切页，避免动画被
#: 页面切换打断。
_SAVE_TOAST_DWELL = 1.2

#: 嵌入通道（知识库用，可跳过）
_EMBED_KEYS = ("EMBEDDING_BASE_URL", "EMBEDDING_API_KEY", "EMBEDDING_MODEL")


# ---------------------------------------------------------------- 错误翻译

# ⚠️ V3 阶段四（#323）：实现已迁到 ``failure.py``，此处**再导出**同名符号。
# 迁移原因：任务书 §六.4 要求回答"是否可以重试"，而这必须与错误翻译用
# **同一套分类**——两处各写一份判据必然慢慢漂移（"401 翻译成密钥问题、
# 重试建议却归类成可重试"这类自相矛盾就是这么来的）。
# ``failure`` 只依赖标准库（不 import streamlit），因此后台工作线程也能用。
from failure import classify, friendly_error  # noqa: F401  (re-export)


# ---------------------------------------------------------------- 连接测试

def test_connection(base_url: str, api_key: str, model: str, *, timeout: float = 30.0) -> tuple[bool, str]:
    """真调一次模型，返回 (是否成功, 结果说明)。

    刻意**不经过** ``app.llm``——那里按配置项读取，而向导此处的值还没有落盘。
    直接构造客户端测试，语义更清晰，也不会污染既有配置。
    """
    from openai import OpenAI

    if not (base_url and api_key and model):
        return False, "三项都填写后才能测试连接。"
    try:
        client = OpenAI(base_url=base_url.strip(), api_key=api_key.strip(), timeout=timeout)
        resp = client.chat.completions.create(
            model=model.strip(),
            messages=[{"role": "user", "content": "请只回复两个字符：OK"}],
            max_tokens=32,
        )
        content = (resp.choices[0].message.content or "").strip()
        if content:
            return True, f"连接成功，模型已响应（返回：{content[:40]}）"
        # 推理模型可能把预算全用在思维链上，正文为空但通道其实是通的
        return True, "连接成功（模型只返回了推理过程，正文为空，属正常现象）。"
    except Exception as exc:  # noqa: BLE001 - 需要把各类异常统一翻译
        return False, friendly_error(exc)


# ---------------------------------------------------------------- 表单状态

def _init_state() -> None:
    """初始化表单默认值：优先用已有配置，其次用学校平台预设。"""
    presets = config.presets()
    if "_wiz_ready" in st.session_state:
        return
    for key, cfg_name in zip(("wiz_base", "wiz_key", "wiz_model"), _LLM_KEYS):
        st.session_state[key] = config.get(cfg_name)
    st.session_state["wiz_platform"] = _detect_platform(config.get("LLM_BASE_URL"))
    st.session_state["wiz_embed_base"] = config.get("EMBEDDING_BASE_URL")
    st.session_state["wiz_embed_key"] = config.get("EMBEDDING_API_KEY")
    st.session_state["wiz_embed_model"] = config.get("EMBEDDING_MODEL")
    st.session_state["_wiz_ready"] = True
    # 首次进入若全空，用预设填上地址与模型名，减少手打
    if not st.session_state["wiz_base"]:
        st.session_state["wiz_base"] = presets["ahau"]["base_url"]
        st.session_state["wiz_model"] = presets["ahau"]["model"]


def _detect_platform(base_url: str) -> str:
    """按地址反查属于哪个预设平台，用于回显选择框。"""
    base_url = (base_url or "").strip().rstrip("/")
    for key, preset in config.presets().items():
        if preset["base_url"].rstrip("/") and preset["base_url"].rstrip("/") == base_url:
            return key
    return "custom" if base_url else "ahau"


def _on_platform_change() -> None:
    """切换平台时把对应预设写进表单。"""
    preset = config.presets().get(st.session_state.get("wiz_platform", "ahau"), {})
    if preset.get("base_url"):
        st.session_state["wiz_base"] = preset["base_url"]
    if preset.get("model"):
        st.session_state["wiz_model"] = preset["model"]


# ---------------------------------------------------------------- 表单主体

def _announce_saved(*, compact: bool) -> None:
    """弹一条「配置成功」提示，并**等它显示完**才让调用方 ``st.rerun()``。

    为什么必须是「先显示、等一下、再 rerun」（这是本轮实测出来的，不是猜测）：
    ``st.rerun()`` 会把**同一轮脚本刚入队、尚未 flush 的一次性元素一起丢掉**。
    四种写法的实测对照：

        A. ``toast`` → 立刻 ``rerun``      ❌ 看不到
        B. ``toast`` → 等 1.2s → ``rerun`` ✅ 看得到
        C. 只 ``toast``（不 rerun）        ✅ 看得到
        D. ``st.success`` → 立刻 ``rerun`` ❌ 看不到

    改造前的设置页正是 D（``st.success`` 紧随 ``st.rerun()``），所以用户点了
    「保存并开始使用」**什么都没看到** —— 这就是本轮要修的缺陷。

    为什么用 ``sleep`` 而不用"把提示存进 ``session_state``、rerun 后在新一轮里
    再渲染"：后者在 ``compact=False``（首次向导）这条链路上**行不通** ——
    rerun 之后页面已被切成主界面，向导的渲染代码不再执行，存下的标志没有
    消费者。而 ``sleep`` 只有 1.2 秒、且只在用户**主动点击保存**时发生一次，
    对交互无可感影响。
    """
    msg = "已保存，下次提问即生效。" if compact else "配置已保存，正在进入主界面…"
    st.toast(msg, icon=":material/check_circle:", duration=_SAVE_TOAST_SECS)
    time.sleep(_SAVE_TOAST_DWELL)


def _render_form(*, compact: bool) -> bool:
    """渲染配置表单，返回是否已完成保存。"""
    presets = config.presets()

    st.selectbox(
        "模型平台",
        options=list(presets.keys()),
        format_func=lambda k: presets[k]["label"],
        key="wiz_platform",
        on_change=_on_platform_change,
        help="选学校平台或任意 OpenAI 兼容平台；不在这里的选「自定义」。",
    )
    note = presets.get(st.session_state.get("wiz_platform", "ahau"), {}).get("note", "")
    if note:
        st.caption(note)

    st.text_input("接口地址（base_url）", key="wiz_base",
                  help="需以 /v1 结尾，例如 https://api.deepseek.com/v1")
    st.text_input("模型名（model）", key="wiz_model",
                  help="例如 deepseek-chat、glm-4-plus")
    st.text_input("API Key", key="wiz_key", type="password",
                  help="只保存在本机，不会上传到任何地方。")

    with st.expander("知识库嵌入通道（可选，不使用知识库可跳过）"):
        st.caption("知识库检索需要单独的嵌入模型；不填则知识库功能不可用，其余功能不受影响。")
        st.text_input("嵌入接口地址", key="wiz_embed_base")
        st.text_input("嵌入模型名", key="wiz_embed_model")
        st.text_input("嵌入 API Key", key="wiz_embed_key", type="password")

    col_test, col_save = st.columns(2)
    saved = False

    with col_test:
        if st.button("测试连接", width="stretch"):
            ok, msg = test_connection(
                st.session_state["wiz_base"],
                st.session_state["wiz_key"],
                st.session_state["wiz_model"],
            )
            if ok:
                st.success(msg)
            else:
                st.error(msg)

    with col_save:
        if st.button("保存并开始使用", type="primary", width="stretch"):
            base = st.session_state["wiz_base"].strip()
            key = st.session_state["wiz_key"].strip()
            model = st.session_state["wiz_model"].strip()
            if not (base and key and model):
                st.warning("接口地址、模型名、API Key 三项都需要填写。")
            else:
                values = {"LLM_BASE_URL": base, "LLM_API_KEY": key, "LLM_MODEL": model}
                # 嵌入通道三项齐全才保存，避免存半截配置
                embed = {
                    "EMBEDDING_BASE_URL": st.session_state["wiz_embed_base"].strip(),
                    "EMBEDDING_API_KEY": st.session_state["wiz_embed_key"].strip(),
                    "EMBEDDING_MODEL": st.session_state["wiz_embed_model"].strip(),
                }
                if all(embed.values()):
                    values.update(embed)
                config.set_values(values)
                saved = True
                # ⚠️ 提示必须在**这里**发（而不是交给 caller 在 rerun 前发）：
                #    提示要能显示完，就必须赶在 ``st.rerun()`` 之前、且中间留出
                #    展示时间。caller 那边是「if saved: rerun()」紧跟着执行，
                #    把提示放过去会被 rerun 吃掉（实测写法 A/D）。
                _announce_saved(compact=compact)

    return saved


# ---------------------------------------------------------------- 对外入口

def render_welcome() -> None:
    """首次启动的整页向导（未配置时取代主界面）。"""
    _init_state()
    st.title(config.APP_NAME_EN)
    st.caption("首次使用：先配置模型通道，两步即可开始。")

    st.info(
        "本程序**不内置任何密钥**。请填写你自己的模型通道——"
        "可以是学校平台，也可以是 DeepSeek、智谱等任意 OpenAI 兼容平台。"
    )

    if _render_form(compact=False):
        st.rerun()
    st.stop()


def render_config_panel() -> None:
    """侧栏常驻配置面板（已配置后随时修改）。

    ⚠️ 这里**不再自己发提示**：保存成功的提示已由 :func:`_render_form` 内部
    用 :func:`_announce_saved` 发出（并等它显示完）。若在此处再补一句
    ``st.success``，它会**紧挨着** ``st.rerun()`` 被丢掉（实测写法 D），既
    看不见、又让"提示到底在哪发"出现两个说法。
    """
    _init_state()
    with st.expander("配置模型通道"):
        st.caption(f"当前：{config.active_summary()}")
        if _render_form(compact=True):
            st.rerun()
