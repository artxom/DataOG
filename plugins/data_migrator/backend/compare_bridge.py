"""Data.O.G「数据对比」共享映射零耦合只读桥接器与本地智能配对引擎 (compare_bridge.py).

严格遵守 Data.O.G 4.0 插件零互引红线：
- 严禁导入 `modules.cross_comparator`；
- 仅通过 `ctx.store.module_db(scope="workspace")` 只读访问平台 Layer 3 共享工作区表
  (`cmp_links` / `cross_table_bindings` / `cross_column_bindings` / `field_standard_bindings`)；
- 在未初始化上述表的最小离线 SDK 沙箱中优雅降级为空，绝不抛出未建表异常。
"""

from __future__ import annotations

import difflib
import json
import re
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

from core.platform.context import PlatformContext

_QUOTE_STRIP_CHARS = '"\'“”‘’`「」『』[] \t\r\n\u200b\u3000\ufeff'
_IDENT_PREFIX_RE = re.compile(r"^(?:ods|dwd|dws|ads|dim|tmp|stg|src|tgt|col|fld|f|c|t|v)_", re.IGNORECASE)
_NON_WORD_RE = re.compile(r"[^a-z0-9\u4e00-\u9fff]+")
_COMMENT_NOISE_RE = re.compile(r"[\s_\-:：（）()\[\]【】,.，。/\\]+")

# 词法分片：依次匹配单引号字面量、${var} 变量、双引号/反引号/方括号标识符、裸标识符、其他字符
_SQL_TOKEN_RE = re.compile(
    r"('(?:''|[^'])*')"
    r"|(\$\{[a-zA-Z_][a-zA-Z0-9_]{0,47}\})"
    r'|("(?:""|[^"])*")'
    r"|(`(?:``|[^`])*`)"
    r"|(\[[^\]]+\])"
    r"|(\b[a-zA-Z_][a-zA-Z0-9_]*\b)"
)

_SQL_KEYWORDS = frozenset(
    {
        "and", "or", "not", "in", "is", "null", "true", "false", "between", "like", "ilike",
        "case", "when", "then", "else", "end", "as", "cast", "from", "where", "select",
        "date", "timestamp", "interval", "current_date", "current_timestamp", "coalesce",
        "nullif", "trim", "upper", "lower", "substr", "substring", "length", "to_date",
        "to_char", "date_format", "str_to_date", "exists", "distinct",
    }
)


def clean_ident(name: Any) -> str:
    return str(name or "").strip(_QUOTE_STRIP_CHARS)


def _parse_json_safe(raw: Any, default: Any) -> Any:
    if isinstance(raw, type(default)):
        return raw
    if not raw or not isinstance(raw, str):
        return default
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, type(default)) else default
    except Exception:
        return default


def _workspace_tables_present(conn: Any) -> Set[str]:
    try:
        rows = conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        return {str(r[0]) for r in rows if r and r[0]}
    except Exception:
        return set()


def _table_columns_present(conn: Any, table_name: str) -> Set[str]:
    try:
        rows = conn.execute(f'PRAGMA table_info("{table_name}")').fetchall()
        return {str(r[1]) for r in rows if r and len(r) > 1}
    except Exception:
        return set()


def translate_filter_columns(filter_sql: str, col_map: Dict[str, str]) -> str:
    """将统一过滤条件中的源列名安全翻译为目标列名（跳过字符串字面量、${var} 与 SQL 关键字）."""
    raw = str(filter_sql or "").strip()
    if not raw or not col_map:
        return raw
    norm_map = {
        clean_ident(k).lower(): clean_ident(v)
        for k, v in col_map.items()
        if clean_ident(k) and clean_ident(v) and clean_ident(k).lower() != clean_ident(v).lower()
    }
    if not norm_map:
        return raw

    def _replace(match: re.Match[str]) -> str:
        if match.group(1) or match.group(2):
            return match.group(0)
        if match.group(3):
            inner = match.group(3)[1:-1].replace('""', '"')
            repl = norm_map.get(inner.lower())
            return f'"{repl.replace(chr(34), chr(34) * 2)}"' if repl else match.group(0)
        if match.group(4):
            inner = match.group(4)[1:-1].replace("``", "`")
            repl = norm_map.get(inner.lower())
            return f"`{repl.replace('`', '``')}`" if repl else match.group(0)
        if match.group(5):
            inner = match.group(5)[1:-1]
            repl = norm_map.get(inner.lower())
            return f"[{repl}]" if repl else match.group(0)
        bare = match.group(6)
        if not bare or bare.lower() in _SQL_KEYWORDS:
            return match.group(0)
        # 若紧跟左括号则是函数调用而非列名
        end_pos = match.end()
        tail = raw[end_pos:].lstrip()
        if tail.startswith("("):
            return match.group(0)
        repl = norm_map.get(bare.lower())
        return repl if repl else match.group(0)

    return _SQL_TOKEN_RE.sub(_replace, raw)


def _build_profile_lookup(ctx: PlatformContext) -> Dict[str, Dict[str, Any]]:
    out: Dict[str, Dict[str, Any]] = {}
    try:
        for p in ctx.connection_hub.list_profiles() or []:
            if isinstance(p, dict):
                cid = str(p.get("connection_id") or "")
                if cid:
                    out[cid] = p
            else:
                cid = str(getattr(p, "connection_id", "") or "")
                if cid:
                    out[cid] = {
                        "connection_id": cid,
                        "name": str(getattr(p, "name", cid) or cid),
                        "db_type": str(getattr(p, "db_type", "") or ""),
                        "default_schema": str(getattr(p, "default_schema", "") or ""),
                    }
    except Exception:
        pass
    return out


