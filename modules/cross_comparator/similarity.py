"""数据比对智能相似度匹配引擎（表级 + 字段级统一内核）.

设计目标：
1. 严格区分 100% 精确一致（默认勾选）与 50%–99% 近似匹配（人工确认，封顶 99%）；
2. 自动兼容跨库/跨层常见前后缀差异（如 ods_/dwd_/t_/tb_ 与 _df/_di/_his 等）及常见数仓缩写词元；
3. 支持低于阈值（默认 50%）自动过滤，并为每个源对象提供 Top-K 候选列表供界面下拉换选。
"""

from __future__ import annotations

import difflib
import re
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

from core.platform.dialects import clean_identifier_input

# 常见数仓/业务表层级前缀（可多层剥离，如 ods_t_cust_info -> cust_info）
_TABLE_PREFIXES: Set[str] = {
    "ods", "dwd", "dws", "ads", "dim", "dm", "dw", "edw", "edw1", "edw2",
    "stg", "stage", "tmp", "temp", "src", "tgt", "mid", "rpt", "app", "bi",
    "t", "tb", "tbl", "tab", "f", "v", "vw", "view", "mv",
    "cb", "core", "pub", "com", "ext", "his", "hist", "b", "m", "s", "r",
}

# 常见数仓表增量/全量/快照后缀
_TABLE_SUFFIXES: Set[str] = {
    "df", "di", "hf", "hi", "mf", "mi", "yf", "yi", "dd", "mm", "yy",
    "inc", "incr", "full", "all", "his", "hist", "history", "bak", "backup",
    "tmp", "temp", "new", "old", "snap", "snapshot", "day", "daily",
    "mon", "month", "dt", "v1", "v2", "v3", "v4", "copy", "test", "uat",
}

# 常见字段层级前缀（轻量剥离，避免破坏核心语义词）
_COL_PREFIXES: Set[str] = {
    "ods", "dwd", "dws", "ads", "dim", "stg", "tmp", "src", "tgt",
    "t", "f", "c", "col", "fld", "v",
}

# 常见数仓与金融/业务英文缩写归一化词典（用于词元级语义等价判定）
_TOKEN_SYNONYMS: Dict[str, str] = {
    "cust": "customer",
    "cst": "customer",
    "client": "customer",
    "acct": "account",
    "acc": "account",
    "nm": "name",
    "nam": "name",
    "no": "num",
    "nbr": "num",
    "number": "num",
    "cd": "code",
    "dt": "date",
    "tm": "time",
    "ts": "timestamp",
    "amt": "amount",
    "bal": "balance",
    "qty": "quantity",
    "cnt": "count",
    "pct": "percent",
    "rt": "rate",
    "lvl": "level",
    "typ": "type",
    "cat": "category",
    "cls": "class",
    "sts": "status",
    "stat": "status",
    "flg": "flag",
    "ind": "flag",
    "desc": "description",
    "rmk": "remark",
    "memo": "remark",
    "comm": "comment",
    "addr": "address",
    "tel": "phone",
    "mob": "phone",
    "mobile": "phone",
    "cert": "id",
    "ident": "id",
    "org": "org",
    "dept": "department",
    "emp": "employee",
    "usr": "user",
    "txn": "tx",
    "trans": "tx",
    "transaction": "tx",
    "prin": "principal",
    "int": "interest",
    "ovd": "overdue",
    "crdt": "credit",
    "lmt": "limit",
    "guar": "guarantee",
    "cur": "currency",
    "curr": "currency",
    "ccy": "currency",
    "exch": "exchange",
    "rpt": "report",
    "inf": "info",
    "dtl": "detail",
    "sum": "summary",
    "avg": "average",
    "min": "minimum",
    "max": "maximum",
    "chg": "change",
    "upd": "update",
    "crt": "create",
    "del": "delete",
    "exp": "expire",
    "eff": "effective",
    "mat": "maturity",
    "val": "value",
    "prd": "product",
    "prod": "product",
    "chnl": "channel",
    "pay": "payment",
    "repay": "repayment",
    "ln": "loan",
    "dep": "deposit",
    "corp": "corporate",
    "indiv": "individual",
    "pers": "personal",
    "vch": "voucher",
}

