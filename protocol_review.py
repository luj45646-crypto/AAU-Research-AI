"""实验方案预审：确定性检查实验方案的完整性与可复现性。

【能力边界 —— 这是本模块最重要的一段，必须原样保留在输出中】
本模块**只判断方案里"有没有提到"某个要素，不判断该要素"写得对不对"**。
例如它能发现"方案没写对照组"，但不能判断"方案设的对照组是否科学"。
因此输出一律定位为「方案文本的缺项检查」，**不是专业评审，也不构成实验可行性结论**。
涉及安全、伦理、生物安全的内容，一律归入「需要专业人员确认」，不做判断。

【为什么用纯规则而不是让模型审】
模型审方案无法复现、无法解释、也无法回答"为什么说它缺"。这里每一项判定都对应
一个可复核的关键词命中/未命中，答辩时可以逐条指着说"这句没提到对照"。

【三档结论】
- 缺少说明(缺少)：方案正文完全未提及该要素。
- 建议补充(建议)：提及了，但属于笼统表述，不足以让他人复现。
- 需要专业人员确认(确认)：涉及安全/伦理/生物安全，超出本模块判断范围。

【两类检查】
完整性(8 项)：实验目的、实验对象、组别设置、对照设计、重复设置、
              评价指标、数据分析方法、安全事项。
可复现性(5 项)：材料与试剂、仪器设备、操作步骤、关键参数、数据记录方式。

【同义词与繁简（本轮补强）】
- 关键词按**同义词**扩充（对照/参照/对比/CK、重复/平行/批次/n=…），
  因为科研写作同一要素有多种规范写法，只认字面会造成大量误报。
- 入口做**繁→简归一**（自建映射表，零依赖），繁体方案可正常预审。
- 否定判定从"精确短语"升级为「否定词 + 短距核心词」模式，
  可覆盖"未设对照""不需要设置对照组""无需对照组"等各种语序。

【仍然存在的固有边界（如实说明）】
关键词本质是**字面匹配**：若方案用完全不同的措辞表达同一要素
（例如用"每处理做三管"表达重复而不含"重复/平行/批次"字样），仍会漏判。
这是关键词方案的固有上限，无法通过扩表彻底消除。
"""
from __future__ import annotations

import re
from dataclasses import asdict, dataclass, field

import config

# 严重度
MISSING = "缺少说明"
SUGGEST = "建议补充"
CONFIRM = "需要专业人员确认"

SEVERITY_ORDER = {MISSING: 0, SUGGEST: 1, CONFIRM: 2}


# ---------------- 可配置阈值（统一经 config.py 读取，可由环境变量覆盖） ----------------
def _env_int(name: str, default: int) -> int:
    return config.get_int(name, default)


# 可审下限：低于该字数多半是标题或片段，审查结果没有意义
MIN_REVIEW_CHARS = _env_int("PROTOCOL_MIN_CHARS", 80)
# 单次参与检查的最大字数：超出部分不检查，并在结果中明确告知（不静默截断）
MAX_REVIEW_CHARS = _env_int("PROTOCOL_MAX_CHARS", 60_000)
# 否定词与核心词之间允许的最大间隔字数（越小越保守，越大越易误报）
NEGATION_GAP = _env_int("PROTOCOL_NEGATION_GAP", 4)