def list_compare_catalog(ctx: PlatformContext) -> Dict[str, Any]:
    """只读列出工作区中全部「数据对比」链路与映射表对（零耦合兼容离线沙箱）."""
    profiles = _build_profile_lookup(ctx)
    with ctx.store.module_db(scope="workspace") as conn:
        present = _workspace_tables_present(conn)
        if "cross_table_bindings" not in present:
            return {
                "available": False,
                "links": [],
                "unassigned_pairs": [],
                "total_pairs": 0,
            }

        has_links = "cmp_links" in present
        has_cols = "cross_column_bindings" in present
        tb_cols = _table_columns_present(conn, "cross_table_bindings")
        cb_cols = _table_columns_present(conn, "cross_column_bindings") if has_cols else set()

        links_raw: List[Dict[str, Any]] = []
        if has_links:
            try:
                links_raw = [
                    dict(r)
                    for r in conn.execute(
                        "SELECT * FROM cmp_links ORDER BY sort_order ASC, created_at ASC"
                    ).fetchall()
                ]
            except Exception:
                links_raw = []

        tables_raw = [
            dict(r)
            for r in conn.execute("SELECT * FROM cross_table_bindings ORDER BY id ASC").fetchall()
        ]

        col_stats: Dict[str, Dict[str, int]] = {}
        if has_cols:
            has_is_key = "is_key" in cb_cols
            has_ovr = "source_table_override" in cb_cols
            has_tx = "transform_expr" in cb_cols
            has_ign = "ignore_in_data_diff" in cb_cols
            sql = f"""
                SELECT
                    LOWER(c.std_table_key) AS tk,
                    COUNT(*) AS total_cols,
                    SUM(CASE WHEN TRIM(COALESCE(c.bound_source_col, '')) != '' AND TRIM(COALESCE(c.bound_target_col, '')) != '' THEN 1 ELSE 0 END) AS paired_count,
                    {"SUM(CASE WHEN COALESCE(c.is_key, 0) = 1 THEN 1 ELSE 0 END)" if has_is_key else "0"} AS key_col_count,
                    {"COUNT(DISTINCT CASE WHEN TRIM(COALESCE(c.source_table_override, '')) != '' AND LOWER(TRIM(c.source_table_override)) != LOWER(TRIM(COALESCE(t.source_table, ''))) THEN LOWER(TRIM(c.source_table_override)) ELSE NULL END)" if has_ovr else "0"} AS extra_source_tables,
                    {"SUM(CASE WHEN TRIM(COALESCE(c.transform_expr, '')) != '' THEN 1 ELSE 0 END)" if has_tx else "0"} AS transform_count,
                    {"SUM(CASE WHEN COALESCE(c.ignore_in_data_diff, 0) = 1 THEN 1 ELSE 0 END)" if has_ign else "0"} AS ignored_count
                FROM cross_column_bindings c
                LEFT JOIN cross_table_bindings t ON LOWER(t.std_table_key) = LOWER(c.std_table_key)
                GROUP BY LOWER(c.std_table_key)
            """
            try:
                for r in conn.execute(sql).fetchall():
                    col_stats[str(r["tk"] or "")] = {
                        "total_cols": int(r["total_cols"] or 0),
                        "paired_count": int(r["paired_count"] or 0),
                        "key_col_count": int(r["key_col_count"] or 0),
                        "extra_source_tables": int(r["extra_source_tables"] or 0),
                        "transform_count": int(r["transform_count"] or 0),
                        "ignored_count": int(r["ignored_count"] or 0),
                    }
            except Exception:
                pass

    links_by_id: Dict[str, Dict[str, Any]] = {}
    ordered_links: List[Dict[str, Any]] = []
    for lk in links_raw:
        lid = str(lk.get("link_id") or "").strip()
        if not lid:
            continue
        sc = str(lk.get("source_connection_id") or "").strip()
        tc = str(lk.get("target_connection_id") or "").strip()
        sp = profiles.get(sc) or {}
        tp = profiles.get(tc) or {}
        item = {
            "link_id": lid,
            "name": str(lk.get("name") or "未命名链路"),
            "link_mode": str(lk.get("link_mode") or ("same_db" if sc and sc == tc else "cross_db")),
            "source_connection_id": sc,
            "target_connection_id": tc,
            "source_connection_name": str(sp.get("name") or sc),
            "target_connection_name": str(tp.get("name") or tc),
            "source_db_type": str(sp.get("db_type") or ""),
            "target_db_type": str(tp.get("db_type") or ""),
            "default_source_schema": str(lk.get("default_source_schema") or sp.get("default_schema") or ""),
            "default_target_schema": str(lk.get("default_target_schema") or tp.get("default_schema") or ""),
            "default_filter_sql": str(lk.get("default_filter_sql") or ""),
            "default_params": _parse_json_safe(lk.get("default_params_json"), {}),
            "notes": str(lk.get("notes") or ""),
            "pairs": [],
        }
        links_by_id[lid] = item
        ordered_links.append(item)

    unassigned_pairs: List[Dict[str, Any]] = []
    for t in tables_raw:
        tk = str(t.get("std_table_key") or "").strip()
        if not tk:
            continue
        st = col_stats.get(tk.lower(), {})
        lid = str(t.get("link_id") or "").strip() if "link_id" in tb_cols else ""
        lk = links_by_id.get(lid)
        sc = (
            str(t.get("source_connection_id") or "").strip()
            if "source_connection_id" in tb_cols
            else ""
        ) or (lk["source_connection_id"] if lk else "")
        tc = (
            str(t.get("target_connection_id") or "").strip()
            if "target_connection_id" in tb_cols
            else ""
        ) or (lk["target_connection_id"] if lk else "")
        sp = profiles.get(sc) or {}
        tp = profiles.get(tc) or {}
        key_cols = _parse_json_safe(t.get("key_columns_json"), []) if "key_columns_json" in tb_cols else []

        src_schema = clean_ident(t.get("source_schema") or t.get("std_schema_name") or (lk["default_source_schema"] if lk else ""))
        src_table = clean_ident(t.get("source_table") or t.get("std_table_name") or "")
        tgt_schema = clean_ident(t.get("target_schema") or t.get("std_schema_name") or (lk["default_target_schema"] if lk else ""))
        tgt_table = clean_ident(t.get("target_table") or t.get("std_table_name") or "")
        if not src_table and not tgt_table:
            continue

        pair_item = {
            "std_table_key": tk,
            "link_id": lid if lk else "",
            "link_name": lk["name"] if lk else "未归属历史表对",
            "source_connection_id": sc,
            "target_connection_id": tc,
            "source_connection_name": str(sp.get("name") or sc),
            "target_connection_name": str(tp.get("name") or tc),
            "source_db_type": str(sp.get("db_type") or ""),
            "target_db_type": str(tp.get("db_type") or ""),
            "source_schema": src_schema,
            "source_table": src_table or tgt_table,
            "target_schema": tgt_schema,
            "target_table": tgt_table or src_table,
            "is_renamed_table": (src_table or "").lower() != (tgt_table or "").lower() or (src_schema or "").lower() != (tgt_schema or "").lower(),
            "paired_count": int(st.get("paired_count", 0)),
            "total_cols": int(st.get("total_cols", 0)),
            "key_count": max(len(key_cols), int(st.get("key_col_count", 0))),
            "has_filter": bool(
                str(t.get("filter_sql") or "").strip()
                or str(t.get("source_filter_sql") or "").strip()
                or str(t.get("target_filter_sql") or "").strip()
                or (lk and lk.get("default_filter_sql"))
            ),
            "has_transform": int(st.get("transform_count", 0)) > 0,
            "is_multi_source": int(st.get("extra_source_tables", 0)) > 0,
            "extra_source_tables": int(st.get("extra_source_tables", 0)),
            "notes": str(t.get("notes") or t.get("std_table_comment") or ""),
            "updated_at": str(t.get("updated_at") or ""),
        }
        if lk is not None:
            lk["pairs"].append(pair_item)
        else:
            unassigned_pairs.append(pair_item)

    for lk in ordered_links:
        lk["pair_count"] = len(lk["pairs"])

    total_pairs = sum(len(lk["pairs"]) for lk in ordered_links) + len(unassigned_pairs)
    return {
        "available": True,
        "links": ordered_links,
        "unassigned_pairs": unassigned_pairs,
        "total_pairs": total_pairs,
    }