_DATE_SUFFIX_RE = re.compile(r"^(?:19|20)\d{4,6}$")
_CAMEL_SPLIT_RE = re.compile(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])")
_COMMENT_NOISE_RE = re.compile(r"[\s_\-:：（）()\[\]【】,.，。/\\;；|]+")


def normalize_comment_text(text: str) -> str:
    s = str(text or "").strip().lower()
    return _COMMENT_NOISE_RE.sub("", s)


def split_identifier_tokens(name: str) -> List[str]:
    """将下划线或驼峰标识拆分为小写词元列表."""
    raw = clean_identifier_input(name or "")
    if not raw:
        return []
    camel_spaced = _CAMEL_SPLIT_RE.sub("_", raw)
    parts = re.split(r"[^a-zA-Z0-9\u4e00-\u9fff]+", camel_spaced.lower())
    return [p for p in parts if p]


def strip_table_affixes(name: str) -> Tuple[str, List[str]]:
    """剥离表名中常见的数仓层级前缀与增量/全量/日期后缀，返回 (核心串, 核心词元)."""
    tokens = split_identifier_tokens(name)
    if not tokens:
        return "", []
    core = list(tokens)
    # 最多剥离 2 层常见前缀，保留至少 1 个词元
    stripped_pre = 0
    while len(core) > 1 and stripped_pre < 2 and core[0] in _TABLE_PREFIXES:
        core.pop(0)
        stripped_pre += 1
    # 最多剥离 2 层常见后缀（含日期后缀如 _202601），保留至少 1 个词元
    stripped_suf = 0
    while len(core) > 1 and stripped_suf < 2 and (
        core[-1] in _TABLE_SUFFIXES or bool(_DATE_SUFFIX_RE.match(core[-1]))
    ):
        core.pop()
        stripped_suf += 1
    return "_".join(core), core


def strip_column_affixes(name: str) -> Tuple[str, List[str]]:
    """剥离字段名中常见表层前缀，返回 (核心串, 核心词元)."""
    tokens = split_identifier_tokens(name)
    if not tokens:
        return "", []
    core = list(tokens)
    if len(core) > 1 and core[0] in _COL_PREFIXES:
        core.pop(0)
    return "_".join(core), core


def _canonical_token(tok: str) -> str:
    return _TOKEN_SYNONYMS.get(tok, tok)


def _token_pair_affinity(a: str, b: str) -> float:
    if a == b:
        return 1.0
    ca, cb = _canonical_token(a), _canonical_token(b)
    if ca == cb:
        return 0.96
    # 前缀缩写匹配，如 guar <-> guarantee, cust <-> customer
    shorter, longer = (ca, cb) if len(ca) <= len(cb) else (cb, ca)
    if len(shorter) >= 3 and longer.startswith(shorter):
        return 0.80 + 0.14 * (len(shorter) / len(longer))
    ratio = difflib.SequenceMatcher(None, ca, cb).ratio()
    return ratio if ratio >= 0.72 else 0.0


def soft_token_dice(tokens_a: Sequence[str], tokens_b: Sequence[str]) -> float:
    """带缩写归一化的双向最大加权词元 Dice 相似度 (0.0 ~ 1.0)."""
    if not tokens_a or not tokens_b:
        return 0.0
    # 贪心一对一匹配最高亲和度词元，防止单通用词重复计分
    pairs: List[Tuple[float, int, int]] = []
    for i, ta in enumerate(tokens_a):
        for j, tb in enumerate(tokens_b):
            aff = _token_pair_affinity(ta, tb)
            if aff > 0.0:
                pairs.append((aff, i, j))
    if not pairs:
        return 0.0
    pairs.sort(key=lambda x: x[0], reverse=True)
    used_a: Set[int] = set()
    used_b: Set[int] = set()
    matched_weight = 0.0
    for aff, i, j in pairs:
        if i in used_a or j in used_b:
            continue
        used_a.add(i)
        used_b.add(j)
        matched_weight += aff
    return (2.0 * matched_weight) / (len(tokens_a) + len(tokens_b))


