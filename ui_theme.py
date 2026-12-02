"""界面视觉层：设计 token、整站 CSS、产品头部（所有页面共用）。

它解决什么问题
--------------
改造前 ``app.py`` 是一条 2100 行的竖线：CSS、品牌头部、渲染助手、四个功能区、
主流程全挤在一个文件里。拆成四个独立页面后，CSS 与品牌头部若仍留在入口，
要么每个页面重复一份，要么只能靠入口"提前渲染"（那就回到假页面了）。
这里把「所有页面都要用、且与页面内容无关」的部分收拢成一个模块。

边界
----
- 只放**纯视觉**：``<style>`` 注入、设计 token、语义标题、产品头部。
- 不碰任何业务状态、不读写 session_state、不调模型。
- CSS 保留**全部既有类名**（.dots / .sec-title / .phase / .ahu-* …）——
  界面测试与既有渲染函数都依赖它们。

👁 交付口径：「公网链接、评委自己打开」。第一屏就是全部印象，可读性优先于装饰。
"""
from __future__ import annotations

import base64
from functools import lru_cache
from pathlib import Path

import streamlit as st

import config

# ⚠️ 刻意**不**在模块顶层 ``from app.llm import active_model``（2026-11-27 实测）。
#
# ``app/llm.py`` 顶层 ``from openai import OpenAI, Timeout``，而 ``openai``
# 连类型子模块一起导入实测 **≈ 1.9 s**（``-X importtime``：``openai`` 累计
# 1.88 s，其中 ``openai.types`` 1.68 s）。本模块被**每一个页面**导入
# （``inject_css`` / ``render_brand_header`` 是全局壳层），于是这 1.9 s
# 变成了"打开任何一页都要付"的固定税 —— 而本模块真正用到的只有
# ``active_model()``，它干的只是 ``load_configs()[0].model`` **读配置**，
# 完全不碰 openai 客户端。
#
# 改为在 :func:`render_brand_header` 内部按需导入：只有真正渲染品牌头时
# 才付这笔钱，且 Streamlit 首次渲染后模块已在 ``sys.modules`` 里，后续零成本。
# 行为与文案**逐字不变**（同一次调用、同一个函数）。

#: 产品副标题
BRAND_SUB = "本地优先 · 科研任务规划智能体 · 每条结论可回原文核对"

#: 品牌标识素材路径（**无文字版**：抽象字母 A + 展开书本 + 科技弧线 + 星芒）。
#:
#: ⚠️ 2026-12-02 品牌更新：原徽标是**代码画的** DNA 双螺旋内联 SVG（白线 + 蓝方块底）。
#:    用户提供了最终确定的 Logo 位图，要求「忠实使用提供的素材，不要重绘」。
#:    ⇒ 改为读取项目内静态素材，**不再用代码画图形**，也**不保留旧图标叠加**。
#:
#: ⚠️ 素材规格（``assets/brand/aau-research-ai-logo.png``，150x96，18.8KB）：
#:    · 由用户提供的 1402x1122 原图加工而来 —— 只做三件事：**去纯白底**（原图是
#:      #FDFEFE 白底，而侧栏是暖白 ``--ahu-side #FAFAF8``，不去底会贴出一块白方块，
#:      违反「不增加背景块」）、**裁到主体外接框**、**等比缩到 96px 高**
#:      （品牌位显示 34~44px，96px 恰好覆盖 44px 的 @2x；再大只会让内联 base64
#:      从 26KB 涨到 53KB，而侧栏每轮 rerun 都要带着它走）；
#:    · 图形本身**像素级保留**（抽象 A / 书本 / 弧线 / 星芒、明亮蓝→青→绿渐变），
#:      未重绘、未拆解重组；
#:    · 原始素材留档在同目录 ``aau-research-ai-logo-original.png``，日后可重新加工。
BRAND_LOGO_PATH = Path(__file__).resolve().parent / "assets" / "brand" / "aau-research-ai-logo.png"


@lru_cache(maxsize=1)
def brand_logo_data_uri() -> str:
    """把品牌 Logo 读成 ``data:image/png;base64,…``（读一次，之后走缓存）。

    为什么内联成 data URI 而不是 ``st.image`` / 静态文件 URL：
      · 品牌头是**一段自写 HTML**（logo + 名称 + 副标题在同一行、同一基线），
        ``st.image`` 是独立 Streamlit 元素，塞进去会把这一行拆成两块、破坏对齐；
      · 项目没开 ``server.enableStaticServing``，没有静态文件路由可用；
      · 与改造前的内联 SVG 口径一致：**零外部请求**，离线/弱网首屏不受影响。
    ⚠️ ``lru_cache``：本函数每次侧栏渲染都会调用，不缓存就会每次重读磁盘 + 重编码
       39KB（Streamlit 每轮 rerun 都要画侧栏）。
    ⚠️ 文件缺失时返回空串、**不抛异常**：品牌素材丢了的正确表现是"少一个图标"，
       而不是"整个应用起不来"。
    """
    try:
        raw = BRAND_LOGO_PATH.read_bytes()
    except OSError:
        return ""
    return "data:image/png;base64," + base64.b64encode(raw).decode("ascii")

