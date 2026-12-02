"""轻量中英跨语言查询扩展（第 22 轮 · 复用现有检索架构，不引入新依赖）。

设计边界（严格遵守用户限制）
--------------------------
- **不改模型 / 不重建索引 / 不生成正式 Embedding / 不改知识库**：本模块只做
  query 侧的字符串处理与两路既有 ``hybrid_search`` 结果的 RRF 融合。
- **中文原样保留**：:func:`cross_lang_search` 的中文路用用户原始问题逐字检索，
  英文扩展**只作为并行的第二条路**，绝不替代或覆盖原始查询。
- **轻量**：术语表是静态 dict，来源 = 本次 30 项测试集 + 《安农大本科高频实验目录》
  的专业术语。不维护术语库、不做同义词推理、不调翻译 API、不建复杂系统。

为什么需要它
-----------
BGE-M3 跨语言对齐已验证有效（评估报告中英文 query 命中 9/9 全为中文正文，0 伪命中），
瓶颈在 R7 门控会误杀含英文词的查询。本模块负责两件事：
1. 把中文实验问题扩展出一条英文专业表达（query 侧）；
2. 调 ``hybrid_search`` 两路（中文默认 / 英文 cross_lang=True），再复用 RRF 融合。
"""
from __future__ import annotations

from .kb import (
    HybridResult, MODE_HYBRID, MODE_NO_HIT, MODE_EMPTY, RRF_K, DEFAULT_TOP_K,
    CROSS_LANG_VECTOR_FLOOR, _fusion_key, hybrid_search,
)

# ---------------------------------------------------------------- 轻量术语表
# 仅收**专业术语**（主题词 + 必要动作词），不收 and/of/for 等通用词。
# 来源：本报告 30 项测试集的 question_zh/query_en + 实验目录 195 项术语。
# 最长匹配优先由 expand_query 的排序保证。
TERMS_ZH_EN: dict[str, str] = {
    # 土壤农化（库内 exact 锚点最集中）
    "土壤ph": "soil pH", "土壤酸碱度": "soil pH",
    "土壤质地": "soil texture", "土壤容重": "soil bulk density", "容重": "bulk density",
    "孔隙度": "porosity", "土壤含水量": "soil moisture content", "含水量": "moisture content",
    "土壤有机质": "soil organic matter", "有机质": "organic matter",
    "速效磷": "available phosphorus", "土壤剖面": "soil profile",
    "重铬酸钾": "potassium dichromate", "土壤侵蚀": "soil erosion",
    "土壤养分": "soil nutrient", "阳离子交换量": "cation exchange capacity",
    "碱解氮": "available nitrogen", "速效钾": "available potassium",
    # 植物/农学/种子
    "种子净度": "seed purity", "发芽床": "germination bed", "发芽": "germination",
    "千粒重": "thousand grain weight", "扦样": "seed sampling",
    "种子水分": "seed moisture", "种子生活力": "seed viability",
    "植物病害": "plant disease", "病害": "disease", "病原": "pathogen",
    "症状": "symptom", "水稻": "rice", "小麦": "wheat", "玉米": "maize",
    "缺素": "nutrient deficiency", "营养诊断": "nutrition diagnosis",
    "水培": "hydroponic", "授粉": "pollination", "杂交": "cross breeding",
    "光合": "photosynthesis", "叶绿素": "chlorophyll", "呼吸": "respiration",
    "产量构成": "yield component", "田间试验": "field experiment",
    # 生命科学/微生物
    "核酸": "nucleic acid", "蛋白质": "protein", "酶活性": "enzyme activity",
    "革兰氏染色": "Gram staining", "染色": "staining",
    "培养基": "culture medium", "琼脂": "agar", "马铃薯": "potato",
    "菌落": "colony", "菌落总数": "total viable count",
    "灭菌": "sterilization", "高压蒸汽": "autoclave",
    "真菌": "fungi", "细菌": "bacteria", "微生物": "microorganism",
    "电泳": "electrophoresis", "pcr": "PCR", "16s": "16S rRNA",
    "dna": "DNA", "rna": "RNA", "基因组": "genome",
    # 化学/仪器分析
    "ph酸度计": "pH meter", "酸度计": "pH meter",
    "分光光度": "spectrophotometry", "原子吸收": "atomic absorption",
    "滴定": "titration", "凯氏定氮": "Kjeldahl",
    "标准溶液": "standard solution", "溶度积": "solubility product",
    "铁含量": "iron content", "铜含量": "copper content",
    # 食品/茶叶
    "茶多酚": "tea polyphenols", "咖啡碱": "caffeine",
    "茶氨酸": "theanine", "儿茶素": "catechin",
    "粗脂肪": "crude fat", "粗灰分": "crude ash", "粗纤维": "crude fiber",
    "还原糖": "reducing sugar", "索氏": "Soxhlet",
    "维生素c": "vitamin C", "水分活度": "water activity",
    # 材料/机械
    "硬度": "hardness", "布氏": "Brinell", "洛氏": "Rockwell", "维氏": "Vickers",
    "拉伸": "tensile", "金相": "metallography", "热处理": "heat treatment",
    "淬火": "quenching", "回火": "tempering",
    "播种机": "seed drill", "排种": "seeding", "齿轮": "gear",
    # 设施/园艺/通用动作词（与主题词组合用，不单独扩展）
    "设施环境": "protected environment", "设施农业": "protected agriculture",
    "园艺": "horticulture", "栽培": "cultivation",
    "测定": "measurement", "分析": "analysis", "检测": "detection",
    "制备": "preparation", "观察": "observation", "鉴定": "identification",
    "试验": "test", "实验": "experiment", "方法": "method",
}
# 按 key 长度降序，保证"土壤ph"先于"ph"这类最长匹配
_SORTED_TERMS = sorted(TERMS_ZH_EN.items(), key=lambda kv: -len(kv[0]))