def _load_compare_pair_raw(ctx: PlatformContext, std_table_key: str) -> Optional[Tuple[Dict[str, Any], Optional[Dict[str, Any]], List[Dict[str, Any]]]]:
    t_key = clean_ident(std_table_key).lower()
    if not t_key:
        return None
    with ctx.store.module_db(scope="workspace") as conn:
        present = _workspace_tables_present(conn)
        if "cross_table_bindings" not in present:
            return None
        row = conn.execute(
            "SELECT * FROM cross_table_bindings WHERE LOWER(std_table_key) = ?",
            (t_key,),
        ).fetchone()
        if not row:
            return None
        tb = dict(row)
        lk = None
        lid = str(tb.get("link_id") or "").strip()
        if lid and "cmp_links" in present:
            lrow = conn.execute("SELECT * FROM cmp_links WHERE link_id = ?", (lid,)).fetchone()
            if lrow:
                lk = dict(lrow)
        cols: List[Dict[str, Any]] = []
        if "cross_column_bindings" in present:
            cols = [
                dict(r)
                for r in conn.execute(
                    "SELECT * FROM cross_column_bindings WHERE LOWER(std_table_key) = ? ORDER BY row_index ASC, id ASC",
                    (t_key,),
                ).fetchall()
            ]
        return tb, lk, cols