#: 整站 CSS（Modern Scientific AI · 蓝白科研工作台）。
AHU_CSS = """
<style>
/* ===== 设计 token（2026-11-28 第 56 轮 · 「去祭奠感 · 一处点睛色」）=====
   ⚠️⚠️ **配色口径（同日第三次修订，以此为准）**：
   第 54 轮先按《UI 美化方案》+ skill 的 **teal 体系**落地。用户看到实物后连提两次：
     ① 「类似首页的这种大面积背景还是原来的白色吧，现在这种浅绿色眼睛看着不舒服」
     ② 「**不行这绿色好难受，全部改成白底黑字**」
   ⇒ 第 54 轮末**整体退出绿/teal 色系**，改回**纯白底 + 近黑文字 + 中性灰面**。

   ⭐ 第 54 轮的判定依据（不是"用户随口一说"）：
     · 大面积绿色底：即使只有 1.043 的极弱对比，**铺满整屏也形成整体偏色**，
       长时阅读更累 —— 这属**主观体验判据**，泛化不到"可读性缺陷"。
     · 主色/文字/面色全部带绿：**同类不适叠加**（导航、按钮、气泡、线框处处是绿）。
   ⭐ 结论：**用户体感优先于配色体系的形式一致性** —— 一个"看起来高级"但让用户
      眼睛难受的体系，是这个项目的**失败**，不是"设计坚持"。

   ⭐⭐ 第 56 轮（本轮）：中性灰体系"过冷"了 —— 纯黑发送按钮 + 黑底 Logo +
      深灰选中态 + 冷灰边框 + 大留白 + 细线图标，**全部无彩色**，中文语境下
      像黑白照/悼念页（"祭奠感"）。
      ⚠️ 但**不推翻第 54 轮的结论**：页底仍纯白、正文仍深色、仍不用大面积色块。
      ⇒ 本轮只做两件事（**只此两件，禁止扩张**）：
        ① 引入**一处点睛色**（天青蓝 #0284C7），视觉面积 **<=5%**；
        ② 把**冷灰**换成**暖灰**（侧栏/次级面带极淡米黄，正文用暖黑）。
      ⇒ 判据："改完**还像白底黑字的简约界面**，但不再像悼念页"。

   现口径（2026-11-28 第 56 轮「去祭奠感 · 一处点睛色」）：
     品牌主色 #0284C7（**底色/图形**，白 4.10 过图形 3.0）· 深阶文字 #0369A1（白 5.93）
     选中淡底 #F0F9FF · 选中 hover #E0F2FE · 品牌系边框 #BAE6FD
     页面底 纯白（不动）· 侧栏 #FAFAF8 · 次级面/气泡 #F7F7F5（**暖灰**）
     分隔线 #E7E5E4 · 主文字 #1F2328（暖黑）· 次级 #57534E · 弱化 #6B6560
     语义绿 #16A34A（**状态图形**，白 3.30）· 绿文字阶 #15803D（白 5.02）· 绿淡底 #F0FDF4

   ⚠️ 「一处点睛色」怎么落（**本轮唯一的设计意图**，勿扩张）：
      白底 + 黑字 + 灰边框**全部保持不动**，只引入**一个品牌色**（天青蓝）。
      品牌色的视觉面积目标 **<= 5%**：只出现在
        ① 发送按钮圆底  ② Logo 方底  ③ 侧栏/会话选中态  ④ 状态标签  ⑤ 空状态图标
      其余位置（页底 / 正文 / 分隔线 / 卡片）一律**无色**，只是把"冷灰"改成"暖灰"。
      ⇒ 判据不是"好不好看"，而是"**改完还像白底黑字的简约界面**"。
      ⚠️ 禁止扩张到：彩色背景 / 大面积色块 / 布局结构 / 文案 / 功能逻辑。

   ⚠️ **对比度分工（本轮最容易被忽略的一条）**：
      用户定稿的 #0284C7（白 4.10）与 #16A34A（白 3.30）都**过图形门槛 3.0、
      未达文字 AA 4.5**。而用户同时要求"正文与背景对比度 >= 4.5"。
      ⇒ 分工：**底色/图形用定稿原色，承载文字改用同色相深阶**
         （#0369A1 / #15803D，肉眼几乎同色）。这不是改用户定的色，
         而是把"一个色"按**用途**拆成"底色档 + 文字档"两档，两档同色相。

   ⚠️ 变量名仍叫 ``--ahu-blue*`` 而值已是品牌色（**必读**）：
      本文件内 `var(--ahu-blue*)` 出现 **90 次**，另有 `.streamlit/config.toml`、
      `tests/app_test.py` 按这些**名字**取值。改前缀 = 把"换色"变成"改契约"，
      要同步 90+ 处引用 + 4 套测试断言。故继续「**换值不换名**」：
      语义上 ``--ahu-blue`` 已等价于「**品牌主色**（brand/primary）」。

   ⚠️ 本次是**整体迁移**，不是叠加：不留上一版的**中性近黑**体系
      （#111827 / #000000 / #F3F4F6 / #E5E7EB / #D1D5DB / #111111 / #5A6170 / #676D74），
      也不留更早的 teal 体系（#0F766E / #115E59 / #14B8A6 / #F0FDFA / #CCFBF1 …）
      与蓝色体系（#2563EB / #1D4ED8 / #EFF6FF / #3478E5 …），
      避免页面出现两种主色或两种灰。

   ⚠️ 对比度已逐项核算（**五底**：白 / 侧栏 #FAFAF8 / 次面 #F7F7F5 /
      品牌淡底 #F0F9FF / 绿淡底 #F0FDF4）：
      `--ahu-ink` 14.73 · `--ahu-ink-2` 7.11 · `--ahu-ink-3` 5.36
      `--ahu-blue-strong` 5.57（最深底）· `--ahu-ok-strong` 4.70（最深底）
      ⇒ 承载文字的 token **全部过 WCAG AA 4.5:1**；
      纯图形 token（--ahu-blue 4.10 / --ahu-ok 3.30 / --ahu-blue-lite 1.67）
      按 AA 图形门槛 3.0 判定（--ahu-blue-lite 为纯装饰，不承载信息）。
   ⚠️ 本文件是**权威源**：`.streamlit/config.toml`（喂原生组件）必须逐项同源，
      改一侧必改另一侧（`tests/app_test.py::test_theme_unification_static` 会红）。 */
:root {
    /* ===== 字号阶梯（2026-11-26 · minimalist-ui 重构）=====
       ⚠️ 改造前**没有字号体系**：64 处 font-size 用了 **27 个不同取值**，
          其中 0.70/0.72/0.73/0.74/0.75/0.76/0.78/0.79/0.80 这 9 个挤在
          1–2px 的差里，肉眼无法区分 ⇒ 等于没有层级，用户读不出主次。
       现收敛为 **6 档**（对齐 Notion × OpenAI 体系的 30/24/20/16/14/12）：
          display 1.875rem = 30px      首页主标题（首屏唯一大标题）
          h1      1.5rem   = 24px      页面标题（"知识库"/"历史记录"…）
          h2      1.25rem  = 20px      区块标题（品牌名 / 统计数字）
          h3      1rem     = 16px      小节标题（.ahu-sec / 输入框正文）
          body    0.875rem = 14px      **正文基准**（原 0.8–0.92rem 全部并入）
          small   0.75rem  = 12px      元信息 / 标签 / 说明（原 0.62–0.79rem 并入）
       ⚠️ 用变量而非直接写数值：层级要成为**可复用契约**，而不是散落各处的魔数。
          改一档即全站同步，不会再出现"顺手写个 0.78"这种漂移。
       ⚠️ 已知副作用（如实）：small 档由 0.62–0.72 提到 0.75 后，侧栏等窄容器内
          文字会**变大 4–21%**，可能增加省略号。已实机截图逐页确认（见交付说明）。 */
    --ahu-fs-display: 1.875rem;
    --ahu-fs-h1:      1.5rem;
    --ahu-fs-h2:      1.25rem;
    --ahu-fs-h3:      1rem;
    --ahu-fs-body:    0.875rem;
    --ahu-fs-small:   0.75rem;

    --ahu-blue:        #0284C7;   /* 品牌主色（天青蓝）：**底色 / 图形**专用 ——
                                     主按钮底 / 发送按钮 / Logo 底 / 进度条 / 圆点。
                                     ⚠️ 名字沿用 blue，语义已是「主色」，理由见本节开头。
                                     实测：白字/白图标于其上 **4.10:1**（过图形门槛 3.0）。
                                     ⚠️ 4.10 **未达文字 AA 4.5** ⇒ 本 token **禁止**直接
                                        承载文字（小字尤甚）；需要品牌色文字时一律用
                                        ``--ahu-blue-strong``（同色相深一阶，5.93）。
                                        这是本轮「一处点睛色」的关键分工：
                                        色值按用户定稿，可读性靠同色相深阶兑现。 */
    --ahu-blue-strong: #0369A1;   /* 品牌深阶：**文字 / 悬停加深**（比主色深一档）。
                                     实测白底 **5.93:1**（过 AA 4.5），品牌淡底上 5.57。
                                     与 #0284C7 同色相、仅明度低一档 ⇒ 肉眼几乎同色，
                                     同时满足"点睛色"与"正文 >=4.5"两条硬要求。 */
    --ahu-blue-lite:   #7DD3FC;   /* 提亮端（淡品牌色）：**仅装饰性图形** ——
                                     空状态图标 / 弱化点缀（用户第 5 项点名）。
                                     ⚠️ 白底仅 1.67:1，**禁止**承载任何文字/信息图形。 */
    --ahu-blue-soft:   #F0F9FF;   /* 品牌 8% 淡底：**导航当前项 / 选中背景 / 小块浅底**。
                                     用户定稿值。白底 1.13 —— 极淡，但作"选中"足够可见。
                                     ⚠️ 仅用于**小块**选中/浅底，不做任何全屏底色。 */
    --ahu-blue-soft-2: #E0F2FE;   /* 选中态 hover（比 soft 深一阶，同为品牌色系） */
    --ahu-blue-line:   #E7E5E4;   /* **次要边框（暖灰）**：徽章 / 引文串 / 附件面板 /
                                     步骤序号圆的描边 —— 与 --ahu-line 同值。
                                     ⚠️ 名字沿用 blue，但值已是**暖灰**（同「换值不换名」）。
                                        理由：这些边框在用户口径里属「边框等次要灰」，
                                        必须保持灰、不得变蓝 —— 否则品牌色面积失控、
                                        "灰边框保持不动"的约束被破坏。
                                     ⚠️ **真正的品牌色系边框不存在**：本轮不收窄到"品牌
                                        小元素描边"，因为那会让每个徽章/引文都带蓝边，
                                        视觉面积远超 5%。品牌色只出现在 5 个点名位置。 */
    --ahu-blue-rgb:    2, 132, 199; /* 主色 RGB 分量：供 rgba() 阴影/描边复用，
                                     避免把 #0284C7 手工换算成十进制时写错。
                                     ⚠️ 改上游色值必须同步改这里（否则光晕/描边不同色） */
    --ahu-ink:         #1F2328;   /* 主文字：**暖黑**（替代纯黑，去掉冷硬观感）。
                                     实测五底（白 / 侧栏 / 次面 / 品牌淡底 / 绿淡底）
                                     最差 **14.73:1** —— 远过 AA。 */
    --ahu-ink-rgb:     31, 35, 40; /* 主文字 RGB 分量：供 rgba() 阴影复用 */
    --ahu-ink-2:       #57534E;   /* 次级文字：**暖灰**（原 #5A6170 为冷灰）。
                                     实测五底最差 **7.11:1**（过 AA）。 */
    --ahu-ink-3:       #6B6560;   /* 弱化文字：编号 / 元信息（**暖灰**）。
                                     实测五底最差 **5.36:1**（过 AA 4.5，余量比上一版更足）。
                                     ⚠️ 方案原建议 #98A2B3 白底仅 2.58:1，**未采纳**。 */
    --ahu-surface:     #FFFFFF;   /* 纯白：对话内容卡片 / 输入框（**保持不动**）。 */
    --ahu-canvas:      #FFFFFF;   /* 页面整体底色：**纯白**（用户明确"保留"）。
                                     ⚠️ 2026-11-28 用户连提两次后定为纯白：
                                        「类似首页的这种大面积背景还是原来的白色吧，
                                         现在这种浅绿色眼睛看着不舒服」
                                        「不行这绿色好难受，全部改成白底黑字」。
                                        绿色底哪怕只有 1.043 的极弱对比，铺满整屏
                                        仍形成**整体偏色**，长时阅读更累 ——
                                        属主观体验判据，不是可读性缺陷，
                                        故**按用户感受为准**（体感优先于体系形式）。
                                     ⚠️ 第 56 轮"去祭奠感"同样**保留纯白页底** ——
                                        本轮只把"偏冷的灰"换成"偏暖的灰"，
                                        即侧栏与卡片槽位带极淡米黄（下两行），
                                        而**页底仍是纯白**（大面积不动）。 */
    --ahu-side:        #FAFAF8;   /* 侧栏背景：**极淡暖白**（原与页底同为纯白）。
                                     第 56 轮：冷灰 → 暖灰体系，侧栏带一丝米黄，
                                     与纯白页底形成"暖-冷"极弱分界（白底 1.03 —— 极淡）。
                                     ⚠️ 分界仍主要靠 1px 暖灰分隔线（--ahu-line）。 */
    --ahu-surface-2:   #F7F7F5;   /* 次级面：统计卡 / 边界条 / 证据面 / 悬停底。
                                     **暖灰**（原 #F3F4F6 为冷灰）。 */
    --ahu-line:        #E7E5E4;   /* 分隔线 / 输入框边界：**暖灰**（原 #E5E7EB 为冷灰）。
                                     实测：纯白上 1.26 —— 可见但不抢视线。 */
    --ahu-line-soft:   #F2F1EF;   /* 更轻的分隔线（比 --ahu-line 再淡一阶，同为暖灰） */
    --ahu-user-bubble: #F7F7F5;   /* 用户消息气泡底（暖灰），与纯白 AI 阅读面区分 */
    --ahu-ok:          #16A34A;   /* 语义绿：**状态图形**专用（圆点 / 状态条左线 / 勾选）。
                                     用户第 4 项定稿值（"最强的'活着'信号"）。
                                     实测白底 **3.30:1**（过图形门槛 3.0）。
                                     ⚠️ 与主色同理：3.30 **未达文字 AA 4.5** ⇒
                                        本 token 只做**图形/圆点**，承载文字的
                                        状态标签一律用 ``--ahu-ok-strong``。 */
    --ahu-ok-strong:   #15803D;   /* 语义绿**文字阶**：状态标签文字（"可用/已就绪"）。
                                     实测白底 **5.02:1**（过 AA 4.5），绿淡底上 4.79。
                                     与 #16A34A 同色相、明度低一档 ⇒ 观感一致且可读。 */
    --ahu-ok-soft:     #F0FDF4;   /* 语义绿淡底：**状态标签底**（用户定稿值）。
                                     白底 1.06 —— 仅作"小胶囊"底，不做大面积底色。 */
    --ahu-ok-line:     #BBF7D0;   /* 语义绿系边框：状态小胶囊描边。
                                     白底 1.21 —— 与 --ahu-blue-line(1.33) 同量级。
                                     ⚠️ 抽成 token 的理由同 --ahu-blue-line：状态标签有 3 处
                                        渲染点（面板标签 / 首页状态行 / 知识库行），散落硬编码
                                        会让"改绿"变成"改 3 处且必漏 1 处"。 */
    --ahu-ok-rgb:      22, 163, 74; /* 语义绿 RGB 分量：供 rgba() 光晕复用。
                                     ⚠️ 改造前这里在 .ahu-badge-dot 处**手工写死**了
                                        ``rgba(36, 168, 154, .18)``（旧色的十进制分量）——
                                        一旦改 --ahu-ok 就会漏改那处，形成"圆点与光晕不同色"
                                        的静默漂移。抽成 token 后两处同源，改一处即全改。 */
    /* 等宽字体栈（V3 阶段六统一）：引文串 / 工具名 / 网址等"机器文本"共用一套。
       ⚠️ 改造前三处各写各的（一处带 "Cascadia Mono"、一处不带），Windows 下
          落到的实际字体可能不同。抽成变量后**一处定义、处处一致**。 */
    --ahu-mono: ui-monospace, SFMono-Regular, "Cascadia Mono", Consolas, "Liberation Mono", monospace;
    /* ===== 正文字体栈（2026-11-28 第 54 轮 · skill「Plus Jakarta Sans」）=====
       ⚠️⚠️ **中文必须回退到系统字体**，这是本节最关键的一条：
          Plus Jakarta Sans 只含拉丁字形，**没有 CJK**。若把它放在栈首而不给
          中文回退，浏览器会为中文去找"第一个能画汉字的字体" —— 在 Windows
          上是**随机的**（可能落到宋体/等线，与英文的几何感严重割裂）。
          所以栈的顺序是：**拉丁用 Plus Jakarta Sans，中文用系统无衬线**：
              "Plus Jakarta Sans" → 系统 UI 栈 → "Microsoft YaHei"(Win) / "PingFang SC"(mac)
          这样英文与数字拿到几何无衬线观感，汉字仍走各平台最舒服的系统字。
       ⚠️ **不引入 @import / @font-face 外链**，两个理由：
          ① 交付形态是"公网链接、评委自己跑"，外链字体在弱网/离线时会**阻塞
             首屏渲染**（FOIT），而本项目此前明确"不引入新依赖、离线可用优先"；
          ② 工程上没有字体文件就没有"字体加载失败"这个状态。
          因此本栈是**渐进增强**：机器上装了 Plus Jakarta Sans 就用，没装就
          自然回退到系统无衬线 —— 两种情况都不难看，也不会布局跳动。
       ⚠️ 中文回退栈里 ``system-ui`` 必须排在具体字体名前：让 macOS/iOS 拿到
          PingFang、Windows 拿到 Segoe UI Variable/YaHei，而不是钉死某一家。 */
    --ahu-font-sans: "Plus Jakarta Sans", system-ui, -apple-system,
                     "Segoe UI Variable Text", "Segoe UI",
                     "Microsoft YaHei UI", "Microsoft YaHei",
                     "PingFang SC", "Hiragino Sans GB",
                     "Noto Sans CJK SC", sans-serif;
    /* ===== 圆角阶梯（2026-11-26 · minimalist-ui 重构）=====
       ⚠️ 改造前 39 处 border-radius 用了 **13 个不同取值**，且同一语义有多种写法
          （卡片既有 ``var(--ahu-radius)`` 也有裸写 ``10px``）⇒ 改配色时必漏一处。
       现收敛为 **3 档 + 2 个几何必需**（对齐 skill 的 8/10/12）：
          sm 8px   输入 / 小控件 / 侧栏项
          md 10px  卡片 / 面板（沿用原值，不动既定契约）
          lg 12px  大容器（**原 14px，超出 skill 的 8–12px 上限，收进 12px**）
       两个特殊值**刻意保留**（属几何必需，不是随意越界）：
          999px 胶囊徽章 / 圆形发送键（任务书 §三.3 明确要求胶囊与圆按钮）
          50%   圆点（三点加载 / 状态点）
       ⚠️ 输入框的 22px 胶囊同样保留 —— 任务书 §三.3 逐条给了规格，
          且 ``tests/app_test.py`` 把它钉成断言，改它属"破契约"而非"修隐患"。 */
    --ahu-radius-sm:   8px;
    --ahu-radius:      10px;      /* 卡片圆角（沿用原值） */
    --ahu-radius-lg:   12px;      /* 大容器（原 14px → 12px，收进规范上限） */
    /* ===== 图标尺寸（2026-11-26 最终一轮 UI 定稿）=====
       ⚠️ 图标与文字是**两条独立的尺度轴**：Material Symbols 是字体图标，
       尺寸由 ``font-size`` 控制，但它的取值**不该**落进 6 档文字阶梯
       —— 用 ``--ahu-fs-body``(14px) 当图标尺寸会偏小（图标视觉重量需略大于
       同排文字），而随意写 1.1/1.15 又会重新产生"魔数漂移"。
       故单列一个 token，几何唯一。
       ⚠️ **全站一个值**：任务书 §三 要求"统一图标库，线宽与尺寸一致" ——
       侧栏导航项与首页快捷入口用同一档，改一处即全改。 */
    --ahu-icon:        1.1rem;
    /* 阴影：刻意压到极轻——规范要求"减少厚重阴影"，
       层次主要交给边框与留白，阴影只作极弱的浮起暗示。
       ⚠️ 用**墨色**分量（--ahu-ink-rgb）而非蓝色：阴影的作用是"压暗"，
          带蓝的阴影在浅蓝底上会显脏。主色相关的 rgba（如 logo 投影）
          另走 var(--ahu-blue-rgb)。 */
    --ahu-shadow:      0 1px 2px rgba(var(--ahu-ink-rgb), .04);
}

/* ===== 全局字体（2026-11-28 第 54 轮）：拉丁走 Plus Jakarta Sans =====
   ⚠️ 为什么必须在这里显式声明一次：`--ahu-font-sans` 只是**定义**，不声明就
      没有任何元素用它。挂在 ``html, body`` 上可以让**未被规则覆盖的元素**
      （Streamlit 动态插入的容器、第三方组件外壳）一并继承，比逐类名挂更稳。
   ⚠️ 这里同时覆盖**原生组件**的文字（dataframe/下拉/滑块标签）—— Streamlit
      给这些组件的字体来自 `.streamlit/config.toml` 的 ``font = "sans-serif"``，
      与本 CSS 是两条路径；config 那边只给"sans-serif"这个族名，具体字形由
      浏览器的默认无衬线决定，故这里统一声明一次以拿到一致的拉丁观感。
   ⚠️ **中文不受影响**（回退到系统字体，见 token 段说明）—— 不存在"中文被
      几何字体画坏"的风险，因为栈里根本没有含 CJK 的几何字体。 */
html, body, [data-testid="stAppViewContainer"] {
    font-family: var(--ahu-font-sans);
}
/* 代码 / 机器文本仍走等宽栈（不能被上面的正文字体覆盖） */
code, kbd, samp, pre, [data-testid="stCode"] {
    font-family: var(--ahu-mono);
}

/* ===== 页面底色：纯白（2026-11-28 第 54 轮 · 按用户实测反馈改回）=====
   ⚠️ 本段曾被改为极浅 teal `#F0FDFA`（skill `--color-background`），
      理由是"让白卡浮在底上"。**用户看到实物后否掉了这个做法**：
      「类似首页的这种大面积背景还是原来的白色吧，现在这种浅绿色眼睛看着不舒服」。
   ⭐ 判定：这是**主观体验判据**，不是可读性缺陷 ——
      1.043 的对比度在公式上"有分离"，但铺满整屏时会形成**整体偏色**，
      长时间阅读确实更累。**用户感受优先于公式上的微弱层次**。
   ⚠️ 分层改由 `border` + `box-shadow` 承担（白卡仍有 1px 边框与淡阴影），
      不依赖"底浅面白"。
   ⚠️ 主区与侧栏（--ahu-side）**同值** ⇒ 两侧边界只靠 1px 分隔线，
      这是刻意接受的取舍（同第 53 轮纯白体系）。 */
[data-testid="stAppViewContainer"] {
    background: var(--ahu-canvas);
}
[data-testid="stHeader"] { background: transparent; }

/* 版面宽度与留白：**统一版心 + 居中**（2026-11-28 第 54 轮 · 方案 §三 + §9.3）
   ⚠️ 这是本轮的**头号改动**，与上一版是**反向**的约定（属契约变更，非回归）：
      上一版任务书 §六 明确"中央工作区占据剩余全部空间"，故当时写
      ``max-width:100%``（**刻意铺满**，内容各自限宽）。
      本版方案 §一 的观察结论是"主内容区几乎从侧栏一直延伸到窗口右侧 →
      宽屏下视线横向移动距离大，页面显得空、散"，§三/§9.3 给出的处方是
      **统一版心**（桌面 ~1120px、居中）。
   ⇒ 新约定：**主内容容器本身限宽居中**，而不是"容器铺满 + 内容各自限宽"。

   尺寸（方案 §三 + §9.3，**2026-11-30 起四页统一**）：
     · 四页一律 **1120px**（border-box），不再按页差异化。
       历史沿革：知识库曾 1160px（后收窄到 1120）、历史 1000px、设置 1040px
       —— 三套值 + 居中导致内容左边缘各差 0/40/60px，切页时横向跳动，
       故本轮取消按页覆写（详见下方 `:has()` 段落的说明）。
   ⚠️ 为什么不用方案原话的 ``width: min(100% - 48px, 1120px)``：
      Streamlit 的 ``.block-container`` 是**已有元素**，它的宽度由框架决定
      （``width: 100%``），我们只该"限制上限 + 居中"，不该接管 width
      —— 接管 width 会与框架的 ``isWideMode``/``showPadding`` 逻辑打架。
      故实现为 ``max-width + margin:auto``，等价效果：
        · 窗口 > 1120+64 时：外框锁定 1120px 并居中（两侧留白随窗口增长）
        · 窗口 < 1120+64 时：外框 = 窗口宽，内容 = 窗口宽 - 左右 padding
   ⚠️ **``box-sizing`` 实测为 ``border-box``**（2026-11-28 第 54 轮 CDP 取证，
      脚本 `_faoscratch/r54_verify/boxsizing_source.py`）：Streamlit 前端产物里
      **有** ``*, ::before, ::after { box-sizing: border-box }`` 全局重置
      （`CSS.getMatchedStylesForNode` 在 `.block-container` 上直接命中该规则）。
      ⇒ **max-width 限的是"外框（border-box）宽"，不是内容区宽**：
        1920px 实测 ``borderBoxW=1160 / clientW=1160 / 内容区=1096``（1160−32×2）。
      ⚠️ 这条在改前被写反过（原注释断言 content-box、且说"没有全局重置"），
         两个判断都错 —— 且错的**方向**是"以为版心更宽"。
         改版心数值或加 padding 前，先按上面脚本重新实测，不要照抄注释。
      ⇒ 语义对照（方案 §三「主内容版心 1120px」）：方案要的是**内容区不无限
         拉伸**；本实现把 1120px 加在 border-box 上，实际内容区 = 1056px。
         偏差 −64px（≈5.7%），落在方案给出的 980–1160 各页区间内，
         且四页**相对关系**（助手 < 知识库、历史最窄）与方案一致，故保持不改；
         若日后要严格等于方案字面值，把 ``max-width`` 改成 ``calc(1120px + 4rem)``。
   ⚠️ 左右内边距统一由**容器**承担（方案要求桌面 28–36px → 取 2rem=32px；
      窄屏 16–20px → 取 1rem=16px）。窄屏档位见下方两张媒体查询。
   ⚠️ 主区与底部输入区（stBottom）的**左右内边距必须逐档同源**，否则输入框会
      与消息行错轴（本项目历史上修过这个缺陷，见下方 stBottomBlockContainer 段）。 */
.block-container {
    max-width: 1120px; margin-left: auto; margin-right: auto;
    padding-top: 1.6rem; padding-bottom: 5rem;
    padding-left: 2rem; padding-right: 2rem;
}
/* ⭐ 2026-11-30 界面优化（任务书 §2「左边缘对齐」+ §3-8「内容宽度统一」）：
   **四页共用一个版心**，不再按页覆写宽度。

   历史遗留（本轮去掉）：知识库 1120 / 系统设置 1040 / 科研历史 1000 三套值，
   且容器一律 ``margin:auto`` 居中 ⇒ 内容左边缘分别内缩 0 / 40 / 60px。
   宽度被用来表达"哪页更重要"是有代价的：用户在三页之间切换时，标题、卡片、
   表格会在水平方向**跳动**，而当截屏或投屏时看不出哪张图是哪一页。

   ⚠️ **阅读型正文仍然限宽居中**（对话消息行 56rem、欢迎态 780px）—— 那不是
      "版心"，而是"与底部输入框共用同一条视觉中线"的既有硬约束，有自己的
      回归测试（见 [data-testid="stChatMessage"] 与 stBottomBlockContainer 段），
      不能为了"左缘对齐"去动它：动它会破掉"输入框与消息行同轴"。

   ⚠️ ``.ahu-page-*`` 标识类**保留**（`views/*.py` 里仍然挂在页面标题上），
      供将来挂页面级样式；只是**不再携带宽度**。

   下面这条统一声明就是给那三个钩子的"实体"：它只登记"本页版心 1120px"这一
   事实（供页面级样式复用），**没有任何视觉副作用**，同时避免三个钩子变成
   "CSS 里查无此类"的孤儿类（有回归测试钉住孤儿类）。 */
.ahu-page-kb, .ahu-page-hist, .ahu-page-set { --ahu-page-max: 1120px; }


/* ===== 侧边栏：纯白面 + 1px 分隔线（任务书 §三.1 + §四）=====
   §四 要求"左侧导航背景 #FFFFFF"，§三.1 要求"与主区域自然融合"——
   故侧栏底色与主区**完全相同**（都是纯白），仅靠一条 #E5E7EB 细线划出边界。
   这是 ChatGPT 式左栏的核心特征：不做深浅分色，只做一条线。 */
[data-testid="stSidebar"] {
    background: var(--ahu-side);
    border-right: 1px solid var(--ahu-line);
}
[data-testid="stSidebar"] .block-container {
    padding-top: 0.6rem; padding-bottom: 2.4rem;
}
[data-testid="stSidebarHeader"] { min-height: 0; height: auto; padding-bottom: 0; }
[data-testid="stSidebarUserContent"] { padding-top: 0.4rem; }

/* 侧栏一级标题（h5）：导航分组卡片的"组名" —— 蓝点 + 字重 */
[data-testid="stSidebar"] h5 {
    margin-top: 1.05rem; margin-bottom: 0.35rem;
    padding-left: 0; letter-spacing: -0.005em;
    color: var(--ahu-ink); font-weight: 650;
    display: flex; align-items: center; gap: 0.42rem;
}
/* 组名前的小圆点（纯 CSS，不改 DOM 结构） */
[data-testid="stSidebar"] h5::before {
    content: ""; flex: none;
    width: 7px; height: 7px; border-radius: 2px;
    background: var(--ahu-blue);
    box-shadow: 0 0 0 3px var(--ahu-blue-soft);
}
[data-testid="stSidebar"] h5:first-of-type { margin-top: 0.1rem; }
/* 子标题（h6，用于「资料」分组下的两个入口）：比 h5 更轻，
   靠字号与灰度形成层级，不加粗、不占额外留白。 */
[data-testid="stSidebar"] h6 {
    margin-top: 0.7rem; margin-bottom: 0.2rem;
    font-size: var(--ahu-fs-body); font-weight: 600; color: var(--ahu-ink-2);
    letter-spacing: 0;
}
/* 说明文字与控件贴紧各自标题，避免大段空白 */
[data-testid="stSidebar"] [data-testid="stCaptionContainer"] { margin-bottom: 0.2rem; }
[data-testid="stSidebar"] hr { margin: 0.8rem 0 !important; }
[data-testid="stSidebar"] [data-testid="stElementContainer"] { margin-bottom: 0; }
/* 展开面板在侧栏里无需额外下间距 */
[data-testid="stSidebar"] [data-testid="stExpander"] { margin-bottom: 0.35rem; }

/* ---- 思考中的三点圆周旋转动画（配色随主题蓝） ----
   ⚠️ 2026-11-27 第 51 轮（任务书 §6.2）：删去原 ``dot-breathe`` **透明度闪烁**
   （0.28 ↔ 1.0）—— §6.2 明确点名「不是三个点依次闪烁、上下跳动或简单改变
   透明度」。现在三个点只随外层 ``orbit-spin`` 匀速自转（``linear``），
   半径与相对角度恒定 ⇒ 是**真圆周运动**。
   ⚠️ 本段保留旧类名 ``.dots``：``ui_render._ORBIT_DOTS`` 与
   ``phase_row_html`` 仍在用（``app.py`` / 测试都引用），删类名会波及无关代码。
   新的底部状态行用 ``.ahu-orbit``（见下方），两者外观同源、互不冲突。 */
.dots {
    display: inline-block; position: relative;
    width: 15px; height: 15px;
    margin-left: 7px; vertical-align: -2px;
    animation: orbit-spin 1.15s linear infinite;
}
.dots i {
    position: absolute; top: 50%; left: 50%;
    width: 3.5px; height: 3.5px; border-radius: 50%;
    background: var(--ahu-blue);
    margin: -1.75px 0 0 -1.75px;
}
.dots i:nth-child(1) { transform: rotate(0deg)   translateY(-5.5px); }
.dots i:nth-child(2) { transform: rotate(120deg) translateY(-5.5px); }
.dots i:nth-child(3) { transform: rotate(240deg) translateY(-5.5px); }
@keyframes orbit-spin { from { transform: rotate(0deg); } to { transform: rotate(360deg); } }
/* 尊重系统"减少动态效果"设置：静止显示三点，不做旋转 */
@media (prefers-reduced-motion: reduce) {
    .dots { animation: none; }
}

/* ===== 正文排版：行高与段间距优先于装饰 =====
   ⚠️ 2026-11-28 第 54 轮（方案 §五「正文 14px；行高 1.55–1.7」）：
      原值 1.78 **超出方案区间**，本轮收到 **1.7**（区间上沿）。
      为什么取上沿而不是中点 1.62：本项目正文是**中文科研长段落**，
      中文方块字没有西文的升降部留白，行高偏紧会明显发闷；1.7 既落在
      方案区间内，又是距原值最近的一档（改动最小）。
      即"规范给了区间 → 在区间内保留原观感"，而不是一律取中点。 */
.stMarkdown p, .stMarkdown li { line-height: 1.7; }
.stMarkdown h1, .stMarkdown h2, .stMarkdown h3,
.stMarkdown h4, .stMarkdown h5, .stMarkdown h6 {
    letter-spacing: -0.01em; font-weight: 650; color: var(--ahu-ink);
}

/* ⭐ 2026-11-28 第 57 轮（用户实测缺陷）：「生成的回答中部分字体过大」。
   ------------------------------------------------------------------
   **根因（探针 `_faoscratch/r57_bugs/r57_title_probe.py` 实测钉死）**：
   本文件从头到尾**只给 h1 写了 font-size**（下一行），h2/h3/h4 只有
   letter-spacing/weight/color —— 于是它们在**回答正文**里落回 Streamlit
   原生标题字号。实测（真实库任务 #4 的回答，含 5 个 `##` 标题）：

       `## 目标分三层` → **36px**，而同一气泡里的正文 `p` 仅 **16px**
       ⇒ 标题是正文的 **2.25 倍**，一屏被标题切得支离破碎。

   为什么"以前没发现"：本项目的**自有标题**（`.ahu-page-title` / `.ahu-sec`
   / `.ahu-brand-name`）全部走自定义类，**从不经过 `.stMarkdown h2`**；
   所以只有**模型自己写的 markdown 标题**会露出原生字号 —— 正是用户看到的
   "回答里部分字体过大"。这也解释了为什么它只在**回答正文**里出现。

   **修法**：把标题层级补齐，全部走**既有字号 token**（不新造第 6 档以外的值），
   并且**必须带 `!important`** —— Streamlit 原生的 h2 是
   `2.25rem`（36px）且来自组件库 emotion 样式，特异性不低于 `.stMarkdown h2`，
   不加 `!important` 压不过去（铁律 75：写了 ≠ 命中过；这里还会"写了没用"）。

   **取值理由（⚠️ 参照系 = 回答正文的**真实**字号 16px，不是 token 的 14px）**：
   探针实测同一气泡内 `p` 为 **16px** —— 那是 Streamlit 原生正文基准
   （`1rem`，root 16px），**不是** `--ahu-fs-body`(14px)；后者只作用于本项目
   自写的 `.ahu-*` 元素。故标题按 16px 为基准往下收：
     h1 → 24px（`--ahu-fs-h1`）  回答里极少用，保留一档
     h2 → 20px（`--ahu-fs-h2`）  实测最常用的一级（`##`），原 36px 的主要受害层
     h3 → 16px（`--ahu-fs-h3`）  与正文同号，**靠 650 字重区分**（中文排版常规做法）
     h4 → 14px（`--ahu-fs-body`）
     h5/h6 → 12px（`--ahu-fs-small`）
   ⚠️ 刻意**不给 h3 造 18px 那种新档**：本项目字号阶梯定稿为 6 档，为标题单独
      加一档会外溢成第 7 个魔数（`tests/app_test.py` 的"无裸写魔数"断言会红，
      且该断言的口径是**对的** —— 收敛档位就是为了防漂移）。
      宁可 h3 与正文同号、靠字重分主次，也不破坏已经收敛的字号体系。
      用户诉求是"字体过大"，**宁小勿大**，这个取法正好只降不升。 */
h1 { font-size: var(--ahu-fs-h1) !important; margin-bottom: 0.2rem !important; }
/* ⚠️ 以下 4 行的 `!important` 不可省：Streamlit 原生 h2/h3/h4 由组件库样式给出
   （h2 实测 2.25rem = 36px），特异性高于 `.stMarkdown h2`，不加就压不动。
   ⚠️⚠️ **必须限主内容区**（铁律 75 同族坑，本轮差点踩中）：
    侧栏另有 ``[data-testid="stSidebar"] h5/h6`` 规则，与 ``.stMarkdown h5/h6``
    **特异性完全相同**（各 1 属性/类 + 1 元素）。若不加前缀，靠"后来者胜"
    尚可侥幸，但一旦我这侧带 `!important`，就会**反过来压掉侧栏的 h6 字号**
    （14px → 12px）—— 那是本轮之外的界面退化。加主区前缀即彻底隔离。 */
[data-testid="stMainBlockContainer"] .stMarkdown h2 { font-size: var(--ahu-fs-h2) !important; }
[data-testid="stMainBlockContainer"] .stMarkdown h3 { font-size: var(--ahu-fs-h3) !important; }
[data-testid="stMainBlockContainer"] .stMarkdown h4 { font-size: var(--ahu-fs-body) !important; }
[data-testid="stMainBlockContainer"] .stMarkdown h5,
[data-testid="stMainBlockContainer"] .stMarkdown h6 { font-size: var(--ahu-fs-small) !important; }
/* 标题上下间距：原生 h2 带 1.5rem 上边距，落到回答里会撑出大片空白。
   收到"略大于段间距"即可 —— 层级靠字号与字重表达，不靠留白堆。 */
[data-testid="stMainBlockContainer"] .stMarkdown h2,
[data-testid="stMainBlockContainer"] .stMarkdown h3,
[data-testid="stMainBlockContainer"] .stMarkdown h4 {
    margin-top: 1.15rem !important; margin-bottom: 0.45rem !important;
    line-height: 1.35 !important;
}
[data-testid="stMainBlockContainer"] .stMarkdown h2:first-child,
[data-testid="stMainBlockContainer"] .stMarkdown h3:first-child,
[data-testid="stMainBlockContainer"] .stMarkdown h4:first-child {
    margin-top: 0.1rem !important;
}

/* ===== 对话消息：把「阅读面」与「气泡」分开（V3 阶段五 §七.2 / §七.3）=====
   ⚠️ 改造前**每一条消息**都套一张白卡（border + 阴影 + 圆角），观感上就是
   §七.3 点名要避免的"每段内容都套进独立卡片"。这里把消息外壳**去卡片化**：
     · 行本身透明、无边框、无阴影 —— 层次交给留白，不再交给卡壳；
     · **用户消息** = 浅蓝气泡（§七.2：右排列 · 浅蓝底 · 圆角 · 适当限宽）；
     · **AI 消息** = 白色阅读面（§七.3：白/极浅蓝底 · 不套卡 · 排版优先）。
   只改外观，Streamlit 的 DOM 契约（stChatMessage* 全部 testid）一字未动。

   ⚠️ **实测更正（读 Streamlit 1.67 前端产物确认，勿再按旧印象改）**：
     `stChatMessage` 原生样式 = `width:100%; display:flex; align-items:flex-start`
     —— **没有 row-reverse**，用户消息原生**并不靠右**，只是多了一层灰底；
     内容区 `stChatMessageContent` 原生 = `margin:auto; flexGrow:1`（会占满整行）。
     因此"靠右 + 限宽 + 去占满"**必须自己写**，不能指望原生。 */
[data-testid="stChatMessage"] {
    background: transparent !important;
    border: 0 !important;
    border-radius: 0 !important;
    box-shadow: none !important;
    /* 只留垂直微距；左右留白交给 block-container（横向已被它统一约束） */
    padding: 0.1rem 0 !important;
    margin-bottom: 0.5rem;
    gap: 0.6rem;
    align-items: flex-start;
    /* ⭐ 2026-11-25 页面重塑（任务书 §三）：**整条消息行居中限宽**。
       右栏移除后中央工作区自动占满剩余宽度（不再被 3.4:1 挤压），
       但"占满"不等于"横铺到屏幕两端"——任务书 §三 要求"删除后中央工作区
       必须重新计算宽度并**合理居中**"，§六 又要求"欢迎态内容设置合理最大宽度，
       避免在宽屏上横向拉伸；对话区与输入框保持一致的水平边界"。
       因此这里给消息行 56rem 上限 + 左右 auto，与 `.ahu-hero`(780px)
       和底部输入框形成同一条视觉中线。
       ⚠️ 限宽加在**行**上（不是内容），这样用户气泡的右排与 AI 阅读面的
       左对齐都相对同一条中线，视觉上仍是对齐的。 */
    max-width: 56rem;
    margin-left: auto !important;
    margin-right: auto !important;
}

/* ⭐ 2026-12-01 第 68 轮（需求：桌面 ``scroll-behavior-prompt.md`` §二"防止页面
   自己漂移"）：**关掉浏览器的滚动锚定**（scroll anchoring）。
   为什么必须关：下方折叠面板（知识库检索状态 / 核查报告 / 可信度 / 审查回执）
   展开或延迟渲染时，浏览器会"为了不让可视内容跳走"而**自己改 scrollTop** ——
   表现正是需求点名要治的"画面跳动、下移"。关掉锚定后，下方内容增长**不再**
   牵动视口；定位只由 ``_TURN_SCROLL_JS`` 那一次显式写入负责（每回合至多一次）。
   ⚠️ 两处都要关：滚动容器（真正落 scrollTop 的那个）+ 消息行（anchor 的候选）。
   ⚠️ 只影响"浏览器自作主张的补偿滚动"，不影响程序与用户的滚动。 */
[data-testid="stAppScrollToBottomContainer"],
[data-testid="stMain"],
[data-testid="stChatMessage"],
.ahu-panel {
    overflow-anchor: none;
}

/* —— 用户消息（任务书 §三.2）：右排列 · 极浅蓝底 · 适度圆角 · 适当限宽 ——
   底色用任务书 §四点名的**当前选中色 #EFF6FF**（与 --ahu-blue-soft 同值）：
   §四 的配色表里只有这一个"极浅蓝"（"当前选中背景 | #EFF6FF"），
   用户气泡复用它是最自然的选择 —— 保持全站**只有一个极浅蓝**，
   不再引入第二种浅蓝（旧版的 #EAF2FF 正是这样多出来的一个色）。
   AI 的阅读面是纯白，两者形成"一眼可辨的左右两色"。
   `row-reverse` 让头像与气泡**一起靠右**；气泡本身 `width:fit-content` +
   `max-width` 限宽，长消息在气泡内自然换行（不改 white-space）。 */
[data-testid="stChatMessage"]:has([data-testid="stChatMessageAvatarUser"]) {
    flex-direction: row-reverse;
}
[data-testid="stChatMessage"]:has([data-testid="stChatMessageAvatarUser"])
    [data-testid="stChatMessageContent"] {
    background: var(--ahu-user-bubble) !important;
    border: 1px solid var(--ahu-blue-line);
    border-radius: var(--ahu-radius-lg);
    padding: 0.55rem 0.9rem;
    max-width: min(74%, 40rem);
    width: fit-content;
    flex: 0 1 auto !important;   /* 覆盖原生 flexGrow:1，否则被拉满整行 */
    margin: 0 !important;        /* 覆盖原生 margin:auto（会把气泡推向中间） */
}
/* ⭐ 2026-11-27 第 51 轮（任务书 §五）：**移除双方头像**（用户 + AI）。
   ⚠️⚠️ 实现方式是 ``display: none`` 而**不是**删 DOM / 改渲染调用点 ——
   因为本项目**全部**用户/AI 消息的差异化样式都以
   ``[data-testid="stChatMessage"]:has([data-testid="stChatMessageAvatarUser"])``
   为判据（右排列 ``row-reverse`` / 浅蓝气泡 / 限宽）。

   实测（``tests/_run/probe_r51_risks.py`` P1，真实 Edge + CDP，1600×1000）：
   ``:has()`` 在元素 ``display: none`` 时**仍然匹配** ——
       · 用户行 ``flex-direction`` 仍是 ``row-reverse``；
       · 用户气泡底色仍是 ``rgb(239, 246, 255)``（= --ahu-user-bubble）；
       · 气泡右间隙 16px / 左间隙 484px ⇒ **靠右成立**。
   ⇒ 一条 CSS 即可去头像，**零渲染调用点改动**，消息顺序 / 引用 / 附件 /
     代码块 / 表格 / 图片 / 复制 / 反馈等能力全部不受影响（任务书 §五 末两条）。
   ⚠️ 顺带删掉原「AI 微标」段（``stChatMessageAvatarAssistant > * {display:none}``
      + ``::after {content:"AI"}``）：那块蓝底方块就是 §五 要移除的"蓝色 AI 头像"。
   ⚠️ 相应地，``tests/app_test.py`` 里"防文本化：用户头像 face"两条断言
     **已过期**（头像不再绘制，防文本化对它无意义），随本轮一并更新。 */
[data-testid="stChatMessageAvatarUser"],
[data-testid="stChatMessageAvatarAssistant"] {
    display: none !important;
}

/* —— AI 消息（§七.3）：白色阅读面，**不是卡片**（无边框、无阴影）——
   阅读宽度单独约束（长报告不会被拉成一整行）；内容仍由 Markdown 自身排版，
   不再逐段套壳 —— 级别交给标题层级与留白。
   ⭐ 2026-11-25 UI 重构（计划书 §三.2）：消息区**居中**（整条消息行居中限宽，
   见下方 `stChatMessage` 的 `margin:0 auto`）—— 与 ChatGPT"消息区域居中 +
   合理最大宽度"一致。这里仅定义阅读面本身的样式与阅读宽度。 */
[data-testid="stChatMessage"]:not(:has([data-testid="stChatMessageAvatarUser"]))
    [data-testid="stChatMessageContent"] {
    background: var(--ahu-surface) !important;
    border: 0;
    border-radius: var(--ahu-radius);
    padding: 0.55rem 0.95rem 0.4rem 0.95rem;
    max-width: 52rem;
    margin: 0 !important;
}

/* —— AI 小标识（§七.3）：原「蓝色 AI 微标」—— **2026-11-27 第 51 轮已移除** ——
   任务书 §五 明列「AI 消息不显示蓝色 AI 头像或 AI 图标」。
   改造前这里是：把助手默认图标 ``> * {display:none}`` 藏掉，再用
   ``::after {content:"AI"}`` 画一个 26px 蓝底方块（``background: var(--ahu-blue)``）
   —— 那个方块正是 §五 要点名移除的对象，故整段删除。
   ⚠️ 头像容器（``stChatMessageAvatarAssistant``）本身由上方「移除双方头像」段
     ``display:none`` 接管，DOM 仍在（用户/AI 消息区分靠 :has() 判据，见该段注释）。
   ⚠️ 移除后消息区**仍有区分**（§五 第 3 条）：用户 = 右排浅蓝气泡，AI = 左排
     白色阅读面，两者由 ``:has()``/``:not(:has())`` 两条既有规则各自承担。 */

/* ===== 展开面板：白色卡片（次要信息区）===== */
[data-testid="stExpander"] details {
    border: 1px solid var(--ahu-line); border-radius: var(--ahu-radius);
    box-shadow: none; background: var(--ahu-surface);
}
/* ⚠️ 2026-11-28 第 54 轮（方案 §五「折叠面板标题行高度 44–48px」）：
   原样只有字号声明，标题行高度由原生内边距决定（实测约 40px），
   略低于方案要求，且**低于触控热区 44px**（方案 §七 与 WCAG 2.5.5 同一门槛）。
   本轮显式给 46px（区间中值），并让内容与标题垂直居中 ——
   行高够时才既能点得准（触控）又不会显得"挤在一起"。
   ⚠️ 用 ``min-height`` 而非 ``height``：标题文案换行时能自然长高。 */
[data-testid="stExpander"] summary {
    font-size: var(--ahu-fs-body); color: var(--ahu-ink-2);
    min-height: 46px; display: flex; align-items: center;
    border-radius: var(--ahu-radius) var(--ahu-radius) 0 0;
}
[data-testid="stExpander"] summary:hover { color: var(--ahu-blue-strong); }
/* 折叠态下没有内容承接，圆角要回到四角（否则下半角是直角） */
[data-testid="stExpander"] details:not([open]) > summary {
    border-radius: var(--ahu-radius);
}

/* ===== 键盘焦点可见（2026-11-28 第 54 轮 · 方案 §五/§七）=====
   方案原文：「输入框…聚焦时蓝色描边」「键盘焦点清晰」。
   ⚠️ 此前全站只有 ``.ahu-copy-btn`` 一条 ``:focus-visible``，
      原生控件（按钮 / 下拉 / 折叠 / 上传）**只靠浏览器默认轮廓** ——
      而 Streamlit 的基础样式里写了 ``outline: none``（实测：VegeTheme 等
      组件带 ``&:focus-visible{outline:none}``），默认轮廓被抹掉后，
      纯键盘用户**看不到焦点在哪**（WCAG 2.4.7 Focus Visible 失败）。
   ⚠️ 用 ``:focus-visible`` 而不是 ``:focus``：鼠标点击不触发，
      只有键盘导航才显示 —— 这样既是无障碍要求，也不会给鼠标用户添噪。
   ⚠️ 用 ``outline`` 而非 ``box-shadow``：outline 不占布局、不引发重排，
      且**在高对比度模式下会被系统保留**（box-shadow 会被丢弃）。
   ⚠️ ``:focus-within`` 已在输入框那条规则里给了品牌色描边（更醒目），
      这里只兜底"还没有专属焦点样式的原生交互元素"，两条不冲突。 */
[data-testid="stBaseButton-secondary"]:focus-visible,
[data-testid="stBaseButton-primary"]:focus-visible,
[data-testid="stExpander"] summary:focus-visible,
[data-testid="stFileUploaderDropzone"]:focus-visible {
    outline: 2px solid var(--ahu-blue);
    outline-offset: 2px;
}

/* ===== 原生图标的「文本化」防护（2026-11-27）=====
   ⭐ 修一个**用户实测报告的显示缺陷**：开启浏览器网页翻译时，
      「AI 回复下方折叠面板的前缀箭头」显示成中文「右箭头」，
      「侧栏折叠后左上角的展开按钮」显示成「双箭头右」，
      而且中文词会**盖住**右边标签的首字（「知识库检索状态」→ 可见「右箭识库检索状态」）。

   根因（实测，非推断；证据 = ``tests/_run/probe_icon_translate.py``）：
     ① Streamlit 原生图标是**字体连字文本** —— ``span[data-testid="stIconMaterial"]``
        的 textContent 就是连字名（如 ``keyboard_arrow_right``），靠
        ``Material Symbols Rounded`` + ``font-feature-settings:'liga'`` 渲染成图形。
     ② 图标盒宽由 ``font-size`` 同源给出（16/24px），``overflow: visible``。
     ③ 翻译器把连字名换成中文后，该字体**无 CJK 字形** → 回退系统字体 →
        实测文本绘制宽 **48px / 盒宽 16px（3 倍）**，且与相邻标签**重叠 8px**
        ⇒ 就是肉眼看到的「重影压字」。
     ⚠️ Streamlit 已给该 span 加 ``translate="no"``，**实测无效**
        （``probe_icon_fix_ab.py`` 方案 B 与"未修复"逐项一致）；``lang="en"`` 同样无效。
        ⇒ 任何"告知翻译器别动它"的声明式手段都不可靠，只能**不让图形由 DOM 文本承载**。

   修法（治本，且图形与原图标**逐像素同源**）：
     ① ``font-size: 0`` 让可能已被改写的中文文本**不再绘制**（实测 48px → 0）；
     ② 图形改由 ``::before`` 的 **CSS 生成内容**绘制 —— ``content`` 里的连字名是
        静态字符串、**不在 DOM 里**，翻译器读不到也改不了；
     ③ ``content`` 仍写**原连字名** + 原字体 ⇒ 浏览器照常做 liga 替换 ⇒
        渲染出的就是原字符，不是"另画一个像它的 SVG"，故不存在画不像的问题；
     ④ ``overflow: hidden`` 兜底：万一 content 失效，也只会被裁在本盒内，
        绝不会再去压相邻标签。

   ⚠️ 覆盖范围**曾刻意收窄**（只覆盖箭头），理由是"侧栏导航图标与首页入口图标在
      用户实际环境中未被翻译（同一张截图里这些图形完全正常）"。
      **该判断已被用户截图两次证伪**（第 50 轮）：
        ① 用户头像 `face` → 显示成孤立汉字「脸」；
        ② 侧栏「历史记录」→「历史历史记录」、首页 6 个快捷入口图标 → 全部中文压字。
      ⇒ 这些位置的防护补在本文件下方「按钮类图标」段（`st-key-nav_*` / `st-key-intro_*`）。
      ⚠️ **本文所有"未被翻译/看起来正常"式的结论一律不可信**，
         唯一可靠判据 = 该位置是否为 `iconValue: ':material/<名>:'`。
      （复验：`tests/_run/probe_translated_icons.py` 全站逐页枚举。）
   ⚠️ 若未来 Streamlit 改了连字名，症状是图标退化成英文单词（**可见、可发现**），
      用 ``tests/_run/probe_icon_before_scheme.py`` 复验后同步改名。
   ⚠️ 展开面板若将来给 ``st.expander(icon=...)`` 传自定义图标，本段会把它也覆盖成
      箭头 —— 目前项目**未使用**该参数（``app_test`` 有守卫钉住）。
   ⚠️ ``font-size`` 仍写 16px/24px 字面量：它必须与框架 ``size="base"``/``size="xl"``
      的取值**完全相等**，用 ``--ahu-icon``(1.1rem=17.6px) 会大于盒宽而被裁。 */

/* —— 展开面板前缀箭头（size="base" → 16px）—— */
[data-testid="stExpander"] summary [data-testid="stIconMaterial"] {
    font-size: 0 !important;
    overflow: hidden;
}
[data-testid="stExpander"] summary [data-testid="stIconMaterial"]::before {
    content: "keyboard_arrow_right";
    display: block; text-align: center;
    font-family: "Material Symbols Rounded";
    font-size: 16px; line-height: 1;
    font-feature-settings: 'liga'; -webkit-font-feature-settings: 'liga';
}
/* 展开态换向：框架把连字名切成 keyboard_arrow_down，这里同步 */
[data-testid="stExpander"] details[open] > summary
    [data-testid="stIconMaterial"]::before {
    content: "keyboard_arrow_down";
}

/* —— 侧栏折叠/展开按钮（size="xl" → 24px）—— */
[data-testid="stSidebarCollapseButton"] [data-testid="stIconMaterial"],
[data-testid="stExpandSidebarButton"] [data-testid="stIconMaterial"] {
    font-size: 0 !important;
    overflow: hidden;
}
[data-testid="stSidebarCollapseButton"] [data-testid="stIconMaterial"]::before,
[data-testid="stExpandSidebarButton"] [data-testid="stIconMaterial"]::before {
    display: block; text-align: center;
    font-family: "Material Symbols Rounded";
    font-size: 24px; line-height: 1;
    font-feature-settings: 'liga'; -webkit-font-feature-settings: 'liga';
}
[data-testid="stSidebarCollapseButton"] [data-testid="stIconMaterial"]::before {
    content: "keyboard_double_arrow_left";
}
[data-testid="stExpandSidebarButton"] [data-testid="stIconMaterial"]::before {
    content: "keyboard_double_arrow_right";
}

/* —— 用户头像图标（2026-11-27 第 50 轮新增）——
   ⭐ 用户实测报告：对话里**用户消息头像**显示成一个蓝色孤立汉字「**脸**」。
      根因与上面四类箭头**完全相同**：Streamlit 前端（`index.DormvYxC.js`）
      把用户头像写成 `iconValue: ':material/face:'`，`face` 是**连字名文本**，
      浏览器翻译器把它译成中文「脸」；该字体无 CJK 字形 → 回退中文字体 →
      在 26px 小盒内外溢出绘制。

   ⚠️ 上一轮（2026-11-27 上午）**刻意漏掉了这里**，理由写的是"头像在用户
      环境中未被翻译"—— 该判断已被用户截图**证伪**（同一张截图里箭头正常，
      头像却成了「脸」）。教训：**"某处没被翻译"是不可靠的假设**，
      凡 `iconValue: ':material/...:'` 的位置都可能被改写（离线扫描见
      `tests/_run/probe_material_icons.py`）。

   清单（离线扫描 `streamlit/static/static/js` 得到，共 19 个 iconValue 图标）：
     已覆盖：keyboard_arrow_right / keyboard_arrow_down /
             keyboard_double_arrow_left / keyboard_double_arrow_right
     第 50 轮新增：**9 个按钮图标**（侧栏导航 5 + 首页入口 6，见下方"按钮类图标"段）
     第 51 轮**移出**（有理由，非漏）：
       · `face`（用户头像）—— §五 要求移除双方头像，容器已 `display:none`，
         图标不绘制，防文本化无意义（原规则见下方"用户头像"段的备查说明）；
       · `smart_toy`（assistant 头像）—— 同上，一并隐藏。
     仍不覆盖（有理由，非漏）：
       · `upload` / `visibility` —— Streamlit 组件内部图标，非项目 `icon=` 指定；
         后者还会 `visibility`↔`visibility_off` 动态切换，写死 content 会**弄坏明文切换**。
       · `check/error/info/close` 等 toast/状态条图标 —— 未在实测中溢出绘制。

   写法与上面完全一致（`font-size:0` 停绘 DOM 文本 + `::before` 用原连字名重绘），
   保证**逐像素同源**、且 `content` 不在 DOM 里、翻译器读不到。 */
/* —— 用户头像（face）防文本化 —— **2026-11-27 第 51 轮已整体移除** ——
   任务书 §五 要求移除双方头像，两个头像容器由上方「移除双方头像」段
   ``display: none !important`` 接管 ⇒ 图标根本不绘制，防文本化对它已无意义。
   ⚠️ 被删除的规则（原第 50 轮新增，写在这里备查，勿再恢复）：
       [data-testid="stChatMessageAvatarUser"] [data-testid="stIconMaterial"]
           { font-size: 0 !important; overflow: hidden; }
       ...::before { content: "face"; ... }
   ⚠️ 相应地 ``tests/app_test.py`` 的两条"用户头像 face"守卫**已过期**
     （铁律 63：断言会过期），随本轮一并改写为"头像确实已隐藏"的正向守卫。
   ⚠️ **同源的 `assistant` 头像 `smart_toy`**：它原先也未进防文本化清单
     （理由是容器被整体隐藏、改画 "AI"）；现在整块隐藏，该理由依然成立。 */

/* —— 按钮类图标：侧栏导航 5 项 + 首页快捷入口 6 项（2026-11-27 第 50 轮新增）——
   ⭐ 用户实测报告（两张截图，原话「不止这一处，那排快捷入口下面也是」）：
      首页那排科研任务的**六个图标全部**被译成中文词并**压住标签首字**；
      侧栏「历史记录」一行更出现图标位中文与标签文字**叠在一起**的重复压字。

   ⚠️⚠️ 这**第二次证伪**了本文件上方那段旧判断 ——
      上面箭头段写着"侧栏导航图标与首页入口图标在用户实际环境中**未被翻译**
      （同一张截图里这些图形完全正常），故不转换"。事实是这张截图里它们**全都坏了**。
      教训（与头像那次同源）：**"某处没被翻译"是不可靠假设**，
      判据不能是"我看截图觉得它正常"，而应是"这个图标名是否出现在 DOM 文本里"。
      ⇒ 只要项目用 `st.button(icon=":material/<名>:")`，就一律改由 `::before` 承载。

   ⚠️⚠️ **本段注释刻意不复述那六个入口的按钮文案**（只写 slug / 连字名）——
      因为 `ui_theme.py` 的整份 CSS 会经 `st.markdown` 注入，
      其**注释文本同样进入**测试的 `_all_text`；
      `tests/v3_phase3_state_test.py` 有条断言"对话态不出现六入口文案"，
      注释里写这些词会**把它弄红**（该文件 892–900 行记录过同类教训：
      CSS 里的 `ahu-hero` 字样曾污染 `_all_text` 判据）。
      ⇒ 注释只写 slug 与连字名，不写中文按钮文案（同类坑第 2 次，勿重犯）。

   受影响的连字名（`tests/_run/probe_translated_icons.py` 全站逐页枚举实测，
   覆盖全部 5 个页面；旧文档若写"四类箭头 + face"即为**过期口径**，铁律 63）：
     侧栏导航（5，五个页面都出现）：
        nav_new_chat=edit_square · nav_assistant=chat_bubble · nav_knowledge=menu_book
        nav_history=history · nav_settings=settings
     首页快捷入口（6，见 `views.assistant._ENTRY_ICON` / `_ENTRY_KEY`）：
        intro_lit_search=search · intro_plan=route · intro_experiment=science
        intro_data=table_chart · intro_writing=edit_note · intro_review=fact_check

   ⚠️ 为什么必须**逐个 key 写死**连字名，不能写"通用规则"：
      实测枚举了 `stIconMaterial` 的**全部属性**，只有
      `color / data-testid / aria-hidden / translate / class` ——
      **没有任何属性保存原连字名**（`content: attr(...)` 因此无从取用）；
      且 Streamlit 自带的 `translate="no"` 与 `aria-hidden="true"` 实测**均无效**
      （见本段上方箭头部分，方案 B 与"未修复"逐项一致）。
      ⇒ CSS 读不回图标名，只能与 `ui_nav.NAV_ICON` / `views.assistant._ENTRY_ICON`
        各写一份 —— `tests/app_test.py` 有守卫**逐个比对两边**，改名漏改会被测出。

   ⚠️ 这里**刻意不加** `overflow: hidden`（与上方箭头/头像段不同）：
      按钮图标盒宽 16px 而字号 `--ahu-icon`(17.6px)，加 `overflow: hidden` 会把
      `::before` 画出的图形**裁掉约 1.6px**；而 `font-size: 0` 本身已让 DOM 文本
      不再绘制、溢出根本不会发生（实测修复前后 `scrollW 17 / clientW 16` 完全一致）。
      ⇒ **不为"兜底"引入"裁掉真图标"的真实代价**。

   ⚠️ 未覆盖（**有理由，非漏**，如实登记）：
      · `upload`（知识库页 file_uploader 内部图标）与 `visibility`（系统设置页
        密码框的显示/隐藏眼睛）—— 二者都**不是项目用 `icon=` 指定的**，而是
        Streamlit 组件内部产物；其中 `visibility` 会随点击在
        `visibility` / `visibility_off` 之间**动态切换**，写死 `content` 会让
        "点一下看明文"的图标不再变化（**功能受损**）。⇒ 先不动，待用户确认。
      · `assistant` 头像 `smart_toy` —— 其容器已被整体隐藏、改由 `::after` 画 "AI"
        （见上方 `stChatMessageAvatarAssistant > * { display:none }`），图标不显示。 */
[class*="st-key-nav_"] [data-testid="stIconMaterial"],
[class*="st-key-intro_"] [data-testid="stIconMaterial"] {
    font-size: 0 !important;      /* 必须 !important：覆盖上方按钮段的 --ahu-icon 字号 */
}
[class*="st-key-nav_"] [data-testid="stIconMaterial"]::before,
[class*="st-key-intro_"] [data-testid="stIconMaterial"]::before {
    display: block; text-align: center;
    font-family: "Material Symbols Rounded";
    /* 与上方按钮段同一 token（侧栏 / 首页入口都是 17.6px），保证图形与原图标同尺寸 */
    font-size: var(--ahu-icon); line-height: 1;
    font-feature-settings: 'liga'; -webkit-font-feature-settings: 'liga';
}
/* —— 侧栏导航五项 —— */
[class*="st-key-nav_new_chat"] [data-testid="stIconMaterial"]::before { content: "edit_square"; }
[class*="st-key-nav_assistant"] [data-testid="stIconMaterial"]::before { content: "chat_bubble"; }
[class*="st-key-nav_knowledge"] [data-testid="stIconMaterial"]::before { content: "menu_book"; }
[class*="st-key-nav_history"] [data-testid="stIconMaterial"]::before { content: "history"; }
[class*="st-key-nav_settings"] [data-testid="stIconMaterial"]::before { content: "settings"; }
/* —— 首页快捷入口六项 ——
   ⚠️ 这里用的是 **ASCII slug**（``views/assistant._ENTRY_KEY``），不是中文标题：
      实测 Streamlit 会把 widget key 里的非 ASCII 字符**逐个替换成 ``-``**，
      三个都是 7 个汉字的入口会净化成**同一个** ``st-key-intro_-------`` ——
      它们在 DOM 里根本区分不开，CSS 无法逐项接管图标。故 key 改用 ASCII slug。
      ⚠️ 与 ``_ENTRY_KEY`` / ``_ENTRY_ICON`` 三处**必须同步**（有守卫比对）。 */
[class*="st-key-intro_lit_search"] [data-testid="stIconMaterial"]::before {
    content: "search";
}
[class*="st-key-intro_plan"] [data-testid="stIconMaterial"]::before {
    content: "route";
}
[class*="st-key-intro_experiment"] [data-testid="stIconMaterial"]::before {
    content: "science";
}
[class*="st-key-intro_data"] [data-testid="stIconMaterial"]::before {
    content: "table_chart";
}
[class*="st-key-intro_writing"] [data-testid="stIconMaterial"]::before {
    content: "edit_note";
}
[class*="st-key-intro_review"] [data-testid="stIconMaterial"]::before {
    content: "fact_check";
}

/* ===== 表格统一（任务书 §六.4 / §六.5）=====
   §六.4："表格保留原有数据、排序和交互能力" → 本段**只调外观**，
   不碰任何交互：排序菜单、列宽拖拽、勾选、统计面板全部保留（它们是
   前端组件自身能力，我们只改颜色与边框）。
   §六.5："表格表头采用极浅灰色" → 表头底用 --ahu-surface-2(#F3F4F6)，
   即 §四 的"悬停背景"色（全站唯一的极浅灰，不另引新色）。
   §六.3："主内容区域采用白色背景" → 表格正文底纯白。
   ⚠️ DOM 契约来自 Streamlit 1.67 前端产物实测（testid 清单：
      stDataFrame / stDataFrameGlideDataEditor / stDataFrameColumnMenu /
      stDataFrameStatisticsMenu / stTableStyledTable 等）。
   ⚠️ 表头文案（Sort ascending / Autosize / Pin column / Hide column 等）
      **改不动** —— 它们硬编码在压缩后的 DataFrame-*.js 里，无 i18n 语言包。
      本段只负责"让表格看起来与纯白体系一致"，不改文案。 */
[data-testid="stDataFrame"] {
    border: 1px solid var(--ahu-line);
    border-radius: var(--ahu-radius);
    background: var(--ahu-surface);
    overflow: hidden;             /* 让表格正文不溢出圆角外 */
}
[data-testid="stDataFrameGlideDataEditor"] {
    background: var(--ahu-surface);
}

/* ===== 窄屏长表格：局部横滑承接（任务书 §八；2026-11-27 审计 F-3）=====
   问题（审计 C-2，真实浏览器实测）：390px 下 4 列 markdown 表格宽 **507px**，
   而它的容器只有 **298px** —— 中间每一层祖先都是 ``overflow-x: visible``，
   表格把容器撑破，**唯一能承接横向滚动的是最外层的 ``stMain``**。
   代价有两个，都很实在：
     · 横滑 ``stMain`` = 整条对话流一起左移，正文与表格错位；
     · ``bodyScrollW == innerW == 390`` —— 移动端滚动条默认隐藏，
       用户**根本看不出"右边还有内容"**（内容存在但用户不知道，最糟的一种）。

   修法：给**表格的包裹层**加 ``overflow-x: auto``，让横向滚动**只作用在表格上**。
   ⚠️ 为什么选 ``[data-testid="stMarkdownContainer"]``（实测得出，勿凭印象改）：
     真实 DOM 链（CDP 实测，390px）：
       TABLE(clientW 507) → [stMarkdownContainer](clientW **298**, scrollW 507)
                          → div.ef3bkur2 → [stMarkdown] → …
     ``stMarkdownContainer`` 正是**表格的直接父元素**，且它的 clientW 已经是
     被压缩后的 298 —— 只有它是"该截住却没收住"的那一层。给它 ``overflow-x:auto``
     后，横向滚动条就落在表格自己身上，``stMain.scrollLeft`` 保持 0。
   ⚠️ 只作用于**含表格**的容器：用 ``:has(> table)`` 限定，否则会让所有
     正文容器都变成 BFC、改变长文本的换行行为。实测 ``CSS.supports(has) = true``。
   ⚠️ 宽度用 ``max-width: 100%`` + ``min-width: 0``：前者防再次撑破，
     后者是关键 —— flex 容器内的子项默认 ``min-width:auto``，会被内容顶大。 */
[data-testid="stMarkdownContainer"]:has(> table) {
    overflow-x: auto;
    max-width: 100%;
    min-width: 0;
    /* 底部留一点空间给滚动条，避免它压住表格最后一行 */
    padding-bottom: 2px;
    /* iOS 惯性滚动；不改变布局语义 */
    -webkit-overflow-scrolling: touch;
}
/* 可横滑时给一条**可见的**提示：右侧渐隐 + 细滚动条（任务书 §八
   "应提供合理的降级方案"）。用阴影暗示而非箭头 —— 箭头会随滚动位置失真。 */
[data-testid="stMarkdownContainer"]:has(> table)::-webkit-scrollbar {
    height: 6px;
}
[data-testid="stMarkdownContainer"]:has(> table)::-webkit-scrollbar-thumb {
    background: var(--ahu-line);
    border-radius: 999px;
}
[data-testid="stMarkdownContainer"]:has(> table)::-webkit-scrollbar-thumb:hover {
    background: var(--ahu-ink-3);
}
[data-testid="stMarkdownContainer"]:has(> table)::-webkit-scrollbar-track {
    background: transparent;
}
/* Firefox：细滚动条（无 -webkit- 前缀可用） */
@supports not selector(::-webkit-scrollbar) {
    [data-testid="stMarkdownContainer"]:has(> table) {
        scrollbar-width: thin;
        scrollbar-color: var(--ahu-line) transparent;
    }
}
/* 表头 / 单元格 / 边框用 Glide Data Grid 自身的 CSS 变量覆盖（§六.5）。
   ⚠️ 变量名**逐个实测**于 Streamlit 1.67 前端产物 DataFrame-*.js，
   不是按印象写的（曾写错 ``--gdg-accent-light-color``，实际是
   ``--gdg-accent-light``）。实测存在的清单即下方所用：
     accent-color / accent-light / bg-header / bg-header-hovered /
     bg-cell / bg-cell-medium / border-color /
     text-header / text-medium / text-dark */
[data-testid="stDataFrame"] {
    --gdg-accent-color: var(--ahu-blue);
    --gdg-accent-light: var(--ahu-blue-soft);
    --gdg-bg-header: var(--ahu-surface-2);      /* §六.5 表头极浅灰 */
    --gdg-bg-header-hovered: var(--ahu-line);
    --gdg-bg-cell: var(--ahu-surface);          /* §六.3 正文纯白 */
    --gdg-bg-cell-medium: var(--ahu-surface);
    --gdg-border-color: var(--ahu-line);
    --gdg-text-header: var(--ahu-ink-2);
    --gdg-text-medium: var(--ahu-ink-2);
    --gdg-text-dark: var(--ahu-ink);
}
/* 静态表格（st.table / markdown 表格）走 DOM，可直接上色 */
[data-testid="stTableStyledTable"] th {
    background: var(--ahu-surface-2); color: var(--ahu-ink-2);
    font-weight: 600; border-bottom: 1px solid var(--ahu-line);
}
[data-testid="stTableStyledTable"] td {
    background: var(--ahu-surface); border-bottom: 1px solid var(--ahu-line-soft);
}

/* ===== 提示条（任务书 §六.6）=====
   §六.6："警告提示和成功提示可以保留必要的浅色区分，但**不要使用大面积
   彩色背景**" → 底色统一取 --ahu-surface-2(#F3F4F6) 的极浅灰，只用
   **左侧 3px 色条**表达语义（info 蓝 / success 青绿 / warning 琥珀 /
   error 红），主体仍是浅底深字 —— 既有区分度，又不铺大色块。

   ⚠️⚠️ 2026-11-28 第 54 轮实测订正 —— **这一段原本是「假守卫」**（两重错，都躲过了
       静态检查，必须记下来）：
       ① **元素选错**：原规则写 ``[data-testid="stAlert"]``，但实测**真正承载
          背景与文字色的元素是 ``[data-testid="stAlertContainer"]``**。
          两者特异性同为 (0,1,0)，而 Streamlit 的 emotion 样式是**运行时注入**、
          位置在我们的 ``<style>`` **之后** ⇒ 同特异性下后者胜
          ⇒ 原规则**从未命中过**。
       ② **``:has()`` 大小写错**：原规则写 ``stAlertContentSUCCESS``（全大写），
          实测 testid 是 **``stAlertContentSuccess``（驼峰）**
          ⇒ 即便元素选对，语义色条那三条也一条都匹配不上。
       表现：切到白底黑字后，知识库页的成功提示**仍是浅绿底 rgb(241,251,246)
       + 深绿字 rgb(12,90,68)**（``st.success`` 的框架默认色）——
       那是「第三轨（框架默认）」的色，静态 grep 源码永远看不到。
       ⚠️ 教训：注释里写着"实测于前端产物"**证明不了覆盖性**；必须真的量出
       "命中元素的计算样式"（本次靠 ``_faoscratch/r54_verify/colors_probe.py``
       扫全页计算样式才抓到）。
       ⚠️ 用 ``!important`` 是**必要的**（不是偷懒）：emotion 运行时注入的类
       与我们的属性选择器同特异性，且注入位置在后 —— 不加就没法稳定压住。
       ⚠️ 后代一律 ``color: inherit``：``stAlertContentSuccess`` 自带深绿文字色，
       只改容器是不够的；用 inherit 而非写死色值，保留将来统一调整的余地。 */
[data-testid="stAlertContainer"],
[data-testid="stAlert"] {
    border-radius: var(--ahu-radius) !important;
    border: 1px solid var(--ahu-line) !important;
    background: var(--ahu-surface-2) !important;
    color: var(--ahu-ink-2) !important;
    border-left: 3px solid var(--ahu-blue) !important;
}
[data-testid="stAlertContainer"] *,
[data-testid="stAlert"] * {
    color: inherit !important;
}
/* ⚠️ testid 后缀是**驼峰** Success/Warning/Error（实测 Streamlit 1.67），
   不是全大写 —— 写错等于这三条规则永久空转（见上方订正说明②）。 */
[data-testid="stAlertContainer"]:has([data-testid="stAlertContentSuccess"]),
[data-testid="stAlert"]:has([data-testid="stAlertContentSuccess"]) {
    border-left-color: var(--ahu-ok) !important;
}
[data-testid="stAlertContainer"]:has([data-testid="stAlertContentWarning"]),
[data-testid="stAlert"]:has([data-testid="stAlertContentWarning"]) {
    border-left-color: #A15C00 !important;   /* 琥珀：仅状态提示用，不进主色体系。
                                     ⚠️ 2026-11-26 由 #D97706 改为 #A15C00：
                                        旧值对白底仅 **3.19:1**，作为**文字/图标**色不过 AA；
                                        新值 5.19:1，过 AA。色相仍是琥珀，只压暗明度。 */
}
[data-testid="stAlertContainer"]:has([data-testid="stAlertContentError"]),
[data-testid="stAlert"]:has([data-testid="stAlertContentError"]) {
    border-left-color: #B42318 !important;   /* 红：仅错误用。
                                     ⚠️ 2026-11-26 由 #DC2626 改为 #B42318：
                                        旧值 4.83:1 虽已过 AA，但偏"警报红"；
                                        新值 6.57:1 留出余量，色相更沉稳，与极简体系一致。 */
}
/* 「跳到主内容」无障碍链接（Streamlit 自带，坐标在视口外 [-1,-1,1,1]，
   用户看不见）：它不参与视觉，但会带着 **UA 默认链接蓝 rgb(0,0,238)**
   出现在计算样式里，与"白底黑字"口径不一致 ⇒ 一并归到品牌主色。 */
[data-testid="stSkipToContent"] {
    color: var(--ahu-blue-strong) !important;
}

/* ===== 按钮：默认白底蓝边，主按钮蓝底白字 ===== */
[data-testid="stBaseButton-secondary"] {
    background: var(--ahu-surface); color: var(--ahu-ink);
    border: 1px solid var(--ahu-line); border-radius: var(--ahu-radius);
    transition: background .15s ease, border-color .15s ease, color .15s ease;
}
[data-testid="stBaseButton-secondary"]:hover {
    background: var(--ahu-blue-soft); border-color: var(--ahu-blue);
    color: var(--ahu-blue-strong);
}
[data-testid="stBaseButton-primary"] {
    /* ⭐ 第 56 轮点睛色第 ① 组的同族：主按钮底走品牌深阶。
       ⚠️ 为什么用 --ahu-blue-strong 而不是 --ahu-blue：这里底上是**白字**
          （"提交/保存"），属**文字**对比度 => 必须 >=4.5。
          #0284C7 白字仅 4.10（不过），#0369A1 白字 5.93（过）。
          两色同色相、肉眼几乎同色，故"按钮看着还是那个天青蓝，但字够清楚"。 */
    background: var(--ahu-blue-strong); color: #ffffff;
    border-radius: var(--ahu-radius); border: 1px solid var(--ahu-blue-strong);
}
[data-testid="stBaseButton-primary"]:hover {
    background: #075985; border-color: #075985; color: #ffffff;
}

/* ===== 输入框 / 下拉：白底 + 浅蓝边，聚焦时蓝边 ===== */
[data-baseweb="input"], [data-baseweb="select"] > div {
    border-radius: var(--ahu-radius) !important; border-color: var(--ahu-line) !important;
    background: var(--ahu-surface) !important;
}
[data-baseweb="input"]:focus-within, [data-baseweb="select"] > div:focus-within {
    border-color: var(--ahu-blue) !important;
    box-shadow: 0 0 0 3px rgba(var(--ahu-blue-rgb), .12) !important;
}

/* ===== 文件上传区：虚线蓝边 + 悬停变蓝 =====
   ⚠️ 2026-11-28 第 54 轮（方案 §4.1「上传区域高度控制在 88–112px」）：
      显式给 ``min-height: 96px``（区间中值）。原样只有边框与底色，
      高度由内部按钮+说明的自然行高决定（实测约 72px）—— 低于方案下限，
      拖拽目标偏小（方案同段要求"拖拽区应有清晰 hover/拖入状态"，
      太小则拖不进去）。96px 既落在区间内，也不至于把页面拉长。 */
[data-testid="stFileUploaderDropzone"] {
    background: var(--ahu-surface-2);
    border: 1.5px dashed var(--ahu-blue-line);
    border-radius: var(--ahu-radius);
    min-height: 96px;
    transition: border-color .15s ease, background .15s ease;
}
[data-testid="stFileUploaderDropzone"]:hover {
    border-color: var(--ahu-blue); background: var(--ahu-blue-soft);
}

/* ===== 核心对话输入框：首页视觉主角（任务书 §三.3）=====
   任务书 §三.3 逐条给了样式规格，本段按条对应：
     · "白色背景"       → background: var(--ahu-surface)（#FFFFFF）
     · "浅灰色细边框"   → 1px solid var(--ahu-line)（#E5E7EB）
     · "适度圆角"       → 由 --ahu-radius-lg 提为 **胶囊级 22px**
     · "轻微阴影"       → 一层极浅投影（§四.4"不使用过多阴影"，故只有一层）
     · "左侧附件入口" / "右侧蓝色发送按钮" → 原生 accept_file 回形针 + 原生发送键
   ⚠️ "避免过度装饰，不要使用厚重的蓝色边框"（§三.3 末）⇒ **默认态边框必须是灰的**，
      品牌蓝只在 focus 时出现一瞬（聚焦反馈，不是装饰）。
   ⚠️ 这里**只调外观**，不改 Streamlit 的控件契约：回形针（accept_file）与
      发送按钮仍是原生元素，附件行为一字未动（任务书 §七"不删除文件上传能力"）。 */
[data-testid="stChatInput"] {
    border: 1px solid var(--ahu-line);
    border-radius: 22px;
    background: var(--ahu-surface);
    box-shadow: 0 1px 2px rgba(var(--ahu-ink-rgb), .04);
    transition: border-color .15s ease, box-shadow .15s ease;
}
[data-testid="stChatInput"]:focus-within {
    border-color: var(--ahu-blue);
    box-shadow: 0 0 0 3px rgba(var(--ahu-blue-rgb), .10), 0 1px 2px rgba(var(--ahu-ink-rgb), .04);
}
/* 输入区高度（任务书 §三.2："输入框应具有足够的视觉权重"）。
   68px → **56px**：胶囊形态下 68px 会显得"胖而钝"（左右已是 22px 圆角，
   上下再给 68px 就接近正方形）。56px 约等于两行，既有分量又不臃肿；
   仍是 Streamlit 原生自扩展行为（随内容长高），此处只给**初始高度**。
   ⚠️ 圆形胶囊的两个细节：内边距改为左右更宽（避开圆角弧线）、
      底部对齐方式由靠上改为居中，否则文字会贴着上弧。 */
[data-testid="stChatInput"] textarea {
    min-height: 56px !important;
    font-size: var(--ahu-fs-h3) !important;
    line-height: 1.5 !important;
    padding: 0.85rem 1.2rem !important;
}
/* 占位文案：清晰可读，是"第一屏唯一指令" */
[data-testid="stChatInput"] textarea::placeholder {
    color: var(--ahu-ink-3);
}
/* 回形针（附件）与发送按钮：贴合胶囊形态与品牌蓝（任务书 §三.3）
   ⭐ 第 56 轮「一处点睛色」第 ① 项（**最高优先级**）：它原是**纯黑实心圆**，
   是全屏最抢眼的黑块，也是"祭奠感"的主要来源。改为品牌色实心圆 + 白箭头。
   ⚠️ 形状/尺寸/圆角一字未改（仍 999px 圆形），只换底色 —— 版式零位移。 */
[data-testid="stChatInput"] button { border-radius: 999px; }
[data-testid="stChatInput"] button[data-testid="stChatInputSubmitButton"] {
    background: var(--ahu-blue); color: #fff; border-color: var(--ahu-blue);
    border-radius: 999px;
}
/* 悬停：用**同色相更深**的一档（--ahu-blue-strong 现为文字阶，故这里显式给深色）。
   ⚠️ 不能再用纯黑 —— 那会让"点一下变黑"，点睛色被自己盖掉。 */
[data-testid="stChatInput"] button[data-testid="stChatInputSubmitButton"]:hover {
    background: #0369A1; border-color: #0369A1; color: #fff;
}

/* ===== 底部区（stBottom）：执行期状态条 + 停止操作（V3 阶段五 §七.5）=====
   ⚠️ 实测（Streamlit 1.67 · probe_bottom_geo）：
     · ``st.chat_input`` 在主区根容器下**自动被搬进** ``stBottom``
       （DOM ``inputInsideBottom=true``），容器钉在视口底部（几何 737→908），
       主区滚动内容止于其上方 → **"输入框固定底部 + 不遮挡最后一条消息"是原生行为**，
       本文件**不写 position:fixed**（自写会在窄屏/侧栏展开时错位）。
     · 因此这里只做**底部区的视觉整理**：给状态条一点与输入框一致的呼吸感，
       去掉默认分隔线（默认那条横线把底部区切成"另一块"，与"输入框为主角"冲突）。
   ⚠️ 不做的事：不给 ``stBottom`` 设固定高度（那会把多行自扩展输入框压扁）。 */
[data-testid="stBottom"] > div { background: transparent; }
/* ⭐ 2026-11-25 页面重塑（任务书 §六）："对话区与输入框保持**一致的**水平边界"。
   消息行限宽 56rem 且居中（见 [data-testid="stChatMessage"]），输入框若铺满
   整个底部区，两者左右边界就会错开——宽屏下尤其明显（输入框比对话宽一大截）。
   这里给底部区内容同样 56rem 上限 + 居中，使**输入框左右边缘与消息行对齐**，
   形成一条贯穿"对话—输入"的视觉竖线。
   ⚠️ 只限**内层**容器的宽度，不动 stBottom 本身（它的定位与高度由原生管）。

   ⭐⭐ 2026-11-26《聊天界面重塑与模块切换性能优化》阶段 1（任务书 §3.1
   "聊天工作区为视觉中心，内容居中限宽"、§3.4"底部输入区为容器式输入栏"）
   —— 修一个**实测存在**的对齐缺陷（真机取证，不是估算）：

       现象：宽度 ≥864px 时，输入框比消息行**左右各窄 80px**，两者不同轴。
       量化（1600×1000，``probe_bottom_padding``）：
             stChatMessage（消息行）    x=477  w=896
             stChatInput（输入框）      x=557  w=736   ← 左右各内缩 80px
       归属：那 80px **不是本项目写的**，是 Streamlit 原生样式：
             ``.st-emotion-cache-xxx`` 上的
             ``@media (min-width: calc(736px + 8rem)) { padding: 0 5rem }``
             （即 ≥864px 时给底部容器左右各 5rem=80px 内边距）。
             本项目这一段只写了 ``max-width:56rem`` + ``margin:auto``，
             **从未设置左右 padding**，于是框架的 5rem 直接生效并向内挤压内容。

       修法（**把限宽下沉到内层、由容器承担与主区同源的水平内边距**）：
         · 容器 ``stBottomBlockContainer``：**不再限宽**（宽度交给父级 →
           与主区同宽），左右内边距改为与主区 ``.block-container`` **完全同源**
           （见下方 3 处共用声明），从而"底部内容盒" ≡ "主区内容盒"；
         · 内层 ``> div``：保留 ``max-width:56rem`` + ``margin:auto``，
           负责居中限宽。
       这样无论容器是否被 56rem 截断，输入框都与消息行落在同一条竖线上。

   ⚠️ 为什么不给容器设 ``max-width:56rem`` + 左右 padding(2rem)：
      宽屏下容器本身已被截到 896px，再叠加 2.2rem 内边距会让输入框变成
      825.6px，反而比消息行窄 70.4px —— 越修越偏（这也是上一版的错法）。 */
[data-testid="stBottomBlockContainer"] > div {
    max-width: 56rem;
    margin-left: auto;
    margin-right: auto;
}
[data-testid="stBottomBlockContainer"] {
    padding-top: 0.15rem;
    padding-bottom: 0.7rem;
    /* ⭐ 左右内边距**与主区 .block-container 逐档同源**（见下方三处媒体查询）。
       目的：让"底部内容盒"与"主区内容盒"左右边界完全重合，
       输入框因此天然与消息行同轴（配合内层 56rem 居中限宽）。
       ⚠️ 必须带 ``!important``：框架的 5rem 规则也是普通特异性，
         否则在 ≥864px 时框架的 ``padding-left:5rem`` 会因文档顺序胜出。 */
    padding-left: 2rem !important;
    padding-right: 2rem !important;
}
/* 与 .block-container 的窄屏收紧**逐档对齐**（值必须一致，否则又会错轴）。
   ⚠️ 2026-11-28 第 54 轮：档位按《UI 美化方案》§三「响应式断点 1200/900/640」
      重排（原为 1100/640 两档）。**本段与下方 `.block-container` 段的媒体查询
      必须逐档同值** —— 任一处改了另一处没改，输入框就会与消息行错轴。 */
@media (max-width: 1200px) {
    [data-testid="stBottomBlockContainer"] {
        padding-left: 1.5rem !important;
        padding-right: 1.5rem !important;
    }
}
@media (max-width: 900px) {
    [data-testid="stBottomBlockContainer"] {
        padding-left: 1.2rem !important;
        padding-right: 1.2rem !important;
    }
}
@media (max-width: 640px) {
    [data-testid="stBottomBlockContainer"] {
        padding-left: 1rem !important;
        padding-right: 1rem !important;
    }
}
/* 输入框上方那条分隔线：隐去（相邻状态条已自带文案，不需要再划一刀） */
[data-testid="stBottomBlockContainer"] > hr { display: none; }
/* ===== 底部区内的两个控件：倒三角 + 停止执行（2026-11-27 第 51 轮）=====
   ⚠️ 为什么必须单独写：它们落在 ``stBottom`` 内，会继承**全站通用按钮**的
   尺寸（默认 ``min-height`` 约 2.5rem + 较大内边距），实测在 1600×1000 下
   渲染成两个**大圆角方框**（截图 ``02_exec_running.png`` 肉眼可见），与
   §6.1「状态行应紧凑、轻量」直接冲突 —— 状态文字那一行本身已压到 1.6rem，
   旁边却挂着两个 2.5rem 高的按钮，视觉上就不像"一条状态行"。
   ⚠️ 判据用 ``st.key`` 前缀而不是给整个 ``stBottom`` 里的按钮压扁：
   底部区将来可能再放别的按钮，逐个点名比"一刀切"安全（同侧栏那条教训）。
   ⚠️ 倒三角：``st-key-trace_toggle_*``；停止键：``st-key-stop_*``。 */
[data-testid="stBottom"] [class*="st-key-trace_toggle_"] button {
    /* 唯一展开入口：小方盒、无边框无底色，静止时几乎隐去 */
    justify-content: center;
    min-height: 1.5rem; height: 1.5rem;
    padding: 0 0.3rem;
    font-size: var(--ahu-fs-small); line-height: 1;
    color: var(--ahu-ink-3);
    background: transparent; border-color: transparent;
    box-shadow: none;
    opacity: 0.6;
    transition: opacity .14s ease, color .14s ease;
}
[data-testid="stBottom"] [class*="st-key-trace_toggle_"] button:hover {
    color: var(--ahu-blue-strong); opacity: 1;
    background: transparent; border-color: transparent;
}
[data-testid="stBottom"] [class*="st-key-stop_"] button {
    /* 停止执行：仍是正经操作按钮（保留边框与可点性暗示），只是压到与状态行同高 */
    min-height: 1.5rem; height: 1.5rem;
    padding: 0 0.6rem;
    font-size: var(--ahu-fs-small); line-height: 1;
    color: var(--ahu-ink-2);
    background: transparent; border-color: var(--ahu-line);
}
[data-testid="stBottom"] [class*="st-key-stop_"] button:hover {
    color: var(--ahu-blue); border-color: var(--ahu-blue);
}
/* ===== 底部状态行：**一条**紧凑状态行（2026-11-27 第 51 轮，任务书 §6.1）=====
   ⚠️ 改造前是「浅蓝底 + 1px 蓝边框 + 0.4rem 内边距」的**矩形卡片**，
   与消息流里那条 `phase_row_html` 阶段行**同时存在** —— 同一次运行状态画两遍，
   正是任务书 §6.1 点名的"重复状态框"。
   ⇒ 本轮：① 消息流里的阶段行删除（``_live_fragment`` 不再画）；
            ② 这里改成**无边框、无底色**的单行（只靠字色分层，不做卡片）。

   目标结构（任务书 §6.1 原文）：
       ● 正在分析研究任务          00:18   ▾
   左侧 = 三点圆周动画 + 状态文字；右侧 = 真实耗时 + **唯一**倒三角。

   ⚠️ 类名 ``ahu-bottom-bar`` / ``ahu-bottom-timer`` **保留**（``tests/app_test.py``
   有源码级契约断言；改类名会让守卫假红，而它钉的语义"计时徽标在"仍然成立）。
   ⚠️ 唯一被移除的类是旧单点 ``.ahu-bottom-dot``（呼吸闪动）—— 它被
   §6.2 要求的三点圆周动画（``.ahu-orbit``）取代，见下方。 */
.ahu-bottom-bar {
    display: flex; align-items: center; gap: 0.5rem;
    background: transparent;
    border: 0;
    border-radius: 0;
    padding: 0.1rem 0.15rem 0.25rem 0.15rem;
    font-size: var(--ahu-fs-small); color: var(--ahu-ink-2);
    min-height: 1.6rem;
}
.ahu-bottom-bar .ahu-bottom-text {
    flex: 0 1 auto; min-width: 0;
    overflow: hidden; text-overflow: ellipsis; white-space: nowrap;
}
.ahu-bottom-bar .ahu-bottom-text b { color: var(--ahu-ink); font-weight: 600; }
/* 已等待计时徽标（2026-11-25）：一个**每秒都在变**的数字，是"任务还活着"最
   便宜也最可信的信号 —— 长任务静默期（推理模型综合阶段实测可达数分钟）里，
   它让用户不必靠猜来判断"是卡死还是在跑"。用等宽数字避免每秒跳动时宽度抖动。
   ⚠️ 第 51 轮起改为**无底色**的弱灰字（任务书 §6.1「不要保留厚重背景卡片」），
   仍是等宽数字（防跳动），只是不再是一个蓝色药丸。 */
.ahu-bottom-bar .ahu-bottom-timer {
    flex: none; margin-left: 0.35rem;
    font-size: var(--ahu-fs-small); color: var(--ahu-ink-3);
    font-variant-numeric: tabular-nums;
    white-space: nowrap;
}
/* 首字迟滞的如实说明（2026-12-01，任务 #14 崩溃后补）："模型推理中，正文稍后出现"。
   渲染在 .ahu-bottom-text **内部**、紧跟状态文字 —— 状态行仍只有"状态 + 计时"
   两个子级（不新开块、不换行），视觉上是从属小字，不与两个状态标志争焦点。
   ⚠️ 只在该说明**真的成立**时（running 且首字超过 8 秒）才输出，平时为空串，
   故不会给每一次生成都挂一句解释。 */
.ahu-bottom-bar .ahu-bottom-note {
    font-style: normal; margin-left: 0.5rem;
    color: var(--ahu-ink-3); font-size: var(--ahu-fs-small);
}
/* 进度摘要（"已完成 N 步"）：**行内**右侧，不另起一行。
   ⚠️ 2026-11-27 第 51 轮截图验收修正：原为 ``display: block`` ⇒ 状态行被撑成
   两行（实测 h=44.8px），与 §6.1「紧凑、轻量」不符。§6.1 原文把"进度信息"
   与耗时同列为**右侧**内容，故它本就该与 timer 同排。
   ``flex: 0 1 auto`` + 省略号：窄屏先压这句，保住左侧状态文字（§2 要求
   "窄屏不得挤压或遮挡"），且不会把倒三角挤出可视区。 */
.ahu-bottom-bar .ahu-bottom-sub {
    flex: 0 1 auto; min-width: 0;
    color: var(--ahu-ink-3); font-size: var(--ahu-fs-small);
    margin-left: 0.2rem;
    overflow: hidden; text-overflow: ellipsis; white-space: nowrap;
}

/* ===== 三点**圆周运动**动画（2026-11-27 第 51 轮，任务书 §6.2）=====
   ⚠️ 任务书要求逐条（§6.2）：「三个小圆点构成连续旋转的动态指示器，三个点沿
   圆形轨迹运动」「实际的圆周运动，而不是三个点依次闪烁、上下跳动或简单改变
   透明度」「CSS transform/rotate + @keyframes，linear 匀速」「只在活动状态播放」。

   实现：**外层容器匀速自转**（``orbit-spin 1.1s linear``），三个点用
   ``rotate(Ndeg) translateY(-r)`` 固定在圆周上 —— 于是容器一转，三点整体沿
   圆轨迹扫过，彼此的**相对角度恒定**（这才是"稳定、连贯的旋转"，不是各自乱闪）。

   实测取证（``tests/_run/probe_r51_render.py`` Q10，真实 Edge + CDP 连抓 16 帧）：
       · 半径**恒定** ``r = 6.00``（每帧三个点都是 6.00，无一例外）；
       · 角度**持续推进**：帧0→帧9 从 120°→342°，约 22–30°/帧（0.07s）⇒ 匀速；
       · ``prefers-reduced-motion: reduce`` 下 ``transform: none``（**正确静止**）。 */
.ahu-orbit {
    display: inline-block; position: relative; flex: none;
    width: 16px; height: 16px;
    margin-right: 0.15rem; vertical-align: -3px;
    animation: orbit-spin 1.1s linear infinite;
}
.ahu-orbit i {
    position: absolute; top: 50%; left: 50%;
    width: 3.5px; height: 3.5px; border-radius: 50%;
    background: var(--ahu-blue);
    margin: -1.75px 0 0 -1.75px;   /* 让元素中心落在圆心，同心旋转才不抖 */
}
.ahu-orbit i:nth-child(1) { transform: rotate(0deg)   translateY(-6px); }
.ahu-orbit i:nth-child(2) { transform: rotate(120deg) translateY(-6px); }
.ahu-orbit i:nth-child(3) { transform: rotate(240deg) translateY(-6px); }
/* 收尾态（完成 / 失败 / 停止）：不转、不闪，只是一个静态圆点 ——
   任务书 §6.2「任务完成、失败或停止后立即切换为静态状态图标/文字」。 */
.ahu-orbit.done { animation: none; }
.ahu-orbit.done i { background: var(--ahu-ink-3); }
.ahu-orbit.done i:nth-child(2),
.ahu-orbit.done i:nth-child(3) { display: none; }
/* 尊重系统"减少动态效果"设置（§6.2 明列）：静止显示三点，不做旋转。 */
@media (prefers-reduced-motion: reduce) {
    .ahu-orbit { animation: none; }
}

/* ===== 两种状态标志的"趣味性"动画（2026-11-30 用户要求）=====
   用户原话：「仅保留"正在思考中"和"生成回复中"两种标志，并适当添加动画
   提高趣味性，可保留时间统计。」

   ⚠️ 设计底线（不能因为"加动画"就破坏既有纪律）：
     · 动画**只表达"它还活着"**，不制造进度假象（不画百分比、不画没跑完的勾）；
     · 只动 opacity / transform / background-position —— 全是合成层属性，
       不触发重排，长任务时不会拖慢轮询；
     · 全部在 ``prefers-reduced-motion: reduce`` 下静止（系统设置优先）。

   ① 「正在思考中」= 文字后三个点**依次点亮**（错峰 0.18s），节奏比转圈更轻；
      不用 ``content`` 动画（Chrome 支持但属非标行为，稳定性不如离散元素）。 */
.ahu-think-dots {
    display: inline-flex; align-items: center; gap: 3px;
    margin-left: 0.28rem; vertical-align: 1px;
}
.ahu-think-dots i {
    width: 3px; height: 3px; border-radius: 50%;
    background: var(--ahu-blue);
    opacity: 0.18;
    animation: ahu-think 1.35s ease-in-out infinite;
}
.ahu-think-dots i:nth-child(2) { animation-delay: 0.18s; }
.ahu-think-dots i:nth-child(3) { animation-delay: 0.36s; }
@keyframes ahu-think {
    0%, 60%, 100% { opacity: 0.18; transform: none; }
    30%           { opacity: 1;    transform: translateY(-1px); }
}

/* ② 「生成回复中」= 文字本身极轻的**流光**（深墨 → 品牌蓝 → 深墨）。
      对比度全程保持在正文级（两端的颜色都是深色字），只让中间那段亮起来，
      所以"一直在动"却不刺眼，也不影响读字。 */
.ahu-bottom-bar.is-gen .ahu-bottom-text b {
    background-image: linear-gradient(
        100deg,
        var(--ahu-ink) 0%, var(--ahu-ink) 38%,
        var(--ahu-blue) 50%,
        var(--ahu-ink) 62%, var(--ahu-ink) 100%);
    background-size: 260% 100%;
    -webkit-background-clip: text;
    background-clip: text;
    -webkit-text-fill-color: transparent;
    animation: ahu-gen-flow 2.6s linear infinite;
}
@keyframes ahu-gen-flow {
    0%   { background-position: 130% 50%; }
    100% { background-position: -130% 50%; }
}

/* ③ 流式正文的行尾光标（"字正在往外走"最直接的暗示，替代整段突然出现）。
      ⚠️ 用元素而不是 CSS ``content``；高度按 1em 跟随字号，不撑行高。 */
.ahu-caret {
    display: inline-block;
    width: 0.42em; height: 1.02em;
    margin-left: 0.16em;
    vertical-align: -0.16em;
    border-radius: 1px;
    background: var(--ahu-blue);
    animation: ahu-caret-blink 1.05s steps(2, start) infinite;
}
@keyframes ahu-caret-blink { 50% { opacity: 0; } }

/* ④ 「思考中」实时块（2026-12-02 · 本轮"白屏"专项）。
      用途：推理模型在 plan/loop 阶段几十秒只产 ``reasoning_content``、不产正文，
      改造前 AI 气泡里除了一行状态什么都没有。这里把**真实增长中**的思维链显示出来
      （后端见 ``task_worker._EventWriter.think``），使"1 秒内可见反馈"由真内容兑现。
      ⚠️ 视觉上必须与正文**明确区分**（浅底、细左边框、灰字、限高滚动）：
        它是"内部思考过程"，不是回答；混在一起就违反了"内部话术不得进正文"。
      ⚠️ 只动 opacity 的呼吸动画，不触发重排（同本节其它动画的纪律）。 */
.ahu-think-live {
    margin: 0.35rem 0 0.15rem;
    padding: 0.45rem 0.6rem;
    border-left: 2px solid var(--ahu-line);
    border-radius: 2px;
    background: var(--ahu-bg-soft, rgba(127, 127, 127, 0.06));
    max-height: 12rem;
    overflow: hidden;
    animation: ahu-think-breathe 2.4s ease-in-out infinite;
}
.ahu-think-live-h {
    font-size: var(--ahu-fs-small);
    color: var(--ahu-ink-3);
    margin-bottom: 0.22rem;
    letter-spacing: 0.02em;
}
.ahu-think-live-b {
    font-size: var(--ahu-fs-small);
    color: var(--ahu-ink-3);
    opacity: 0.82;
    line-height: 1.55;
    white-space: pre-wrap;
    word-break: break-word;
    /* 只露尾部：思维链可能数千字，容器底对齐露出最后几行（最新进度） */
    max-height: 9.2rem;
    overflow: hidden;
    display: flex;
    flex-direction: column;
    justify-content: flex-end;
}
@keyframes ahu-think-breathe {
    0%, 100% { opacity: 0.72; }
    50%      { opacity: 1; }
}

@media (prefers-reduced-motion: reduce) {
    .ahu-think-dots i,
    .ahu-bottom-bar.is-gen .ahu-bottom-text b,
    .ahu-think-live,
    .ahu-caret { animation: none; }
    .ahu-bottom-bar.is-gen .ahu-bottom-text b {
        -webkit-text-fill-color: currentColor;
        background: none;
    }
}

/* ===== 输入框内部的模型名（2026-11-27 第 51 轮，任务书 §3.1/§3.2）=====
   ⚠️ 任务书 §3.1：「输入框内部**只嵌入当前模型名称**……不要把模型供应商、
   版本说明、重复的"当前模型"标签等冗余内容塞进输入框」；§3.2：「放在不影响
   输入文字的位置；优先考虑输入框顶部或底部的工具栏区域」。

   ⚠️⚠️ 实测（``tests/_run/probe_r51_composer.py`` Q1）确认：composer 内部
   **没有工具栏区** —— `stChatInput` 的子树只有「flex 行（textarea + 回形针 +
   发送键）」三个元素，全部带 `st-emotion-cache-*` 类名，**没有任何可用挂载点**。
   ⇒ 只能由 CSS 自己造一条带：给 composer 加 `padding-bottom` 腾出空间，
   再用伪元素绝对定位画在上面（不占内容流，故**不可能**挤压文本框）。

   ⚠️ 为什么用 ``content: var(--ahu-model-name)`` 而不是 DOM 文本：
     · 几何上不占内容流 ⇒ 挤压/遮挡风险从结构上被排除；
     · 且 ``content`` 是**静态字符串**、不在 DOM 里，**浏览器翻译器读不到**
       （该手段已在第 50 轮图标防文本化中验证，见本文件"原生图标的文本化防护"段）。

   ⚠️ 变量由 ``views.assistant._composer_model_var()`` 每次渲染注入真实模型名，
   故切换模型后**即时更新**（不是硬编码，任务书 §八 明令禁止硬编码模型名）。

   实测几何（1600×1000，同一探针 Q9）：模型名带与 textarea / 回形针 / 发送键的
   **两两重叠面积全部 = 0**，且无横向溢出。 */
[data-testid="stChatInput"] {
    position: relative;
}
[data-testid="stChatInput"]::after {
    content: var(--ahu-model-name, "");
    position: absolute;
    right: 1.15rem; bottom: 0.34rem;
    max-width: 58%;
    overflow: hidden; text-overflow: ellipsis; white-space: nowrap;
    font-size: 11px; line-height: 14px;
    color: var(--ahu-ink-3);
    pointer-events: none;      /* 不拦截点击：附件/发送键的可点区域一点不减 */
    letter-spacing: 0.01em;
}
/* 窄屏：模型名让位（§3.2「窄窗口下不允许模型名称挤压输入文字或遮挡发送按钮」）。
   ≤640px 时整条隐藏 —— 宁可少一条弱信息，也不挤坏输入体验。 */
@media (max-width: 640px) {
    [data-testid="stChatInput"]::after { display: none; }
}

/* ===== 输入框**下方**的知识库状态行（任务书 §3.1）=====
   文案格式：``知识库　已入库 N 份 · M 块``（数字读真实统计，空态如实显示）。
   视觉上比模型名略强一档（它在输入框外、有独立一行），但仍属环境信息：
   无边框、无底色、小字号弱灰。 */
.ahu-kb-row {
    display: flex; align-items: center; gap: 0.4rem;
    font-size: var(--ahu-fs-small); color: var(--ahu-ink-3);
    padding: 0.15rem 0.15rem 0;
    min-height: 1.25rem;
}
.ahu-kb-row .ahu-kb-k { color: var(--ahu-ink-3); }
.ahu-kb-row b { color: var(--ahu-ink-2); font-weight: 500; }
/* 首页状态行 / 知识库行状态标签：**语义绿**（第 56 轮第 ④ 项）。
   ⭐ 改造前 = 灰底(#F3F4F6) + 深灰字(#111827)，正是用户说的"灰底灰字"——
      与"未配置/待投喂"的弱化态几乎分不开，「可用」这个信号被埋掉了。
   ⚠️ 与 .ahu-panel-tag 同一分工：底走 --ahu-ok-soft，字走 --ahu-ok-strong（过 AA）。
   ⚠️ 两处（.ahu-statusline-tag 与 .ahu-kb-row 内）**必须同改** ——
      否则首页出现两种绿（一处绿淡底、一处仍灰），正是铁律 75「同特异性各自为政」。 */
.ahu-kb-row .ahu-statusline-tag {
    /* ⚠️ 字号走 token（``--ahu-fs-small``），不写裸值 —— 本项目有
       "字号阶梯 token 化、裸写魔数清零"的守卫（``tests/app_test.py``
       的"字号已无裸写魔数"），第一版这里写了 ``0.68rem`` 被守卫当场抓红。
       缩小观感改由**更紧的 padding** 实现，不靠再塞一个新字号档。 */
    font-size: var(--ahu-fs-small); padding: 0 0.34rem; border-radius: 999px;
    border: 1px solid var(--ahu-ok-line); background: var(--ahu-ok-soft);
    color: var(--ahu-ok-strong); font-weight: 600;
}
.ahu-kb-row .ahu-statusline-tag.idle {
    background: var(--ahu-surface-2); color: var(--ahu-ink-3);
    border-color: var(--ahu-line);
}

/* ===== 首页状态行：一行两段（当前模型 · 知识库）=====
   规范要求"不要把这些信息做成大面积状态卡片"→ 由两张卡压成一条紧凑行。

   ⚠️ V3 阶段六：此处原有 ``.ahu-domains`` / ``.ahu-domain`` 两条规则
      （首页"能力领域 chip 行"）。该 chip 行已在 V3 阶段五 §七.1 被 3 个
      **可点击任务入口**取代（任务书要求"不要再放置大量示例文字"），
      这两条规则**零引用**（`tests/app_test.py` 亦已标注"已过期"），故删除。
      —— 纯删死样式，不改变任何现役外观。 */
.ahu-statusline {
    display: flex; align-items: center; justify-content: center; flex-wrap: wrap;
    gap: 0.5rem; max-width: 780px; margin: 1.1rem auto 0 auto;
    font-size: var(--ahu-fs-small); color: var(--ahu-ink-3);
    /* ⚠️ 2026-11-26：位置由"紧贴大标题下方"改为"首屏末尾"，并整体弱化一档
       （ink-2 → ink-3）。理由：参考图主区没有任何状态堆叠，状态属**环境信息**，
       不该与欢迎语争重心。信息项（当前模型 / 知识库份数 / 就绪标签）一字未减。 */
}
.ahu-statusline-item { display: inline-flex; align-items: center; gap: 0.35rem; }
.ahu-statusline-k { color: var(--ahu-ink-3); }
.ahu-statusline-item b { color: var(--ahu-ink-2); font-weight: 500; }
.ahu-statusline-sep {
    width: 1px; height: 0.85rem; background: var(--ahu-line); flex: none;
}
.ahu-statusline-tag {
    font-size: var(--ahu-fs-small); padding: 0.02rem 0.42rem; border-radius: 999px;
    border: 1px solid var(--ahu-ok-line); background: var(--ahu-ok-soft);
    color: var(--ahu-ok-strong); font-weight: 600;
}
.ahu-statusline-tag.idle {
    background: var(--ahu-surface-2); color: var(--ahu-ink-3);
    border-color: var(--ahu-line);
}

/* ===== 进度条：蓝色 ===== */
[data-testid="stProgress"] > div > div > div { background: var(--ahu-blue); }

/* 分隔线更轻，避免切割阅读节奏。
   ⭐ 2026-11-26 最终一轮 UI 定稿（任务书 §三「克制留白、低噪声」）：
   上半间距由 1.4rem 收到 **1.0rem**（原值在"线 + 标题 + 线"连续出现时
   会切出两道大空白）。仍保留 `st.divider()` 的能力（需物理隔开的区块
   如"删除 / 恢复"仍靠它，见知识库页注释）。 */
hr { border-color: var(--ahu-line-soft) !important; margin: 1.0rem 0 !important; }

/* ===== 组件类（保留原类名）===== */
/* 小节标题：编号 + 名称，靠上间距拉开层级 */
.sec-title {
    font-size: var(--ahu-fs-h3); font-weight: 650; color: var(--ahu-ink);
    margin: 1.6rem 0 0.45rem 0; letter-spacing: -0.005em;
}
.sec-index { color: var(--ahu-blue-strong); font-weight: 600; margin-right: 0.5rem; }
.lead { color: var(--ahu-ink-2); font-size: var(--ahu-fs-body); margin: 0.2rem 0 0.6rem 0; }

/* ===== 复制条（任务书 §七；2026-11-27 对话体验专项审计 F-2）=====
   ⚠️ 图标**必须**用 CSS 绘制，不能用内联 SVG —— 实测 ``st.html`` 的
   DOMPurify 配置是 ``USE_PROFILES:{html:true}``，``<svg>`` 不在允许清单内
   会被整段剥离（CDP 实测 ``svg_kept:false``，只剩一个空 div）。
   故用两层错位矩形画通用"复制"隐喻：后层只留左上"L"（右/下边不画），
   前层是完整描边矩形盖在右下 —— 不需要背景遮挡，在任何底色上都干净。

   尺寸（任务书 §七 硬指标，逐条对应）：
     桌面：可视 32×32、热区 **36×36**（``::after`` 外扩 2px；间距 8px > 4px 无重叠）
     移动（≤640px）：可视 36×36、热区 **44×44**（外扩 4px；间距 8px = 4+4 恰好相接）
   ⚠️ 为什么用 ``::after`` 外扩而不是 ``outline`` / ``padding``：
     ``outline`` 不参与命中测试（点了不算点按钮）；``padding`` 会把图标推歪、
     且改不了 flex 基线对齐。伪元素属于按钮自身 → 点它等于点按钮，视觉尺寸不变。 */
.ahu-copy-bar {
    display: flex; align-items: center; gap: 8px;
    margin: 8px 0 0 0;                 /* §七：与正文间距约 8px */
    min-width: 0;
}
.ahu-copy-btn {
    /* 去掉浏览器默认按钮皮：它是"极轻操作"，不是主按钮 */
    -webkit-appearance: none; appearance: none;
    position: relative;                 /* 供 ::after 定位 */
    flex: none;
    display: inline-flex; align-items: center; justify-content: center;
    box-sizing: border-box;
    width: 32px; height: 32px;          /* 桌面可视 32×32 */
    padding: 0;
    background: transparent;
    border: 1px solid var(--ahu-line);
    border-radius: var(--ahu-radius-sm);
    color: var(--ahu-ink-2);
    cursor: pointer;
    transition: background-color .12s ease, border-color .12s ease, color .12s ease;
}
.ahu-copy-btn::after {                  /* 热区外扩：36×36（视觉仍 32×32） */
    content: ""; position: absolute; inset: -2px;
}
.ahu-copy-btn:hover {
    background: var(--ahu-surface-2);
    color: var(--ahu-ink);
}
.ahu-copy-btn:focus-visible {
    border-color: var(--ahu-blue);
    box-shadow: 0 0 0 3px var(--ahu-blue-soft-2);
    outline: none;
}
.ahu-copy-ico {
    position: relative; flex: none;
    width: 16px; height: 16px;          /* §七：图标 16–18px */
    display: inline-block;
}
.ahu-copy-ico > i {
    position: absolute; box-sizing: border-box;
    border: 1.4px solid currentColor;
}
/* 后层：只留左上两条边（"被前层压住的那一份"）——不画右/下，无需底色遮挡 */
.ahu-copy-ico-back {
    left: 0; top: 0; width: 10px; height: 11px;
    border-right: 0; border-bottom: 0;
    border-top-left-radius: 3px;
}
/* 前层：完整描边矩形，盖在右下 */
.ahu-copy-ico-front {
    left: 3px; top: 3px; width: 10px; height: 11px;
    border-radius: 2px;
}
.ahu-copy-status {
    color: var(--ahu-ink-3); font-size: var(--ahu-fs-small);
    min-width: 0; white-space: nowrap;
}
/* 三态（任务书 §七）：
     success → 图标切成对勾 + 文案「已复制」（1.6s 后自动回落，由 JS 控制）
     error   → 如实说「复制失败，请手动选择」，**不得假报成功** */
.ahu-copy-bar[data-state="success"] .ahu-copy-btn {
    color: var(--ahu-ok); border-color: var(--ahu-ok);
}
.ahu-copy-bar[data-state="success"] .ahu-copy-ico-back { display: none; }
.ahu-copy-bar[data-state="success"] .ahu-copy-ico-front {
    left: 3px; top: 4px; width: 9px; height: 5px;
    border: 0;
    border-left: 1.7px solid currentColor;
    border-bottom: 1.7px solid currentColor;
    border-radius: 0;
    transform: rotate(-45deg);
    transform-origin: left bottom;
}
/* ⚠️ 文案是**文字**（12px 小字）⇒ 走绿色文字阶 --ahu-ok-strong（白底 5.02 过 AA）；
   定稿色 #16A34A 白底仅 3.30，作小字不过 AA（与状态标签同一分工）。 */
.ahu-copy-bar[data-state="success"] .ahu-copy-status { color: var(--ahu-ok-strong); }
.ahu-copy-bar[data-state="error"] .ahu-copy-btn { color: var(--ahu-ink); border-color: var(--ahu-ink-3); }
.ahu-copy-bar[data-state="error"] .ahu-copy-status { color: var(--ahu-ink); }
/* 尊重系统"减少动态效果"：去掉过渡（状态文案仍会变，功能不受影响） */
@media (prefers-reduced-motion: reduce) {
    .ahu-copy-btn { transition: none; }
}
/* ===== 窄屏点按热区（任务书 §七 移动端 44×44；2026-11-27 审计 C-4）=====
   审计实测：答案下方「重新生成」按钮为 **82×40** —— 高度 40 < 44，
   在移动端属"边缘可点"，手指容易点偏。
   修法：窄屏给消息内的 secondary 按钮一个 **≥44px 的最小高度**。
   ⚠️ 只提到 44px，不做成"大按钮" —— §三 的克制原则不让操作区抢正文。
   ⚠️ 用 ``min-height`` 而非 ``height``：文案换行时按钮能自然长高。

   ⚠️⚠️ 锚点必须用 ``stChatMessageContent``，**不能用 ``stMain``**
   （2026-11-27 实测踩坑，勿改回去）：对话页渲染完成后 DOM 里**没有
   ``stMain``**，实测该前缀命中 **0** 个 secondary 按钮 —— 规则写了却
   永远不生效，而「重新生成」量到仍是 **82×40**（min-height 计算值
   ``40px``）。最初正是被"同页 hasMain=true"误导：``stMain`` 只在
   rerun/骨架期**闪烁存在**，终态并不在。

   实测「重新生成」的真实祖先链（390px，CDP）：
     BUTTON[stBaseButton-secondary] → DIV[stButton]
       → DIV[stElementContainer] → DIV[stVerticalBlock]
       → **DIV[stChatMessageContent]** → DIV[stChatMessage] → …
   ``stChatMessageContent`` 是消息正文容器，**既覆盖答案下方操作区、又天然
   排除侧栏**（侧栏链为 …→stSidebarUserContent→stSidebar，不含它）。
   实测命中：stChatMessageContent = 1（恰为「重新生成」）；
   stAppViewContainer = 5（其中 5 个在侧栏内，**不可用**）。 */
@media (max-width: 640px) {
    [data-testid="stChatMessageContent"] [data-testid="stBaseButton-secondary"] {
        min-height: 44px;
        padding-top: 0.5rem;
        padding-bottom: 0.5rem;
    }
}
/* 窄屏（任务书 §七 移动端档）：可视 36×36、热区 ≥44×44、不贴屏幕边缘。
   ::after inset 由 -2px 放到 -4px —— 视觉 36 + 4×2 = 44，正好达标；
   与相邻元素的 8px 间距意味着两侧热区各吃 4px，恰好相接而不重叠。 */
@media (max-width: 640px) {
    .ahu-copy-bar { gap: 8px; margin-top: 8px; }
    .ahu-copy-btn { width: 36px; height: 36px; }
    .ahu-copy-btn::after { inset: -4px; }
    .ahu-copy-ico { width: 18px; height: 18px; }     /* 图标随之上到 18px */
    .ahu-copy-ico-back  { width: 11px; height: 12px; }
    .ahu-copy-ico-front { left: 3px; top: 3px; width: 11px; height: 12px; }
    .ahu-copy-bar[data-state="success"] .ahu-copy-ico-front {
        left: 3px; top: 5px; width: 10px; height: 6px;
    }
}
.meta { color: var(--ahu-ink-3); font-size: var(--ahu-fs-small); }
.phase { color: var(--ahu-ink-2); font-size: var(--ahu-fs-body); padding: 0.15rem 0; }
/* 长任务等待说明：比主行更小更浅，避免抢视觉重心（它只是安抚，不是结论） */
.phase-sub { color: var(--ahu-ink-3); font-size: var(--ahu-fs-small); margin-top: 0.1rem; }
.step-ok { color: var(--ahu-ink); font-size: var(--ahu-fs-body); line-height: 1.7; }
.step-dim { color: var(--ahu-ink-3); font-size: var(--ahu-fs-body); line-height: 1.7; }
/* 检索状态行：靠字重与灰度区分，不引入彩色（保持克制） */
.kb-line { font-size: var(--ahu-fs-body); line-height: 1.7; margin: 0.1rem 0; }
.kb-on   { color: var(--ahu-ink); font-weight: 500; }
.kb-off  { color: var(--ahu-ink-3); }
.kb-warn { color: var(--ahu-ink-2); font-weight: 500; }

/* ===== 产品头部（科研工作台）=====
   ⚠️ 2026-11-26 最终一轮 UI 定稿：主区品牌头已移除（产品名只属于侧栏），
   故 ``.ahu-brand`` 现在**只在侧栏**出现一次，其默认尺寸即为侧栏尺寸。
   ``render_brand_header()`` 的 ``compact`` 参数保留（侧栏显式传 True），
   两者视觉已收敛（见下方 .ahu-brand-name 的 h3 档）。 */
.ahu-brand {
    display: flex; align-items: center; gap: 0.6rem;
    padding: 0.15rem 0 0.35rem 0.1rem;
}
.ahu-logo {
    flex: none; width: 44px; height: 44px;
    display: flex; align-items: center; justify-content: center;
    /* ⭐ 2026-12-02（品牌更新）：**去掉蓝底方块**。
       改造前这里是 ``background: var(--ahu-blue)`` + 圆角 + 投影，用来给"白线 DNA
       螺旋"当衬底。现在换成了**自带明亮蓝→青→绿渐变的位图 Logo**：
         · 再套一层蓝底方块 = 图形上叠色块，渐变的青绿端会被吃掉；
         · 圆角 + 投影会把它裁成"应用图标"，任务书要求"不增加背景块、阴影、
           装饰线"，并要求主体不得被裁切。
       ⇒ 容器只负责**尺寸与居中**，视觉全部交给素材本身（透明底直接坐在侧栏暖白上，
         不留白框、不留描边）。 */
    background: transparent;
    border-radius: 0;
    box-shadow: none;
    position: relative;
}
/* Logo 位图：等比 contain，绝不拉伸/压扁/裁切（任务书 §二.3）。 */
.ahu-logo img {
    width: 100%; height: 100%; display: block;
    object-fit: contain;
    /* 位图缩到 34~44px 时浏览器默认插值会发虚，这里显式要求高质量降采样。 */
    image-rendering: auto;
}
.ahu-brand-text {
    display: flex; flex-direction: column; gap: 0.08rem;
    /* 允许收缩到可用宽度内，否则长产品名会把徽章/侧栏撑破 */
    min-width: 0;
}
.ahu-brand-name {
    font-size: var(--ahu-fs-h2); font-weight: 700; color: var(--ahu-ink);
    letter-spacing: -0.01em; line-height: 1.25;
    /* ⚠️ 任务书 §二.4：「AAU Research AI」必须**完整显示，不换行、不截断**。
       侧栏可用宽度是固定的，产品名一旦折成两行，品牌头的高度会跳变、副标题
       被挤下去。nowrap 把"折行"变成"不折行"，配合上面的 min-width:0 与
       max-width:100% 让它在极端窄屏下只**缩字号**风险 —— 实测侧栏最窄时
       （244px）该串在 16px 下约 130px，仍有余量，不会溢出。 */
    white-space: nowrap;
    max-width: 100%;
}
.ahu-brand-sub { font-size: var(--ahu-fs-small); color: var(--ahu-ink-3); }
.ahu-badge {
    display: inline-flex; align-items: center; gap: 0.32rem;
    font-size: var(--ahu-fs-small); color: var(--ahu-ink-2);
    /* ⚠️ 第 56 轮：徽章属**静态信息面**（不经用户选中）⇒ 走暖灰，不用品牌淡底；
       否则"品牌色只出现在 5 个点名位置"会被打破（徽章会跟着变蓝）。 */
    background: var(--ahu-surface-2); border: 1px solid var(--ahu-line);
    border-radius: 999px; padding: 0.12rem 0.55rem;
}
.ahu-badge-dot {
    width: 6px; height: 6px; border-radius: 50%; background: var(--ahu-ok);
    /* 光晕走 --ahu-ok-rgb（2026-11-26）：改造前此处**手工写死** rgba(36,168,154,.18)，
       即旧青绿 #24A89A 的十进制分量。那是个静默漂移点 —— 改 --ahu-ok 时
       圆点会变色而光晕不变，出现"圆心与光环不同色"却无人察觉。
       抽成 token 后两处同源（详见 :root 里 --ahu-ok-rgb 的注释）。 */
    box-shadow: 0 0 0 2px rgba(var(--ahu-ok-rgb), .18);
}
/* st.title 保留为可访问性/语义标题（app_test 断言依赖它存在），
   视觉上交给品牌头部，避免同屏出现两次产品名。 */
h1#ahu-title {
    position: absolute !important; width: 1px !important; height: 1px !important;
    padding: 0 !important; margin: -1px !important;
    overflow: hidden !important; clip: rect(0 0 0 0) !important;
    white-space: nowrap !important; border: 0 !important;
}


/* ===== 证据卡片：知识库依据 / 科研审查 / 轨迹统一容器 =====
   左侧一条 3px 科技蓝细边 = "这条有出处、可回原文核对"的视觉承诺；
   不改变任何既有类名与渲染顺序，仅在既有结构外加一层卡片壳。
   ⚠️ 阶段五刀二：AI 阅读面已是白底，证据卡若也用纯白会只剩一条边可辨 ——
   改用极浅蓝面（--ahu-surface-2），在"不套卡"的前提下仍能一眼分出
   "这是引文、不是正文学术"。 */
.ahu-evi {
    background: var(--ahu-surface-2);
    border: 1px solid var(--ahu-line);
    border-left: 3px solid var(--ahu-blue);
    border-radius: var(--ahu-radius);
    padding: 0.62rem 0.8rem;
    margin: 0.42rem 0;
    box-shadow: none;
}
.ahu-evi-head {
    display: flex; align-items: baseline; gap: 0.5rem; flex-wrap: wrap;
    font-size: var(--ahu-fs-body); color: var(--ahu-ink); font-weight: 620;
}
/* 引文串（文件名 · 第X页）：等宽 + 浅蓝底，强化"可定位"的观感 */
.ahu-cite {
    font-family: var(--ahu-mono);
    font-size: var(--ahu-fs-small); color: var(--ahu-ink-2);
    /* ⚠️ 引文串是**高频出现的静态标记**（每条依据一个）⇒ 必须保持暖灰；
       若染品牌淡底，整页会"到处是淡蓝小块"，与"一处点睛"冲突。 */
    background: var(--ahu-surface-2); border: 1px solid var(--ahu-line);
    border-radius: var(--ahu-radius-sm); padding: 0.02rem 0.4rem;
}
/* 通用等宽文本（V3 阶段六新增）：网址、路径、ID 等"照抄用"的机器文本。
   ⚠️ 改造前 `views/web_collect.py` 已经在用 ``class="ahu-mono"``，但 CSS 里
      **根本没有这个类** —— 该处文字一直按正文字体渲染（孤儿类名，无样式）。
      补上定义即修复：不需要改页面侧任何一行。 */
.ahu-mono { font-family: var(--ahu-mono); font-size: var(--ahu-fs-small); }
.ahu-evi-score {
    margin-left: auto; font-size: var(--ahu-fs-small); color: var(--ahu-ink-2);
    background: var(--ahu-surface-2); border: 1px solid var(--ahu-line-soft);
    border-radius: 999px; padding: 0.05rem 0.5rem; white-space: nowrap;
}
.ahu-evi-text {
    font-size: var(--ahu-fs-small); color: var(--ahu-ink-2); line-height: 1.65;
    margin-top: 0.28rem;
}
.ahu-evi-kw {
    font-size: var(--ahu-fs-small); color: var(--ahu-ink-3); margin-top: 0.22rem;
}
/* 轨迹卡：圆形序号 + 描述 + 状态标签 */
.ahu-step {
    display: flex; align-items: baseline; gap: 0.5rem; flex-wrap: wrap;
    padding: 0.34rem 0; border-bottom: 1px dashed var(--ahu-line-soft);
    font-size: var(--ahu-fs-body); color: var(--ahu-ink); line-height: 1.7;
}
.ahu-step:last-child { border-bottom: 0; }
.ahu-step-no {
    flex: none; width: 1.3rem; height: 1.3rem; border-radius: 50%;
    background: var(--ahu-surface-2); border: 1px solid var(--ahu-line);
    color: var(--ahu-ink-2); font-size: var(--ahu-fs-small); font-weight: 650;
    display: inline-flex; align-items: center; justify-content: center;
}
.ahu-step-tool {
    font-size: var(--ahu-fs-small); color: var(--ahu-ink-3);
    font-family: var(--ahu-mono);
}
/* ⭐ 2026-11-30 第 56 轮（任务书 §5.2）：「三步状态引导」的**当前步/已完成步**。
   ⚠️ 一个颜色值都没有新造：
      · 当前步 = 既有的 --ahu-blue-soft / --ahu-blue-strong（导航当前项同款）；
      · 已完成 = 既有的 --ahu-ok-soft / --ahu-ok-strong / --ahu-ok-line。
   只把复用色挂到"序号圆点"这一个既有构件上（`_collect_steps` 生成）。 */
.ahu-step.on { color: var(--ahu-ink); font-weight: 650; }
.ahu-step.on .ahu-step-no {
    background: var(--ahu-blue-soft); color: var(--ahu-blue-strong);
    border-color: var(--ahu-blue-soft-2);
}
.ahu-step.done .ahu-step-no {
    background: var(--ahu-ok-soft); color: var(--ahu-ok-strong);
    border-color: var(--ahu-ok-line);
}
/* ⭐ 2026-11-30 第 56 轮（任务书 §5.2）：资料详情里的**不可撤销**警示条。
   ⚠️ 三个色值 ``#FEF3F2 / #B42318 / #FECDCA`` **全部沿用**本文件既有的
      错误档（原用于 st.alert 错误左线 + .ahu-panel-tag.err）——
      本轮**新增颜色值 0 个**，只是把同一组语义色复用到新容器上。
   ⚠️ 为什么需要它：下架不可撤销，若与普通说明同为弱化小字，用户会当成
      "又一段说明"直接跳过。左侧色条是本项目既有的风险提示语言
      （与 st.error 的左线同族），不引入新色即可获得"这是警告"的读感。 */
.ahu-risk {
    display: block; margin: 0.4rem 0 0.5rem; padding: 0.5rem 0.7rem;
    background: #FEF3F2; color: #B42318;
    border: 1px solid #FECDCA; border-left: 3px solid #B42318;
    border-radius: 0 var(--ahu-radius-sm) var(--ahu-radius-sm) 0;
    font-size: var(--ahu-fs-small); line-height: 1.7;
}
/* 三档计数 / 可信度指标的统计小卡 */
.ahu-stats { display: flex; flex-wrap: wrap; gap: 0.5rem; margin: 0.5rem 0; }
.ahu-stat {
    flex: 1 1 6.5rem; min-width: 6.5rem;
    background: var(--ahu-surface-2); border: 1px solid var(--ahu-line);
    border-radius: var(--ahu-radius); padding: 0.5rem 0.7rem;
}
.ahu-stat-num {
    font-size: var(--ahu-fs-h2); font-weight: 700; color: var(--ahu-blue-strong);
    line-height: 1.2; font-variant-numeric: tabular-nums;
}
.ahu-stat-lbl { font-size: var(--ahu-fs-small); color: var(--ahu-ink-2); margin-top: 0.1rem; }

/* ===== 概览的「紧凑 chip 行」（2026-11-28 第 55 轮）=====
   ⚠️ 承接第 54 轮的「三列统计」（``.ahu-kpi*``，数值 20px / 字重 700）——
      本轮**撤掉**，理由是任务书 §2.1 的原文判据：
      「顶部统计卡片虽然有数字，但缺少清晰的主次和语义分组；
        '已入库文件、向量索引块、关键词索引块'应成为**简洁的状态摘要**，
        而不是**抢占页面视觉中心的大型后台指标**。」
      ⇒ 20px + 700 的三列大数字正是"大型后台指标"；改为**紧凑 chip 行**
        （数值与标签同处一个胶囊、字号回落），与历史页 ``_stat_overview()``
        **同一套类、同一个观感** —— 这才是任务书要的同构。
   ⚠️ 本类**复用** ``.ahu-stat-line`` / ``.ahu-stat-chip``（历史页现有），
      不新增自己的类名：两页共用一套选择器，才有可能"看着一样"。
      曾考虑新增 ``.ahu-kpi-row`` 的紧凑版，已否决 —— 同类异名会让两页
      在后续微调时**各自漂移**（那正是任务书 §二 抱怨的现状成因）。
   ⚠️ 大数字加千分位（`80,246`）由**页面侧格式化**完成，不放 CSS
      （CSS 无千分位能力；`font-variant-numeric: tabular-nums` 只对齐字宽）。 */

/* ===== 空状态面板（2026-11-28 第 54 轮 · 方案 §4.2）=====
   方案原文：「空状态改为**居中的轻量状态面板**：使用简洁图标、标题
   『本会话暂无记录』、说明『完成一次科研任务后，完整过程会自动保存在
   这里』，并提供『前往科研助手』入口。」
   并明确区分两种情形（方案 §4.2 表格）：
     · 「当前会话为空」→ 轻量空状态卡片 + 前往入口
     · 「没有任何历史数据」→ 说明记录会在任务完成后自动保存，
       避免让用户误以为**加载失败**
   ⚠️ 为什么原来是"未完成页面"：改前只有一行 ``st.info`` 顶在页面左上角，
      下面大片留白 —— 方案 §一 的观察结论正是"空白像未完成页面、
      缺少明确的空状态引导"。故本轮把"大片留白"改成"有中心、有下一步"。
   ⚠️ 居中用 ``max-width + margin:auto`` 而不是 ``text-align:center`` 包全部：
      图标与标题居中、说明文字左对齐更易读；整体块居中即可。
   ⚠️ 不动任何取数逻辑：本面板只在"确实没有任务"时出现（判据未变）。 */
.ahu-empty {
    max-width: 26rem; margin: 1.4rem auto 0.6rem auto;
    background: var(--ahu-surface); border: 1px solid var(--ahu-line);
    border-radius: var(--ahu-radius); padding: 1.4rem 1.5rem;
    box-shadow: var(--ahu-shadow); text-align: center;
}
/* 空状态图标（历史页 ▷ 时钟 / 知识库 ▤）：**淡品牌色**，用户第 5 项点名。
   ⭐ 第 56 轮「一处点睛色」第 ⑤ 项：原为 `color: var(--ahu-blue); opacity: .65`
      —— 主色原是近黑 ⇒ 渲染成**灰黑色图标**，空状态像"这里什么都没有"。
      现直接给淡品牌色 #7DD3FC（--ahu-blue-lite），是"有引导、等你开始"的语气。
   ⚠️ 去掉 opacity：改用**淡色本身**表达"轻"，而不是靠降低不透明度
      （半透明色在浅底上会与底色混合出脏灰，且不同显示器观感不一）。
   ⚠️ 该图标纯装饰（旁边有标题+说明文字），不承载信息 ⇒ 不适用 3:1 图形门槛；
      但若将来要让它承载信息，须换回 --ahu-blue（4.10）或 --ahu-blue-strong（5.93）。 */
.ahu-empty-ico {
    /* ⚠️ 必须走 token，不能裸写 rem：字号阶梯的守卫会检查"全文件无裸写
       font-size 魔数"（唯一豁免是 AI 头像里的 'AI' 字）。图标尺寸用
       ``var(--ahu-fs-h2)``（20px）—— 空状态图标是**唯一的视觉锚点**，
       比正文大但不超过区块标题，故取 h2 档；不新造第 7 个字号。 */
    font-size: var(--ahu-fs-h2); line-height: 1; color: var(--ahu-blue-lite);
    margin-bottom: .55rem;
}
.ahu-empty-t {
    font-size: var(--ahu-fs-h3); font-weight: 620; color: var(--ahu-ink);
    margin-bottom: .3rem;
}
.ahu-empty-d {
    font-size: var(--ahu-fs-small); color: var(--ahu-ink-2); line-height: 1.65;
}
/* 附在空状态下方的按钮由**原生列**居中（见 views/history.py 的注释：
   markdown 的 div 无法跨元素包裹原生按钮），故此处不留 .ahu-empty-act 死规则。
   ⚠️ 2026-11-28 实测补正（`geom_probe.py`）：窄屏（≤640px）下 Streamlit 会把
      ``st.columns([1,1.5,1])`` 三列**塌成单列**，中列宽度 = 整行宽度
      （640px 实测：三列 x/w 完全相同，皆 16/608），于是按钮变成通栏 608px、
      而卡片仍被限在 416px —— 两者左右不齐，视觉上像是"卡片没对齐"。
      对策：卡片在窄屏改为**占满内容宽**（与按钮同宽），桌面端维持 26rem。
      这是纯 CSS 修正，不改任何取数或按钮行为。 */
@media (max-width: 640px) {
    .ahu-empty { max-width: none; }
}

/* ===== 提示条（2026-11-28 第 54 轮 · 方案 §4.1「次级提示」）=====
   ⚠️ 这是一个**空标记 div**：它自己不带文字，只用来"标记下一个元素"。
      为什么不能直接给文字套 HTML：文字必须留在 ``st.caption`` 里，
      界面测试与屏幕阅读器都按 caption 集合取文本（见 views/knowledge.py 的
      实测记录）—— 写进 HTML 就读不到了。
   ⚠️ 为什么用 ``+ [data-testid="stCaptionContainer"]``：Streamlit 把
      markdown 与 caption 渲染成**同级兄弟块**，相邻选择器正好命中紧随其后的
      那一条 caption。**不跨元素包裹**、不改任何组件契约。
   ⚠️ 只作用于紧随其后的**一条** caption（不是整个容器），
      故不会把页面上其它说明文字一起染色。
   ⚠️ 用"左色条 + 浅底"而不是整块蓝：方案 §五「提示条仅用于需要用户注意的
      信息；普通解释改为辅助文字，避免整页蓝色提示块」。这里引导的是
      "另一个入口在哪"，属需要注意到的一类，故给边界但压到最轻。 */
.ahu-callout + [data-testid="stCaptionContainer"] {
    background: var(--ahu-surface-2);
    border-left: 3px solid var(--ahu-blue-line);
    border-radius: 0 var(--ahu-radius-sm) var(--ahu-radius-sm) 0;
    padding: 0.5rem 0.7rem;
    margin-top: 0.5rem;
}
.ahu-callout + [data-testid="stCaptionContainer"] p {
    color: var(--ahu-ink-2); line-height: 1.65;
}

/* 边界声明条：与"结论"区分开，避免被读成评分 */
.ahu-note {
    font-size: var(--ahu-fs-small); color: var(--ahu-ink-2); line-height: 1.65;
    background: var(--ahu-surface-2); border: 1px solid var(--ahu-line-soft);
    border-radius: var(--ahu-radius); padding: 0.5rem 0.7rem; margin: 0.35rem 0;
}
/* 知识库空手时的来源声明（2026-11-30）：在 .ahu-note 的中性底上只加一条
   **品牌蓝左条** —— 它是"说明来源"不是"报错"，所以不用 .ahu-risk 的红。 */
.ahu-kb-fallback {
    border-left: 3px solid var(--ahu-blue);
    color: var(--ahu-ink-2);
}
/* 统计图容器（F 块）：给内联 SVG 一个与卡片一致的边框与内边距。
   ⚠️ 宽度交给 SVG 自身的 width="100%"；这里**不写死像素**，
   窄屏（如右栏展开时）也随容器收缩，不产生横向溢出。 */
.ahu-chart {
    background: var(--ahu-surface); border: 1px solid var(--ahu-line-soft);
    border-radius: var(--ahu-radius); padding: 0.4rem 0.5rem;
    margin: 0.45rem 0;
}
.ahu-chart svg { display: block; width: 100%; height: auto; }

/* ===== 左导航：固定工作台宽度（任务书 §三.1：250–280px）=====
   ⚠️⚠️ 必须带 ``@media (min-width: 641px)`` 守卫（2026-11-25 §八 实测缺陷）：
   Streamlit 在**窄屏（≤640px）**会把侧栏切成**浮层**布局（侧栏
   ``position:relative`` + ``z-index:999991`` 悬在上层，主区块 ``x`` 归 0）。
   若在这里无条件下 ``width:260px !important``，侧栏就变成一条**常驻遮罩**：
   实测 640px 下侧栏占 0→240，而正文左边界也在 12.8 —— 重叠 **227px**、
   正文左端 4/4 个命中点全落在侧栏里（正文被盖住、"知识库"标题看不见）。
   更要命的是这种遮挡**不会**触发横向滚动条，所以"无横向滚动条"那类判据
   照样 PASS（假绿）。守卫之后：桌面端（≥641px）保持 260px 的设计宽度，
   窄屏交还给 Streamlit 的原生浮层行为（可用原生按钮开合）。
   ⭐ 2026-11-25 页面简化重构：248px → **260px**（落在任务书 §三.1 的 250–280
      区间中部）。本版任务书明确"左侧栏宽度参考 ChatGPT，建议 250–280px"，
      260px 比上一版的 248px 更贴近该区间中值，条目文字截断也更少。

   ⭐⭐ 2026-11-26《聊天界面重塑与模块切换性能优化》阶段 1（任务书 §3.2：
       "左导航**支持折叠/展开，折叠后主区平滑扩展，不出现布局跳动/横向滚动/遮挡**"）
       —— 修一个**实测存在**的折叠失效缺陷（这是本轮真机 A/B 定因，不是猜测）：

       现象：点侧栏折叠按钮后，侧栏被 ``translateX(-300px)`` 平移出屏，
             但**仍占 260px 布局宽度**，主区左边界停在 260 →
             屏上 0–260px 成了**死区**（侧栏看不见、主区又不用）。
       量化（1600×1000，``probe_collapse_ab2``）：折叠后
             ``侧栏 width=260`` / ``主区 x=260 w=1330`` / ``死区 gap=260px``。

       根因：Streamlit 的折叠机制是给 ``stSidebar`` 下 ``max-width:0``
             （实测折叠后 ``computed max-width: 0px``），靠它把宽度塌陷掉。
             而本段原来写的是 ``width:260px !important; min-width:260px !important``
             —— **CSS 里 min-width 与 max-width 冲突时 min 胜**，
             于是 ``min-width:260px`` 把框架的 ``max-width:0`` 彻底压住，
             宽度塌不动，只剩 transform 平移。

       取证（同页同操作，逐个变体，见 ``tests/_run/probe_collapse_ab2.py``）：
             V0 现状(260/260)          → 折叠后 主区 x=260 w=1330 死区 260px ❌
             V1 内联只去掉 min-width   → 折叠后 主区 x=1   w=1589 死区   1px ✅
             V2 用 :has(折叠按钮) 门控 → 折叠后 主区 x=260 w=1330 死区 260px ❌
             V3 连 width 也去掉        → 折叠后主区扩展 ✅ 但**展开态宽度也塌了**
                                          （x=1 w=1，侧栏展开时消失）❌
       故唯一正确解 = **保留 width、去掉 min-width**（V1）。
       ⚠️ 为什么 V2 门控不行：折叠后 ``stSidebarCollapseButton`` 确实被换成
          ``stExpandSidebarButton``，选择器本应不命中；但**同一帧内**框架先给
          ``max-width:0`` 再换按钮，``!important`` 的 min-width 已在计算中胜出，
          实测仍塌不动。⇒ 不要再用"门控"这条思路。
       ⚠️ 为什么不能连 width 一起去掉：``width:260px`` 是**展开态的设计宽度**
          （任务书 §三.1 的 250–280 区间），去掉后 Streamlit 会回落到内联的
          300px 之外**再被压到 1px**，展开态直接坏掉（V3 实测）。 */
@media (min-width: 641px) {
    [data-testid="stSidebar"] { width: 260px !important; }
}
[data-testid="stSidebar"] .block-container { padding-left: 0.9rem; padding-right: 0.9rem; }

/* ===== 侧栏（2026-11-26 最终一轮 UI 定稿）：菜单行统一规范 =====
   对齐参考图（ChatGPT 桌面端）：品牌 → 新建对话 → 功能导航 → 历史列表 → 底部状态。
   ⚠️ 本版的**核心变更**：侧栏不再出现任何"带边框按钮"或"实心蓝按钮"，
   所有可点项统一为**菜单行**（无边框、无底色，hover 极浅灰、选中极浅蓝）。
   理由：任务书 §三「不要把每个功能都做成卡片式按钮」「少量强调色」，
   而改造前"蓝底新建按钮 + 带边框导航项"让侧栏同时出现两种重控件，
   与"克制留白"直接冲突。 */

/* ---- 分组标签（"功能" / "历史对话"）：参考图的 section label ----
   比正文更小更浅，**不做大写变形**（中文无此语义，且变形会改变字形）。 */
.ahu-side-label {
    font-size: var(--ahu-fs-small); font-weight: 600; color: var(--ahu-ink-3);
    letter-spacing: 0.02em;
    margin: 1.1rem 0 0.35rem 0.55rem;
}
/* 时间分组标题（今天 / 昨天 / 最近 7 天 / 更早）：比 section label 更轻 */
.ahu-side-group {
    font-size: var(--ahu-fs-small); color: var(--ahu-ink-3);
    margin: 0.55rem 0 0.15rem 0.55rem;
}
.ahu-side-sub {
    font-size: var(--ahu-fs-small); color: var(--ahu-ink-3);
    margin: 0.5rem 0 0.15rem 0.55rem;
}
/* 当前会话条目：极浅蓝底 + 深蓝字，作为"正在看的这一条"的锚点（不是可点控件）。
   ⚠️ 去掉了改造前的 1px 蓝边框（`--ahu-blue-line`）：参考图里选中项**只有底色**，
   描边会让每一行都像一张小卡片，正是任务书 §三 要避免的"卡片化"。 */
.ahu-side-item {
    border-radius: var(--ahu-radius-sm); padding: 0.4rem 0.55rem; margin-bottom: 0.1rem;
    border: 1px solid transparent;
}
/* 侧栏「重命名」触发按钮（stPopover 的按钮本体，不在 .stButton 里）：
   ⭐ 2026-11-27 第 51 轮（任务书 §四）：由**全宽文字行**改为**一枚小图标**。
   任务书逐条要求与落点：
     · 「缩小重命名控件的视觉体积，降低字号、图标尺寸、上下间距和视觉权重，
       使其成为次级操作」→ 触发按钮改用 ``✎`` 单字符、字号 11px、
       22×22 的小方盒、无边框无底色；
     · 「重命名入口可放在条目右侧的更多操作菜单中，或在**悬停/选中时**显示」
       → 默认 ``opacity: 0.35``（几乎隐去），hover 该条目时才提到 1；
     · 「将重命名入口嵌入对应的会话条目内部，不再作为独立的大块内容或
       单独占据一整行的显眼控件」→ 调用方（``ui_nav._render_session_item``）
       已把它与标题放进同一条 ``st.columns`` 行。

   ⚠️ 定位方式：``st.popover(key=...)`` 会生成 ``st-key-nav_rename_pop_<sid>``
   类名（``probe_r51_risks.py`` P2 实测），故用 ``[class*="st-key-nav_rename_pop_"]``
   精确命中**所有**重命名触发按钮，不会误伤别的岛层。 */
.ahu-side-item.active { background: var(--ahu-blue-soft); }   /* 第 56 轮：品牌 8% 淡底 */
[data-testid="stSidebar"] [class*="st-key-nav_rename_pop_"] [data-testid="stPopoverButton"] {
    justify-content: center;
    background: transparent; border-color: transparent;
    color: var(--ahu-ink-3);
    font-size: 11px; font-weight: 400; line-height: 1;
    padding: 0; min-height: 1.35rem; height: 1.35rem;
    box-shadow: none;
    /* 次级操作：静止时几乎隐去（任务书 §四「成为次级操作」） */
    opacity: 0.35;
    transition: opacity .14s ease, color .14s ease;
}
[data-testid="stSidebar"] [class*="st-key-nav_rename_pop_"] [data-testid="stPopoverButton"]:hover {
    background: transparent; border-color: transparent;
    color: var(--ahu-blue-strong); opacity: 1;
}
[data-testid="stSidebar"] [class*="st-key-nav_rename_pop_"] [data-testid="stPopoverButton"] p {
    text-align: center; width: auto; margin: 0;
}
/* 悬停整条会话时才让重命名图标清晰可辨（"悬停时显示"那条的落点）。 */
[data-testid="stSidebar"] [class*="st-key-nav_sess_"]:hover
    ~ * [class*="st-key-nav_rename_pop_"] [data-testid="stPopoverButton"],
[data-testid="stSidebar"] .stColumn:hover [class*="st-key-nav_rename_pop_"]
    [data-testid="stPopoverButton"] {
    opacity: 1;
}
.ahu-side-item-t {
    display: block; font-size: var(--ahu-fs-body); color: var(--ahu-ink);
    font-weight: 600; overflow: hidden; text-overflow: ellipsis; white-space: nowrap;
}
.ahu-side-item.active .ahu-side-item-t { color: var(--ahu-blue-strong); }
.ahu-side-item-m { display: block; font-size: var(--ahu-fs-small); color: var(--ahu-ink-3); }

/* ---- 侧栏内全部可点项（导航项 / 新建对话 / 会话条目 / 任务条目）：统一菜单行 ----
   ⚠️ 判据是"在侧栏里的普通按钮"，而不是按 key 逐个点名——侧栏按钮种类多
   （nav_* / 各 popover 按钮 / 会话条目），逐个写选择器必然漏。
   ⚠️ **必须排除** ``stPopoverBody`` 内的按钮：那里是「重命名」弹层里的
   "保存"（``type="primary"``），属正经操作按钮，压成菜单行会让它失去
   可点性暗示（实测确认 Streamlit 给 popover 内容容器 testid 为
   ``stPopoverBody``）。 */
[data-testid="stSidebar"] .stButton > button {
    text-align: left; justify-content: flex-start;
    font-size: var(--ahu-fs-body); font-weight: 500;
    padding: 0.44rem 0.55rem;
    border-radius: var(--ahu-radius-sm);
    background: transparent; border-color: transparent;
    color: var(--ahu-ink-2);
    transition: background .14s ease, color .14s ease;
    /* 菜单行高度统一（含图标行）：参考图里每行约 34–36px */
    min-height: 2.15rem;
    gap: 0.6rem;               /* 图标与文字间距（原生 icon 在 label 前） */
}
/* ⚠️ 例外：**侧栏弹层内**的按钮（「重命名 → 保存」）恢复普通按钮外观 ——
   它是正经的操作按钮，不是导航行。用"在 stPopoverBody 内"作判据，
   比按 key 点名（``nav_rename_save_*``）稳：key 会随实现改，容器 testid 是
   Streamlit 的公开契约（已读前端产物核实 testid=`stPopoverBody`）。 */
[data-testid="stSidebar"] [data-testid="stPopoverBody"] .stButton > button {
    justify-content: center; font-weight: 650;
    /* ⚠️ 第 56 轮：底上是**白字**（"保存"）⇒ 走品牌深阶 --ahu-blue-strong（5.93 过 AA）；
       #0284C7 白字仅 4.10 不达文字门槛。与主按钮同一条分工。 */
    background: var(--ahu-blue-strong); border-color: var(--ahu-blue-strong);
    color: #ffffff;
    min-height: 0;
}
[data-testid="stSidebar"] [data-testid="stPopoverBody"] .stButton > button:hover {
    background: #075985; border-color: #075985;
    color: #ffffff;
}
/* 侧栏「重命名」触发按钮的**通用兜底**（stPopover 的按钮本体，不在 .stButton 里）：
   ⚠️ 2026-11-27 第 51 轮（任务书 §四）：上面那段
   ``[class*="st-key-nav_rename_pop_"]`` 是**目标规则**（小图标、几乎隐去）；
   这里这条**必须保留但退居兜底** —— 它是全侧栏 popover 的通用外观，
   将来若新增别的 popover（不属于重命名），仍能得到一致的基础样式。
   ⚠️ 它**不得**覆盖目标规则的尺寸：故只给"不会与目标冲突"的属性
   （透明底/无边/基础字号），刻意**不**写 padding 与 min-height ——
   那两项正是 §四 要压小的量（写在目标规则里）。
   ⚠️ 历史教训：本轮曾把目标规则插在文件较早处，而这条通用规则在**更后面**，
   同权重下后出现者胜 → 小图标被"还原"成全宽文字行，且肉眼难查
   （SS 权重相同，只有靠阅读顺序判断）。判据：**特异性更高者胜**
   （目标规则多一层属性选择器），故两者可共存；这里仍去掉尺寸以免歧义。 */
[data-testid="stSidebar"] [data-testid="stPopoverButton"] {
    background: transparent; border-color: transparent;
    color: var(--ahu-ink-3);
    font-size: var(--ahu-fs-small); font-weight: 500;
    box-shadow: none;
    transition: color .14s ease, background .14s ease;
}
[data-testid="stSidebar"] [data-testid="stPopoverButton"]:hover {
    background: transparent; border-color: transparent; color: var(--ahu-blue-strong);
}
[data-testid="stSidebar"] [data-testid="stPopoverButton"] p {
    text-align: left; width: 100%; margin: 0;
}
[data-testid="stSidebar"] .stButton > button:hover {
    background: var(--ahu-surface-2); border-color: transparent;
    color: var(--ahu-ink);
}
/* 图标：统一尺寸与颜色，随行文字深浅（Material Symbols 是字体图标，用 font-size 控尺寸）。
   ⚠️ 选中态图标必须**同步变蓝**，否则会出现"文字蓝、图标灰"的割裂。
   ⚠️ 尺寸走 ``--ahu-icon`` token（与首页快捷入口同一值）—— 不写裸数字。 */
[data-testid="stSidebar"] .stButton > button [data-testid="stIconMaterial"] {
    font-size: var(--ahu-icon); line-height: 1;
    color: currentColor;
    flex: none;
}
/* 标签文本容器：占满剩余宽度，让长标题能正确省略而不是撑破侧栏 */
[data-testid="stSidebar"] .stButton > button p {
    text-align: left; width: 100%; margin: 0;
    overflow: hidden; text-overflow: ellipsis; white-space: nowrap;
}
/* ---- 当前页选中态（primary）：**只有底色 + 品牌色文字/图标**，无边框无阴影 ----
   ⚠️ 与未选中态的唯一差别就是这两样。改造前还有 `border-color: blue-line`
   与 `font-weight:650`，导致选中行比其它行"厚"一圈；参考图的选中行与未选中行
   **几何完全一致**，只换底色与字色。
   ⭐ 第 56 轮「一处点睛色」第 ③ 项：底色**自动**变为品牌 8% 淡底
      （--ahu-blue-soft = #F0F9FF），文字与图标变为品牌色 —— 这正是用户要的
      「淡底 + 品牌色文字/图标」，且**未选中项一字未动**（保持既有暖灰文字）。
   ⚠️ 但文字色**不能**用 --ahu-blue（#0284C7，白底仅 4.10，未达文字 AA 4.5）：
      在淡底 #F0F9FF 上更是 3.84 ⇒ 选中项文字会比未选中项**更难读**，本末倒置。
      ⇒ 文字/图标一律用 --ahu-blue-strong（#0369A1，淡底 5.57），同色相深一档，
        肉眼与品牌色几乎无差，但可读性达标。 */
[data-testid="stSidebar"] .stButton > button[kind="primary"] {
    background: var(--ahu-blue-soft); border-color: transparent;
    color: var(--ahu-blue-strong); font-weight: 600; box-shadow: none;
}
[data-testid="stSidebar"] .stButton > button[kind="primary"]:hover {
    background: var(--ahu-blue-soft-2); border-color: transparent;
    color: var(--ahu-blue-strong);
}
[data-testid="stSidebar"] .stButton > button[kind="primary"] p {
    color: var(--ahu-blue-strong) !important;
}
/* ---- 侧栏底部（模型 + 版本）：细上加一线，弱灰度，不抢导航 ---- */
.ahu-side-footer {
    margin-top: 1rem; padding-top: 0.6rem;
    border-top: 1px solid var(--ahu-line-soft);
}
.ahu-side-footer-row {
    display: flex; justify-content: space-between; gap: 0.5rem;
    font-size: var(--ahu-fs-small); color: var(--ahu-ink-2); padding: 0.1rem 0.55rem;
}
.ahu-side-footer-k { color: var(--ahu-ink-3); flex: none; }
.ahu-side-footer-v {
    text-align: right; color: var(--ahu-ink-3);
    overflow: hidden; text-overflow: ellipsis; white-space: nowrap;
}
/* ---- 数据边界说明（公网演示实例的知情提示；本地开发不渲染）----
   ⭐ 2026-12-02 公网部署新增：只出现在隔离实例的侧栏最底部。
   样式取向是"**读得到、但不抢任何东西**"：最小字号、三级灰、正常换行
   （一句话必须完整读完，不能截断成省略号 —— 那等于没说）。
   刻意**不加**底色/边框/图标：它是说明文字，不是警告条，做成醒目的色块
   反而会跟侧栏导航按钮争夺注意力。 */
.ahu-side-notice {
    margin: 0.6rem 0 0.2rem 0; padding: 0 0.55rem;
    font-size: 11px; line-height: 1.55; color: var(--ahu-ink-3);
    white-space: normal; word-break: break-word;
}

/* ===== 信息面板（页面内信息卡：知识库概览 / 设置分组 / 旧右栏契约）=====
   ⚠️ 2026-11-25 页面重塑（任务书 §三）：右侧独立任务面板已**彻底移除**，
   但这一组类名**必须保留** —— 知识库页（`views/knowledge.py`）与系统设置页
   （`views/settings.py`）都在用 `.ahu-panel / -head / -row / -tag / -empty`，
   `ui_render.status_panel_html()` 亦作为旧契约保留（历史页等可直接调用）。
   故此处只把语义从"右侧常驻"改为"页面内信息卡"，类名与样式一字未改。 */
.ahu-panel {
    background: var(--ahu-surface); border: 1px solid var(--ahu-line);
    border-radius: var(--ahu-radius); padding: 0.7rem 0.8rem;
    box-shadow: var(--ahu-shadow); margin-bottom: 0.6rem;
}
.ahu-panel-head {
    display: flex; align-items: center; gap: 0.4rem;
    font-size: var(--ahu-fs-body); font-weight: 650; color: var(--ahu-ink);
    margin-bottom: 0.45rem;
}
.ahu-panel-head .ahu-panel-ico { font-size: var(--ahu-fs-h3); }
/* 状态标签（"可用 / 已就绪 / 运行中 / 已对齐"）：**语义绿**，用户第 4 项点名。
   ⭐ 第 56 轮「一处点睛色」第 ④ 项（用户原话：「这是最强的'活着'信号」）：
      原为**灰底灰字**，与"未配置"的弱化态几乎分不开；现改绿淡底 + 绿文字。
   ⚠️ 分工（同主色逻辑）：**底色走 --ahu-ok-soft（#F0FDF4）**，
      **文字走 --ahu-ok-strong（#15803D，白 5.02 / 绿淡底 4.79，过 AA）**。
      理由：定稿色 #16A34A 白底仅 3.30，作 12px 小字**不达 AA 4.5** ——
      而状态标签恰恰是"要一眼读到"的信息，故文字必须用深阶。
      ⚠️ 边框也随语义走绿系（#BBF7D0），否则"绿字配灰边"会显脏。
   ⚠️ `.idle`（未配置 / 偏暗态）**保持暖灰不变** —— 语义对立才看得出"活着"。 */
.ahu-panel-tag {
    margin-left: auto; font-size: var(--ahu-fs-small); padding: 0.05rem 0.42rem;
    border-radius: 999px; border: 1px solid var(--ahu-ok-line);
    background: var(--ahu-ok-soft); color: var(--ahu-ok-strong);
}
.ahu-panel-tag.idle {
    background: var(--ahu-surface-2); color: var(--ahu-ink-3);
    border-color: var(--ahu-line-soft);
}
/* 反向态（**执行失败**）：绿是"活着"，失败必须**不能**是绿的。
   ⚠️ 为什么必须加这一条：``.ahu-panel-tag`` 基类不只用于"可用/已对齐"，
   ``ui_render._panel_state()`` 还用它渲染**真实任务状态**（含「执行失败」/
   「已取消」/「执行中断」）—— 基类无条件变绿就会出现**绿色的「执行失败」**，
   属"与事实相反的展示"（本项目 #323 明令禁止的那类问题）。
   故按语义拆三档：**正向=绿 · 中性=idle 暖灰 · 失败=err 红**。
   ⚠️ 红沿用本文件既有的错误色 ``#B42318``（原用于 st.alert 错误左线，
      白底 6.57:1 过 AA）—— **不新造色**，只是复用到小胶囊上。
   ⚠️ 本轮"一处点睛色"仍成立：这是**语义必需**的红（失败信号），不是装饰色，
      且只在"任务执行失败"时出现，日常界面不可见。 */
.ahu-panel-tag.err {
    background: #FEF3F2; color: #B42318; border-color: #FECDCA;
}
.ahu-panel-row {
    display: flex; justify-content: space-between; gap: 0.5rem;
    font-size: var(--ahu-fs-small); color: var(--ahu-ink-2);
    padding: 0.16rem 0; line-height: 1.6;
}
.ahu-panel-row b { color: var(--ahu-ink); font-weight: 620; }
.ahu-panel-k { flex: none; color: var(--ahu-ink-3); }
.ahu-panel-v { text-align: right; word-break: break-word; }
/* 值缺失时的弱化态（V3 阶段六）。
   ⚠️ 改造前这里是页面内联 ``style="color:#8b9aad"`` —— 该色值**不在 token 表里**，
      是历史遗留的第三种灰，与 --ahu-ink-3(#94A3B8) 肉眼几乎分不清却各自为政。
      收进类名后：① 色值回到 token 体系；② 页面不必再拼 inline style。
      （状态标签的弱化态另有 ``.ahu-panel-tag.idle``，在下方定义，勿在此重复。） */
.ahu-panel-v.is-idle { color: var(--ahu-ink-3); }
.ahu-panel-empty {
    font-size: var(--ahu-fs-small); color: var(--ahu-ink-3); line-height: 1.65;
}

/* ===== 通道摘要卡内的「标签在上、值在下」行（2026-11-28 第 54 轮 · 方案 §4.3）=====
   方案原文：「状态、模型名、接口地址采用清晰的**标签和值**，不要把所有信息
   挤在**右侧边缘**。」
   ⚠️ 为什么不能用 .ahu-panel-row（space-between + 值右对齐）：
      ``LLM_BASE_URL`` 这类值很长，右对齐后**值紧贴卡片右边缘、标签在左边缘**，
      中间是一整段空白 —— 视线要在两点间来回跳，且三个值互不对齐。
      网络地址越长，这个问题越明显（正是方案审查截图里看到的那个现象）。
   ⚠️ 改为堆叠：标签 12px 弱化在上一行，值 14px 正常字重在下一行，
      三行值共用同一左边界 → 纵向可扫读，长值也有足够宽度**换行**而不是溢出。
   ⚠️ 与 .ahu-panel-row **并存**（不替换）：那套仍服务于知识库概览等
      "短值两列"场景（如"已对齐 / 空库"），短值右对齐才省空间。
      判据是**值的长短**，不是"哪个新就用哪个"。 */
.ahu-cfg-row { padding: 0.2rem 0 0.3rem 0; }
.ahu-cfg-row + .ahu-cfg-row { border-top: 1px dashed var(--ahu-line-soft); }
.ahu-cfg-k {
    font-size: var(--ahu-fs-small); color: var(--ahu-ink-3); line-height: 1.5;
}
.ahu-cfg-v {
    font-size: var(--ahu-fs-body); color: var(--ahu-ink); line-height: 1.55;
    word-break: break-all;          /* 长 URL / 长模型名不撑破卡片 */
}
.ahu-cfg-v.is-idle { color: var(--ahu-ink-3); }
/* 引用列表（文件名 + 页码）：保持"可定位"口径。
   ⚠️ 原为右侧面板专属；右栏移除后仅 `ui_render.status_panel_html()`（旧契约）
   使用，保留以不破坏历史页等既有调用点。 */
.ahu-panel-cite {
    font-size: var(--ahu-fs-small); color: var(--ahu-ink-2); line-height: 1.6;
    padding: 0.14rem 0; border-bottom: 1px dashed var(--ahu-line-soft);
}
.ahu-panel-cite:last-child { border-bottom: 0; }

/* ===== 附件面板（对话框输入框上方）=====
   与页面信息面板同一套 token，但**顶部圆角收紧、底部贴住输入框**，
   视觉上形成"附件挂在输入框上"的一体感，而不是另一张独立卡片。 */
.ahu-attach-panel {
    background: var(--ahu-surface-2);
    border: 1px solid var(--ahu-line);
    border-bottom: 0;
    border-radius: var(--ahu-radius) var(--ahu-radius) 0 0;
    padding: 0.55rem 0.7rem 0.5rem 0.7rem;
    margin-bottom: 0;
}
.ahu-attach-head {
    display: flex; align-items: center; gap: 0.4rem;
    font-size: var(--ahu-fs-small); font-weight: 650; color: var(--ahu-blue-strong);
    margin-bottom: 0.35rem;
}
.ahu-attach-tag {
    margin-left: auto; font-size: var(--ahu-fs-small); font-weight: 500;
    padding: 0.05rem 0.42rem; border-radius: 999px;
    border: 1px solid var(--ahu-blue-line); background: var(--ahu-surface);
    color: var(--ahu-blue-strong);
}
.ahu-attach-row {
    display: flex; align-items: center; gap: 0.45rem;
    font-size: var(--ahu-fs-small); color: var(--ahu-ink-2);
    padding: 0.2rem 0; line-height: 1.5;
}
.ahu-attach-row + .ahu-attach-row {
    border-top: 1px dashed var(--ahu-blue-line);
}
.ahu-attach-ico { flex: none; font-size: var(--ahu-fs-body); }
.ahu-attach-name {
    flex: 1 1 auto; min-width: 0; color: var(--ahu-ink); font-weight: 560;
    overflow: hidden; text-overflow: ellipsis; white-space: nowrap;
}
.ahu-attach-kind {
    flex: none; font-size: var(--ahu-fs-small); padding: 0.05rem 0.4rem;
    border-radius: 999px; background: var(--ahu-surface);
    border: 1px solid var(--ahu-blue-line); color: var(--ahu-blue-strong);
}
.ahu-attach-size { flex: none; color: var(--ahu-ink-3); font-size: var(--ahu-fs-small); }

/* ===== 页面标题与小节标题（各独立页面共用）=====
   ⭐ 2026-11-26 最终一轮 UI 定稿（任务书 §三「统一字号阶梯」+ §六 第 5 条
   "全站一致规范"）：三处此前**各自为政**的垂直节奏在此收敛为一条规则：
     · 页面标题 `.ahu-page-title`：h1 档（24px），上 0.1rem / 下 0.35rem；
     · 标题下的一句说明：正文档 small → body 色 ink-3，与标题间距 0.35rem；
     · 小节标题 `.ahu-sec`：h3 档（16px），**上间距统一 1.6rem**。
   ⚠️ 为什么要"统一上间距"：改造前知识库页有 8 个 `.ahu-sec`、系统设置页 4 个、
   历史页 2 个，而每个区块前面又各插 `st.divider()`，于是页面被切成
   "线 + 大标题 + 线 + 大标题"的碎片。参考图的分区**只靠留白**，不靠横线。 */
.ahu-page-title {
    font-size: var(--ahu-fs-h1); font-weight: 700; color: var(--ahu-ink);
    letter-spacing: -0.012em; margin: 0.1rem 0 0.4rem 0; line-height: 1.35;
}
/* 小节标题：用于页面内部的功能分区 */
.ahu-sec {
    font-size: var(--ahu-fs-h3); font-weight: 650; color: var(--ahu-ink);
    margin: 1.6rem 0 0.45rem 0; letter-spacing: -0.005em;
}
/* 首个分区不叠加额外上间距（避免标题区与第一个分区之间空出一大块） */
.ahu-page-title + div .ahu-sec:first-child,
[data-testid="stMainBlockContainer"] > div:first-child .ahu-sec:first-child {
    margin-top: 0.6rem;
}
.ahu-nav-gap { height: 0.35rem; }

/* ===== 科研助手首页：欢迎区（欢迎语 → 快捷入口 → 状态行）=====
   ⭐ 2026-11-26 最终一轮 UI 定稿（任务书 §三）：对齐参考图（ChatGPT 桌面端）
   后，首屏结构收敛为**三段递进**：
      ① 唯一一句欢迎语（视觉中心，居中）
      ② 六个科研快捷入口（**无边框菜单行**，三列网格）
      ③ 一行极弱的状态行（当前模型 / 知识库）
   ⚠️ 与上一版的差异（三处，均为"减噪声"）：
      · 欢迎语副标题由两段拼接收成一句（删去"—— 选一个方向开始…"附加句）；
      · 快捷入口由**带边框按钮**改为**无边框菜单行**（判据见页面侧注释）；
      · 状态行由"紧贴标题下方"下移到首屏末尾，并在下方规则里再弱化一档。
   ⚠️ 大标题字号保持 ``--ahu-fs-display``（30px）：任务书 §三 要求"统一字号
      阶梯、禁止标题过度醒目"，30px 已是全站最大档，**不再上调**。
   ⚠️ 约束可读宽度：宽屏下正文一行太长会伤阅读；但**整页仍铺满**，
   只是文字块自身有限宽，不产生"内容居中、两侧大片空白"的观感。 */
.ahu-hero {
    max-width: 780px; margin: 0.6rem auto 1.6rem auto; text-align: center;
}
.ahu-hero-title {
    font-size: var(--ahu-fs-display); font-weight: 700; color: var(--ahu-ink);
    letter-spacing: -0.018em; line-height: 1.3;
}
.ahu-hero-accent { color: var(--ahu-blue-strong); }
.ahu-hero-sub {
    font-size: var(--ahu-fs-body); color: var(--ahu-ink-2); line-height: 1.75;
    margin-top: 0.55rem;
}
/* 首页居中容器里的辅助类：让小节标题/说明也居中（仅首页用）。 */
.ahu-center { text-align: center; }

/* ---- 首页科研快捷入口：无边框菜单行（三列网格，由页面侧 st.columns 提供）----
   ⚠️ 用 ``.ahu-sec`` 的**兄弟容器**定位会不稳（Streamlit 每个元素包一层
   ``stElementContainer``），故这里按"在主区内、且不在侧栏/底部区"限定，
   再用 key 前缀 ``st-key-intro_`` 精确命中——Streamlit 会为带 key 的控件
   生成 ``.st-key-<key>`` 类（已读前端产物核实），这是**公开**契约，
   比猜层级稳（铁律：同源教训——凡"我记得"的 DOM 必须核实）。 */
[data-testid="stMain"] [class*="st-key-intro_"] .stButton > button,
[data-testid="stMainBlockContainer"] [class*="st-key-intro_"] .stButton > button {
    justify-content: flex-start;
    min-height: 2.6rem;
    padding: 0.5rem 0.8rem;
    font-size: var(--ahu-fs-body); font-weight: 500;
    background: transparent; border-color: transparent;
    color: var(--ahu-ink-2);
    border-radius: var(--ahu-radius);
    transition: background .14s ease, color .14s ease;
}
[data-testid="stMain"] [class*="st-key-intro_"] .stButton > button:hover,
[data-testid="stMainBlockContainer"] [class*="st-key-intro_"] .stButton > button:hover {
    background: var(--ahu-surface-2); border-color: transparent;
    color: var(--ahu-ink);
}
/* 入口图标：与侧栏同一套 Material Symbols、同一 ``--ahu-icon`` 尺寸 */
[data-testid="stMainBlockContainer"] [class*="st-key-intro_"]
    [data-testid="stIconMaterial"] {
    font-size: var(--ahu-icon); line-height: 1; color: currentColor; flex: none;
}
/* 入口文案：允许在窄列里省略，不撑破网格 */
[data-testid="stMainBlockContainer"] [class*="st-key-intro_"] .stButton > button p {
    text-align: left; width: 100%; margin: 0;
    overflow: hidden; text-overflow: ellipsis; white-space: nowrap;
}

/* ===== 历史记录：任务列表（radio 列表项的排版）===== */
[data-testid="stSidebar"] [data-testid="stRadio"], .ahu-task-list { font-size: var(--ahu-fs-body); }

/* ===== 历史页：小型数据概览（计划书 §五"统计信息简化为小型数据概览"）=====
   ⭐ 2026-11-25 UI 重构：替代原三张 st.metric 大卡。一行紧凑 chip，
   信息不减（会话 / 任务 / 执行轨迹），但不抢页面主体空间。 */
.ahu-stat-line {
    display: flex; flex-wrap: wrap; gap: 0.5rem; margin: 0.2rem 0 0.1rem 0;
}
.ahu-stat-chip {
    display: inline-flex; align-items: baseline; gap: 0.35rem;
    background: var(--ahu-surface-2); border: 1px solid var(--ahu-line);
    border-radius: 999px; padding: 0.2rem 0.7rem;
}
.ahu-stat-chip-n {
    font-size: var(--ahu-fs-h3); font-weight: 700; color: var(--ahu-blue-strong);
    font-variant-numeric: tabular-nums;
}
.ahu-stat-chip-l { font-size: var(--ahu-fs-small); color: var(--ahu-ink-2); }

/* ⚠️ 2026-11-25 页面重塑（任务书 §三）：此处原有「右栏折叠态」一整块 CSS
   （`.ahu-panel-compact` / `.ahu-panel-compact-q` / `.ahu-panel-compact-l` /
   `.ahu-panel-toggle`，以及服务它们的 `@media (max-width: 1280px)`）——
   随右侧任务面板整体移除而**删除**，不留死规则。
   任务书 §三 明确"不得仅隐藏面板内容而继续保留空白列"，故这是**真删**：
   对应渲染函数 `_render_side_panel()` 与 `st.columns([3.4, 1])` 已一并移除。
   （`ui_render.status_panel_compact_html()` 作为旧契约仍保留，但已无人调用；
    见 `views/assistant.py` 的 import 注释。） */

/* 窄屏（≤1200px）：收紧主区左右留白，让阅读宽度不被挤成"一根柱"。
   ⚠️ 档位按《UI 美化方案》§三「响应式断点 1200/900/640」重排（原为 1100/640 两档）。
      方案只给了两档取值（桌面 28–36px、窄屏 16–20px），中间档无明文，
      取 **24px**（1.5rem）作为 1200–901px 的过渡档 —— 比桌面档小、比窄屏档大，
      单调递减且落在两档之间，不引入第四个直觉之外的数。
   ⚠️ 三档值必须与上方 `stBottomBlockContainer` 段**逐档同值**（否则输入框与消息行错轴）。
   ⚠️ 侧栏宽度只在 ≥641px 强设（≤640px 交给 Streamlit 原生浮层，
   否则会变成常驻遮罩盖住正文 —— 见本文件侧栏宽度那段注释的实测数据）。 */
@media (max-width: 1200px) {
    .block-container { padding-left: 1.5rem; padding-right: 1.5rem; }
}
@media (max-width: 900px) {
    .block-container { padding-left: 1.2rem; padding-right: 1.2rem; }
}

/* ===== 窄屏 / 手机端可浏览（不追求完整交互，保证不溢出、不错位）===== */
@media (max-width: 640px) {
    .block-container { padding-top: 1.2rem; padding-left: 1rem; padding-right: 1rem; }
    .ahu-brand { gap: 0.6rem; flex-wrap: wrap; }
    .ahu-brand-name { font-size: var(--ahu-fs-h3); }
    .ahu-brand-sub { font-size: var(--ahu-fs-small); }
    .ahu-badge { margin-left: 0 !important; }
    .ahu-stats { gap: 0.4rem; }
    .ahu-stat { flex: 1 1 calc(50% - 0.4rem); min-width: 0; }
    [data-testid="stChatMessage"] { margin-bottom: 0.3rem; }
    /* 窄屏下气泡/阅读面占满可用宽度，不再限宽（限宽会让长句折成"一根柱"） */
    [data-testid="stChatMessage"]:has([data-testid="stChatMessageAvatarUser"])
        [data-testid="stChatMessageContent"],
    [data-testid="stChatMessage"]:not(:has([data-testid="stChatMessageAvatarUser"]))
        [data-testid="stChatMessageContent"] { max-width: 100%; }
    /* 证据卡头部的得分徽章在窄屏改为换行，避免与长文件名挤在一起 */
    .ahu-evi-score { margin-left: 0; }
    .ahu-cite { word-break: break-all; }
}

/* ===== 技能（Skill）紧凑卡：状态胶囊 + 查看/管理（2026-12-01）=====
   ⚠️ 作用域**全部挂在 `.st-key-*` 上**（Streamlit 会给带 key 的控件/容器生成
      `st-key-<key>` 类名）—— 技能卡、胶囊、"查看/管理"按钮的 key 都带
      ``skill_`` 前缀，所以这些规则不会碰到其它页面的同名元素，
      也不会把整页按钮改成胶囊（作用域限定，不是全局改样式）。 */
[class*="st-key-skill_card_"] {
    background: var(--ahu-surface);
    border: 1px solid var(--ahu-line);
    border-radius: var(--ahu-radius);
    box-shadow: var(--ahu-shadow);
    padding: 0.3rem 0.6rem 0.32rem;
    margin-bottom: 0.24rem;
}
/* 停用态：整卡弱化（胶囊一并变浅，但**仍可点** —— 它就是开关） */
[class*="st-key-skill_card_"][class*="_idle"] { opacity: 0.6; }
/* 卡片内部的列间距收紧：默认 gap 会让两行卡片撑成三行高 */
[class*="st-key-skill_card_"] [data-testid="stHorizontalBlock"] { gap: 0.5rem; }
[class*="st-key-skills_list"] [data-testid="stVerticalBlock"] { gap: 0.14rem; }

.ahu-skill-line {
    display: flex; flex-wrap: wrap; align-items: baseline; gap: 0.4rem;
    font-size: var(--ahu-fs-body); color: var(--ahu-ink);
    line-height: 1.45; word-break: break-word;
}
.ahu-skill-ico { font-size: var(--ahu-fs-small); color: var(--ahu-blue-strong); }
.ahu-skill-name { font-weight: 650; }
.ahu-skill-desc { color: var(--ahu-ink-2); }
.ahu-skill-meta {
    font-size: var(--ahu-fs-small); color: var(--ahu-ink-3);
    line-height: 1.4; margin-top: 0.05rem; word-break: break-word;
}

/* 状态胶囊：外观沿用既有 `.ahu-panel-tag`（绿底绿字胶囊），只是这回是个按钮 */
[class*="st-key-skill_pill_"] { display: flex; justify-content: flex-end; }
[class*="st-key-skill_pill_"] button {
    min-height: 0; padding: 0.05rem 0.46rem; border-radius: 999px;
    font-size: var(--ahu-fs-small); font-weight: 400; line-height: 1.7;
    border: 1px solid var(--ahu-ok-line);
    background: var(--ahu-ok-soft); color: var(--ahu-ok-strong);
}
[class*="st-key-skill_pill_"] button:hover,
[class*="st-key-skill_pill_"] button:focus:not(:active) {
    border-color: var(--ahu-ok-strong);
    background: var(--ahu-ok-soft); color: var(--ahu-ok-strong);
}
/* 已停用 / 已拒载：灰胶囊（与绿胶囊同形，只换色阶） */
[class*="st-key-skill_pill_off_"] button,
[class*="st-key-skill_pill_refused_"] button {
    border-color: var(--ahu-line);
    background: var(--ahu-surface-2); color: var(--ahu-ink-3);
}
[class*="st-key-skill_pill_off_"] button:hover,
[class*="st-key-skill_pill_refused_"] button:hover {
    border-color: var(--ahu-ink-3);
    background: var(--ahu-surface-2); color: var(--ahu-ink-2);
}
[class*="st-key-skill_pill_refused_"] button { cursor: not-allowed; }

/* 「查看 / 管理」：在卡片里**水平居中**，尺寸收到与胶囊同高 */
[class*="st-key-skill_open_"] { display: flex; justify-content: center; }
[class*="st-key-skill_open_"] button {
    min-height: 0; padding: 0.05rem 0.6rem; border-radius: 999px;
    font-size: var(--ahu-fs-small); line-height: 1.7;
    border: 1px solid var(--ahu-line); background: var(--ahu-surface-2);
    color: var(--ahu-ink-2);
}
[class*="st-key-skill_open_"] button:hover,
[class*="st-key-skill_open_"] button:focus:not(:active) {
    border-color: var(--ahu-blue-strong); color: var(--ahu-blue-strong);
    background: var(--ahu-blue-soft);
}
</style>
"""