# ---------------- 繁→简映射（自建，零依赖） ----------------
# 口径：**只覆盖本文件关键词用到的字**，不追求完整繁简转换能力。
# 逐对列出便于人工核对；未收录的字原样保留——宁可不转换，也不做错误转换。
TRAD_TO_SIMP: dict[str, str] = {
    "對": "对", "組": "组", "設": "设", "試": "试", "驗": "验", "樣": "样",
    "標": "标", "測": "测", "檢": "检", "評": "评", "價": "价", "濃": "浓",
    "統": "统", "計": "计", "顯": "显", "歸": "归", "關": "关", "準": "准",
    "護": "护", "風": "风", "險": "险", "倫": "伦", "審": "审", "廢": "废",
    "棄": "弃", "滅": "灭", "劑": "剂", "藥": "药", "養": "养", "號": "号",
    "廠": "厂", "產": "产", "純": "纯", "購": "购", "來": "来", "製": "制",
    "儀": "仪", "備": "备", "離": "离", "機": "机", "驟": "骤", "後": "后",
    "於": "于", "溫": "温", "時": "时", "間": "间", "種": "种", "鐘": "钟",
    "搖": "摇", "記": "记", "錄": "录", "採": "采", "數": "数", "據": "据",
    "檔": "档", "賬": "账", "連": "连", "網": "网", "頁": "页", "結": "结",
    "構": "构", "圖": "图", "說": "说", "點": "点", "線": "线", "區": "区",
    "類": "类", "別": "别", "變": "变", "異": "异", "適": "适", "當": "当",
    "範": "范", "圍": "围", "誤": "误", "複": "复", "處": "处", "釋": "释",
    "塗": "涂", "稱": "称", "轉": "转", "裝": "装", "濕": "湿", "羅": "罗",
    "競": "竞", "爭": "争", "參": "参", "獻": "献", "視": "视", "況": "况",
    "條": "条", "規": "规", "鏡": "镜", "應": "应", "預": "预", "淨": "净",
    "臺": "台", "恆": "恒", "鍋": "锅", "譜": "谱", "陽": "阳", "陰": "阴",
    "報": "报", "貨": "货", "盤": "盘", "證": "证", "療": "疗", "週": "周",
    "膿": "脓", "黴": "霉", "賦": "赋", "質": "质", "減": "减", "環": "环",
    "儲": "储", "級": "级", "體": "体", "積": "积", "極": "极", "終": "终",
    "斷": "断", "續": "续", "觀": "观", "獲": "获", "維": "维", "確": "确",
    "認": "认", "閱": "阅", "讀": "读",
}


def to_simplified(text: str) -> str:
    """繁体转简体（仅覆盖预审关键词用字）。

    零依赖实现：不引入 zhconv / opencc，符合"零成本本地部署"约束。
    未收录的字原样保留——宁可不转换，也不做错误的转换。
    """
    if not text:
        return ""
    return "".join(TRAD_TO_SIMP.get(ch, ch) for ch in text)