def build_table_spec_from_compare_pair(
    ctx: PlatformContext,
    std_table_key: str,
    *,
    reversed_direction: bool = False,
    src_conn_id: str = "",
    tgt_conn_id: str = "",
) -> Optional[Dict[str, Any]]:
    """将一条「数据对比」表对完整转换为 data_migrator 规范 TableSpec（支持正向与一键反向翻转）."""
    loaded = _load_compare_pair_raw(ctx, std_table_key)
    if not loaded:
        return None
    tb, lk, saved_cols = loaded

    orig_src_cid = str(tb.get("source_connection_id") or (lk.get("source_connection_id") if lk else "") or "").strip()
    orig_tgt_cid = str(tb.get("target_connection_id") or (lk.get("target_connection_id") if lk else "") or "").strip()

    orig_src_schema = clean_ident(
        tb.get("source_schema") or (lk.get("default_source_schema") if lk else "") or tb.get("std_schema_name") or ""
    )
    orig_src_table = clean_ident(tb.get("source_table") or tb.get("std_table_name") or "")
    orig_tgt_schema = clean_ident(
        tb.get("target_schema") or (lk.get("default_target_schema") if lk else "") or tb.get("std_schema_name") or ""
    )
    orig_tgt_table = clean_ident(tb.get("target_table") or tb.get("std_table_name") or "")

    if reversed_direction:
        eff_src_cid = src_conn_id or orig_tgt_cid
        eff_tgt_cid = tgt_conn_id or orig_src_cid
        eff_src_schema, eff_src_table = orig_tgt_schema, orig_tgt_table
        eff_tgt_schema, eff_tgt_table = orig_src_schema, orig_src_table
    else:
        eff_src_cid = src_conn_id or orig_src_cid
        eff_tgt_cid = tgt_conn_id or orig_tgt_cid
        eff_src_schema, eff_src_table = orig_src_schema, orig_src_table
        eff_tgt_schema, eff_tgt_table = orig_tgt_schema, orig_tgt_table

    col_mappings: List[Dict[str, Any]] = []
    skipped_multi_source: List[Dict[str, str]] = []
    seen_tgt_cols: Set[str] = set()
    src_to_tgt: Dict[str, str] = {}
    orig_src_to_tgt: Dict[str, str] = {}
    orig_tgt_to_src: Dict[str, str] = {}
    key_from_cols: List[str] = []

    for c in saved_cols:
        b_src = clean_ident(c.get("bound_source_col") or "")
        b_tgt = clean_ident(c.get("bound_target_col") or "")
        if not b_src or not b_tgt:
            continue

        # 检测 AI 血缘/多源副表字段（仅来自非主源表的字段自动跳过并留痕预警）
        ovr_tbl = clean_ident(c.get("source_table_override") or "")
        ovr_sch = clean_ident(c.get("source_schema_override") or "")
        if ovr_tbl and orig_src_table and ovr_tbl.lower() != orig_src_table.lower():
            skipped_multi_source.append(
                {
                    "source_table": f"{ovr_sch}.{ovr_tbl}" if ovr_sch else ovr_tbl,
                    "source_column": b_src,
                    "target_column": b_tgt,
                    "reason": "多源副表字段（非主源表，单表同步已自动跳过）",
                }
            )
            continue

        orig_src_to_tgt[b_src.lower()] = b_tgt
        orig_tgt_to_src[b_tgt.lower()] = b_src

        s_col, t_col = (b_tgt, b_src) if reversed_direction else (b_src, b_tgt)
        if t_col.lower() in seen_tgt_cols:
            continue
        seen_tgt_cols.add(t_col.lower())
        src_to_tgt[s_col.lower()] = t_col

        is_key = bool(int(c.get("is_key") or 0))
        if is_key:
            key_from_cols.append(t_col)

        raw_tx = str(c.get("transform_expr") or "").strip()
        tx_hint = f"[原方向逻辑参考] {raw_tx}" if (raw_tx and reversed_direction) else raw_tx

        col_mappings.append(
            {
                "source_column": s_col,
                "target_column": t_col,
                "keep": True,
                "mask_rule": "none",
                "source_expr": "",  # 铁律：默认不下推 transform_expr，由用户显式确认开启
                "transform_hint": tx_hint,
                "compare_ignored": bool(int(c.get("ignore_in_data_diff") or 0)),
                "is_primary_key": is_key,
                "match_reason": "数据对比反向映射" if reversed_direction else "数据对比映射",
            }
        )

    # 解析并翻译对齐主键到当前目标列名（支持 STAGE_UPSERT）
    raw_keys = _parse_json_safe(tb.get("key_columns_json"), [])
    translated_keys: List[str] = []
    seen_keys: Set[str] = set()
    for rk in list(raw_keys) + key_from_cols:
        clean_k = clean_ident(rk)
        if not clean_k:
            continue
        kl = clean_k.lower()
        resolved_tgt_k = ""
        if reversed_direction:
            # 反向时：目标侧是原 source_table
            if kl in orig_src_to_tgt:
                resolved_tgt_k = clean_k
            elif kl in orig_tgt_to_src:
                resolved_tgt_k = orig_tgt_to_src[kl]
            elif kl in seen_tgt_cols:
                resolved_tgt_k = clean_k
        else:
            # 正向时：目标侧是原 target_table
            if kl in orig_tgt_to_src:
                resolved_tgt_k = clean_k
            elif kl in orig_src_to_tgt:
                resolved_tgt_k = orig_src_to_tgt[kl]
            elif kl in seen_tgt_cols:
                resolved_tgt_k = clean_k
        # 精确还原目标列大小写
        if resolved_tgt_k:
            for cm in col_mappings:
                if cm["target_column"].lower() == resolved_tgt_k.lower():
                    resolved_tgt_k = cm["target_column"]
                    break
            if resolved_tgt_k.lower() not in seen_keys:
                seen_keys.add(resolved_tgt_k.lower())
                translated_keys.append(resolved_tgt_k)

    # 双端过滤条件继承与异名列翻译
    link_def_filter = str(lk.get("default_filter_sql") or "").strip() if lk else ""
    uni_filter = str(tb.get("filter_sql") or "").strip() or link_def_filter
    raw_src_flt = str(tb.get("source_filter_sql") or "").strip()
    raw_tgt_flt = str(tb.get("target_filter_sql") or "").strip()

    if reversed_direction:
        eff_src_where = raw_tgt_flt or translate_filter_columns(uni_filter, orig_src_to_tgt)
        eff_tgt_where = raw_src_flt or uni_filter
    else:
        eff_src_where = raw_src_flt or uni_filter
        eff_tgt_where = raw_tgt_flt or translate_filter_columns(uni_filter, orig_src_to_tgt)

    link_params = _parse_json_safe(lk.get("default_params_json"), {}) if lk else {}
    if not isinstance(link_params, dict):
        link_params = {}

    return {
        "src_conn_id": eff_src_cid,
        "tgt_conn_id": eff_tgt_cid,
        "variables": link_params,
        "link_id": str(tb.get("link_id") or ""),
        "link_name": str(lk.get("name") or "") if lk else "",
        "table_spec": {
            "src_schema": eff_src_schema,
            "src_table": eff_src_table,
            "tgt_schema": eff_tgt_schema,
            "tgt_table": eff_tgt_table,
            "where_sql": eff_src_where,
            "delete_where_sql": eff_tgt_where,
            "tgt_where_sql": eff_tgt_where,
            "key_columns": translated_keys,
            "column_mappings": col_mappings,
            "mapping_source": "compare_reverse" if reversed_direction else "compare",
            "compare_table_key": str(tb.get("std_table_key") or ""),
            "compare_link_id": str(tb.get("link_id") or ""),
            "compare_reversed": bool(reversed_direction),
            "skipped_multi_source_columns": skipped_multi_source,
        },
    }