def inject_css() -> None:
    """注入整站样式。每个页面的渲染入口调用一次。

    ⚠️ :data:`AHU_CSS` 自身已含 ``<style>`` 与 ``</style>`` 标签（原实现就是
    整段注入的），此处**不再重复包裹**——否则会得到 ``<style><style>…``，
    浏览器会把内层当文本内容，样式整体失效。
    """
    st.markdown(AHU_CSS, unsafe_allow_html=True)


def render_semantic_title() -> None:
    """渲染语义标题（视觉上隐藏）。

    为什么保留：屏幕阅读器与"页面标题已渲染"这条既有断言都依赖它存在；
    视觉产品名交给 :func:`render_brand_header`，两者不会重复出现。

    ⚠️ 必须显式传 ``anchor="ahu-title"``：``st.title`` 的 anchor 默认由正文
    自动生成 slug（"AAU Research AI" → ``aau-research-ai``），而隐藏规则
    是按 ``h1#ahu-title`` 写的 —— 不显式指定就对不上号，语义标题会**真的显示
    出来**，首屏于是出现两次产品名（实测截图确认）。
    ⚠️ 顺带说明：正因为 anchor 是写死的 ``ahu-title``，换产品名（→ ``config.APP_NAME_EN``）
       不会改变隐藏规则要匹配的 id，视觉层无需跟着改。
    """
    st.title(config.APP_NAME_EN, anchor="ahu-title")


