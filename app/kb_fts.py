"""关键词检索：SQLite FTS5(trigram) 全文索引 + LIKE 短词兜底。

为什么需要它
------------
向量检索（``app/kb.py``）擅长语义相似，但对**专有名词、缩写、编号**
并不敏感：查询里的「刚果红」「16S rRNA」「pH 7.0」这类词，向量空间里
未必能把含该词的段落排到最前。关键词检索正好补这一块——
它只认字面命中，因此可解释、可复核，与向量检索互补。

三条硬约束（来自实测，不是推测）
--------------------------------
1. **默认分词器对中文完全无效**。实测本机 SQLite 的 unicode61 分词器
   对「秸秆」「产量」等中文查询一律 0 命中——中文没有空格，默认按空格
   切词等于不切。故必须用 ``tokenize='trigram'``（三字符滑窗）。
2. **trigram 对 2 个字符的查询必然失败**。trigram 的最小索引单元是
   3 个字符，「秸秆」「氮肥」这类 2 字中文词无法构成一个 trigram，
   实测 MATCH 恒为 0 命中。**这不是 bug，是 trigram 的定义决定的**，
   所以短词必须走 LIKE 兜底，不能只依赖 FTS5。
3. **trigram 匹配的是连续子串**。实测文档含「秸秆降解菌筛选」时，
   查「壤中筛选」能命中（连续），查「解菌筛」不能（跨字）。这与
   ``LIKE '%词%'`` 的语义一致，因此在同一套排序里可以统一处理。

中文短词如何兜底
----------------
按关键词长度分两条路：

- **长词（≥3 字符）** → FTS5 MATCH，用双引号包裹成短语，多个词用 OR 连接；
- **短词（1–2 字符）** → 转义后的 ``LIKE '%词%' ESCAPE '\'``。
  转义必须做：否则用户输入的 ``%`` 会变成通配符、``_`` 会变成单字符
  通配符，查询语义被悄悄改写。

另外还有一层保险：若长词走 MATCH 后**一条都没命中**，则改为对全部
关键词走 LIKE。这样即便遇到 trigram 的边界情况（如极短文档、含标点
打断的连续串），也不会静默返回空结果。

安全处理
--------
- 所有 SQL 一律参数化（``?`` 占位），**不拼接任何用户输入**；
- FTS5 短语内的双引号按 FTS5 规范翻倍转义（``"`` → ``""``）；
- LIKE 模式的 ``\`` ``%`` ``_`` 三个字符转义后再交给 ``ESCAPE '\'``；
- ``ESCAPE`` 子句里的反斜杠是代码常量，不是用户输入。

与向量索引的关系
----------------
关键词索引**不替代**向量索引，两者各自独立：

- 向量索引：``vectors.npy`` + ``meta.json``（``app/kb.py`` 维护）
- 关键词索引：``kb_fts.db``（本模块维护）

两者以 ``doc_id`` 为关联键，逐块对应（``chunk_id = doc_id#chunk_index``）。
本模块**不读写** ``history.db``（对话历史），也不参与任何向量运算。

依赖：仅标准库（sqlite3/json/re/pathlib），零新增第三方包。
"""
from __future__ import annotations

import re
import sqlite3
from contextlib import contextmanager
from functools import lru_cache
from pathlib import Path
from typing import Any, Iterable, Iterator

import config

#: 关键词索引文件名（与向量索引同目录，但独立成库）
FTS_FILENAME = "kb_fts.db"

#: FTS5 虚拟表名
TABLE = "kb_fts"

#: 分词器：trigram 是中文检索唯一可用选项（见模块文档第 1 条）
TOKENIZER = "trigram"

#: trigram 的最小字符数。低于此长度的关键词无法走 MATCH，必须 LIKE 兜底。
MIN_TRIGRAM_CHARS = 3

#: 默认返回条数 / 上限（避免一次捞回全库）
DEFAULT_LIMIT = 20
MAX_LIMIT = 100

#: 单次查询最多拆出的关键词个数（防止超长输入构造巨大 OR 表达式）
MAX_TERMS = 8

#: LIKE 的转义字符（同时用于 LIKE 模式转义与 ESCAPE 子句）
LIKE_ESCAPE = "\\"