def build_import_specs_from_compare(
    ctx: PlatformContext,
    *,
    table_keys: Optional[Sequence[str]] = None,
    link_id: str = "",
    reversed_direction: bool = False,
) -> Dict[str, Any]:
    """批量将选中的比对链路或表对转为可直接进入向导第 2 步的迁移配置."""
    keys = [clean_ident(k) for k in (table_keys or []) if clean_ident(k)]
    if not keys and link_id:
        cat = list_compare_catalog(ctx)
        for lk in cat["links"]:
            if lk["link_id"] == link_id:
                keys = [p["std_table_key"] for p in lk["pairs"]]
                break
    if not keys:
        raise ValueError("请至少选择 1 对「数据对比」映射表对")

    specs: List[Dict[str, Any]] = []
    merged_vars: Dict[str, Any] = {}
    resolved_src_cid = ""
    resolved_tgt_cid = ""
    resolved_link_name = ""

    for tk in keys:
        built = build_table_spec_from_compare_pair(ctx, tk, reversed_direction=reversed_direction)
        if not built:
            continue
        if not resolved_src_cid and built["src_conn_id"]:
            resolved_src_cid = built["src_conn_id"]
        if not resolved_tgt_cid and built["tgt_conn_id"]:
            resolved_tgt_cid = built["tgt_conn_id"]
        if not resolved_link_name and built["link_name"]:
            resolved_link_name = built["link_name"]
        for k, v in (built.get("variables") or {}).items():
            if k not in merged_vars and v not in (None, ""):
                merged_vars[k] = v
        specs.append(built["table_spec"])

    if not specs:
        raise ValueError("所选表对在当前工作区中未找到有效映射")

    return {
        "ok": True,
        "src_conn_id": resolved_src_cid,
        "tgt_conn_id": resolved_tgt_cid,
        "link_name": resolved_link_name,
        "reversed": bool(reversed_direction),
        "variables": merged_vars,
        "tables": specs,
    }


def find_matching_compare_pairs(
    ctx: PlatformContext,
    *,
    src_conn_id: str,
    tgt_conn_id: str,
    src_schema: str,
    src_table: str,
) -> List[Dict[str, Any]]:
    """根据手动选中的 (源连接, 目标连接, 源 Schema, 源表) 静默检索匹配的数据对比表对（支持正/反向）."""
    s_tbl = clean_ident(src_table).lower()
    s_sch = clean_ident(src_schema).lower()
    if not s_tbl:
        return []

    cat = list_compare_catalog(ctx)
    if not cat.get("available"):
        return []

    all_pairs: List[Dict[str, Any]] = []
    for lk in cat.get("links") or []:
        all_pairs.extend(lk.get("pairs") or [])
    all_pairs.extend(cat.get("unassigned_pairs") or [])

    scored: List[Tuple[int, str, Dict[str, Any]]] = []
    for p in all_pairs:
        p_sc = str(p.get("source_connection_id") or "")
        p_tc = str(p.get("target_connection_id") or "")
        p_ss = clean_ident(p.get("source_schema") or "").lower()
        p_st = clean_ident(p.get("source_table") or "").lower()
        p_ts = clean_ident(p.get("target_schema") or "").lower()
        p_tt = clean_ident(p.get("target_table") or "").lower()

        # 1) 正向精确连接命中
        if src_conn_id and tgt_conn_id and p_sc == src_conn_id and p_tc == tgt_conn_id:
            if p_st == s_tbl and (not s_sch or not p_ss or p_ss == s_sch):
                score = 100 if (s_sch and p_ss == s_sch) else 90
                scored.append((score, str(p.get("updated_at") or ""), {**p, "reversed": False}))
                continue

        # 2) 反向精确连接命中（数据对比里是 tgt->src，当前同步要 src->tgt）
        if src_conn_id and tgt_conn_id and p_sc == tgt_conn_id and p_tc == src_conn_id and src_conn_id != tgt_conn_id:
            if p_tt == s_tbl and (not s_sch or not p_ts or p_ts == s_sch):
                score = 85 if (s_sch and p_ts == s_sch) else 75
                scored.append((score, str(p.get("updated_at") or ""), {**p, "reversed": True}))
                continue

        # 3) 历史未归属表对（无连接归属时按源 schema.table 正向匹配）
        if not p_sc and not p_tc:
            if p_st == s_tbl and (not s_sch or not p_ss or p_ss == s_sch):
                score = 60 if (s_sch and p_ss == s_sch) else 50
                scored.append((score, str(p.get("updated_at") or ""), {**p, "reversed": False}))

    scored.sort(key=lambda x: (x[0], x[1]), reverse=True)
    return [item for _, _, item in scored]


# =============================================================================
# 目标库元数据探测与本地零延迟智能字段配对 (std_code > 同名 > 归一化 > 注释)
# =============================================================================


def _extract_inceptor_part_keys_from_clause(text: str, pattern: str) -> List[str]:
    """从 PARTITIONED BY [RANGE|LIST] (...) 或 PARTITION BY RANGE/LIST (...) 括号块中提取分区列名."""
    if not text:
        return []
    m_hdr = re.search(pattern, text, flags=re.IGNORECASE)
    if not m_hdr:
        return []
    depth = 1
    pos = m_hdr.end()
    end_pos = pos
    while pos < len(text) and depth > 0:
        ch = text[pos]
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0:
                end_pos = pos
                break
        pos += 1
    part_block = text[m_hdr.end() : end_pos] if depth == 0 else ""
    if not part_block.strip():
        return []
    segments: List[str] = []
    cur_seg: List[str] = []
    p_depth = 0
    in_sq = False
    i = 0
    while i < len(part_block):
        ch = part_block[i]
        if in_sq:
            if ch == "\\" and i + 1 < len(part_block):
                cur_seg.append(ch)
                cur_seg.append(part_block[i + 1])
                i += 2
                continue
            if ch == "'":
                if i + 1 < len(part_block) and part_block[i + 1] == "'":
                    cur_seg.append("''")
                    i += 2
                    continue
                in_sq = False
            cur_seg.append(ch)
            i += 1
            continue
        if ch == "'":
            in_sq = True
            cur_seg.append(ch)
        elif ch == "(":
            p_depth += 1
            cur_seg.append(ch)
        elif ch == ")":
            p_depth = max(0, p_depth - 1)
            cur_seg.append(ch)
        elif ch == "," and p_depth == 0:
            segments.append("".join(cur_seg))
            cur_seg = []
        else:
            cur_seg.append(ch)
        i += 1
    if cur_seg:
        segments.append("".join(cur_seg))

    parsed_keys: List[str] = []
    seen_low: Set[str] = set()
    for raw_item in segments:
        seg = raw_item.strip()
        if not seg:
            continue
        m_col = re.match(
            r"^(?:`([^`]+)`|\"([^\"]+)\"|([A-Za-z_][A-Za-z0-9_$]*))(?:\s+[A-Za-z]|\s*$)",
            seg,
        )
        if not m_col:
            continue
        pk = clean_ident(m_col.group(1) or m_col.group(2) or m_col.group(3) or "")
        if pk and pk.lower() not in seen_low:
            seen_low.add(pk.lower())
            parsed_keys.append(pk)
    return parsed_keys