# ---------------- 检查项定义 ----------------
# 每项字段：
#   key        标识
#   name       展示名
#   group      完整性 / 可复现性
#   keywords   命中任一即视为"已提及"（同义词表）
#   core       该要素的核心词，用于构建否定模式（否定词 + 短距 + core）
#   vague      命中则升级为"建议补充"（提及但笼统）
#   negations  显式否认短语（与 core 模式互为补充）
#   impact     缺项时的影响说明
#   advice     补充建议
#   escalate   命中即归入「需要专业人员确认」
CHECKLIST: list[dict] = [
    # ---- 完整性 ----
    {
        "key": "purpose", "name": "实验目的", "group": "完整性",
        "keywords": ("目的", "目标", "旨在", "拟解决", "研究问题", "假设", "拟探究",
                     "拟考察", "拟研究", "拟验证", "探讨", "验证", "考察",
                     "本课题", "本试验", "本研究", "本研究拟", "为后续", "为筛选"),
        "core": ("目的", "目标"),
        "vague": (),
        "impact": "读者无法判断实验要回答什么问题，也就无法评估设计是否匹配。",
        "advice": "用一句话写明「本研究要验证/测定什么」，避免只写课题大方向。",
    },
    {
        "key": "subject", "name": "实验对象", "group": "完整性",
        "keywords": ("对象", "菌株", "菌种", "样品", "受试", "细胞", "植株", "供试",
                     "供试材料", "供试品", "受试物", "实验动物", "土壤", "种子",
                     "小麦", "水稻", "玉米", "大豆", "菌液", "孢子", "菌悬液"),
        "core": ("对象", "菌株", "菌种", "样品", "供试", "受试"),
        "vague": ("若干", "一些", "某些", "多种"),
        "impact": "对象不明确时，结果无法被他人对应到具体物种或材料，无法复用。",
        "advice": "写清对象的具体名称（含菌株编号/品种名/来源），不要只写类别。",
    },
    {
        "key": "groups", "name": "组别设置", "group": "完整性",
        "keywords": ("分组", "组别", "处理组", "试验组", "实验组", "处理", "分别设置",
                     "设为", "每组", "各组", "设置处理", "处理方式", "分组设计",
                     "对照组", "空白组", "各处理", "组设置"),
        "core": ("分组", "组别", "处理组", "试验组", "实验组", "每组"),
        "vague": ("若干组", "多组", "分成几组"),
        "impact": "组别不清会导致读者无法还原实验结构，也无法判断比较关系。",
        "advice": "逐组列出名称与处理方式（如：空白组、对照组、处理组 A/B/C）。",
    },
    {
        "key": "control", "name": "对照设计", "group": "完整性",
        "keywords": ("对照", "空白对照", "阴性", "阳性", "CK", "ck", "Ctrl", "control",
                     "参照组", "参照", "对比组", "比较组", "对照组", "对比实验",
                     "对照实验", "空白处理", "空白对照组"),
        "core": ("对照", "参照", "阳性", "阴性"),
        "vague": ("适当对照", "设置对照"),
        "negations": ("无对照", "未设对照", "没有对照", "不设对照", "无需对照",
                      "不需要设置对照", "不需要对照", "未设置对照", "未做对照",
                      "不用对照", "无需设置对照", "不设置对照", "不需要设对照"),
        "impact": "缺乏对照时，观察到的变化无法归因于处理因素，结论不成立。",
        "advice": "说明对照组的类型（空白/阳性/阴性）以及它与处理组的唯一差异。",
    },
    {
        "key": "replicates", "name": "重复设置", "group": "完整性",
        "keywords": ("重复", "平行", "n=", "N=", "三次", "3次", "两次", "四次",
                     "生物学重复", "技术重复", "样本量", "平行样", "重复数",
                     "个重复", "次重复", "组重复", "每个处理", "各处理", "批次"),
        "core": ("重复", "平行", "样本量", "平行样"),
        "vague": ("多次", "若干次", "数次"),
        "negations": ("无重复", "未设重复", "没有重复", "不做重复", "无平行",
                      "不设置重复", "不需要重复", "未设置重复", "单次实验"),
        "impact": "无重复或重复数不明时，结果无法做统计推断，可能把偶然当规律。",
        "advice": "写明重复次数与重复类型（生物学重复/技术重复），如 n=3。",
    },
    {
        "key": "indicators", "name": "评价指标", "group": "完整性",
        "keywords": ("指标", "测定", "检测", "评价", "酶活", "含量", "失重率",
                     "吸光", "浓度测定", "测量", "计量", "考察指标", "检测指标",
                     "测定指标", "降解率", "生物量", "生长量", "OD", "OD600",
                     "干重", "鲜重", "产量", "效价", "透明圈", "抑菌圈"),
        "core": ("指标", "测定", "检测"),
        "vague": ("相关指标", "各项指标", "适量指标", "相关参数"),
        "impact": "指标不明时，无法判断实验结果是否能支撑研究目的。",
        "advice": "列出要测的具体指标及其单位或测定原理。",
    },
    {
        "key": "statistics", "name": "数据分析方法", "group": "完整性",
        "keywords": ("统计", "方差分析", "ANOVA", "t检验", "T检验", "t 检验", "显著性",
                     "SPSS", "GraphPad", "Origin", "SAS", "DPS", "回归", "相关性分析",
                     "标准差", "均值", "方差", "Duncan", "LSD", "Tukey", "卡方",
                     "显著性水平", "检验"),
        "core": ("统计", "方差分析", "检验", "显著性"),
        "vague": ("常规统计", "适当统计", "统计分析处理", "统计处理"),
        "impact": "未说明统计方法时，读者无法复核结论是否由数据支持。",
        "advice": "写明统计方法、显著性水平（如 α=0.05）与所用软件。",
    },
    {
        "key": "safety", "name": "安全事项", "group": "完整性",
        "keywords": ("安全", "防护", "风险", "生物安全", "伦理", "审批", "通风",
                     "手套", "废弃物", "灭菌", "消毒", "护目镜", "应急预案",
                     "规程", "操作规范", "有害", "毒性", "危化品", "注意事项"),
        "core": ("安全", "防护", "伦理", "风险"),
        "vague": ("注意安全", "注意防护"),
        "escalate": True,   # 命中即归入「需要专业人员确认」
        "impact": "涉及高危操作而未写安全措施时，方案不可直接执行。",
        "advice": "补充防护措施、废弃物处置与是否需要生物安全/伦理审批。",
    },
    # ---- 可复现性 ----
    {
        "key": "materials", "name": "材料与试剂", "group": "可复现性",
        "keywords": ("试剂", "药品", "培养基", "型号", "厂家", "生产商", "CAS",
                     "分析纯", "购自", "来源", "配制", "货号", "批号", "品牌",
                     "供货", "试剂盒", "生产厂家", "有限公司", "sigma", "国药",
                     "化学纯", "优级纯"),
        "core": ("试剂", "药品", "培养基"),
        "vague": ("常规试剂", "市售", "国产", "普通试剂"),
        "impact": "试剂规格/来源不明时，他人无法排除批次差异导致的结果不同。",
        "advice": "写清试剂名称、纯度等级、生产厂家（必要时附货号）。",
    },
    {
        "key": "instruments", "name": "仪器设备", "group": "可复现性",
        "keywords": ("仪器", "设备", "分光光度计", "离心机", "培养箱", "PCR",
                     "型号", "厂家", "摇床", "天平", "显微镜", "色谱", "灭菌锅",
                     "超净台", "水浴", "恒温", "有限公司", "分析仪", "发酵罐"),
        "core": ("仪器", "设备"),
        "vague": ("常规仪器", "常用设备"),
        "impact": "仪器型号不明时，测量结果的可比性无法保证。",
        "advice": "写清仪器名称与型号（关键仪器附厂家）。",
    },
    {
        "key": "procedure", "name": "操作步骤", "group": "可复现性",
        "keywords": ("步骤", "方法", "流程", "操作", "首先", "然后", "接着", "最后",
                     "加入", "置于", "吸取", "接种", "培养", "离心", "稀释",
                     "涂布", "称取", "转移到", "活化", "振荡", "静置"),
        "core": ("步骤", "流程", "操作"),
        "vague": ("按标准方法", "常规方法", "参照文献", "参照国标", "同前", "如常"),
        "impact": "步骤笼统或依赖未注明的文献时，他人无法照做。",
        "advice": "把关键操作写成可执行步骤；引用文献时注明具体章节或编号。",
    },
    {
        "key": "parameters", "name": "关键参数", "group": "可复现性",
        "keywords": ("温度", "时间", "pH", "转速", "浓度", "接种量", "℃", "min", "h",
                     "小时", "分钟", "摇床", "光照", "湿度", "r/min", "rpm",
                     "DO", "装液量", "接种比例", "培养时间", "培养温度"),
        "core": ("温度", "pH", "转速", "接种量"),
        "vague": ("适宜条件", "适宜温度", "适当时间", "一定时间", "一定浓度",
                  "合适条件", "常规条件", "适当条件", "适宜", "适当"),
        "impact": "关键参数缺失或笼统时，实验不可复现，结果差异也无法解释。",
        "advice": "把「适宜条件」等表述替换为具体数值与单位。",
    },
    {
        "key": "records", "name": "数据记录方式", "group": "可复现性",
        "keywords": ("记录", "采集", "数据表", "记录表", "拍照", "原始数据", "归档",
                     "台账", "录入", "登记", "报表", "存档", "表格", "自记"),
        "core": ("记录", "采集"),
        "vague": ("做好记录", "详细记录"),
        "impact": "未说明记录方式时，数据可追溯性无法保证。",
        "advice": "说明数据记录形式（表格字段/采集频率）与保存方式。",
    },
]