# ------------------------------------------------------------- 英文词界（R1）
#: 背景（2026-11-20 第 17 轮量化，第 18 轮修复）：
#: 原先命中判定用**裸子串包含**（``low.count(needle)`` / ``LIKE '%词%'``），
#: 短词会被任何"含它"的无关词命中。实测正式库 3606 块：
#:   · ``sem``（扫描电镜）子串 46 次，**独立词 0 次**，全来自
#:     ``semester`` 22 / ``semiprofessional`` 4 / ``advertisement`` 2 …；
#:   · ``ratio`` 子串 187 块，其中 123 块来自 ``incineration`` / ``duration`` /
#:     ``preparation`` 等词尾，**与"配比"无关**；
#:   · ``mix`` 子串 61 块，17 块其实是 ``admixture``（外加剂，不是"混合料"）。
#: 这类"字面命中≠语义正确"直接违反"检索必须可向用户交代"。
#:
#: 口径（与 ``app/literature_review.py`` 的 :func:`_present` 同源，**复用同一套
#: 边界常量与判定思路，避免两处各写一套而慢慢走偏**）：
#:   · **长词（> 4 字母）**：只加**左词界** + 允许 ``s/es`` 复数后缀，右侧不限。
#:     只加左界是刻意的——右界会误杀合法派生（``method→methodology``、
#:     ``result→resulting``），而**漏检比误报更隐蔽**。
#:   · **短词（≤ 4 个纯字母）**：**双向词界**。``sem`` / ``xrd`` 这类缩写本就
#:     独立成词，双向不会漏检；而左界拦不住位于词首的误命中
#:     （``sem`` 在 ``semester`` 左侧无字母）。
#:     但短词**要允许常见派生后缀**——否则 ``mix`` 会丢掉 ``mixtures``(17)、
#:     ``mixture``(16) 共 33 次**真实**命中（这些正是"混合料"本身）。
#:   · **中文 / 含符号词**（``秸秆``、``16S_rRNA``、``C++``、``100%``）：无词界
#:     概念，一律保持**原样子串**，行为与修复前完全一致。
_WORD_LEFT = r"(?<![a-z])"
_WORD_RIGHT = r"(?![a-z])"
#: 长词允许的后缀（保住 method→methods、ratio→ratios）
_WORD_PLURAL = ("", "s", "es")
#: 短词允许的后缀。比长词多出**比较级/派生**后缀，原因有二：
#:   1. 短词若只认原形+复数，会误杀合法派生——实测 ``mix`` 会丢掉
#:      ``mixture``(16)/``mixtures``(17) 共 33 次真实命中（这些正是"混合料"）；
#:   2. 形容词类短词（``high``/``low``）的比较级是高频真实用法，实测
#:      ``high`` 在窄后缀下从 329 块掉到 162（丢 ``higher`` 152 / ``highest`` 37 /
#:      ``highly`` 9），而加宽后仍有 304——**漏检比误报更隐蔽**，不能为压噪声
#:      把整类派生词一起砍掉。
#: 双向词界保证了"这些后缀只作用于该词本身"，不会因此命中别的词的尾部。
#:
#: 2026-11-21 第 19 轮**逐后缀收益量化**后的精简（依据见下）：
#:   在正式库 3606 块上，对每个后缀统计"3–4 字母真词干（该词干独立出现
#:   ≥10 块）+ 该后缀"的全部命中块数（=真收益），与"碎片词干"命中块数：
#:     · 删 ``tion``  ：真收益 2 块（``men``+``tion``→``mention``，语义无关），
#:       碎片 150 块（``addi``→``addition``65 / ``sec``→``section``47 /
#:       ``elec``→``election``23）——**英语构词上 ≤4 字母词干本就不可能派生
#:       ``-tion``**（``action`` = ``act``+``ion``，不是 ``act``+``tion``）。
#:     · 删 ``tions`` ：真收益 0 块，碎片 17 块。
#:     · 删 ``ible``  ：真收益 0 块，碎片 0 块（本语料完全无命中）。
#:     · 删 ``ives``  ：真收益 0 块，碎片 6 块。
#:   其余 20 项均有真词干收益，全部保留（``er`` 虽碎片较多但真收益 446 块，
#:   ``high``→``higher``(129)、``low``→``lower``(119) 是必须保住的高频派生）。
_SHORT_SUFFIXES = ("", "s", "es", "d", "ed", "ing", "ings", "er", "ers", "est",
                   "ly", "ture", "tures", "al", "ally",
                   "ness", "ment", "ments", "able", "ive")
#: 触发"双向词界"的短词长度上限（与 literature_review._SHORT_WORD_MAX 一致）
_SHORT_WORD_MAX = 4

#: 后缀表的**词干长度下限**（第 19 轮量化校准新增护栏）。
#:
#: 原实现让后缀表对**所有** ≤4 字母词干无条件生效，这在 ≤2 字母词干上
#: 会产生大量"拼出别的词"的误召回。实测正式库（3606 块）逐条列举：
#:   ``an``+``d``→``and``(2737 块) · ``i``+``s``→``is``(2445) ·
#:   ``a``+``s``→``as``(800) · ``t``+``able``→``table``(702) ·
#:   ``t``+``est``→``test``(617) · ``us``+``ing``→``using``(537, 词根是 ``use``) ·
#:   ``ha``+``s``→``has``(452) · ``wa``+``s``→``was``(345) · ``it``+``s``→``its``(151) …
#: 全库共 **353 个这类组合、累计 12985 块**（去重前）。
#: 这不是理论风险：评测集 Q06 含 ``I``、Q14 含 ``t``、Q03/Q04/Q16 含 ``a``，
#: 当前版本真的在靠这些假命中污染候选。
#:
#: 代价（如实列出被消除的**合法**派生）：``go``+``es``→``goes``(23 块)、
#: ``do``+``ing``→``doing``(27 块)、``do``+``es``→``does``(289 块，但语料中
#: ``does`` 绝大多数是助动词而非 ``do`` 的第三人称)。这三项在学术检索里
#: 作为查询词的概率极低，换掉的是上面 1.3 万块量级的噪声。
_SUFFIX_STEM_MIN = 3