def parse_inceptor_partition_info(
    raw_ddl: str,
    existing_part_keys: Sequence[str] = (),
    partition_clause: str = "",
) -> Tuple[List[str], str]:
    """解析星环 Inceptor / Hive 表的分区键与分区模式 (none | single_value | range)."""
    cleaned_existing: List[str] = []
    seen_low: Set[str] = set()
    for k in existing_part_keys or ():
        ck = clean_ident(k)
        if ck and ck.lower() not in seen_low:
            seen_low.add(ck.lower())
            cleaned_existing.append(ck)

    ddl = str(raw_ddl or "")
    pclause = str(partition_clause or "")
    if (ddl and re.search(r"\bPARTITIONED\s+BY\s+(?:RANGE|LIST)\b", ddl, flags=re.IGNORECASE)) or (
        pclause and re.search(r"\bPARTITION(?:ED)?\s+BY\s+(?:RANGE|LIST)\b", pclause, flags=re.IGNORECASE)
    ):
        if cleaned_existing:
            return cleaned_existing, "range"
        parsed_rl = _extract_inceptor_part_keys_from_clause(
            ddl, r"\bPARTITIONED\s+BY\s+(?:RANGE|LIST)\s*\("
        ) or _extract_inceptor_part_keys_from_clause(
            pclause, r"\bPARTITION(?:ED)?\s+BY\s+(?:RANGE|LIST)\s*\("
        )
        return parsed_rl, "range"

    if cleaned_existing:
        return cleaned_existing, "single_value"

    if ddl:
        parsed_keys = _extract_inceptor_part_keys_from_clause(ddl, r"\bPARTITIONED\s+BY\s*\(")
        if parsed_keys:
            return parsed_keys, "single_value"

    return [], "none"


def try_get_table_metadata(
    ctx: PlatformContext,
    connection_id: str,
    schema_name: str,
    table_name: str,
) -> Dict[str, Any]:
    """安全探测表元数据（兼容真实 Data.O.G TableMeta 与离线 dev_host 字典，表不存在时返回 exists=False）."""
    cid = str(connection_id or "").strip()
    tbl = clean_ident(table_name)
    sch = clean_ident(schema_name)
    empty_meta = {
        "exists": False,
        "schema_name": sch,
        "table_name": tbl,
        "columns": [],
        "primary_keys": [],
        "unique_keys": [],
        "distribute_keys": [],
        "partition_keys": [],
        "partition_mode": "none",
        "raw_ddl": "",
    }
    if not cid or not tbl:
        return empty_meta

    try:
        prof = ctx.connection_hub.get_profile(cid)
        eff_sch = sch or (getattr(prof, "default_schema", "") if prof else "") or "main"
        db_type_up = str(getattr(prof, "db_type", "") or "").strip().upper()
        meta = ctx.metadata_hub.get_table_metadata(cid, eff_sch, tbl)
        if hasattr(meta, "to_dict"):
            d = meta.to_dict()
        elif isinstance(meta, dict):
            d = dict(meta)
        else:
            d = {}
        exists_flag = bool(d.get("exists", True))
        cols = list(d.get("columns") or [])
        if not exists_flag or not cols:
            return {**empty_meta, "schema_name": eff_sch}

        raw_part_keys = list(d.get("partition_keys") or [])
        raw_ddl = str(d.get("raw_ddl") or "")
        raw_part_clause = str(d.get("partition_clause") or "")
        # 若 Inceptor 历史缓存既无 raw_ddl 又缺 partition_clause，主动轻量强刷一次元数据以防陈旧缓存漏判单值/范围分区表
        if db_type_up in ("INCEPTOR", "ARGODB", "HIVE") and not raw_ddl and (not raw_part_keys or not raw_part_clause):
            try:
                refreshed = ctx.metadata_hub.get_table_metadata(cid, eff_sch, tbl, force_refresh=True)
                rd = refreshed.to_dict() if hasattr(refreshed, "to_dict") else (dict(refreshed) if isinstance(refreshed, dict) else {})
                if rd and bool(rd.get("exists", True)) and (rd.get("columns") or []):
                    d = rd
                    cols = list(d.get("columns") or [])
                    raw_part_keys = list(d.get("partition_keys") or [])
                    raw_ddl = str(d.get("raw_ddl") or "")
                    raw_part_clause = str(d.get("partition_clause") or "")
            except Exception:
                pass

        if db_type_up in ("INCEPTOR", "ARGODB", "HIVE"):
            part_keys, part_mode = parse_inceptor_partition_info(
                raw_ddl,
                raw_part_keys,
                partition_clause=raw_part_clause,
            )
        else:
            part_keys = [clean_ident(k) for k in raw_part_keys if clean_ident(k)]
            part_mode = "range" if part_keys else "none"

        pks = list(d.get("primary_keys") or [])
        if not pks:
            pks = [str(c.get("column_name")) for c in cols if c.get("is_primary_key") and c.get("column_name")]
        return {
            "exists": True,
            "schema_name": str(d.get("schema_name") or eff_sch),
            "table_name": str(d.get("table_name") or tbl),
            "columns": cols,
            "primary_keys": pks,
            "unique_keys": list(d.get("unique_keys") or []),
            "distribute_keys": list(d.get("distribute_keys") or []),
            "partition_keys": part_keys,
            "partition_mode": part_mode,
            "raw_ddl": raw_ddl,
        }
    except Exception:
        return empty_meta