# 全局笼统表述：命中即提示「不足以复现」，但不定性为缺项
VAGUE_PHRASES: tuple[str, ...] = (
    "适宜条件", "适当条件", "合适条件", "常规条件", "适宜温度", "适当时间",
    "一定时间", "一定浓度", "适量", "按标准方法", "按常规方法", "常规方法",
    "参照文献", "同前", "如常", "酌情", "视情况", "适宜", "适当", "视需要",
)

# 否定词表（构建「否定词 + 短距核心词」模式）
_NEGATION_WORDS: tuple[str, ...] = (
    "不需要设置", "不设置", "不需要", "未设置", "不设", "未设", "未做",
    "未进行", "没有", "不做", "无需", "无须", "不用", "不必",
)
# "无"单独处理：只允许**紧邻**核心词（"无对照"），
# 否则会把"无机盐对照""无菌操作"这类构词误判成否定。
_NEGATION_CHAR = "无"


def _negation_patterns(cores: tuple[str, ...]) -> list[re.Pattern]:
    """为每个核心词构建「否定词 + 短距核心词」正则。"""
    gap = max(NEGATION_GAP, 0)
    patterns: list[re.Pattern] = []
    for core in cores:
        words = "|".join(re.escape(w) for w in _NEGATION_WORDS)
        patterns.append(re.compile(
            r"(?:" + words + r")[^。；;！!，,\n]{0," + str(gap) + r"}" + re.escape(core)
        ))
        # "无" 仅允许紧邻，避免构词误判
        patterns.append(re.compile(re.escape(_NEGATION_CHAR) + re.escape(core)))
    return patterns