#: 英语**闭类词**（冠词 / 代词 / 介词 / 连词 / be 动词）。
#:
#: 闭类词按语言学定义**不通过派生构词**——加后缀只会拼出另一个词。
#: 实测正式库：``for``+``est``→``forest``(12 块)、``off``+``er``→``offer``(18)、
#: ``off``+``ers``→``offers``(8)、``for``+``d``→``ford``(5)、``she``+``d``→``shed``(3)、
#: ``and``+``s``→``ands``(1)、``over``+``ly``→``overly``(1)、``out``+``er``→``outer``(1)、
#: ``our``+``s``→``ours``(1)：**共 12 个组合 / 53 块，逐条核验无一为真派生**。
#: 故这些词只认原形（双向词界），不挂后缀表。
_CLOSED_CLASS = frozenset((
    # 冠词 / 限定词 / 代词
    "a", "an", "the", "this", "that", "these", "those", "such", "each", "both",
    "all", "any", "every", "some", "none", "they", "them", "their", "there",
    "who", "whom", "whose", "what", "which", "its", "our", "his", "her", "him",
    "she", "you", "it", "i", "we", "us", "he", "me", "my",
    # 介词
    "of", "to", "in", "on", "at", "by", "for", "with", "from", "into", "onto",
    "upon", "over", "under", "off", "out", "up", "down", "than", "via", "per",
    "past", "about", "above", "across", "after", "against", "along", "among",
    "around", "before", "behind", "below", "beneath", "beside", "between",
    "beyond", "during", "except", "inside", "outside", "through", "toward",
    "until", "within", "without", "as",
    # 连词
    "and", "but", "nor", "yet", "so", "or", "if", "when", "while", "where",
    "because",
    # be 动词（系动词的形态变化本身即屈折，不应再叠后缀）
    "is", "am", "are", "was", "were", "be", "been", "being",
))

#: 关键词切分的分隔符：空白 + 常见中英文标点。
#: 刻意**不**把 ``_`` ``+`` ``-`` ``.`` ``%`` ``#`` 当分隔符——
#: 它们是专业词的一部分（``16S_rRNA``、``C++``、``C#``、``covid-19``、``0.5%``）。
_SPLIT_RE = re.compile(
    r"[\s,，、;；:：!！?？/\\|—－()（）\[\]【】{}<>《》\"'“”‘’*…~`]+"
)

#: 关键词**首尾**需要剔除的纯装饰标点。分前后两个集合而非一个，
#: 是因为 ``+`` 与 ``#`` 必须保留在尾部（``C++`` / ``C#`` 的真实词形），
#: 否则"查 C++ 却检索 C"——看似无报错，结果却已偏。
_LEADING_TRIM = ".,。*…~`#@$^&=+-"
_TRAILING_TRIM = ".,。*…~`@$^&=-"


# --------------------------------------------------------------------- 路径
# 路径以模块级变量保存，便于测试用临时目录整体替换（与 app/kb.py 同一模式）。
# 生产代码在 kb.build_index() 中调用 set_dir()，把自身的 INDEX_DIR 同步过来，
# 从而保证"覆盖 kb.INDEX_DIR 的测试"能同时隔离两个索引。

FTS_DIR: Path = config.index_dir()
FTS_FILE: Path = FTS_DIR / FTS_FILENAME


def set_dir(directory: str | Path) -> None:
    """把索引目录指向 ``directory``（供测试隔离与生产同步使用）。"""
    global FTS_DIR, FTS_FILE
    FTS_DIR = Path(directory)
    FTS_FILE = FTS_DIR / FTS_FILENAME


def fts_file() -> Path:
    """当前关键词索引数据库文件路径。"""
    return FTS_FILE


def set_file(path: str | Path) -> None:
    """直接指定索引文件路径（供测试注入临时文件）。"""
    global FTS_DIR, FTS_FILE
    FTS_FILE = Path(path)
    FTS_DIR = FTS_FILE.parent


# ----------------------------------------------------------------- 可用性检查

_tokenizer_ok: bool | None = None


def trigram_available() -> bool:
    """本机 SQLite 是否支持 trigram 分词器（结果缓存）。

    trigram 自 SQLite 3.34 起内置。若不支持，关键词检索会退化为
    "仅 LIKE"，此时 :func:`backend` 会如实报告，而不是假装可用。
    """
    global _tokenizer_ok
    if _tokenizer_ok is None:
        conn = sqlite3.connect(":memory:")
        try:
            conn.execute(f"CREATE VIRTUAL TABLE probe USING fts5(x, tokenize='{TOKENIZER}')")
            _tokenizer_ok = True
        except sqlite3.OperationalError:
            _tokenizer_ok = False
        finally:
            conn.close()
    return _tokenizer_ok


def backend() -> str:
    """当前关键词检索的后端标识（供界面与诊断显示）。"""
    return "fts5-trigram" if trigram_available() else "like-only"


def exists() -> bool:
    """关键词索引文件是否已存在。"""
    return FTS_FILE.exists()


# --------------------------------------------------------------------- 连接

@contextmanager
def _connect(*, create: bool = True) -> Iterator[sqlite3.Connection]:
    """打开关键词索引库，``create=True`` 时确保表存在。

    每次操作使用**短连接**：Streamlit 的脚本重跑可能发生在不同线程，
    长连接跨线程复用会踩 ``check_same_thread``；短连接代价极低且免去、
    并发写锁的顾虑。
    """
    if create:
        FTS_DIR.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(FTS_FILE))
    conn.row_factory = sqlite3.Row
    try:
        if create:
            conn.execute(
                f"""CREATE VIRTUAL TABLE IF NOT EXISTS {TABLE} USING fts5(
                    text,
                    doc_id UNINDEXED,
                    chunk_id UNINDEXED,
                    filename UNINDEXED,
                    page UNINDEXED,
                    chunk_index UNINDEXED,
                    tokenize='{TOKENIZER}'
                )"""
            )
        yield conn
    finally:
        conn.close()