def list_target_catalog(
    ctx: PlatformContext,
    connection_id: str,
    *,
    schema_name: str = "",
    query: str = "",
    limit: int = 200,
) -> Dict[str, Any]:
    """读取目标连接的 Schema 与表清单供映射弹窗检索选择已有异名表."""
    cid = str(connection_id or "").strip()
    if not cid:
        raise ValueError("请先指定目标数据源连接")
    prof = ctx.connection_hub.require_profile(cid)
    try:
        cat = ctx.metadata_hub.get_catalog_tree(cid, auto_refresh=False)
    except TypeError:
        cat = ctx.metadata_hub.get_catalog_tree(cid)
    if not isinstance(cat, dict):
        cat = {}

    raw_tables = list(cat.get("tables") or [])
    if not raw_tables and isinstance(cat.get("schemas"), list):
        # 兼容 dev_host / 嵌套树结构
        for sc in cat.get("schemas") or []:
            if isinstance(sc, dict):
                sn = str(sc.get("schema_name") or sc.get("name") or "")
                for t in sc.get("tables") or []:
                    if isinstance(t, dict):
                        raw_tables.append({**t, "schema_name": str(t.get("schema_name") or sn)})

    schemas_set: Set[str] = set()
    def_sch = str(getattr(prof, "default_schema", "") or "").strip()
    if def_sch:
        schemas_set.add(def_sch)
    for sc in cat.get("schemas") or []:
        if isinstance(sc, str) and sc.strip():
            schemas_set.add(sc.strip())
        elif isinstance(sc, dict):
            sn = str(sc.get("schema_name") or sc.get("name") or "").strip()
            if sn:
                schemas_set.add(sn)
    for t in raw_tables:
        sn = str(t.get("schema_name") or "").strip()
        if sn:
            schemas_set.add(sn)

    s_filter = clean_ident(schema_name).lower()
    q_filter = str(query or "").strip().lower()
    cap = max(1, min(5000, int(limit or 500)))

    filtered: List[Dict[str, Any]] = []
    total_matched = 0
    for t in raw_tables:
        sn = clean_ident(t.get("schema_name") or def_sch or "main")
        tn = clean_ident(t.get("table_name") or t.get("name") or "")
        if not tn:
            continue
        if s_filter and sn.lower() != s_filter:
            continue
        comm = str(t.get("table_comment") or t.get("comment") or "")
        if q_filter and (q_filter not in tn.lower() and q_filter not in sn.lower() and q_filter not in comm.lower()):
            continue
        total_matched += 1
        if len(filtered) < cap:
            filtered.append(
                {
                    "schema_name": sn,
                    "table_name": tn,
                    "object_type": str(t.get("object_type") or "TABLE"),
                    "table_comment": comm,
                }
            )

    return {
        "ok": True,
        "connection_id": cid,
        "db_type": str(getattr(prof, "db_type", "") or ""),
        "default_schema": def_sch or (sorted(schemas_set)[0] if schemas_set else "main"),
        "schemas": sorted(schemas_set),
        "tables": filtered,
        "total_matched": total_matched,
        "truncated": total_matched > len(filtered),
    }