_NEGATION_PATTERN_CACHE: dict[tuple[str, ...], list[re.Pattern]] = {}


def _has_negation(text: str, cores: tuple[str, ...]) -> tuple[bool, list[str]]:
    """判断文本是否明确否认某要素（如"未设对照""不需要设置对照组"）。

    用「否定词 + 短距核心词」模式而非穷举短语，可覆盖各种语序。
    返回 (是否否定, 命中的否定片段)。
    """
    if not text or not cores:
        return False, []
    patterns = _NEGATION_PATTERN_CACHE.get(cores)
    if patterns is None:
        patterns = _negation_patterns(cores)
        _NEGATION_PATTERN_CACHE[cores] = patterns
    hits: list[str] = []
    for pattern in patterns:
        for m in pattern.finditer(text):
            if m.group(0) not in hits:
                hits.append(m.group(0))
    return bool(hits), hits[:3]


@dataclass
class Finding:
    key: str
    name: str
    group: str
    severity: str
    detail: str
    impact: str
    advice: str
    hits: list[str] = field(default_factory=list)
    mentioned: bool = False   # 是否命中该要素关键词（与 severity 分离，便于核算提及率）

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class ReviewResult:
    findings: list[Finding]
    vague_phrases: list[str]
    char_count: int
    checked_items: int
    mentioned_items: int          # 「有实质正文」的命中项数（对外口径）
    mention_ratio: float          # 已提及项占比（不是"方案质量分"）
    too_short: bool               # 文本过短，可能不是完整方案
    truncated: bool               # 文本过长被截断，后半部分未参与检查
    simplified: bool = False      # 是否做过繁→简归一（原文未改动）
    keyword_hits: int = 0         # 含"只挂标题"的字面命中数（内部核算用）
    heading_only_items: list[str] = field(default_factory=list)  # 仅标题无内容的项名

    def to_dict(self) -> dict:
        d = asdict(self)
        d["findings"] = [f.to_dict() for f in self.findings]
        return d

    def counts(self) -> dict[str, int]:
        out = {MISSING: 0, SUGGEST: 0, CONFIRM: 0}
        for f in self.findings:
            out[f.severity] = out.get(f.severity, 0) + 1
        return out

    def by_group(self) -> dict[str, list[Finding]]:
        """按完整性 / 可复现性分组，供界面分栏展示。"""
        out: dict[str, list[Finding]] = {}
        for f in self.findings:
            out.setdefault(f.group, []).append(f)
        return out


def _hits(text: str, words: tuple[str, ...]) -> list[str]:
    return [w for w in words if w in text]


# 小标题行判定：形如「3 组别设置与对照设计」「## 材料与试剂」这种只挂标题、不写内容的行。
# 用于修正「提及率被目录标题刷高」——标题命中不等于该要素真的写了内容。
_HEADING_MAX_LEN = 30