def _table_ready(conn: sqlite3.Connection) -> bool:
    """库内是否已经有关键词表（用于避免对空库执行查询时抛异常）。"""
    row = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name=?",
        (TABLE,),
    ).fetchone()
    return row is not None


# --------------------------------------------------------------- 关键词切分

def tokenize_query(query: str, *, max_terms: int = MAX_TERMS) -> list[str]:
    """把用户查询拆成关键词列表（去重、去空、限个数）。

    只做"切分与清洗"，不做停用词过滤、不做同义词扩展——
    少一层加工就少一处不可解释的行为，检索结果才便于向用户交代。

    例：``"秸秆降解菌 的筛选，pH 7.0"`` → ``["秸秆降解菌", "的筛选", "pH", "7.0"]``
    """
    text = (query or "").strip()
    if not text:
        return []
    out: list[str] = []
    seen: set[str] = set()
    for part in _SPLIT_RE.split(text):
        token = (part or "").strip()
        if not token:
            continue
        # 两端剔除装饰性标点；词内字符一律保留（C++ / C# 的尾部 + # 必须留下）
        token = token.lstrip(_LEADING_TRIM).rstrip(_TRAILING_TRIM).strip()
        if not token or token in seen:
            continue
        seen.add(token)
        out.append(token)
        if len(out) >= max_terms:
            break
    return out


# ----------------------------------------------------------------- 转义工具

def escape_fts_phrase(term: str) -> str:
    """把关键词转成 FTS5 短语表达式：内部双引号翻倍后用双引号包裹。

    FTS5 中 ``"`` 是短语分隔符，字面双引号必须写成 ``""``。
    ``AND`` / ``OR`` / ``NEAR`` / ``*`` 等一旦被引号包裹就退化为普通字符，
    因此这一步同时消除了"用户输入被当成查询语法"的风险。
    """
    return '"' + (term or "").replace('"', '""') + '"'


def escape_like_pattern(term: str) -> str:
    """把关键词转成 LIKE 模式（含 ``%`` 两端通配，内部特殊字符已转义）。

    先转义转义符本身，再转义 ``%`` 与 ``_``——顺序不能反，
    否则会把新加的转义符又转义一遍。
    """
    escaped = (term or "").replace(LIKE_ESCAPE, LIKE_ESCAPE * 2)
    escaped = escaped.replace("%", LIKE_ESCAPE + "%").replace("_", LIKE_ESCAPE + "_")
    return f"%{escaped}%"


# --------------------------------------------------------- 英文词界判定（R1）

def _is_word_term(term: str) -> bool:
    """该关键词是否适用英文"词"的匹配口径（纯 ASCII 字母）。

    只有**纯 ASCII 字母**的词才谈得上"词界"：``ratio`` / ``mix`` 是；
    ``16S_rRNA``（含数字与下划线）、``C++``、``100%``、``7.0``、``秸秆``
    都不是——它们按字面子串匹配，与修复前**逐字一致**，不受本次修改影响。
    """
    return bool(term) and term.isascii() and term.isalpha()


def has_ascii_word_terms(query: str, *, max_terms: int = MAX_TERMS) -> bool:
    """查询里是否**至少含一个**可按英文"词界"判定的实词（R7 门控的适用范围）。

    R7（关键词通道缺相关性下限）的修复**只对这类查询生效**。原因是一个硬事实：
    中文查询在英文库里覆盖率**恒为 0**（R3）——那是**语言不匹配**，不是
    "库里没有这个话题"。若对中文查询也套覆盖率下限，会把跨语言检索一并掐死。

    故判据取"有没有英文实词"：全中文 / 纯符号查询返回 ``False``，门控跳过。
    刻意**不做停用词剔除**——``for`` / ``and`` 也是英文实词，含它们的查询
    依然适用门控（实测 Q23 正是靠 ``for`` 才凑出 0.40 覆盖率，门控要能拦住它）。
    """
    return any(_is_word_term(t) for t in tokenize_query(query, max_terms=max_terms))


def _suffix_table_applies(low_term: str) -> bool:
    """短词是否适用**后缀表**（第 19 轮量化校准新增的护栏）。

    只有同时满足下列两条才挂后缀表，否则一律只认"原形 + 双向词界"：

    1. 词干长度 ≥ :data:`_SUFFIX_STEM_MIN`（3）。1–2 字母的词干加后缀
       几乎必然拼出另一个词（``an``+``d``→``and``、``i``+``s``→``is``、
       ``t``+``able``→``table``），实测全库 353 组合 / 12985 块。
    2. 词干**不属于** :data:`_CLOSED_CLASS`。闭类词不派生，加后缀只会
       拼出别的词（``for``+``est``→``forest``、``off``+``er``→``offer``），
       实测 12 组合 / 53 块，逐条核验无一为真派生。

    注意这条护栏**只作用于后缀表**，不改变"双向词界"本身：
    ``a`` 依然不会命中 ``as``/``an``，``in`` 依然不会命中 ``ind``。
    """
    return len(low_term) >= _SUFFIX_STEM_MIN and low_term not in _CLOSED_CLASS