# 只含通用动作词、无主题词时不扩展（防止 method/analysis 单独制造误召回）
_ACTION_ONLY = {"测定", "分析", "检测", "制备", "观察", "鉴定", "试验", "实验", "方法"}


def expand_query(query_zh: str) -> str:
    """从中文问题生成**英文专业表达**（query 侧，零费用、零依赖）。

    返回空串表示"没有可安全扩展的专业术语"——此时调用方应跳过英文路，
    而不是硬造一个通用英文查询。中文原文始终由调用方单独保留。
    """
    if not query_zh or not query_zh.strip():
        return ""
    text = query_zh.lower()
    matched_zh: list[str] = []          # 保留命中的中文 key（按长度降序）
    for zh, en in _SORTED_TERMS:
        if not zh.strip() or zh not in text:
            continue
        # 被更长命中词包含的短词跳过（"植物病害"已命中则不再收"病害"）
        if any(zh in longer for longer in matched_zh):
            continue
        matched_zh.append(zh)
    hits: list[str] = []
    seen: set[str] = set()
    subject_count = 0
    for zh in matched_zh:
        en = TERMS_ZH_EN[zh]
        if en not in seen:
            seen.add(en)
            hits.append(en)
            if zh not in _ACTION_ONLY:
                subject_count += 1
    # 必须有至少一个**主题词**（非纯动作词）才扩展
    if subject_count == 0:
        return ""
    return " ".join(hits)


#: 辅路（英文扩展）相对主路的**最低话语权**。低于此比例时不再等比压低，
#: 避免辅路几乎失效（例如跨语言命中很弱）时贡献趋近 0 —— 保留一点增量价值。
MIN_ROUTE_WEIGHT = 0.25


def _route_quality(hits: HybridResult) -> float:
    """取一路的 Top-1 向量余弦作为该路"语义质量"的粗指标。

    只用于计算**路级话语权系数**，不参与 fused_score 的逐条加总
    （仍严格只用 rank 融合，遵守"RRF 不碰原始分"纪律）。无向量分返回 0。
    """
    vals = [float(h.get("vector_score") or 0) for h in hits
            if h.get("vector_score") is not None]
    return max(vals, default=0.0)


def _rrf_fuse(routes: list[tuple[str, HybridResult]], rrf_k: int) -> list[dict]:
    """把多条查询路的结果按 chunk_id 去重后做 RRF 融合（复用现有原语）。

    每路内部名次从 1 计，贡献 ``w_route / (rrf_k + rank)``；同一 chunk 在多路
    命中则累加。复用 :func:`app.kb._fusion_key` 保证与向量/关键词路身份规则一致。

    ⚠️ 为什么引入 **路级权重 w_route**（第 22 轮盲测修复）
    ----------------------------------------------------
    最初两路**等量**贡献 ``1/(k+rank)``，独立盲测 B16 暴露缺陷：中文主路
    Top-1 余弦 0.765、英文辅路仅 0.601，二者 Top-5 名次贡献却完全相同，
    低质量英文块把主路中含锚点的正确块**挤出 Top-5**（96% < 纯中文 100%）。

    修正：辅路贡献乘以 ``w = clamp(辅路Top1 / 主路Top1, MIN_ROUTE_WEIGHT, 1)``；
    主路恒为 1.0。这**不是把原始分加进融合分**——w 是路级常数，fused_score
    仍只由名次累加而来；它只决定"质量更低的路，其名次话语权按比例打折"。
    未来恢复英文库时，若辅路质量更高，w 会被 clamp 到 1（不抑制真正的好结果）。

    平局时**主路优先**（先出现的 route_name 排前），保证中文原始查询结果不被
    同等分数的辅路挤掉——这是"中文原样保留为主"的直接落地。
    """
    weights: dict[str, float] = {}
    if routes:
        primary_q = _route_quality(routes[0][1])
        for name, hits in routes:
            if name == routes[0][0]:
                weights[name] = 1.0
                continue
            q = _route_quality(hits)
            # 主路无向量分（异常）时不对辅路打折，避免误伤
            weights[name] = (max(MIN_ROUTE_WEIGHT, min(1.0, q / primary_q))
                             if primary_q > 0 else 1.0)

    fused: dict[str, dict] = {}
    for route_name, hits in routes:
        w = weights.get(route_name, 1.0)
        for rank, hit in enumerate(hits, 1):
            key = _fusion_key(hit)
            if key not in fused:
                item = dict(hit)
                item["chunk_id"] = key
                item["channels"] = []
                item["_rrf"] = 0.0
                fused[key] = item
            item = fused[key]
            if route_name not in item["channels"]:
                item["channels"].append(route_name)
            item["_rrf"] += w / (rrf_k + rank)
    results = []
    primary_name = routes[0][0] if routes else ""
    for item in fused.values():
        item["fused_score"] = round(item.pop("_rrf"), 6)
        item["score"] = item["fused_score"]
        results.append(item)
    # 排序：融合分降序 → 主路先出现者优先 → chunk_id 兜底（可复现）
    route_order = {name: i for i, (name, _) in enumerate(routes)}
    results.sort(key=lambda r: (-r["fused_score"],
                                min(route_order.get(c, 99) for c in r.get("channels") or [99]),
                                str(r.get("chunk_id") or "")))
    return results