def _is_heading_line(line: str) -> bool:
    """判断某行是否只是小标题（无实质正文）。

    仅当该行**很短**且**不以句末标点结束**、且**不含带单位的数值**时，
    才认定为标题行。宁可漏判（把标题当正文），也不把正文当标题。
    """
    s = (line or "").strip().strip("#").strip()
    if not s or len(s) > _HEADING_MAX_LEN:
        return False
    if s[-1] in "。；;！!：:":
        return False
    # 含带单位的数值多半是正文（"培养温度 37 ℃"），不当作标题
    if re.search(r"\d+\s*(?:℃|min|h|小时|分钟|%|r/min|rpm|g|mg|mL|L)", s):
        return False
    return True


def _mentioned_items(body: str) -> tuple[int, list[str]]:
    """统计「**含实质正文**的提及」项数，返回 (项数, 仅标题命中的项名)。

    与"命中关键词"的区别：若某要素的关键词**只**出现在孤立小标题行上
    （如只写了「材料与试剂」四个字而下面没有内容），不计入提及数。
    这样目录式方案不会靠标题刷高提及率。
    """
    lines = body.splitlines()
    # 只保留有实质内容（非标题行）的文本，用于二次确认
    substantive = "\n".join(ln for ln in lines if not _is_heading_line(ln))
    count = 0
    heading_only: list[str] = []
    for item in CHECKLIST:
        kw = item["keywords"]
        if not _hits(body, kw):
            continue
        if _hits(substantive, kw):
            count += 1
        else:
            heading_only.append(item["name"])
    return count, heading_only


def review(text: str) -> ReviewResult:
    """审查实验方案文本，返回结构化缺项清单。

    判定口径：关键词命中即视为「已提及」，未命中为「缺少说明」；
    命中笼统信号则升级为「建议补充」。**不判断内容正确性。**

    入口做繁→简归一（繁体方案可正常预审，原文不改动）；
    过短文本以 too_short 标记，超长文本按 MAX_REVIEW_CHARS 截断并以 truncated 标记，
    均不静默处理。
    """
    raw_body = (text or "").strip()
    body = to_simplified(raw_body)
    simplified = body != raw_body

    truncated = len(body) > MAX_REVIEW_CHARS
    body = body[:MAX_REVIEW_CHARS]
    too_short = len(body) < MIN_REVIEW_CHARS

    findings: list[Finding] = []
    mentioned_items = 0          # 关键词字面命中数（含只挂标题）
    substantive_items = 0        # 有实质内容的提及数（对外口径）
    heading_only_found: list[str] = []

    # 仅用于识别「只挂标题、无实质内容」的项名；
    # 提及数在下面的循环里按「关键词命中 且 非同标题项」逐项累计。
    _unused_count, heading_only_items = _mentioned_items(body)

    for item in CHECKLIST:
        hit_words = _hits(body, item["keywords"])
        # 两层否定判定：显式短语（兼容既有口径）+ 模式匹配（覆盖各种语序）
        explicit = tuple(item.get("negations", ()))
        explicit_hits = _hits(body, explicit)
        pattern_hit, pattern_hits = _has_negation(body, item.get("core", ()))
        negated = bool(explicit_hits) or pattern_hit
        if item.get("escalate"):
            # 安全类是「须专业人员确认」档：其"否定"通常是方案结论
            # （如"本实验不涉及致病菌，无需生物安全审批"），只否定某个子项，
            # 不能据此判定整项未提及——充分与否正属专业人员确认范围。
            # 因此安全项不做否定翻转，只要出现关键词即视为已提及。
            negated = False
        # 明确否认（"未设对照"）不算"已提及"——它恰恰说明该要素未被设置
        keyword_hit = bool(hit_words) and not negated
        heading_only = item["name"] in heading_only_items
        if keyword_hit:
            mentioned_items += 1
        # Finding.mentioned 表示「有实质提及」，因此仅有标题的不算
        mentioned = keyword_hit and not heading_only

        # 只挂标题（关键词命中但无实质内容）的项：记录项名用于如实说明
        if keyword_hit and heading_only:
            heading_only_found.append(item["name"])
        if keyword_hit and not heading_only:
            substantive_items += 1

        if not keyword_hit:
            severity = MISSING
            if negated:
                tokens = explicit_hits or pattern_hits
                detail = (
                    "方案中出现明确否认表述（" + "、".join(tokens)
                    + "），视为未设置该要素。"
                )
            else:
                detail = "方案中未提及该要素。"
        elif heading_only:
            # 只挂了小标题、下面没有实质内容：不能算"已提及"，
            # 否则通篇只列目录的方案会被刷成高提及率（不实）。
            severity = SUGGEST
            detail = "只有标题字样，未看到该要素的具体内容（疑似目录式写法）。"
        else:
            vague_hits = _hits(body, item.get("vague", ()))
            if vague_hits:
                severity = SUGGEST
                detail = (
                    f"已提及，但表述笼统（出现「{'、'.join(vague_hits)}」），"
                    "不足以让他人复现。"
                )
            elif item.get("escalate"):
                # 安全类：即使写全了也属专业人员确认范围，不由本模块判定充分性
                severity = CONFIRM
                detail = "已提及安全相关内容。是否充分、是否符合本校制度，需专业人员确认。"
            else:
                # 已充分提及：不构成问题，不进入问题清单
                continue

        if not mentioned and item.get("escalate"):
            # 安全项连提都没提：既缺项又需确认，按更高的确认档呈现
            severity = CONFIRM
            detail = "方案未提及安全事项。除需补充外，还须经专业人员确认合规要求。"

        findings.append(Finding(
            key=item["key"], name=item["name"], group=item["group"],
            severity=severity, detail=detail,
            impact=item["impact"], advice=item["advice"],
            hits=hit_words, mentioned=mentioned,
        ))

    # 按严重度排序：缺项优先，其次建议，最后确认；同档内完整性优先
    findings.sort(key=lambda f: (SEVERITY_ORDER.get(f.severity, 9), f.group != "完整性"))

    vague_found = [p for p in VAGUE_PHRASES if p in body]

    # 对外提及率只统计「有实质正文支撑」的项，避免目录式方案靠标题刷高
    return ReviewResult(
        findings=findings,
        vague_phrases=vague_found,
        char_count=len(raw_body),
        checked_items=len(CHECKLIST),
        mentioned_items=substantive_items,
        mention_ratio=round(substantive_items / len(CHECKLIST), 3),
        too_short=too_short,
        truncated=truncated,
        simplified=simplified,
        keyword_hits=mentioned_items,
        heading_only_items=heading_only_found,
    )