@lru_cache(maxsize=512)
def _term_pattern(term: str) -> re.Pattern[str]:
    """把关键词编译成命中判定用的正则（结果缓存，热路径零重复编译）。

    - 非纯字母词（中文、含符号、含数字）→ 原样子串，行为与修复前一致；
    - 短词（≤ :data:`_SHORT_WORD_MAX` 个字母）→ 左右词界；**词干够长且非闭类**
      时再叠加 :data:`_SHORT_SUFFIXES`，否则只认原形；
    - 长词 → 左词界 + :data:`_WORD_PLURAL`，右侧不限（保住合法派生）。
    """
    low = (term or "").lower()
    if not _is_word_term(low):
        return re.compile(re.escape(low))
    if len(low) <= _SHORT_WORD_MAX:
        if not _suffix_table_applies(low):
            # 护栏命中：只认原形（仍为双向词界，不会命中别的词）
            return re.compile(_WORD_LEFT + re.escape(low) + _WORD_RIGHT)
        alts = "|".join(re.escape(low + s) for s in _SHORT_SUFFIXES)
        return re.compile(_WORD_LEFT + "(?:" + alts + ")" + _WORD_RIGHT)
    alts = "|".join(re.escape(low + s) for s in _WORD_PLURAL)
    return re.compile(_WORD_LEFT + "(?:" + alts + ")")


def _term_present(low_text: str, term: str) -> bool:
    """关键词在该小写文本中是否按**词界口径**命中。

    供候选复核与调试复用同一套判定，避免"粗筛一套、复核另一套"。
    """
    if not term:
        return False
    return _term_pattern(term).search(low_text) is not None


# --------------------------------------------------------------------- 身份

def chunk_id_of(doc_id: str, page: Any, chunk_index: Any) -> str:
    """构造块的稳定唯一标识（**跨两路检索统一使用**）。

    为什么不能只用 ``doc_id#chunk_index``
    ------------------------------------
    ``chunk_index`` 的计数作用域是**每一页**（见 ``kb.chunk_pdf``：
    外循环遍历页、内循环切块，``i`` 每页重新从 0 开始）。
    因此一份 3 页的 PDF 会产出三个 ``chunk_index = 0`` 的块，
    纯用 ``doc_id#chunk_index`` 会得到三个**完全相同**的 id——
    后果不是报错，而是候选互相覆盖：三页都含某关键词时只返回一页。
    这类"静默少结果"比报错危险得多，故页码必须进 id。

    有页码 → ``doc_id#p{page}#{chunk_index}``；无页码（txt/md/docx，
    本身不跨页，chunk_index 全局唯一）→ ``doc_id#{chunk_index}``。
    """
    if page is None or page == "":
        return f"{doc_id}#{int(chunk_index or 0)}"
    return f"{doc_id}#p{int(page)}#{int(chunk_index or 0)}"


# --------------------------------------------------------------------- 写入

def _as_row(chunk: Any) -> dict[str, Any]:
    """把 Chunk 对象或字典统一成待写入的字段字典。"""
    get = (lambda k, d=None: chunk.get(k, d)) if isinstance(chunk, dict) else (
        lambda k, d=None: getattr(chunk, k, d)
    )
    doc_id = str(get("doc_id") or get("filename") or "")
    filename = str(get("filename") or doc_id)
    index = int(get("chunk_index", 0) or 0)
    page = get("page", None)
    page = None if page is None else int(page)
    return {
        "text": str(get("text") or ""),
        "doc_id": doc_id,
        "chunk_id": chunk_id_of(doc_id, page, index),
        "filename": filename,
        "page": page,
        "chunk_index": index,
    }


def index_chunks(chunks: Iterable[Any], *, replace: bool = True) -> int:
    """把文本块写入关键词索引，返回**本次写入后该库的总块数**。

    ``replace=True``（默认）时：先按 ``doc_id`` 删除这些文档的旧块，再插入
    新块。去重键与向量索引保持一致（都用 ``doc_id``，当前即文件名），
    从而两边"同名文件互相替换"的行为完全相同，不会出现一边两份的错位。

    整个过程在一个事务内完成：任一步失败则整体回滚，**不会留下半截索引**。
    """
    rows = [_as_row(c) for c in chunks]
    rows = [r for r in rows if r["text"].strip()]
    if not rows:
        raise ValueError("没有可写入关键词索引的文本块")

    with _connect() as conn:
        with conn:  # 事务：正常提交，异常回滚
            if replace:
                doc_ids = sorted({r["doc_id"] for r in rows})
                conn.executemany(
                    f"DELETE FROM {TABLE} WHERE doc_id = ?",
                    [(d,) for d in doc_ids],
                )
            conn.executemany(
                f"""INSERT INTO {TABLE}
                    (text, doc_id, chunk_id, filename, page, chunk_index)
                    VALUES (?, ?, ?, ?, ?, ?)""",
                [
                    (r["text"], r["doc_id"], r["chunk_id"],
                     r["filename"], r["page"], r["chunk_index"])
                    for r in rows
                ],
            )
        return count(conn=conn)


def rebuild(chunks: Iterable[Any]) -> int:
    """清空关键词索引并全量重建，返回写入块数。

    这是**可恢复机制**：当关键词索引与向量索引不一致（或写入失败）时，
    用向量索引的 ``meta.json`` 重建即可，不必重新调用嵌入接口。
    """
    with _connect() as conn:
        with conn:
            conn.execute(f"DROP TABLE IF EXISTS {TABLE}")
            conn.execute(
                f"""CREATE VIRTUAL TABLE {TABLE} USING fts5(
                    text, doc_id UNINDEXED, chunk_id UNINDEXED,
                    filename UNINDEXED, page UNINDEXED, chunk_index UNINDEXED,
                    tokenize='{TOKENIZER}'
                )"""
            )
    return index_chunks(chunks, replace=False)