def comment_similarity(comment_a: str, comment_b: str) -> float:
    """计算中文/文本注释相似度（长度不足 2 返回 0）."""
    na = normalize_comment_text(comment_a)
    nb = normalize_comment_text(comment_b)
    if len(na) < 2 or len(nb) < 2:
        return 0.0
    if na == nb:
        return 1.0
    seq = difflib.SequenceMatcher(None, na, nb).ratio()
    # 中文字符级 Dice 补充（抗语序微调）
    sa, sb = set(na), set(nb)
    dice = (2.0 * len(sa & sb)) / max(1, len(sa) + len(sb))
    return max(seq, 0.55 * seq + 0.45 * dice)


def compute_table_similarity(
    source_table: str,
    target_table: str,
    *,
    source_comment: str = "",
    target_comment: str = "",
) -> Tuple[int, str, str]:
    """计算两张表的混合相似度，返回 (score_0_100, match_tier, match_reason).

    - 100: 严格同名（忽略大小写/引号），match_tier = "exact"
    - 70~99: 高相似（含去前后缀核心名完全一致、词元高重合），match_tier = "high"
    - 50~69: 中等相似（供人工判断），match_tier = "medium"
    - <50: 低相似，match_tier = "low"
    """
    raw_s = clean_identifier_input(source_table or "").lower()
    raw_t = clean_identifier_input(target_table or "").lower()
    if not raw_s or not raw_t:
        return 0, "low", ""

    if raw_s == raw_t:
        return 100, "exact", "表名完全一致"

    raw_seq = difflib.SequenceMatcher(None, raw_s, raw_t).ratio()
    core_s, core_toks_s = strip_table_affixes(raw_s)
    core_t, core_toks_t = strip_table_affixes(raw_t)
    full_toks_s = split_identifier_tokens(raw_s)
    full_toks_t = split_identifier_tokens(raw_t)

    # 1. 去前后缀核心名完全一致（如 ods_cust_info <-> dwd_cust_info_df）
    if core_s and core_t and core_s == core_t:
        score = int(round(min(98.0, 88.0 + 10.0 * raw_seq)))
        return score, "high", "去前后缀核心名一致"

    core_seq = difflib.SequenceMatcher(None, core_s, core_t).ratio() if (core_s and core_t) else 0.0
    core_compact_s = core_s.replace("_", "")
    core_compact_t = core_t.replace("_", "")
    compact_seq = (
        difflib.SequenceMatcher(None, core_compact_s, core_compact_t).ratio()
        if (core_compact_s and core_compact_t)
        else 0.0
    )
    tok_dice = max(
        soft_token_dice(core_toks_s, core_toks_t),
        soft_token_dice(full_toks_s, full_toks_t) * 0.95,
    )

    # 综合表名相似度：兼顾词元重合与字符编辑距离
    blended_core = 0.52 * tok_dice + 0.48 * max(core_seq, compact_seq)
    name_sim = max(
        raw_seq * 0.96,
        blended_core * 0.97,
        tok_dice * 0.93,
        compact_seq * 0.90,
    )
    score = int(round(min(99.0, name_sim * 100.0)))

    # 轻微参考表中文注释（仅在表名已有基础关联时做辅助加分，不以纯注释硬配毫不相干的表名）
    c_sim = comment_similarity(source_comment, target_comment)
    reason = ""
    if c_sim >= 0.70 and name_sim >= 0.35:
        boosted = int(round(min(95.0, name_sim * 86.0 + c_sim * 16.0)))
        if boosted > score:
            score = boosted
            reason = "表名与注释综合相似"

    if not reason:
        if tok_dice >= 0.75:
            reason = "核心词元高重合"
        elif max(core_seq, compact_seq) >= 0.72:
            reason = "去前后缀表名相似"
        elif tok_dice >= 0.50:
            reason = "部分词元/缩写相似"
        else:
            reason = "表名字符相似"

    score = max(0, min(99, score))
    tier = "high" if score >= 70 else ("medium" if score >= 50 else "low")
    return score, tier, reason