def render_brand_header(*, compact: bool = False) -> None:
    """产品头部：徽标 + 产品名 + 副标题（+ 当前模型徽章）。

    ``compact=True`` 供侧栏导航使用（尺寸更小），默认尺寸供主区使用。

    ⚠️ 2026-11-26 最终一轮 UI 定稿：**当前唯一调用点是侧栏**（``ui_nav`` 传
    ``compact=True``）。主区原先也调这个函数，导致同一屏出现两次产品名
    （侧栏 + 主区），与参考图（产品名只在侧栏）冲突，已移除该调用
    —— 见 ``views/assistant._render_home`` 的注释。

    ⚠️ 因此 ``compact=False`` 这条分支**当前无人调用**。仍然保留，因为：
      ① 它是本函数的**完整形态**（副标题用 ``BRAND_SUB`` 长文案 + 模型徽章），
         不是"废弃代码"，而是"另一种尺寸"；
      ② 删掉会让 ``compact`` 参数的语义退化成"唯一形态 + 一个假开关"。
    如需清理，应在确认永久不需要大尺寸品牌头时连同参数一起删，而不是留半套。

    ⚠️ 2026-12-02（品牌更新）：徽标由**代码画的 DNA 双螺旋 SVG** 换成用户提供的
    **无文字版蓝绿渐变 Logo**（``BRAND_LOGO_PATH``，内联 data URI）。产品名与副标题
    的文案来源**一个都没换**：名称仍取 ``config.APP_NAME_EN``（= "AAU Research AI"），
    副标题仍是"科研工作台"，字号走既有 token —— 这是本次唯一的视觉改动面。
    """
    logo_uri = brand_logo_data_uri()
    # ⚠️ 34px → 40px（2026-12-02 实测）：位图 Logo 是**横向**的（150x96，比例 1.56），
    #    塞进 34x34 的方框后 ``object-fit: contain`` 只剩 34x22 的实高，视觉上比原来的
    #    34x34 蓝方块明显"轻"一档。放宽到 40px 后实高约 40x26，与 16px 粗体产品名
    #    的重量相当，同时**不改变行高**（这一行的高度由两行文字决定，约 40px）。
    logo_img = (
        f'<img src="{logo_uri}" alt="{config.APP_NAME_EN} 标识" '
        'width="40" height="40" decoding="async">'
    ) if logo_uri else ""
    if compact:
        st.markdown(
            '<div class="ahu-brand" style="padding:0.1rem 0 0.5rem 0;">'
            '<div class="ahu-logo" style="width:40px;height:40px;">'
            f'{logo_img}</div>'
            '<div class="ahu-brand-text">'
            f'<span class="ahu-brand-name" style="font-size:var(--ahu-fs-h3);">{config.APP_NAME_EN}</span>'
            '<span class="ahu-brand-sub" style="font-size:var(--ahu-fs-small);">科研工作台</span>'
            '</div></div>',
            unsafe_allow_html=True,
        )
        return
    # ⚠️ ``active_model`` 按需导入，且**只放在这一条分支里**（2026-11-27 实测）：
    #    当前唯一调用点是侧栏 ``compact=True``，它在上方已 ``return``，
    #    走不到这里。若把导入提到函数开头，就等于"每次渲染侧栏都导入 openai"
    #    —— 那 1.9 s 一点没省。放在真正需要模型名的这条分支，才达到目的。
    from app.llm import active_model
    st.markdown(
        '<div class="ahu-brand">'
        f'<div class="ahu-logo" style="width:44px;height:44px;">{logo_img}</div>'
        '<div class="ahu-brand-text">'
        f'<span class="ahu-brand-name">{config.APP_NAME_EN}</span>'
        f'<span class="ahu-brand-sub">{BRAND_SUB}</span>'
        '</div>'
        '<span class="ahu-badge" style="margin-left:auto;">'
        f'<span class="ahu-badge-dot"></span>{active_model()}</span>'
        '</div>',
        unsafe_allow_html=True,
    )