def drop() -> bool:
    """删除关键词索引文件（返回是否确实删掉了）。"""
    if not FTS_FILE.exists():
        return False
    FTS_FILE.unlink()
    return True


def clear() -> None:
    """清空关键词索引内容，保留库文件与表结构。"""
    with _connect() as conn:
        with conn:
            conn.execute(f"DELETE FROM {TABLE}")


# --------------------------------------------------------------------- 读取

def count(*, conn: sqlite3.Connection | None = None) -> int:
    """关键词索引当前块数（库或表不存在时返回 0，不抛异常）。"""
    if conn is None:
        if not FTS_FILE.exists():
            return 0
        with _connect(create=False) as own:
            return count(conn=own)
    try:
        if not _table_ready(conn):
            return 0
        return int(conn.execute(f"SELECT count(*) FROM {TABLE}").fetchone()[0])
    except sqlite3.Error:
        return 0


def is_empty() -> bool:
    """关键词索引是否为空（尚未建立或没有块）。"""
    return count() == 0


def doc_ids() -> list[str]:
    """关键词索引中已有的 doc_id 列表（去重排序）。"""
    if not FTS_FILE.exists():
        return []
    with _connect(create=False) as conn:
        if not _table_ready(conn):
            return []
        rows = conn.execute(f"SELECT DISTINCT doc_id FROM {TABLE}").fetchall()
    return sorted(str(r[0]) for r in rows)


# --------------------------------------------------------------------- 检索

def _prepare_terms(terms: list[str]) -> list[tuple[str, str, re.Pattern[str]]]:
    """把词表预编译成 ``(原词, needle, 正则)`` 三元组，供逐块判定复用。

    为什么要有这一步（第 19 轮性能优化，**结果完全等价**）：
    原先 :func:`_match_terms` 在每个候选块内部对每个词各调一次
    :func:`_term_pattern` 并各自 ``lower()``。多词查询会粗筛出**上千个**候选，
    于是同一批词被重复编译/小写上万次——实测正式库 29 条查询下
    ``str.lower`` 被调用 89 万次，其中绝大部分是这种重复。
    现在整个查询只准备一次，逐块循环里只剩正则扫描本身。
    """
    out: list[tuple[str, str, re.Pattern[str]]] = []
    for term in terms:
        needle = (term or "").lower()
        if not needle:
            continue
        pat = _term_pattern(term)
        out.append((term, needle, pat))
    return out


def _match_prepared(
    text: str, prepared: list[tuple[str, str, re.Pattern[str]]]
) -> tuple[list[str], int, int]:
    """在**预编译词表**上做逐词判定，返回 (命中词, 首次位置, 命中次数)。"""
    low = (text or "").lower()
    hits: list[str] = []
    first = -1
    occurrences = 0
    for term, needle, pat in prepared:
        # 零成本预筛：连**裸子串**都不出现时，词界匹配必然也不出现
        # （词界匹配是裸子串匹配的子集）。``in`` 是 C 级实现，比正则快一个
        # 数量级，而一个候选块通常只含 1–2 个查询词、其余词都会在此被跳过，
        # 因此这一步把"逐块跑正则"的代价压回接近修改前的水平。
        if needle not in low:
            continue
        # 一次扫描同时取"首次位置 + 命中次数"：原先 search + findall 是两遍
        # 扫描，长查询（8 个常见词）下这块是主要开销。
        pos = -1
        n = 0
        for m in pat.finditer(low):
            if pos < 0:
                pos = m.start()
            n += 1
        if n == 0:
            continue
        hits.append(term)
        occurrences += n
        if first < 0 or pos < first:
            first = pos
    return hits, first, occurrences


def _match_hits_first(
    text: str, prepared: list[tuple[str, str, re.Pattern[str]]]
) -> tuple[list[str], int]:
    """**轻量**判定：只取 (命中词, 首次位置)，不统计命中次数。

    第 19 轮性能优化的核心（**排序结果完全等价**）：
    :func:`search` 的排序键是 ``(-命中词数, via, 首次位置, -命中次数, rowid)``，
    命中次数只在**前三位全部相同**时才起作用。而统计次数必须扫完整个文本
    （``finditer`` 全量），仅取首次位置只要 ``search`` 一次——实测同批候选
    从 101 ms 降到 47 ms（省 54%）。

    故第一阶段只用本函数；仅对"轻量键已能进入 top-k 竞争圈"的候选
    再用 :func:`_match_prepared` 补算命中次数。排序键逐位一致，结果不变。
    """
    low = (text or "").lower()
    hits: list[str] = []
    first = -1
    for term, needle, pat in prepared:
        if needle not in low:
            continue
        m = pat.search(low)
        if m is None:
            continue
        hits.append(term)
        if first < 0 or m.start() < first:
            first = m.start()
    return hits, first


def _match_terms(text: str, terms: list[str]) -> tuple[list[str], int, int]:
    """逐词判定命中情况，返回 (命中词列表, 首次命中位置, 命中总次数)。

    判定放在 Python 侧而不是 SQL 里，原因有二：
    一是 ``MATCH`` 与 ``LIKE`` 两条路的命中口径要完全一致，
    在 SQL 里分别统计容易产生细小分歧；二是位置与次数这两个排序依据
    在 SQLite 里没有跨引擎一致的取法。文本块只有 700 字量级，代价可忽略。

    **命中口径为"词界"而非"裸子串"**（2026-11-20 第 18 轮 R1 修复）：
    逐词走 :func:`_term_pattern`，英文短词双向词界、长词左词界，中文/含符号
    词仍按字面子串。修复前这里用 ``low.count(needle)``，会把 ``semester``
    里的 ``sem``、``incineration`` 里的 ``ratio`` 当成命中。

    本函数是 :func:`_match_prepared` 的**单次调用包装**（保留原签名，
    供测试与外部直接调用）；热路径 :func:`search` 走预编译版本。
    """
    return _match_prepared(text, _prepare_terms(terms))