def compute_column_similarity(
    source_col: Dict[str, Any],
    target_col: Dict[str, Any],
    *,
    source_std_code: str = "",
    target_std_code: str = "",
) -> Tuple[int, str, str, str]:
    """计算两个字段的混合相似度，返回 (score_0_100, match_tier, match_reason, lineage_source).

    - 100: 同非空数据标准编号 或 字段名完全一致（默认勾选）
    - 70~99: 高相似（去前缀一致 / 词元高重合 / 中文注释完全一致）
    - 50~69: 中等相似（供人工判断）
    - <50: 低相似
    """
    s_code = str(source_std_code or "").strip()
    t_code = str(target_std_code or "").strip()
    if s_code and t_code and s_code == t_code:
        return 100, "exact", f"同数据标准 ({s_code})", "standard"

    raw_s = clean_identifier_input(str(source_col.get("column_name") or "")).lower()
    raw_t = clean_identifier_input(str(target_col.get("column_name") or "")).lower()
    if not raw_s or not raw_t:
        return 0, "low", "", "auto_name"

    if raw_s == raw_t:
        return 100, "exact", "字段名完全一致", "auto_name"

    raw_seq = difflib.SequenceMatcher(None, raw_s, raw_t).ratio()
    core_s, core_toks_s = strip_column_affixes(raw_s)
    core_t, core_toks_t = strip_column_affixes(raw_t)
    full_toks_s = split_identifier_tokens(raw_s)
    full_toks_t = split_identifier_tokens(raw_t)

    if core_s and core_t and core_s == core_t:
        score = int(round(min(98.0, 90.0 + 8.0 * raw_seq)))
        return score, "high", "去前缀字段名一致", "auto_name"

    core_seq = difflib.SequenceMatcher(None, core_s, core_t).ratio() if (core_s and core_t) else 0.0
    compact_s = core_s.replace("_", "")
    compact_t = core_t.replace("_", "")
    compact_seq = (
        difflib.SequenceMatcher(None, compact_s, compact_t).ratio()
        if (compact_s and compact_t)
        else 0.0
    )
    tok_dice = max(
        soft_token_dice(core_toks_s, core_toks_t),
        soft_token_dice(full_toks_s, full_toks_t) * 0.96,
    )

    name_sim = max(
        raw_seq * 0.96,
        (0.55 * tok_dice + 0.45 * max(core_seq, compact_seq)) * 0.97,
        tok_dice * 0.95,
        compact_seq * 0.91,
    )
    name_score = int(round(min(99.0, name_sim * 100.0)))

    s_comm = str(source_col.get("column_comment") or "")
    t_comm = str(target_col.get("column_comment") or "")
    c_sim = comment_similarity(s_comm, t_comm)

    # 中文注释精确一致（如 open_dt「开户日期」<-> open_date「开户日期」）
    if c_sim >= 0.99:
        comm_score = int(round(min(96.0, max(85.0, name_score + 6.0))))
        if comm_score >= name_score:
            return comm_score, "high", "中文注释完全一致", "auto_comment"

    score = name_score
    lineage_src = "auto_name"
    reason = ""

    if c_sim >= 0.60:
        combo = int(round(min(94.0, max(name_sim * 62.0 + c_sim * 36.0, c_sim * 80.0))))
        if combo > score:
            score = combo
            lineage_src = "auto_comment" if name_score < 50 else "auto_name"
            reason = "中文注释相似" if name_score < 50 else "字段名与注释综合相似"

    if not reason:
        if tok_dice >= 0.75:
            reason = "字段词元高重合"
        elif tok_dice >= 0.50:
            reason = "词元/缩写相似"
        else:
            reason = "字段名字符相似"

    score = max(0, min(99, score))
    tier = "high" if score >= 70 else ("medium" if score >= 50 else "low")
    return score, tier, reason, lineage_src