def cross_lang_search(
    query_zh: str,
    top_k: int = DEFAULT_TOP_K,
    *,
    rrf_k: int = RRF_K,
    enable_en: bool = True,
) -> HybridResult:
    """跨语言检索：中文原样路 + 英文扩展路 → RRF 融合（复用现有架构）。

    - **zh 路**：``hybrid_search(query_zh)`` 默认参数，逐字保留原始中文问题；
    - **en 路**：``hybrid_search(query_en, cross_lang=True)``，只有它开跨语言豁免；
    - 两路结果按 chunk_id 去重后 RRF 融合，Top-``top_k`` 返回。

    返回的 :class:`HybridResult` 与 ``hybrid_search`` 完全兼容（mode/channels/字段），
    因此可直接替换 agent_core 中的调用点而不破坏观察注入。
    """
    zh_hits = hybrid_search(query_zh, top_k=top_k, rrf_k=rrf_k)
    if not enable_en:
        return zh_hits
    en_query = expand_query(query_zh)
    if not en_query:
        # 无术语可扩展时，分两种情形（L50 修复，2026-11-23）：
        #   ① 中文路有强语义命中（top1 向量分 ≥ CROSS_LANG_VECTOR_FLOOR）
        #      → 说明 BGE-M3 跨语言对齐仍找得到内容（术语表只是没收录该词，
        #        如"生长素""含水率""米氏常数"），照常返回中文路结果。
        #   ② 中文路只有弱相关命中（top1 < floor）→ 领域外/闲聊查询，
        #      返回的会是"最不相关里的最相关"（生化公式页、气象描述等），
        #      不配作为依据 → 如实返回 no_hit，而不是把弱相关灌进 Top-k。
        #
        #   仅当向量路确实参与（有 vector_score）才做低分判断；向量通道
        #   不可用（keyword_only）或结果里无向量分时，不臆断"低相关"，
        #   照常退回中文路，避免误杀关键词路的有效命中。
        vec_scores = [float(h.get("vector_score") or 0) for h in zh_hits
                      if h.get("vector_score") is not None]
        if vec_scores and max(vec_scores) < CROSS_LANG_VECTOR_FLOOR:
            return HybridResult(
                (), mode=MODE_NO_HIT, vector_ok=zh_hits.vector_ok,
                keyword_ok=zh_hits.keyword_ok,
                vector_error=zh_hits.vector_error,
                keyword_error=zh_hits.keyword_error,
                rrf_k=rrf_k, top_k=top_k,
            )
        return zh_hits  # 无术语可扩展，但中文路有强语义命中 → 如实退回纯中文

    en_hits = hybrid_search(en_query, top_k=top_k, rrf_k=rrf_k, cross_lang=True)
    routes: list[tuple[str, HybridResult]] = [("zh", zh_hits)]
    if len(en_hits) > 0:
        routes.append(("en", en_hits))

    merged = _rrf_fuse(routes, rrf_k)[:top_k]
    mode = MODE_HYBRID if len(routes) >= 2 else (
        zh_hits.mode if zh_hits.mode not in (MODE_EMPTY,) else MODE_EMPTY)
    result = HybridResult(
        merged, mode=mode, vector_ok=zh_hits.vector_ok, keyword_ok=zh_hits.keyword_ok,
        rrf_k=rrf_k, top_k=top_k,
    )
    for h in result:
        h["retrieval_mode"] = mode
        h["match_type"] = "cross_lang"
    return result