def search(query: str, *, limit: int = DEFAULT_LIMIT) -> list[dict]:
    """关键词检索，返回按匹配程度排序的段落列表。

    每条结果在向量检索字段（``doc_id`` / ``filename`` / ``page`` / ``text``）
    之外，另带关键词检索专有字段：

    - ``score``：**关键词覆盖率**（命中词数 ÷ 查询词数，0–1）。
      注意它与向量检索的 ``score``（余弦相似度）**不同源**，因此额外用
      ``match_type="keyword"`` 标记，调用方据此区分，不混用、不直接比较。
    - ``matched_terms``：本条命中了哪些关键词（供界面高亮与用户复核）。
    - ``via``：``fts`` 表示经 trigram 精确命中，``like`` 表示短词/兜底命中。
    - ``citation``：与向量检索**完全一致**的引用串（``文件名 第X页``）。

    排序键（依次比较，全部为"更好者在前"）：
    命中词数多 → via=fts 优先 → 首次命中位置靠前 → 命中次数多。
    这样"完整命中多个关键词且出现在段首"的段落自然排在最前。

    查询为空、索引不存在、或一个字都没命中时，返回空列表（不抛异常）。
    """
    terms = tokenize_query(query)
    if not terms:
        return []
    limit = max(1, min(int(limit or DEFAULT_LIMIT), MAX_LIMIT))
    if not FTS_FILE.exists():
        return []

    with _connect(create=False) as conn:
        if not _table_ready(conn):
            return []
        candidates = _collect_candidates(conn, terms)

    # 预编译词表（整个查询只做一次，不再逐候选重复编译/小写）
    prepared = _prepare_terms(terms)
    n_terms = len(terms)

    # ---- 第 19 轮性能优化：两阶段（**排序与结果完全等价**）----
    # 阶段一：对每个候选只算"轻量排序键"——命中词数、via、首次位置，
    #         外加确定性所需的 rowid。**不统计命中次数**（那要扫完全文，
    #         实测占本阶段 54% 的时间），也**不构造 result dict**
    #         （原先对上千候选各构造一次完整 dict + citation 字符串，
    #         末尾却只取 limit 条）。
    # 上述两步都只影响"为不参与最终排序的候选所做的无用功"，排序键
    # 本身逐位一致，故结果与顺序均不变。
    light: list[tuple[tuple, sqlite3.Row, bool, list[str], int]] = []
    for row, via_fts in candidates.values():
        text = str(row["text"] or "")
        hits, first = _match_hits_first(text, prepared)
        if not hits:
            # 候选是 SQL 粗筛的结果，仍以 Python 侧判定为准，
            # 避免 LIKE 边界（如多字节字符）带来不一致的命中。
            continue
        key = (
            -len(hits),
            0 if via_fts else 1,
            first if first >= 0 else 10**9,
            int(row["rowid"]),
        )
        light.append((key, row, via_fts, hits, first))
    light.sort(key=lambda item: item[0])

    # 阶段二：只有"轻量键已进入 top-k 竞争圈"的候选才需要命中次数。
    #
    # 等价性论证（关键，改这里必须先读懂）：
    #   最终排序键 = ``(-命中词数, via, 首次位置, -命中次数, rowid)``。
    #   若某候选的前三键**严格大于**「第 limit 名候选的前三键」，
    #   则至少有 limit 个候选的前三键严格小于它，无论命中次数为何，
    #   它都不可能进入前 limit —— 故**无需**为它统计次数。
    #   反之，前三键**等于**阈值者必须全部统计次数（它们在同一个
    #   前三键并列组内，要靠次数再比一次），否则组内次序会错。
    #   因此阈值只取**前三键**，不能连 rowid 一起比（那会漏掉组内
    #   rowid 更大的候选，导致并列组次序错误）。
    ranked: list[tuple[tuple, sqlite3.Row, bool, list[str], int, int]] = []
    if light:
        cutoff3 = light[min(limit, len(light)) - 1][0][:3]
        for key, row, via_fts, hits, first in light:
            if key[:3] <= cutoff3:
                _h, _f, occurrences = _match_prepared(str(row["text"] or ""), prepared)
            else:
                occurrences = 0  # 进不了前 limit，无需精确次数
            ranked.append((key[:3] + (-occurrences, int(row["rowid"])),
                           row, via_fts, hits, first, occurrences))
        ranked.sort(key=lambda item: item[0])

    results: list[dict] = []
    for _key, row, via_fts, hits, first, occurrences in ranked[:limit]:
        page = row["page"]
        meta = {
            "doc_id": row["doc_id"],
            "filename": row["filename"],
            "page": page,
            "chunk_index": row["chunk_index"],
            "text": str(row["text"] or ""),
        }
        results.append({
            **meta,
            "chunk_id": row["chunk_id"],
            "rowid": int(row["rowid"]),
            "score": round(len(hits) / n_terms, 4),
            "match_type": "keyword",
            "matched_terms": hits,
            "via": "fts" if via_fts else "like",
            "occurrences": occurrences,
            "first_position": first,
            "citation": citation(meta),
        })
    return results