def match_tables_by_similarity(
    source_tables: List[Dict[str, Any]],
    target_tables: List[Dict[str, Any]],
    *,
    same_connection: bool = False,
    existing_pairs: Optional[Set[Tuple[str, str, str, str]]] = None,
    min_similarity: int = 50,
    limit: int = 200,
    top_k: int = 3,
) -> Dict[str, Any]:
    """按表名相似度对源表和目标表做全局贪心匹配并输出 Top-K 候选.

    返回：
    - suggestions: 按 (score desc, source_table asc) 排序的匹配建议列表（仅保留 >= min_similarity）
    - filtered_out_count: 未达到最低阈值被忽略的源表数
    - summary: exact_count / high_count / medium_count
    """
    threshold = max(0, min(100, int(min_similarity)))
    ex_set = existing_pairs or set()
    max_items = max(1, min(500, int(limit or 200)))
    k_cap = max(1, min(5, int(top_k or 3)))

    # 为每张源表计算所有 >= threshold 的候选目标表
    all_scored_per_src: List[Tuple[int, Dict[str, Any], List[Dict[str, Any]]]] = []
    filtered_out = 0

    for s_idx, s in enumerate(source_tables):
        s_sch = str(s.get("schema_name") or "")
        s_tbl = str(s.get("table_name") or "")
        s_comm = str(s.get("table_comment") or "")
        sn = clean_identifier_input(s_tbl).lower()
        if not sn:
            continue

        cands: List[Dict[str, Any]] = []
        for t in target_tables:
            t_sch = str(t.get("schema_name") or "")
            t_tbl = str(t.get("table_name") or "")
            if same_connection and t_sch.lower() == s_sch.lower() and t_tbl.lower() == s_tbl.lower():
                continue
            t_comm = str(t.get("table_comment") or "")
            sc, tier, reason = compute_table_similarity(
                s_tbl,
                t_tbl,
                source_comment=s_comm,
                target_comment=t_comm,
            )
            if sc < threshold:
                continue
            already = (
                clean_identifier_input(s_sch).lower(),
                sn,
                clean_identifier_input(t_sch).lower(),
                clean_identifier_input(t_tbl).lower(),
            ) in ex_set
            cands.append(
                {
                    "target_schema": t_sch,
                    "target_table": t_tbl,
                    "target_comment": t_comm,
                    "similarity": sc,
                    "match_tier": tier,
                    "match_reason": reason,
                    "already_exists": already,
                    "_same_schema": 1 if (s_sch.lower() == t_sch.lower() and not same_connection) else 0,
                    "_len_diff": abs(len(s_tbl) - len(t_tbl)),
                }
            )
        if not cands:
            filtered_out += 1
            continue
        cands.sort(
            key=lambda x: (-x["similarity"], -x["_same_schema"], x["_len_diff"], x["target_table"].lower())
        )
        all_scored_per_src.append((s_idx, s, cands))

    # 全局按最高分优先认领目标表（确保 100% 精确同名绝不被其它表抢占）
    all_scored_per_src.sort(
        key=lambda item: (
            -item[2][0]["similarity"],
            item[2][0]["already_exists"],
            str(item[1].get("table_name") or "").lower(),
        )
    )

    used_targets: Set[Tuple[str, str]] = set()
    suggestions: List[Dict[str, Any]] = []
    exact_cnt = 0
    high_cnt = 0
    medium_cnt = 0

    for _s_idx, s, cands in all_scored_per_src:
        s_sch = str(s.get("schema_name") or "")
        s_tbl = str(s.get("table_name") or "")
        s_comm = str(s.get("table_comment") or "")

        # 优先挑选尚未被更高分认领的目标表；若全部被认领但仍有候选则保留首个供人工决定
        best = None
        for c in cands:
            tk = (c["target_schema"].lower(), c["target_table"].lower())
            if tk not in used_targets:
                best = c
                used_targets.add(tk)
                break
        if best is None:
            # 所有 >= threshold 候选都已被更高分源表占用；若最高分 >= 70 仍允许用户看候选，否则跳过
            if cands[0]["similarity"] >= 70:
                best = cands[0]
            else:
                filtered_out += 1
                continue

        # 构造 Top-K 候选（把 best 排在第一位）
        ordered_top: List[Dict[str, Any]] = [best]
        for c in cands:
            if c is best:
                continue
            if len(ordered_top) >= k_cap:
                break
            ordered_top.append(c)

        top_clean = [
            {
                "target_schema": c["target_schema"],
                "target_table": c["target_table"],
                "target_comment": c["target_comment"],
                "similarity": c["similarity"],
                "match_tier": c["match_tier"],
                "match_reason": c["match_reason"],
                "already_exists": c["already_exists"],
            }
            for c in ordered_top
        ]

        sim = best["similarity"]
        tier = best["match_tier"]
        if sim == 100:
            exact_cnt += 1
        elif sim >= 70:
            high_cnt += 1
        else:
            medium_cnt += 1

        suggestions.append(
            {
                "source_schema": s_sch,
                "source_table": s_tbl,
                "source_comment": s_comm,
                "target_schema": best["target_schema"],
                "target_table": best["target_table"],
                "target_comment": best["target_comment"],
                "similarity": sim,
                "match_tier": tier,
                "match_reason": best["match_reason"],
                "default_checked": bool(sim == 100 and not best["already_exists"]),
                "already_exists": bool(best["already_exists"]),
                "candidates": top_clean,
            }
        )
        if len(suggestions) >= max_items:
            break

    suggestions.sort(
        key=lambda x: (-x["similarity"], x["already_exists"], x["source_table"].lower())
    )
    return {
        "suggestions": suggestions,
        "filtered_out_count": filtered_out,
        "min_similarity": threshold,
        "summary": {
            "exact_count": exact_cnt,
            "high_count": high_cnt,
            "medium_count": medium_cnt,
        },
    }