def summary_line(result: ReviewResult) -> str:
    c = result.counts()
    return (
        f"检查 {result.checked_items} 项：缺少 {c[MISSING]} 项 / 建议补充 {c[SUGGEST]} 项 / "
        f"需专业确认 {c[CONFIRM]} 项｜要素提及率 {result.mention_ratio:.0%}"
        f"（{result.mentioned_items}/{result.checked_items}）"
    )


def caveats(result: ReviewResult) -> list[str]:
    """返回本次审查需要随附的限定说明（供界面显式展示，避免误读为质量评分）。"""
    notes = [DISCLAIMER]
    if result.simplified:
        notes.append("方案含繁体字，已按简体口径做关键词匹配（原文未改动）。")
    if result.too_short:
        notes.append(
            f"本次文本仅 {result.char_count} 字，可能只是标题或片段而非完整方案，"
            "缺项提示仅供参考，请提交完整方案后重新预审。"
        )
    if result.truncated:
        notes.append(
            f"文本超过 {MAX_REVIEW_CHARS} 字，仅前 {MAX_REVIEW_CHARS} 字参与检查，"
            "后半部分未纳入，结果可能偏严。"
        )
    if result.heading_only_items:
        notes.append(
            "以下要素只出现标题字样、未见具体内容，已按「建议补充」处理、"
            "未计入提及率：" + "、".join(result.heading_only_items[:8])
            + ("等" if len(result.heading_only_items) > 8 else "") + "。"
        )
    return notes


# 输出时必须随附的边界声明
DISCLAIMER = (
    "本预审只判断方案文本「有没有提到」各必备要素，**不判断内容是否正确、设计是否科学**，"
    "也不构成实验可行性结论。涉及安全、伦理与生物安全的判断，请交由专业人员与本校制度确认。"
)