def _load_std_code_map(
    ctx: PlatformContext,
    connection_id: str,
    schema_name: str,
    table_name: str,
) -> Dict[str, str]:
    """只读读取工作区 field_standard_bindings 中该表已绑定的数据标准编号 (col_lower -> std_code)."""
    cid = str(connection_id or "").strip()
    tbl = clean_ident(table_name).lower()
    sch = clean_ident(schema_name).lower()
    if not cid or not tbl:
        return {}
    out: Dict[str, str] = {}
    try:
        with ctx.store.module_db(scope="workspace") as conn:
            if "field_standard_bindings" not in _workspace_tables_present(conn):
                return {}
            if sch:
                rows = conn.execute(
                    """
                    SELECT column_name, std_code FROM field_standard_bindings
                    WHERE connection_id = ? AND LOWER(schema_name) = ? AND LOWER(table_name) = ?
                      AND TRIM(COALESCE(std_code, '')) != ''
                    """,
                    (cid, sch, tbl),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT column_name, std_code FROM field_standard_bindings
                    WHERE connection_id = ? AND LOWER(table_name) = ?
                      AND TRIM(COALESCE(std_code, '')) != ''
                    """,
                    (cid, tbl),
                ).fetchall()
            for r in rows:
                cn = clean_ident(r["column_name"]).lower()
                sc = str(r["std_code"] or "").strip().upper()
                if cn and sc:
                    out[cn] = sc
    except Exception:
        return {}
    return out


def _norm_col_ident(name: str) -> str:
    s = clean_ident(name).lower()
    s = _IDENT_PREFIX_RE.sub("", s)
    return _NON_WORD_RE.sub("", s)


def _norm_comment_text(comment: str) -> str:
    return _COMMENT_NOISE_RE.sub("", str(comment or "").strip().lower())


def _bigram_dice(a: str, b: str) -> float:
    if not a or not b:
        return 0.0
    if a == b:
        return 1.0
    if len(a) < 2 or len(b) < 2:
        return 1.0 if a == b else 0.0
    sa = {a[i : i + 2] for i in range(len(a) - 1)}
    sb = {b[i : i + 2] for i in range(len(b) - 1)}
    return (2.0 * len(sa & sb)) / max(1, len(sa) + len(sb))


def smart_match_columns(
    ctx: PlatformContext,
    *,
    src_conn_id: str,
    src_schema: str,
    src_table: str,
    src_columns: Sequence[Dict[str, Any]],
    tgt_conn_id: str,
    tgt_schema: str,
    tgt_table: str,
    tgt_columns: Sequence[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """本地零延迟智能列配对：同标准 std_code > 忽略大小写精确同名 > 归一化名 > 中文注释相似度 > 名称模糊相似度."""
    src_std = _load_std_code_map(ctx, src_conn_id, src_schema, src_table)
    tgt_std = _load_std_code_map(ctx, tgt_conn_id, tgt_schema, tgt_table)

    tgt_list = [
        {
            "name": clean_ident(c.get("column_name") or ""),
            "lower": clean_ident(c.get("column_name") or "").lower(),
            "norm": _norm_col_ident(str(c.get("column_name") or "")),
            "comm": _norm_comment_text(str(c.get("column_comment") or "")),
            "std_code": tgt_std.get(clean_ident(c.get("column_name") or "").lower(), ""),
            "raw": c,
        }
        for c in tgt_columns
        if clean_ident(c.get("column_name") or "")
    ]

    src_list = [
        {
            "name": clean_ident(c.get("column_name") or ""),
            "lower": clean_ident(c.get("column_name") or "").lower(),
            "norm": _norm_col_ident(str(c.get("column_name") or "")),
            "comm": _norm_comment_text(str(c.get("column_comment") or "")),
            "std_code": src_std.get(clean_ident(c.get("column_name") or "").lower(), ""),
            "raw": c,
        }
        for c in src_columns
        if clean_ident(c.get("column_name") or "")
    ]

    matched_src: Dict[int, Tuple[int, str, float]] = {}
    used_tgt: Set[int] = set()

    # Pass 1: 同数据标准编号 (std_code)
    for si, sc in enumerate(src_list):
        if not sc["std_code"]:
            continue
        for ti, tc in enumerate(tgt_list):
            if ti in used_tgt or not tc["std_code"]:
                continue
            if sc["std_code"] == tc["std_code"]:
                matched_src[si] = (ti, f"同数据标准 ({sc['std_code']})", 1.0)
                used_tgt.add(ti)
                break

    # Pass 2: 忽略大小写精确同名
    for si, sc in enumerate(src_list):
        if si in matched_src:
            continue
        for ti, tc in enumerate(tgt_list):
            if ti in used_tgt:
                continue
            if sc["lower"] == tc["lower"]:
                matched_src[si] = (ti, "精确同名", 1.0)
                used_tgt.add(ti)
                break

    # Pass 3: 去前缀/下划线归一化完全一致
    for si, sc in enumerate(src_list):
        if si in matched_src or not sc["norm"]:
            continue
        for ti, tc in enumerate(tgt_list):
            if ti in used_tgt or not tc["norm"]:
                continue
            if sc["norm"] == tc["norm"]:
                matched_src[si] = (ti, "名称归一化匹配", 0.90)
                used_tgt.add(ti)
                break

    # Pass 4: 中文注释精确/高相似 + 名称高相似（全局贪心按得分降序防抢占）
    fuzzy_candidates: List[Tuple[float, int, int, str]] = []
    for si, sc in enumerate(src_list):
        if si in matched_src:
            continue
        for ti, tc in enumerate(tgt_list):
            if ti in used_tgt:
                continue
            best_score = 0.0
            best_reason = ""
            if sc["comm"] and tc["comm"]:
                if sc["comm"] == tc["comm"]:
                    best_score = 0.88
                    best_reason = "中文注释一致"
                else:
                    dice = _bigram_dice(sc["comm"], tc["comm"])
                    if dice >= 0.72:
                        best_score = 0.72 + (dice - 0.72) * 0.5
                        best_reason = f"中文注释相似 ({int(round(dice * 100))}%)"
            if sc["norm"] and tc["norm"] and len(sc["norm"]) >= 3 and len(tc["norm"]) >= 3:
                ratio = difflib.SequenceMatcher(None, sc["norm"], tc["norm"]).ratio()
                if ratio >= 0.76 and ratio * 0.85 > best_score:
                    best_score = ratio * 0.85
                    best_reason = f"名称相似 ({int(round(ratio * 100))}%)"
            if best_score >= 0.68:
                fuzzy_candidates.append((best_score, si, ti, best_reason))

    fuzzy_candidates.sort(key=lambda x: x[0], reverse=True)
    for score, si, ti, reason in fuzzy_candidates:
        if si in matched_src or ti in used_tgt:
            continue
        matched_src[si] = (ti, reason, round(score, 2))
        used_tgt.add(ti)

    results: List[Dict[str, Any]] = []
    for si, sc in enumerate(src_list):
        hit = matched_src.get(si)
        if hit is not None:
            ti, reason, conf = hit
            tc = tgt_list[ti]
            results.append(
                {
                    "source_column": sc["name"],
                    "source_type": str(sc["raw"].get("data_type") or "TEXT"),
                    "target_column": tc["name"],
                    "target_type": str(tc["raw"].get("data_type") or ""),
                    "keep": True,
                    "mask_rule": "none",
                    "source_expr": "",
                    "match_reason": reason,
                    "match_confidence": conf,
                }
            )
        else:
            results.append(
                {
                    "source_column": sc["name"],
                    "source_type": str(sc["raw"].get("data_type") or "TEXT"),
                    "target_column": "",
                    "target_type": "",
                    "keep": False,
                    "mask_rule": "none",
                    "source_expr": "",
                    "match_reason": "未匹配",
                    "match_confidence": 0.0,
                }
            )
    return results