def _collect_candidates(
    conn: sqlite3.Connection, terms: list[str]
) -> dict[int, tuple[sqlite3.Row, bool]]:
    """粗筛候选块：长词走 FTS5，短词走 LIKE，必要时长词也走 LIKE 兜底。

    返回 ``{rowid: (行, 是否经 FTS5 命中)}``。

    **去重键用 SQLite 的 rowid，而不是 chunk_id**：rowid 由存储引擎保证
    全局唯一，是这里唯一可靠的"同一行"判据。历史版本曾用 chunk_id 作键，
    遇到多页 PDF（chunk_index 每页从 0 重数）时会互相覆盖，导致少结果——
    见 :func:`chunk_id_of` 的说明。
    """
    columns = "rowid, text, doc_id, chunk_id, filename, page, chunk_index"
    collected: dict[int, tuple[sqlite3.Row, bool]] = {}

    long_terms = [t for t in terms if len(t) >= MIN_TRIGRAM_CHARS]
    if long_terms and trigram_available():
        expr = " OR ".join(escape_fts_phrase(t) for t in long_terms)
        try:
            # 刻意**不加** ``ORDER BY bm25(...)``（第 19 轮性能优化，结果等价）：
            # 本函数只是**粗筛**，候选存入 dict 后最终次序完全由 search() 里的
            # Python 排序键决定（含唯一 rowid 兜底），bm25 的返回顺序不被任何
            # 下游逻辑使用。实测去掉后 FTS 阶段 374 ms → 176 ms（省 53%）。
            for row in conn.execute(
                f"SELECT {columns} FROM {TABLE} WHERE {TABLE} MATCH ?",
                (expr,),
            ):
                collected[int(row["rowid"])] = (row, True)
        except sqlite3.OperationalError:
            # 表达式异常（如某些字符组合不被接受）时静默降级为 LIKE-only，
            # 不让关键词检索这条路整体失败。
            pass

    # 短词必须 LIKE；若长词经 FTS5 一条未中，也改为全词 LIKE 兜底。
    like_terms = [t for t in terms if len(t) < MIN_TRIGRAM_CHARS]
    if not collected:
        like_terms = list(terms)

    for term in like_terms:
        pattern = escape_like_pattern(term)
        for row in conn.execute(
            f"SELECT {columns} FROM {TABLE} "
            f"WHERE text LIKE ? ESCAPE '{LIKE_ESCAPE}'",
            (pattern,),
        ):
            key = int(row["rowid"])
            if key not in collected:
                collected[key] = (row, False)
    return collected


# --------------------------------------------------------------------- 引用

def citation(meta: dict) -> str:
    """生成引用串，格式与 ``app/kb.py`` 的 ``_citation()`` **逐字一致**。

    两处故意各写一份而不互相导入：引用格式是"对外契约"，
    让它在两个模块里各自显式存在，比隐式共享更难被无意改坏；
    测试会同时断言两边格式相同。
    """
    page = meta.get("page")
    return f"{meta['filename']} 第{page}页" if page else meta["filename"]


# ------------------------------------------------------------- 一致性诊断

def sync_status(vector_chunks: int | None = None) -> dict:
    """报告关键词索引与向量索引的一致状态。

    ``vector_chunks`` 为向量索引的块数（调用方从 ``meta.json`` 读出后传入；
    传入 ``None`` 表示只报告关键词索引自身状态）。

    返回字段：
    - ``backend``：``fts5-trigram`` 或 ``like-only``
    - ``available``：索引文件是否存在
    - ``fts_chunks`` / ``vector_chunks``：两侧块数
    - ``in_sync``：两侧块数是否一致（``vector_chunks`` 为 None 时恒为 True）
    - ``hint``：不一致时给出可执行的修复建议
    """
    fts_chunks = count()
    status: dict[str, Any] = {
        "backend": backend(),
        "available": exists(),
        "fts_chunks": fts_chunks,
        "vector_chunks": vector_chunks,
        "in_sync": True,
        "hint": "",
    }
    if vector_chunks is None:
        return status
    if fts_chunks == vector_chunks:
        return status
    status["in_sync"] = False
    status["hint"] = (
        f"关键词索引 {fts_chunks} 块与向量索引 {vector_chunks} 块不一致，"
        "可在界面侧栏知识库区域点「重建关键词索引」修复（无需重新调用嵌入接口）。"
    )
    return status


def rebuild_from_meta(meta_file: str | Path) -> tuple[bool, str, int]:
    """依据向量索引的 ``meta.json`` 重建关键词索引。

    不需要嵌入接口、不需要重新解析原始文件——因为元数据里已含
    ``doc_id/filename/page/chunk_index/text``。这是关键词索引的
    **主恢复路径**：向量侧每块都在，关键词侧就能一比一重建。

    返回 ``(是否成功, 说明, 块数)``；失败不抛异常，交由调用方决定提示方式。
    """
    import json

    path = Path(meta_file)
    if not path.exists():
        return False, "向量索引元数据不存在，无法重建关键词索引", 0
    try:
        metas = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return False, f"元数据读取失败：{str(exc)[:80]}", 0
    if not metas:
        return False, "向量索引为空，无需重建", 0
    try:
        n = rebuild(metas)
    except Exception as exc:  # noqa: BLE001 - 重建失败需如实上报而非中断界面
        return False, f"重建失败：{str(exc)[:100]}", 0
    return True, f"已重建 {n} 块关键词索引", n