def match_columns_by_similarity(
    source_columns: List[Dict[str, Any]],
    target_columns: List[Dict[str, Any]],
    *,
    existing_pairs: Optional[List[Dict[str, Any]]] = None,
    src_std_map: Optional[Dict[str, str]] = None,
    tgt_std_map: Optional[Dict[str, str]] = None,
    min_similarity: int = 50,
    top_k: int = 3,
) -> Dict[str, Any]:
    """按混合相似度对未配对字段做全局贪心匹配并输出 Top-K 候选."""
    threshold = max(0, min(100, int(min_similarity)))
    k_cap = max(1, min(5, int(top_k or 3)))
    s_std = {k.lower(): v for k, v in (src_std_map or {}).items() if v}
    t_std = {k.lower(): v for k, v in (tgt_std_map or {}).items() if v}

    used_src: Set[str] = set()
    used_tgt: Set[str] = set()
    preserved: List[Dict[str, Any]] = []
    for ep in existing_pairs or []:
        sc = clean_identifier_input(str(ep.get("source_col") or "")).lower()
        tc = clean_identifier_input(str(ep.get("target_col") or "")).lower()
        if sc and tc:
            used_src.add(sc)
            used_tgt.add(tc)
            preserved.append(dict(ep))

    rem_src = [
        c for c in source_columns
        if clean_identifier_input(str(c.get("column_name") or "")).lower() not in used_src
    ]
    rem_tgt = [
        c for c in target_columns
        if clean_identifier_input(str(c.get("column_name") or "")).lower() not in used_tgt
    ]

    # 仅 1:1 唯一标准号才触发同标准 100%
    src_std_cnt: Dict[str, int] = {}
    tgt_std_cnt: Dict[str, int] = {}
    for sc in rem_src:
        code = s_std.get(clean_identifier_input(str(sc.get("column_name") or "")).lower(), "")
        if code:
            src_std_cnt[code] = src_std_cnt.get(code, 0) + 1
    for tc in rem_tgt:
        code = t_std.get(clean_identifier_input(str(tc.get("column_name") or "")).lower(), "")
        if code:
            tgt_std_cnt[code] = tgt_std_cnt.get(code, 0) + 1

    scored_src: List[Tuple[Dict[str, Any], List[Dict[str, Any]]]] = []
    filtered_out = 0
    for sc in rem_src:
        s_name = clean_identifier_input(str(sc.get("column_name") or ""))
        if not s_name:
            continue
        s_code = s_std.get(s_name.lower(), "")
        eff_s_code = s_code if (s_code and src_std_cnt.get(s_code) == 1) else ""

        cands: List[Dict[str, Any]] = []
        for tc in rem_tgt:
            t_name = clean_identifier_input(str(tc.get("column_name") or ""))
            if not t_name:
                continue
            t_code = t_std.get(t_name.lower(), "")
            eff_t_code = t_code if (t_code and tgt_std_cnt.get(t_code) == 1) else ""
            sim, tier, reason, lin_src = compute_column_similarity(
                sc, tc, source_std_code=eff_s_code, target_std_code=eff_t_code
            )
            if sim < threshold:
                continue
            cands.append(
                {
                    "target_col": t_name,
                    "target_type": str(tc.get("data_type") or ""),
                    "target_comment": str(tc.get("column_comment") or ""),
                    "target_std_code": t_code,
                    "target_is_key": bool(tc.get("is_key")),
                    "similarity": sim,
                    "match_tier": tier,
                    "match_reason": reason,
                    "lineage_source": lin_src,
                    "_len_diff": abs(len(s_name) - len(t_name)),
                }
            )
        if not cands:
            filtered_out += 1
            continue
        cands.sort(key=lambda x: (-x["similarity"], x["_len_diff"], x["target_col"].lower()))
        scored_src.append((sc, cands))

    scored_src.sort(key=lambda item: (-item[1][0]["similarity"], str(item[0].get("column_name") or "").lower()))

    claimed_tgt: Set[str] = set()
    new_matches: List[Dict[str, Any]] = []
    exact_cnt = 0
    high_cnt = 0
    medium_cnt = 0

    for sc, cands in scored_src:
        s_name = clean_identifier_input(str(sc.get("column_name") or ""))
        s_code = s_std.get(s_name.lower(), "")
        best = None
        for c in cands:
            if c["target_col"].lower() not in claimed_tgt:
                best = c
                claimed_tgt.add(c["target_col"].lower())
                break
        if best is None:
            filtered_out += 1
            continue

        top_cands = [best]
        for c in cands:
            if c is best:
                continue
            if len(top_cands) >= k_cap:
                break
            top_cands.append(c)

        sim = best["similarity"]
        if sim == 100:
            exact_cnt += 1
        elif sim >= 70:
            high_cnt += 1
        else:
            medium_cnt += 1

        new_matches.append(
            {
                "source_col": s_name,
                "source_type": str(sc.get("data_type") or ""),
                "source_comment": str(sc.get("column_comment") or ""),
                "target_col": best["target_col"],
                "target_type": best["target_type"],
                "target_comment": best["target_comment"],
                "source_std_code": s_code,
                "target_std_code": best["target_std_code"],
                "lineage_source": best["lineage_source"],
                "similarity": sim,
                "confidence": round(sim / 100.0, 4),
                "match_tier": best["match_tier"],
                "match_reason": best["match_reason"],
                "default_checked": bool(sim == 100),
                "is_key": bool(sc.get("is_key") or best["target_is_key"]),
                "candidates": [
                    {
                        "target_col": c["target_col"],
                        "target_type": c["target_type"],
                        "target_comment": c["target_comment"],
                        "target_std_code": c["target_std_code"],
                        "similarity": c["similarity"],
                        "match_tier": c["match_tier"],
                        "match_reason": c["match_reason"],
                        "lineage_source": c["lineage_source"],
                    }
                    for c in top_cands
                ],
            }
        )

    new_matches.sort(key=lambda x: (-x["similarity"], x["source_col"].lower()))
    return {
        "pairings": preserved + new_matches,
        "suggestions": new_matches,
        "filtered_out_count": filtered_out,
        "min_similarity": threshold,
        "summary": {
            "exact_count": exact_cnt,
            "high_count": high_cnt,
            "medium_count": medium_cnt,
        },
    }
