"""Data.O.G 数据探查在线编辑、4 位验证码门禁与私有库变更审计回滚核心服务 (DataEditorService).

严格遵循 Data.O.G 分层与安全红线：
1. 仅依赖 `core.platform` 底座与本模块内 `data_editor_sql.py`，与其他 `modules/*` 严格零互引；
2. 所有业务行前后值快照与回滚轨迹均持久化于 Layer 2 本地私有保险箱 (`explorer_edit_batches` / `explorer_edit_items`)，
   绝不随 `.dataog.db` 团队工作区导出，防止敏感业务数据泄露；
3. 后端独立判定是否存在 `INSERT` / `DELETE`：只要包含任一新增或删除（或执行一键回滚），强制核验服务端签发的一次性 4 位随机数字验证码；
4. 整批 DML 在单事务内执行，严格执行单行精确守卫 (`affected_rows == 1`)，任何 0 行或 >1 行命中立即整批 `ROLLBACK`。
"""

from __future__ import annotations

import datetime
import decimal
import json
import secrets
import threading
import time
import uuid
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from core.platform.context import PlatformContext
from core.platform.dialects import quote_dialect_ident
from core.platform.driver_manager import JdbcConnectionAdapter
from core.platform.import_progress import ProgressCallback, noop_progress
from core.platform.inceptor_client import InceptorThriftClient
from core.platform.models import ConnectionProfile, QueryColumn, QueryResult, TableMeta
from core.platform.query_engine import serialize_cell_value
from modules.data_explorer.data_editor_sql import (
    HIDDEN_KEY_PREFIX,
    HIDDEN_RID_PREFIX,
    ORACLE_RN_ALIAS,
    EditableSqlAnalysis,
    PhysicalRowIdSpec,
    PlannedDmlItem,
    analyze_editable_select,
    augment_select_sql_with_hidden_cols,
    build_column_edit_metadata,
    build_physical_projection_exprs,
    build_table_browse_sql,
    choose_best_logical_locator,
    detect_driver_param_style,
    format_qualified_table,
    format_sql_literal,
    get_physical_rowid_candidates,
    plan_dml_batch,
    sql_param_placeholder,
    supports_atomic_transaction,
)

EXPLORER_EDIT_BATCHES_DDL = """
CREATE TABLE IF NOT EXISTS explorer_edit_batches (
    batch_id TEXT PRIMARY KEY,
    batch_kind TEXT NOT NULL DEFAULT 'COMMIT',
    status TEXT NOT NULL DEFAULT 'APPLIED',
    connection_id TEXT NOT NULL DEFAULT '',
    connection_name TEXT NOT NULL DEFAULT '',
    db_type TEXT NOT NULL DEFAULT '',
    schema_name TEXT NOT NULL DEFAULT '',
    table_name TEXT NOT NULL DEFAULT '',
    locator_tier TEXT NOT NULL DEFAULT '',
    locator_columns_json TEXT NOT NULL DEFAULT '[]',
    insert_count INTEGER NOT NULL DEFAULT 0,
    update_count INTEGER NOT NULL DEFAULT 0,
    delete_count INTEGER NOT NULL DEFAULT 0,
    total_count INTEGER NOT NULL DEFAULT 0,
    elapsed_ms REAL NOT NULL DEFAULT 0,
    forward_sql_text TEXT NOT NULL DEFAULT '',
    rollback_sql_text TEXT NOT NULL DEFAULT '',
    rollback_of_batch_id TEXT NOT NULL DEFAULT '',
    rolled_back_by_batch_id TEXT NOT NULL DEFAULT '',
    rolled_back_at TEXT NOT NULL DEFAULT '',
    note TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_exp_edit_batches_conn
    ON explorer_edit_batches (connection_id, schema_name, table_name, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_exp_edit_batches_created
    ON explorer_edit_batches (created_at DESC);
"""

EXPLORER_EDIT_BATCHES_COLUMNS: List[Tuple[str, str]] = [
    ("batch_kind", "TEXT NOT NULL DEFAULT 'COMMIT'"),
    ("status", "TEXT NOT NULL DEFAULT 'APPLIED'"),
    ("connection_id", "TEXT NOT NULL DEFAULT ''"),
    ("connection_name", "TEXT NOT NULL DEFAULT ''"),
    ("db_type", "TEXT NOT NULL DEFAULT ''"),
    ("schema_name", "TEXT NOT NULL DEFAULT ''"),
    ("table_name", "TEXT NOT NULL DEFAULT ''"),
    ("locator_tier", "TEXT NOT NULL DEFAULT ''"),
    ("locator_columns_json", "TEXT NOT NULL DEFAULT '[]'"),
    ("insert_count", "INTEGER NOT NULL DEFAULT 0"),
    ("update_count", "INTEGER NOT NULL DEFAULT 0"),
    ("delete_count", "INTEGER NOT NULL DEFAULT 0"),
    ("total_count", "INTEGER NOT NULL DEFAULT 0"),
    ("elapsed_ms", "REAL NOT NULL DEFAULT 0"),
    ("forward_sql_text", "TEXT NOT NULL DEFAULT ''"),
    ("rollback_sql_text", "TEXT NOT NULL DEFAULT ''"),
    ("rollback_of_batch_id", "TEXT NOT NULL DEFAULT ''"),
    ("rolled_back_by_batch_id", "TEXT NOT NULL DEFAULT ''"),
    ("rolled_back_at", "TEXT NOT NULL DEFAULT ''"),
    ("note", "TEXT NOT NULL DEFAULT ''"),
    ("created_at", "TEXT NOT NULL DEFAULT ''"),
]

EXPLORER_EDIT_ITEMS_DDL = """
CREATE TABLE IF NOT EXISTS explorer_edit_items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    batch_id TEXT NOT NULL DEFAULT '',
    item_index INTEGER NOT NULL DEFAULT 0,
    op_type TEXT NOT NULL DEFAULT '',
    row_ref TEXT NOT NULL DEFAULT '',
    locator_tier TEXT NOT NULL DEFAULT '',
    locator_columns_json TEXT NOT NULL DEFAULT '[]',
    changed_columns_json TEXT NOT NULL DEFAULT '[]',
    before_row_json TEXT NOT NULL DEFAULT '{}',
    after_row_json TEXT NOT NULL DEFAULT '{}',
    forward_sql TEXT NOT NULL DEFAULT '',
    rollback_sql TEXT NOT NULL DEFAULT '',
    rollback_exec_sql TEXT NOT NULL DEFAULT '',
    rollback_params_json TEXT NOT NULL DEFAULT '[]',
    affected_rows INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_exp_edit_items_batch
    ON explorer_edit_items (batch_id, item_index ASC);
"""

EXPLORER_EDIT_ITEMS_COLUMNS: List[Tuple[str, str]] = [
    ("batch_id", "TEXT NOT NULL DEFAULT ''"),
    ("item_index", "INTEGER NOT NULL DEFAULT 0"),
    ("op_type", "TEXT NOT NULL DEFAULT ''"),
    ("row_ref", "TEXT NOT NULL DEFAULT ''"),
    ("locator_tier", "TEXT NOT NULL DEFAULT ''"),
    ("locator_columns_json", "TEXT NOT NULL DEFAULT '[]'"),
    ("changed_columns_json", "TEXT NOT NULL DEFAULT '[]'"),
    ("before_row_json", "TEXT NOT NULL DEFAULT '{}'"),
    ("after_row_json", "TEXT NOT NULL DEFAULT '{}'"),
    ("forward_sql", "TEXT NOT NULL DEFAULT ''"),
    ("rollback_sql", "TEXT NOT NULL DEFAULT ''"),
    ("rollback_exec_sql", "TEXT NOT NULL DEFAULT ''"),
    ("rollback_params_json", "TEXT NOT NULL DEFAULT '[]'"),
    ("affected_rows", "INTEGER NOT NULL DEFAULT 0"),
    ("created_at", "TEXT NOT NULL DEFAULT ''"),
]


class VerificationCodeError(ValueError):
    """4 位数字二次确认验证码缺失、过期或不匹配异常."""


class RowMatchConflictError(RuntimeError):
    """单行精确守卫失败（命中 0 行或 >1 行）导致事务原子回滚的结构化异常."""

    def __init__(
        self,
        message: str,
        *,
        row_ref: str = "",
        item_index: int = -1,
        matched_rows: int = 0,
    ) -> None:
        super().__init__(message)
        self.row_ref = row_ref
        self.item_index = item_index
        self.matched_rows = matched_rows


def _now_str() -> str:
    return datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _json_default(obj: Any) -> Any:
    if isinstance(obj, decimal.Decimal):
        return str(obj)
    if isinstance(obj, (datetime.datetime, datetime.date, datetime.time)):
        return obj.isoformat(sep=" ") if isinstance(obj, datetime.datetime) else obj.isoformat()
    if isinstance(obj, (bytes, bytearray, memoryview)):
        return f"0x{bytes(obj).hex()}"
    return str(obj)


def _safe_json_dumps(data: Any) -> str:
    return json.dumps(data, ensure_ascii=False, default=_json_default)


def _safe_json_loads(raw: Any, fallback: Any) -> Any:
    if raw is None or raw == "":
        return fallback
    try:
        parsed = json.loads(raw)
        if type(parsed) is type(fallback):
            return parsed
        return parsed if parsed is not None else fallback
    except Exception:
        return fallback


def _normalize_param_for_driver(val: Any, db_type: str, driver_track: str) -> Any:
    """将参数值转换为目标驱动可安全绑定的标量（例如 SQLite 不直接支持 Decimal）."""
    if val is None or isinstance(val, (bool, int, float, str)):
        return val
    if isinstance(val, decimal.Decimal):
        if db_type == "SQLITE" or driver_track == "JDBC":
            return str(val)
        return val
    if isinstance(val, (datetime.datetime, datetime.date, datetime.time)):
        if db_type == "SQLITE":
            return val.isoformat(sep=" ") if isinstance(val, datetime.datetime) else val.isoformat()
        return val
    return str(val)


class _NumericChallengeStore:
    """线程安全的本地 4 位纯随机数字验证码签发与一次性核销器."""

    TTL_SEC = 300.0
    MAX_ATTEMPTS = 5
    MAX_ACTIVE = 500

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._items: Dict[str, Dict[str, Any]] = {}

    def _prune_locked(self, now: float) -> None:
        expired = [k for k, v in self._items.items() if now >= float(v.get("expires_at", 0.0))]
        for k in expired:
            self._items.pop(k, None)
        if len(self._items) > self.MAX_ACTIVE:
            ordered = sorted(self._items.items(), key=lambda kv: float(kv[1].get("created_at", 0.0)))
            for k, _ in ordered[: len(self._items) - self.MAX_ACTIVE]:
                self._items.pop(k, None)

    def issue(self, scope_key: str) -> Dict[str, Any]:
        now = time.monotonic()
        cid = f"vch-{uuid.uuid4().hex[:14]}"
        code = f"{1000 + secrets.randbelow(9000)}"
        with self._lock:
            self._prune_locked(now)
            self._items[cid] = {
                "code": code,
                "scope_key": scope_key,
                "attempts": 0,
                "created_at": now,
                "expires_at": now + self.TTL_SEC,
            }
        return {
            "challenge_id": cid,
            "code": code,
            "expires_in_sec": int(self.TTL_SEC),
        }

    def verify_and_consume(self, challenge_id: str, user_code: str, scope_key: str) -> None:
        cid = (challenge_id or "").strip()
        provided = (user_code or "").strip()
        if not cid or not provided:
            raise VerificationCodeError("涉及新增、删除或回滚操作，请先输入界面显示的 4 位数字验证码")
        now = time.monotonic()
        with self._lock:
            self._prune_locked(now)
            entry = self._items.get(cid)
            if entry is None:
                raise VerificationCodeError("验证码已过期或无效，请刷新验证码后重试")
            if entry.get("scope_key") != scope_key:
                raise VerificationCodeError("验证码与当前操作目标不匹配，请重新获取验证码")
            expected = str(entry.get("code") or "")
            if not secrets.compare_digest(expected, provided):
                entry["attempts"] = int(entry.get("attempts") or 0) + 1
                remain = self.MAX_ATTEMPTS - entry["attempts"]
                if remain <= 0:
                    self._items.pop(cid, None)
                    raise VerificationCodeError("验证码错误次数过多已失效，请刷新获取新验证码")
                raise VerificationCodeError(f"4 位数字验证码输入有误，请核对后重试（还可重试 {remain} 次）")
            self._items.pop(cid, None)


_CHALLENGE_STORE = _NumericChallengeStore()


class DataEditorService:
    """数据探查在线编辑、分页筛选、验证码二次确认、原子提交与回滚审计服务."""

    def __init__(self, ctx: PlatformContext) -> None:
        self.ctx = ctx
        self.ensure_schema(ctx.store)

    @staticmethod
    def ensure_schema(store: Any) -> None:
        """幂等注册 Layer 2 私有库在线编辑审计批次与明细表."""
        store.register_table_schema(
            "explorer_edit_batches",
            EXPLORER_EDIT_BATCHES_DDL,
            EXPLORER_EDIT_BATCHES_COLUMNS,
            scope="private",
        )
        store.register_table_schema(
            "explorer_edit_items",
            EXPLORER_EDIT_ITEMS_DDL,
            EXPLORER_EDIT_ITEMS_COLUMNS,
            scope="private",
        )

    # =========================================================================
    # 1. 4 位数字验证码签发
    # =========================================================================

    @staticmethod
    def _commit_scope_key(connection_id: str, schema_name: str, table_name: str) -> str:
        return f"commit:{connection_id.strip()}:{(schema_name or '').strip().lower()}.{(table_name or '').strip().lower()}"

    @staticmethod
    def _rollback_scope_key(batch_id: str) -> str:
        return f"rollback:{batch_id.strip()}"

    def issue_confirm_challenge(
        self,
        *,
        action_kind: str = "commit",
        connection_id: str = "",
        schema_name: str = "",
        table_name: str = "",
        batch_id: str = "",
    ) -> Dict[str, Any]:
        kind = (action_kind or "commit").strip().lower()
        if kind == "rollback":
            bid = (batch_id or "").strip()
            if not bid:
                raise ValueError("回滚验证码缺少 batch_id")
            scope_key = self._rollback_scope_key(bid)
        else:
            cid = (connection_id or "").strip()
            tbl = (table_name or "").strip()
            if not cid or not tbl:
                raise ValueError("提交验证码缺少目标连接或表名")
            scope_key = self._commit_scope_key(cid, schema_name, tbl)
        return _CHALLENGE_STORE.issue(scope_key)

    # =========================================================================
    # 2. 表格浏览（带快速 WHERE / ORDER BY / 服务端分页）与自由 SQL 可编辑查询
    # =========================================================================

    @staticmethod
    def _strip_hidden_columns_and_extract_tokens(
        result: QueryResult,
        *,
        physical_spec: Optional[PhysicalRowIdSpec],
        hidden_key_aliases: Dict[str, str],
    ) -> Tuple[QueryResult, List[Dict[str, Any]]]:
        """剥离结果集中以 `__dog_rid_` / `__dog_k_` / `__dog_rn_` 开头的隐藏列，输出干净网格数据与每行定位 token."""
        rid_index_map: Dict[int, str] = {}
        key_index_map: Dict[int, str] = {}
        visible_indices: List[int] = []

        phys_expr_by_alias: Dict[str, str] = {}
        if physical_spec is not None:
            for idx_p, (col_expr, _cast_tp) in enumerate(physical_spec.columns):
                phys_expr_by_alias[f"{HIDDEN_RID_PREFIX}{idx_p}_{col_expr.lower()}"] = col_expr

        for idx, col in enumerate(result.columns or []):
            cname = str(col.name or "")
            clow = cname.lower()
            if clow in phys_expr_by_alias:
                rid_index_map[idx] = phys_expr_by_alias[clow]
                continue
            if clow in hidden_key_aliases:
                key_index_map[idx] = hidden_key_aliases[clow]
                continue
            if clow.startswith(HIDDEN_RID_PREFIX) or clow.startswith(HIDDEN_KEY_PREFIX) or clow == ORACLE_RN_ALIAS:
                continue
            visible_indices.append(idx)

        clean_cols = [result.columns[i] for i in visible_indices]
        clean_rows: List[List[Any]] = []
        row_tokens: List[Dict[str, Any]] = []

        for row in result.rows or []:
            clean_rows.append([row[i] if i < len(row) else None for i in visible_indices])
            tok: Dict[str, Any] = {}
            if rid_index_map:
                phys_dict = {
                    expr_name: (row[idx] if idx < len(row) else None)
                    for idx, expr_name in rid_index_map.items()
                }
                tok["physical"] = phys_dict
            if key_index_map:
                keys_dict = {
                    real_col: (row[idx] if idx < len(row) else None)
                    for idx, real_col in key_index_map.items()
                }
                tok["keys"] = keys_dict
            row_tokens.append(tok)

        cleaned = QueryResult(
            connection_id=result.connection_id,
            sql=result.sql,
            columns=clean_cols,
            rows=clean_rows,
            row_count=len(clean_rows),
            truncated=result.truncated,
            limit_applied=result.limit_applied,
            elapsed_ms=result.elapsed_ms,
            affected_rows=result.affected_rows,
            message=result.message,
        )
        return cleaned, row_tokens

    def _build_editable_context(
        self,
        *,
        profile: ConnectionProfile,
        meta: TableMeta,
        visible_columns: List[QueryColumn],
        row_tokens: List[Dict[str, Any]],
        logical_tier: str,
        logical_cols: List[str],
        logical_label: str,
        used_physical_spec: Optional[PhysicalRowIdSpec],
        select_items: Optional[Sequence[Any]] = None,
        pagination: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        col_names = [c.name for c in visible_columns]
        col_meta = build_column_edit_metadata(
            col_names, meta, profile.db_type, select_items=select_items
        )
        visible_real_low = {
            str(cm["source_column"]).lower()
            for cm in col_meta
            if cm.get("source_column")
        }

        # 确定最终生效的四级定位策略
        tier = "ALL_COLUMNS"
        loc_cols: List[str] = []
        loc_label = "全字段原值快照匹配"
        loc_warning = ""

        # 判断逻辑键是否全部可用（在可见列或隐藏 token.keys 中）
        first_tok_keys = (
            set((row_tokens[0].get("keys") or {}).keys())
            if row_tokens
            else set()
        )
        first_tok_keys_low = {k.lower() for k in first_tok_keys}
        if logical_tier in ("CUSTOM_KEY", "PRIMARY_KEY", "UNIQUE_KEY") and logical_cols:
            all_present = all(
                (c.lower() in visible_real_low) or (c.lower() in first_tok_keys_low)
                for c in logical_cols
            )
            if all_present or not row_tokens:
                tier = logical_tier
                loc_cols = list(logical_cols)
                loc_label = logical_label

        if tier == "ALL_COLUMNS" and used_physical_spec is not None:
            has_phys = (not row_tokens) or all(
                all(
                    (row_tokens[r_idx].get("physical") or {}).get(expr_nm) is not None
                    for expr_nm, _ in used_physical_spec.columns
                )
                for r_idx in range(min(len(row_tokens), 5))
            )
            if has_phys:
                tier = "PHYSICAL_ROWID"
                loc_cols = [expr_nm for expr_nm, _ in used_physical_spec.columns]
                loc_label = used_physical_spec.label

        if tier == "ALL_COLUMNS":
            loc_cols = [
                cm["source_column"]
                for cm in col_meta
                if cm.get("source_column") and not cm.get("is_binary")
            ]
            loc_label = f"全字段快照匹配 ({len(loc_cols)} 列)"
            loc_warning = (
                "当前表无主键/非空唯一键且无可用物理行号，提交修改或删除时将使用全字段原值匹配，"
                "并启用单行精确守卫（若存在重复行将自动回滚拦截）；你也可以点击定位徽章手动指定虚拟唯一键。"
            )
        elif tier == "CUSTOM_KEY":
            loc_warning = f"当前使用手动指定的虚拟唯一键 ({', '.join(loc_cols)})，提交前将执行单行命中预检。"
        elif profile.db_type == "INCEPTOR":
            loc_warning = "星环 Inceptor 仅 ACID / Holodesk 事务表支持行级 UPDATE / DELETE，提交前将自动执行单行预检。"

        return {
            "editable": True,
            "readonly_reason": "",
            "connection_id": profile.connection_id,
            "db_type": profile.db_type,
            "schema_name": meta.schema_name,
            "table_name": meta.table_name,
            "object_type": meta.object_type or "TABLE",
            "orientation": meta.orientation or "ROW",
            "is_distributed": profile.db_type == "DWS",
            "distribute_keys": list(meta.distribute_keys or []),
            "primary_keys": list(meta.primary_keys or []),
            "unique_keys": [list(g) for g in (meta.unique_keys or [])],
            "locator_tier": tier,
            "locator_columns": loc_cols,
            "locator_label": loc_label,
            "locator_warning": loc_warning,
            "can_define_virtual_key": True,
            "supports_atomic_tx": supports_atomic_transaction(profile.db_type),
            "column_meta": col_meta,
            "table_columns": [c.to_dict() for c in (meta.columns or [])],
            "row_tokens": row_tokens,
            "pagination": pagination,
        }

    def browse_table(
        self,
        *,
        connection_id: str,
        schema_name: str,
        table_name: str,
        where_clause: str = "",
        order_by: str = "",
        page: int = 1,
        page_size: int = 200,
        custom_key_columns: Optional[List[str]] = None,
        progress_cb: ProgressCallback = noop_progress,
    ) -> Dict[str, Any]:
        """带快速 WHERE / ORDER BY / 服务端分页和四级行定位的可编辑表数据浏览."""
        profile = self.ctx.connection_hub.require_profile(connection_id)
        safe_page = max(1, int(page or 1))
        safe_size = max(1, min(2000, int(page_size or 200)))
        eff_schema = (schema_name or profile.effective_default_schema() or "").strip()

        meta = self.ctx.metadata_hub.get_table_metadata(
            connection_id,
            schema_name=eff_schema,
            table_name=table_name,
            force_refresh=False,
            penetrate_views=False,
        )
        # 若旧缓存中无主键且未记录唯一索引，尽力刷新一次确保采集到唯一索引
        if meta.exists and meta.object_type == "TABLE" and not meta.primary_keys and not meta.unique_keys:
            try:
                refreshed = self.ctx.metadata_hub.get_table_metadata(
                    connection_id,
                    schema_name=meta.schema_name,
                    table_name=meta.table_name,
                    force_refresh=True,
                    penetrate_views=False,
                )
                if refreshed.exists:
                    meta = refreshed
            except Exception:
                pass

        actual_schema = meta.schema_name if meta.exists else eff_schema
        actual_table = meta.table_name if meta.exists else table_name

        logical_tier, logical_cols, logical_label = (
            choose_best_logical_locator(meta, custom_key_columns=custom_key_columns)
            if meta.exists and meta.object_type == "TABLE"
            else ("NONE", [], "")
        )

        used_physical_spec: Optional[PhysicalRowIdSpec] = None
        result: Optional[QueryResult] = None
        display_sql = ""

        # 无逻辑唯一键时尝试静默附带物理/分布式行号（失败自动降级回退）
        if meta.exists and meta.object_type == "TABLE" and logical_tier == "NONE":
            for cand_spec in get_physical_rowid_candidates(profile.db_type, meta):
                hidden_projs = build_physical_projection_exprs(cand_spec)
                exec_sql, disp_sql = build_table_browse_sql(
                    profile.db_type,
                    actual_schema,
                    actual_table,
                    where_clause=where_clause,
                    order_by=order_by,
                    page=safe_page,
                    page_size=safe_size,
                    hidden_projections=hidden_projs,
                )
                try:
                    result = self.ctx.query_engine.execute_sql(
                        connection_id,
                        exec_sql,
                        limit=safe_size,
                        timeout_sec=30,
                        progress_cb=progress_cb,
                    )
                    display_sql = disp_sql
                    used_physical_spec = cand_spec
                    break
                except Exception:
                    result = None
                    used_physical_spec = None
                    continue

        if result is None:
            exec_sql, display_sql = build_table_browse_sql(
                profile.db_type,
                actual_schema,
                actual_table,
                where_clause=where_clause,
                order_by=order_by,
                page=safe_page,
                page_size=safe_size,
                hidden_projections=None,
            )
            result = self.ctx.query_engine.execute_sql(
                connection_id,
                exec_sql,
                limit=safe_size,
                timeout_sec=30,
                progress_cb=progress_cb,
            )

        clean_result, row_tokens = self._strip_hidden_columns_and_extract_tokens(
            result,
            physical_spec=used_physical_spec,
            hidden_key_aliases={},
        )
        clean_result.sql = display_sql

        pagination = {
            "mode": "table_browse",
            "page": safe_page,
            "page_size": safe_size,
            "has_prev": safe_page > 1,
            "has_more": bool(clean_result.truncated),
            "where_clause": (where_clause or "").strip(),
            "order_by": (order_by or "").strip(),
        }

        if not meta.exists:
            edit_ctx = {
                "editable": False,
                "readonly_reason": "未在目标数据源元数据中找到该物理表，仅支持只读浏览",
                "connection_id": profile.connection_id,
                "db_type": profile.db_type,
                "schema_name": actual_schema,
                "table_name": actual_table,
                "pagination": pagination,
            }
        elif (meta.object_type or "TABLE").upper() != "TABLE":
            edit_ctx = {
                "editable": False,
                "readonly_reason": f"{meta.object_type}（视图/物化视图）不支持直接在线编辑数据",
                "connection_id": profile.connection_id,
                "db_type": profile.db_type,
                "schema_name": actual_schema,
                "table_name": actual_table,
                "object_type": meta.object_type,
                "pagination": pagination,
            }
        else:
            edit_ctx = self._build_editable_context(
                profile=profile,
                meta=meta,
                visible_columns=clean_result.columns,
                row_tokens=row_tokens,
                logical_tier=logical_tier,
                logical_cols=logical_cols,
                logical_label=logical_label,
                used_physical_spec=used_physical_spec,
                pagination=pagination,
            )

        return {
            "result": clean_result.to_dict(),
            "edit_context": edit_ctx,
            "table_meta": meta.to_dict() if meta.exists else None,
        }

    def execute_editable_sql(
        self,
        *,
        connection_id: str,
        sql: str,
        limit: int = 200,
        timeout_sec: int = 30,
        custom_key_columns: Optional[List[str]] = None,
        progress_cb: ProgressCallback = noop_progress,
    ) -> Dict[str, Any]:
        """执行自由 SQL：自动识别单表 SELECT 并静默附带隐藏定位列，多表/聚合/视图优雅降级为只读."""
        profile = self.ctx.connection_hub.require_profile(connection_id)
        clean_sql = (sql or "").strip()
        if not clean_sql:
            raise ValueError("要执行的 SQL 语句不能为空")
        safe_limit = self.ctx.query_engine.clamp_limit(limit)

        analysis: EditableSqlAnalysis = analyze_editable_select(
            clean_sql,
            db_type=profile.db_type,
            default_schema=profile.effective_default_schema(),
        )

        meta: Optional[TableMeta] = None
        if analysis.is_single_table:
            try:
                meta = self.ctx.metadata_hub.get_table_metadata(
                    connection_id,
                    schema_name=analysis.schema_name,
                    table_name=analysis.table_name,
                    force_refresh=False,
                    penetrate_views=False,
                )
                if meta.exists and meta.object_type == "TABLE" and not meta.primary_keys and not meta.unique_keys:
                    try:
                        refreshed = self.ctx.metadata_hub.get_table_metadata(
                            connection_id,
                            schema_name=meta.schema_name,
                            table_name=meta.table_name,
                            force_refresh=True,
                            penetrate_views=False,
                        )
                        if refreshed.exists:
                            meta = refreshed
                    except Exception:
                        pass
            except Exception:
                meta = None

        # 不可编辑时直接执行原 SQL
        if not analysis.is_single_table or meta is None or not meta.exists or (meta.object_type or "TABLE").upper() != "TABLE":
            result = self.ctx.query_engine.execute_sql(
                connection_id,
                clean_sql,
                limit=safe_limit,
                timeout_sec=timeout_sec,
                progress_cb=progress_cb,
            )
            if not analysis.is_single_table:
                reason = analysis.readonly_reason
            elif meta is None or not meta.exists:
                reason = f"未找到物理表 {analysis.table_name} 的元数据，已自动切换为只读浏览"
            else:
                reason = f"{meta.object_type}（视图/物化视图）不支持直接在线编辑数据"
            return {
                "result": result.to_dict(),
                "edit_context": {
                    "editable": False,
                    "readonly_reason": reason,
                    "connection_id": profile.connection_id,
                    "db_type": profile.db_type,
                    "schema_name": meta.schema_name if meta and meta.exists else analysis.schema_name,
                    "table_name": meta.table_name if meta and meta.exists else analysis.table_name,
                },
                "table_meta": meta.to_dict() if meta and meta.exists else None,
            }

        logical_tier, logical_cols, logical_label = choose_best_logical_locator(
            meta, custom_key_columns=custom_key_columns
        )

        # 判断是否需要静默补列
        explicit_src_low = {
            it.source_column.lower() for it in analysis.select_items if it.source_column
        }
        result: Optional[QueryResult] = None
        used_physical_spec: Optional[PhysicalRowIdSpec] = None
        hidden_key_aliases: Dict[str, str] = {}

        if logical_tier in ("CUSTOM_KEY", "PRIMARY_KEY", "UNIQUE_KEY") and logical_cols:
            missing_keys = (
                []
                if analysis.has_star
                else [c for c in logical_cols if c.lower() not in explicit_src_low]
            )
            if missing_keys:
                key_projs: List[Tuple[str, str]] = []
                for idx_k, k_col in enumerate(missing_keys):
                    alias_nm = f"{HIDDEN_KEY_PREFIX}{idx_k}_{k_col.lower()}"
                    q_col = quote_dialect_ident(k_col, profile.db_type)
                    key_projs.append((f"{{alias}}.{q_col}", alias_nm))
                    hidden_key_aliases[alias_nm.lower()] = k_col
                aug_sql = augment_select_sql_with_hidden_cols(
                    clean_sql, analysis, profile.db_type, key_projs
                )
                try:
                    result = self.ctx.query_engine.execute_sql(
                        connection_id,
                        aug_sql,
                        limit=safe_limit,
                        timeout_sec=timeout_sec,
                        progress_cb=progress_cb,
                    )
                except Exception:
                    result = None
                    hidden_key_aliases = {}
        elif logical_tier == "NONE":
            for cand_spec in get_physical_rowid_candidates(profile.db_type, meta):
                hidden_projs = build_physical_projection_exprs(cand_spec)
                aug_sql = augment_select_sql_with_hidden_cols(
                    clean_sql, analysis, profile.db_type, hidden_projs
                )
                try:
                    result = self.ctx.query_engine.execute_sql(
                        connection_id,
                        aug_sql,
                        limit=safe_limit,
                        timeout_sec=timeout_sec,
                        progress_cb=progress_cb,
                    )
                    used_physical_spec = cand_spec
                    break
                except Exception:
                    result = None
                    used_physical_spec = None
                    continue

        if result is None:
            result = self.ctx.query_engine.execute_sql(
                connection_id,
                clean_sql,
                limit=safe_limit,
                timeout_sec=timeout_sec,
                progress_cb=progress_cb,
            )

        clean_result, row_tokens = self._strip_hidden_columns_and_extract_tokens(
            result,
            physical_spec=used_physical_spec,
            hidden_key_aliases=hidden_key_aliases,
        )
        clean_result.sql = clean_sql

        edit_ctx = self._build_editable_context(
            profile=profile,
            meta=meta,
            visible_columns=clean_result.columns,
            row_tokens=row_tokens,
            logical_tier=logical_tier,
            logical_cols=logical_cols,
            logical_label=logical_label,
            used_physical_spec=used_physical_spec,
            select_items=analysis.select_items,
            pagination={"mode": "sql_query", "page": 1, "page_size": safe_limit, "has_prev": False, "has_more": bool(clean_result.truncated)},
        )

        return {
            "result": clean_result.to_dict(),
            "edit_context": edit_ctx,
            "table_meta": meta.to_dict(),
        }

    # =========================================================================
    # 3. 变更预览与原子事务提交
    # =========================================================================

    def preview_changes(
        self,
        *,
        connection_id: str,
        schema_name: str,
        table_name: str,
        locator_tier: str,
        locator_columns: List[str],
        operations: List[Dict[str, Any]],
    ) -> Dict[str, Any]:
        """在不写入目标库的前提下，生成完整待执行 SQL、逆向回滚 SQL、风险提示与验证码门槛判定."""
        if not operations:
            raise ValueError("当前没有任何待提交的数据修改")
        profile = self.ctx.connection_hub.require_profile(connection_id)
        meta = self.ctx.metadata_hub.get_table_metadata(
            connection_id,
            schema_name=schema_name or profile.effective_default_schema(),
            table_name=table_name,
            force_refresh=False,
            penetrate_views=False,
        )
        if not meta.exists:
            raise ValueError(f"未找到目标物理表 {schema_name}.{table_name}")
        if (meta.object_type or "TABLE").upper() != "TABLE":
            raise ValueError(f"{meta.object_type} 不支持在线修改数据")

        planned, warnings = plan_dml_batch(
            db_type=profile.db_type,
            driver_track=profile.driver_track,
            meta=meta,
            locator_tier=locator_tier,
            locator_columns=locator_columns,
            operations=operations,
        )
        ins_cnt = sum(1 for p in planned if p.op_type == "INSERT")
        upd_cnt = sum(1 for p in planned if p.op_type == "UPDATE")
        del_cnt = sum(1 for p in planned if p.op_type == "DELETE")
        requires_captcha = (ins_cnt + del_cnt) > 0

        return {
            "connection_id": profile.connection_id,
            "connection_name": profile.name,
            "db_type": profile.db_type,
            "schema_name": meta.schema_name,
            "table_name": meta.table_name,
            "locator_tier": planned[0].locator_tier if planned else locator_tier,
            "locator_columns": planned[0].locator_columns if planned else list(locator_columns or []),
            "insert_count": ins_cnt,
            "update_count": upd_cnt,
            "delete_count": del_cnt,
            "total_count": len(planned),
            "requires_captcha": requires_captcha,
            "warnings": warnings,
            "statements": [
                {
                    "item_index": p.item_index,
                    "op_type": p.op_type,
                    "row_ref": p.row_ref,
                    "locator_tier": p.locator_tier,
                    "forward_sql": p.forward_sql_display,
                    "rollback_sql": p.rollback_sql_display,
                    "changed_columns": p.changed_columns,
                }
                for p in planned
            ],
            "forward_sql_text": ";\n".join(p.forward_sql_display for p in planned) + ";",
            "rollback_sql_text": ";\n".join(
                p.rollback_sql_display for p in reversed(planned) if p.rollback_sql_display
            )
            + ";",
        }

    def _begin_atomic_tx(self, conn: Any, profile: ConnectionProfile) -> None:
        if isinstance(conn, InceptorThriftClient):
            return
        if isinstance(conn, JdbcConnectionAdapter):
            conn.set_autocommit(False)
            return
        if profile.db_type == "SQLITE":
            return
        if profile.db_type in ("MYSQL", "MARIADB", "OCEANBASE", "DORIS", "STARROCKS", "TIDB"):
            if hasattr(conn, "autocommit"):
                try:
                    conn.autocommit(False)
                except TypeError:
                    conn.autocommit = False
            if supports_atomic_transaction(profile.db_type) and hasattr(conn, "begin"):
                try:
                    conn.begin()
                except Exception:
                    pass
            return
        # psycopg2 (DWS / PGSQL / KINGBASE)
        if hasattr(conn, "autocommit"):
            try:
                conn.autocommit = False
            except Exception:
                pass

    def _run_preflight_count(
        self,
        conn: Any,
        profile: ConnectionProfile,
        sql: str,
        params: Sequence[Any],
    ) -> int:
        bound_params = [
            _normalize_param_for_driver(v, profile.db_type, profile.driver_track) for v in params
        ]
        if isinstance(conn, InceptorThriftClient):
            rows = conn.execute_query(sql, max_rows=2)
            return int(rows[0][0]) if rows and rows[0] else 0
        if isinstance(conn, JdbcConnectionAdapter):
            with conn.cursor() as cur:
                cur.execute(sql, bound_params if bound_params else None, timeout_sec=15, max_rows=2)
                row = cur.fetchone()
                return int(row[0]) if row and row[0] is not None else 0
        if profile.db_type == "SQLITE":
            cur = conn.execute(sql, bound_params)
            try:
                row = cur.fetchone()
                return int(row[0]) if row and row[0] is not None else 0
            finally:
                cur.close()
        cur = conn.cursor()
        try:
            cur.execute(sql, tuple(bound_params) if bound_params else None)
            row = cur.fetchone()
            return int(row[0]) if row and row[0] is not None else 0
        finally:
            cur.close()

    def _exec_single_dml(
        self,
        conn: Any,
        profile: ConnectionProfile,
        sql: str,
        params: Sequence[Any],
        *,
        returning_cols: Optional[Sequence[str]] = None,
    ) -> Tuple[int, Optional[Dict[str, Any]], Any]:
        """执行单条参数化 DML，返回 `(affected_rows, returning_dict_or_none, lastrowid)`."""
        bound_params = [
            _normalize_param_for_driver(v, profile.db_type, profile.driver_track) for v in params
        ]
        if isinstance(conn, InceptorThriftClient):
            conn.execute_query(sql, max_rows=1)
            return -1, None, None

        if isinstance(conn, JdbcConnectionAdapter):
            with conn.cursor() as cur:
                cur.execute(sql, bound_params if bound_params else None, timeout_sec=30)
                affected = int(cur.rowcount if cur.rowcount is not None else -1)
                return affected, None, None

        if profile.db_type == "SQLITE":
            cur = conn.execute(sql, bound_params)
            try:
                affected = int(cur.rowcount if cur.rowcount is not None else -1)
                return affected, None, getattr(cur, "lastrowid", None)
            finally:
                cur.close()

        # DB-API (psycopg2 / PyMySQL)
        cur = conn.cursor()
        try:
            if returning_cols and profile.db_type in ("PGSQL", "DWS", "KINGBASE"):
                ret_sql = (
                    sql
                    + " RETURNING "
                    + ", ".join(quote_dialect_ident(c, profile.db_type) for c in returning_cols)
                )
                try:
                    cur.execute("SAVEPOINT __dog_ret_sp")
                    cur.execute(ret_sql, tuple(bound_params) if bound_params else None)
                    rrow = cur.fetchone()
                    cur.execute("RELEASE SAVEPOINT __dog_ret_sp")
                    ret_map = (
                        {
                            c: serialize_cell_value(rrow[i])
                            for i, c in enumerate(returning_cols)
                            if i < len(rrow)
                        }
                        if rrow
                        else None
                    )
                    affected = int(cur.rowcount if cur.rowcount is not None else 1)
                    return affected, ret_map, None
                except Exception:
                    try:
                        cur.execute("ROLLBACK TO SAVEPOINT __dog_ret_sp")
                        cur.execute("RELEASE SAVEPOINT __dog_ret_sp")
                    except Exception:
                        pass
            cur.execute(sql, tuple(bound_params) if bound_params else None)
            affected = int(cur.rowcount if cur.rowcount is not None else -1)
            return affected, None, getattr(cur, "lastrowid", None)
        finally:
            cur.close()

    @staticmethod
    def _refine_insert_rollback_with_generated_pk(
        item: PlannedDmlItem,
        *,
        meta: TableMeta,
        profile: ConnectionProfile,
        returned_pk: Optional[Dict[str, Any]],
        lastrowid: Any,
    ) -> None:
        """若自增/默认主键在 INSERT 执行后被捕获，精准补全 after_row 与逆向 DELETE 回滚 SQL."""
        pk_cols = list(meta.primary_keys or [])
        if not pk_cols:
            return
        captured: Dict[str, Any] = {}
        if returned_pk:
            for k in pk_cols:
                if k in returned_pk and returned_pk[k] is not None:
                    captured[k] = returned_pk[k]
        elif len(pk_cols) == 1 and lastrowid is not None and pk_cols[0] not in item.after_row:
            if not isinstance(lastrowid, int) or lastrowid > 0:
                captured[pk_cols[0]] = lastrowid
        if not captured:
            return

        for k, v in captured.items():
            item.after_row[k] = v

        if all(k in item.after_row and item.after_row[k] is not None for k in pk_cols):
            dt = profile.db_type
            param_style = detect_driver_param_style(dt, profile.driver_track)
            ph = sql_param_placeholder(param_style)
            target_ref = format_qualified_table(meta.schema_name, meta.table_name, dt)
            exec_parts: List[str] = []
            disp_parts: List[str] = []
            rb_params: List[Any] = []
            for k in pk_cols:
                val = item.after_row[k]
                q_k = quote_dialect_ident(k, dt)
                lit = format_sql_literal(val, dt)
                disp_parts.append(f"{q_k} = {lit}")
                if param_style == "literal":
                    exec_parts.append(f"{q_k} = {lit}")
                else:
                    exec_parts.append(f"{q_k} = {ph}")
                    rb_params.append(val)
            item.locator_tier = "PRIMARY_KEY"
            item.locator_columns = pk_cols
            item.rollback_sql_exec = f"DELETE FROM {target_ref} WHERE {' AND '.join(exec_parts)}"
            item.rollback_params = rb_params
            item.rollback_sql_display = f"DELETE FROM {target_ref} WHERE {' AND '.join(disp_parts)}"

    def commit_changes(
        self,
        *,
        connection_id: str,
        schema_name: str,
        table_name: str,
        locator_tier: str,
        locator_columns: List[str],
        operations: List[Dict[str, Any]],
        challenge_id: str = "",
        verification_code: str = "",
        note: str = "",
        progress_cb: ProgressCallback = noop_progress,
    ) -> Dict[str, Any]:
        """校验验证码（如含 INSERT/DELETE）并在单事务内原子提交整批变更，同步落盘 Layer 2 回滚日志."""
        if not operations:
            raise ValueError("当前没有任何待提交的数据修改")

        profile = self.ctx.connection_hub.require_profile(connection_id)
        meta = self.ctx.metadata_hub.get_table_metadata(
            connection_id,
            schema_name=schema_name or profile.effective_default_schema(),
            table_name=table_name,
            force_refresh=False,
            penetrate_views=False,
        )
        if not meta.exists:
            raise ValueError(f"未找到目标物理表 {schema_name}.{table_name}")
        if (meta.object_type or "TABLE").upper() != "TABLE":
            raise ValueError(f"{meta.object_type} 不支持在线修改数据")

        planned, _warnings = plan_dml_batch(
            db_type=profile.db_type,
            driver_track=profile.driver_track,
            meta=meta,
            locator_tier=locator_tier,
            locator_columns=locator_columns,
            operations=operations,
        )

        ins_cnt = sum(1 for p in planned if p.op_type == "INSERT")
        upd_cnt = sum(1 for p in planned if p.op_type == "UPDATE")
        del_cnt = sum(1 for p in planned if p.op_type == "DELETE")
        has_insert_or_delete = (ins_cnt + del_cnt) > 0

        # 后端独立校验 4 位数字验证码（严禁信任前端标志）
        if has_insert_or_delete:
            scope_key = self._commit_scope_key(profile.connection_id, meta.schema_name, meta.table_name)
            _CHALLENGE_STORE.verify_and_consume(challenge_id, verification_code, scope_key)

        t0 = time.perf_counter()
        total_ops = len(planned)
        progress_cb(15, "准备事务", f"正在建立到 {profile.name} 的写事务会话...", 0, total_ops)

        affected_list: List[int] = []
        with self.ctx.connection_hub.session(connection_id, timeout_sec=30) as conn:
            self._begin_atomic_tx(conn, profile)
            try:
                # 阶段 1：前置单行命中预检（无强唯一键或非事务库）
                progress_cb(30, "单行守卫预检", "正在核验变更行的唯一命中性...", 0, total_ops)
                for item in planned:
                    if item.op_type in ("UPDATE", "DELETE") and item.needs_preflight_count and item.preflight_sql:
                        hit_cnt = self._run_preflight_count(
                            conn, profile, item.preflight_sql, item.preflight_params
                        )
                        if hit_cnt == 0:
                            raise RowMatchConflictError(
                                f"第 {item.item_index + 1} 条 {item.op_type} 未命中任何记录（数据可能已被他人修改或删除），整批已自动回滚",
                                row_ref=item.row_ref,
                                item_index=item.item_index,
                                matched_rows=0,
                            )
                        if hit_cnt > 1:
                            raise RowMatchConflictError(
                                f"第 {item.item_index + 1} 条 {item.op_type} 命中了 {hit_cnt} 条完全相同的重复记录（违反单行精确守卫），整批已自动回滚；请先为表建唯一键或手动指定虚拟唯一键",
                                row_ref=item.row_ref,
                                item_index=item.item_index,
                                matched_rows=hit_cnt,
                            )

                # 阶段 2：逐条执行参数化 DML 并严格校验 affected_rows == 1
                for step_i, item in enumerate(planned, start=1):
                    pct = 35 + int(50 * step_i / max(1, total_ops))
                    progress_cb(
                        pct,
                        "执行写入",
                        f"正在执行第 {step_i}/{total_ops} 条 ({item.op_type})...",
                        step_i,
                        total_ops,
                    )
                    affected, ret_pk, last_rid = self._exec_single_dml(
                        conn,
                        profile,
                        item.forward_sql_exec,
                        item.forward_params,
                        returning_cols=item.pg_returning_pk if item.op_type == "INSERT" else None,
                    )
                    if item.op_type in ("UPDATE", "DELETE") and affected >= 0:
                        if affected == 0:
                            raise RowMatchConflictError(
                                f"第 {item.item_index + 1} 条 {item.op_type} 实际影响 0 行（数据可能已变动或与原值一致），整批已自动回滚",
                                row_ref=item.row_ref,
                                item_index=item.item_index,
                                matched_rows=0,
                            )
                        if affected > 1:
                            raise RowMatchConflictError(
                                f"第 {item.item_index + 1} 条 {item.op_type} 实际影响 {affected} 行（超过单行守卫上限），整批已自动回滚",
                                row_ref=item.row_ref,
                                item_index=item.item_index,
                                matched_rows=affected,
                            )
                    if item.op_type == "INSERT":
                        self._refine_insert_rollback_with_generated_pk(
                            item,
                            meta=meta,
                            profile=profile,
                            returned_pk=ret_pk,
                            lastrowid=last_rid,
                        )
                    affected_list.append(max(1, affected) if affected >= 0 else 1)

                # 阶段 3：原子提交
                if hasattr(conn, "commit"):
                    conn.commit()
            except Exception as exc:
                if hasattr(conn, "rollback"):
                    try:
                        conn.rollback()
                    except Exception:
                        pass
                elapsed_ms = (time.perf_counter() - t0) * 1000.0
                self.ctx.store.add_log(
                    "ERROR",
                    f"数据编辑 [{profile.name}]",
                    f"{meta.schema_name}.{meta.table_name} 提交失败已回滚 ({elapsed_ms:.1f} ms): {exc}",
                    sql_text=";\n".join(p.forward_sql_display for p in planned)[:2000],
                )
                raise

        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        progress_cb(92, "写入审计日志", "正在将修改快照与回滚脚本落盘至本地私有日志...", total_ops, total_ops)

        batch_record = self._persist_audit_batch(
            profile=profile,
            meta=meta,
            batch_kind="COMMIT",
            planned=planned,
            affected_list=affected_list,
            elapsed_ms=elapsed_ms,
            note=note,
        )

        summary_msg = (
            f"提交成功：{meta.schema_name}.{meta.table_name} "
            f"(+{ins_cnt} 新增 / ~{upd_cnt} 修改 / -{del_cnt} 删除，耗时 {elapsed_ms:.1f} ms)"
        )
        self.ctx.store.add_log(
            "INFO",
            f"数据编辑 [{profile.name}]",
            summary_msg,
            sql_text=batch_record["forward_sql_text"][:2000],
        )

        return {
            "batch": batch_record,
            "message": summary_msg,
            "elapsed_ms": elapsed_ms,
        }

    def _persist_audit_batch(
        self,
        *,
        profile: ConnectionProfile,
        meta: TableMeta,
        batch_kind: str,
        planned: Sequence[PlannedDmlItem],
        affected_list: Sequence[int],
        elapsed_ms: float,
        note: str = "",
        rollback_of_batch_id: str = "",
    ) -> Dict[str, Any]:
        batch_id = f"edb-{uuid.uuid4().hex[:14]}"
        now = _now_str()
        ins_cnt = sum(1 for p in planned if p.op_type == "INSERT")
        upd_cnt = sum(1 for p in planned if p.op_type == "UPDATE")
        del_cnt = sum(1 for p in planned if p.op_type == "DELETE")
        used_tier = planned[0].locator_tier if planned else ""
        used_cols = planned[0].locator_columns if planned else []
        fwd_text = ";\n".join(p.forward_sql_display for p in planned if p.forward_sql_display)
        if fwd_text:
            fwd_text += ";"
        rb_text = ";\n".join(
            p.rollback_sql_display for p in reversed(planned) if p.rollback_sql_display
        )
        if rb_text:
            rb_text += ";"

        with self.ctx.store.module_db("private") as conn:
            conn.execute(
                """
                INSERT INTO explorer_edit_batches (
                    batch_id, batch_kind, status, connection_id, connection_name,
                    db_type, schema_name, table_name, locator_tier, locator_columns_json,
                    insert_count, update_count, delete_count, total_count, elapsed_ms,
                    forward_sql_text, rollback_sql_text, rollback_of_batch_id,
                    rolled_back_by_batch_id, rolled_back_at, note, created_at
                ) VALUES (?, ?, 'APPLIED', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '', '', ?, ?)
                """,
                (
                    batch_id,
                    batch_kind,
                    profile.connection_id,
                    profile.name,
                    profile.db_type,
                    meta.schema_name,
                    meta.table_name,
                    used_tier,
                    _safe_json_dumps(used_cols),
                    ins_cnt,
                    upd_cnt,
                    del_cnt,
                    len(planned),
                    float(elapsed_ms),
                    fwd_text,
                    rb_text,
                    rollback_of_batch_id,
                    (note or "").strip()[:300],
                    now,
                ),
            )
            for idx, p in enumerate(planned):
                aff = affected_list[idx] if idx < len(affected_list) else 1
                conn.execute(
                    """
                    INSERT INTO explorer_edit_items (
                        batch_id, item_index, op_type, row_ref, locator_tier,
                        locator_columns_json, changed_columns_json, before_row_json,
                        after_row_json, forward_sql, rollback_sql, rollback_exec_sql,
                        rollback_params_json, affected_rows, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        batch_id,
                        int(p.item_index),
                        p.op_type,
                        p.row_ref,
                        p.locator_tier,
                        _safe_json_dumps(p.locator_columns),
                        _safe_json_dumps(p.changed_columns),
                        _safe_json_dumps(p.before_row),
                        _safe_json_dumps(p.after_row),
                        p.forward_sql_display,
                        p.rollback_sql_display,
                        p.rollback_sql_exec,
                        _safe_json_dumps(p.rollback_params),
                        int(aff),
                        now,
                    ),
                )
        return self.get_edit_batch_detail(batch_id) or {"batch_id": batch_id}

    # =========================================================================
    # 4. 变更日志查询与一键在线回滚
    # =========================================================================

    @staticmethod
    def _row_to_batch_dict(row: Any) -> Dict[str, Any]:
        return {
            "batch_id": str(row["batch_id"]),
            "batch_kind": str(row["batch_kind"] or "COMMIT"),
            "status": str(row["status"] or "APPLIED"),
            "connection_id": str(row["connection_id"] or ""),
            "connection_name": str(row["connection_name"] or ""),
            "db_type": str(row["db_type"] or ""),
            "schema_name": str(row["schema_name"] or ""),
            "table_name": str(row["table_name"] or ""),
            "locator_tier": str(row["locator_tier"] or ""),
            "locator_columns": _safe_json_loads(row["locator_columns_json"], []),
            "insert_count": int(row["insert_count"] or 0),
            "update_count": int(row["update_count"] or 0),
            "delete_count": int(row["delete_count"] or 0),
            "total_count": int(row["total_count"] or 0),
            "elapsed_ms": round(float(row["elapsed_ms"] or 0.0), 2),
            "forward_sql_text": str(row["forward_sql_text"] or ""),
            "rollback_sql_text": str(row["rollback_sql_text"] or ""),
            "rollback_of_batch_id": str(row["rollback_of_batch_id"] or ""),
            "rolled_back_by_batch_id": str(row["rolled_back_by_batch_id"] or ""),
            "rolled_back_at": str(row["rolled_back_at"] or ""),
            "note": str(row["note"] or ""),
            "created_at": str(row["created_at"] or ""),
        }

    @staticmethod
    def _row_to_item_dict(row: Any) -> Dict[str, Any]:
        return {
            "id": int(row["id"]),
            "batch_id": str(row["batch_id"]),
            "item_index": int(row["item_index"] or 0),
            "op_type": str(row["op_type"] or ""),
            "row_ref": str(row["row_ref"] or ""),
            "locator_tier": str(row["locator_tier"] or ""),
            "locator_columns": _safe_json_loads(row["locator_columns_json"], []),
            "changed_columns": _safe_json_loads(row["changed_columns_json"], []),
            "before_row": _safe_json_loads(row["before_row_json"], {}),
            "after_row": _safe_json_loads(row["after_row_json"], {}),
            "forward_sql": str(row["forward_sql"] or ""),
            "rollback_sql": str(row["rollback_sql"] or ""),
            "affected_rows": int(row["affected_rows"] or 0),
            "created_at": str(row["created_at"] or ""),
        }

    def list_edit_batches(
        self,
        *,
        connection_id: Optional[str] = None,
        schema_name: Optional[str] = None,
        table_name: Optional[str] = None,
        limit: int = 80,
    ) -> List[Dict[str, Any]]:
        safe_limit = max(1, min(300, int(limit or 80)))
        where_parts: List[str] = []
        params: List[Any] = []
        if connection_id and connection_id.strip():
            where_parts.append("connection_id = ?")
            params.append(connection_id.strip())
        if schema_name and schema_name.strip():
            where_parts.append("LOWER(schema_name) = LOWER(?)")
            params.append(schema_name.strip())
        if table_name and table_name.strip():
            where_parts.append("LOWER(table_name) = LOWER(?)")
            params.append(table_name.strip())

        where_sql = ("WHERE " + " AND ".join(where_parts)) if where_parts else ""
        params.append(safe_limit)
        with self.ctx.store.module_db("private") as conn:
            rows = conn.execute(
                f"""
                SELECT * FROM explorer_edit_batches
                {where_sql}
                ORDER BY created_at DESC, rowid DESC
                LIMIT ?
                """,
                params,
            ).fetchall()
        return [self._row_to_batch_dict(r) for r in rows]

    def get_edit_batch_detail(self, batch_id: str) -> Optional[Dict[str, Any]]:
        bid = (batch_id or "").strip()
        if not bid:
            return None
        with self.ctx.store.module_db("private") as conn:
            b_row = conn.execute(
                "SELECT * FROM explorer_edit_batches WHERE batch_id = ?", (bid,)
            ).fetchone()
            if b_row is None:
                return None
            i_rows = conn.execute(
                "SELECT * FROM explorer_edit_items WHERE batch_id = ? ORDER BY item_index ASC, id ASC",
                (bid,),
            ).fetchall()
        batch = self._row_to_batch_dict(b_row)
        batch["items"] = [self._row_to_item_dict(r) for r in i_rows]
        return batch

    def rollback_edit_batch(
        self,
        *,
        batch_id: str,
        challenge_id: str,
        verification_code: str,
        note: str = "",
        progress_cb: ProgressCallback = noop_progress,
    ) -> Dict[str, Any]:
        """按 LIFO 逆序在一个原子事务内一键回滚指定修改批次（强制校验 4 位数字验证码）."""
        bid = (batch_id or "").strip()
        if not bid:
            raise ValueError("缺少要回滚的批次 ID")

        with self.ctx.store.module_db("private") as conn:
            b_row = conn.execute(
                "SELECT * FROM explorer_edit_batches WHERE batch_id = ?", (bid,)
            ).fetchone()
            if b_row is None:
                raise LookupError(f"未找到数据变更批次 ({bid})")
            i_rows = conn.execute(
                "SELECT * FROM explorer_edit_items WHERE batch_id = ? ORDER BY item_index DESC, id DESC",
                (bid,),
            ).fetchall()

        orig = self._row_to_batch_dict(b_row)
        if orig["status"] == "ROLLED_BACK":
            raise ValueError("该变更批次已经执行过回滚，不可重复回滚")
        if orig["batch_kind"] == "ROLLBACK":
            raise ValueError("回滚审计记录本身不支持再次反向回滚")
        if not i_rows:
            raise ValueError("该批次没有可回滚的明细记录")

        # 强制核销回滚 4 位数字验证码
        _CHALLENGE_STORE.verify_and_consume(
            challenge_id, verification_code, self._rollback_scope_key(bid)
        )

        profile = self.ctx.connection_hub.require_profile(orig["connection_id"])
        meta = self.ctx.metadata_hub.get_table_metadata(
            orig["connection_id"],
            schema_name=orig["schema_name"],
            table_name=orig["table_name"],
            force_refresh=False,
            penetrate_views=False,
        )
        if not meta.exists:
            meta = TableMeta(
                schema_name=orig["schema_name"],
                table_name=orig["table_name"],
                exists=True,
            )

        # 校验每条明细均具备可执行回滚 SQL
        rb_steps: List[Tuple[int, str, str, List[Any], Dict[str, Any]]] = []
        for idx_r, ir in enumerate(i_rows):
            rb_exec = str(ir["rollback_exec_sql"] or "").strip()
            rb_disp = str(ir["rollback_sql"] or "").strip()
            rb_params = _safe_json_loads(ir["rollback_params_json"], [])
            orig_op = str(ir["op_type"] or "").upper()
            inv_op = "INSERT" if orig_op == "DELETE" else ("DELETE" if orig_op == "INSERT" else "UPDATE")
            if not rb_exec:
                raise ValueError(
                    f"第 {int(ir['item_index']) + 1} 条记录 ({orig_op}) 缺少可执行逆向 SQL，无法安全自动回滚，请手工核对后处理"
                )
            rb_steps.append((idx_r, inv_op, rb_exec, rb_params if isinstance(rb_params, list) else [], dict(ir)))

        t0 = time.perf_counter()
        total_steps = len(rb_steps)
        progress_cb(20, "准备回滚事务", f"正在建立到 {profile.name} 的回滚事务...", 0, total_steps)

        rb_planned: List[PlannedDmlItem] = []
        rb_affected: List[int] = []

        with self.ctx.connection_hub.session(profile.connection_id, timeout_sec=30) as conn:
            self._begin_atomic_tx(conn, profile)
            try:
                for step_no, (idx_r, inv_op, rb_exec, rb_params, raw_ir) in enumerate(rb_steps, start=1):
                    pct = 25 + int(60 * step_no / max(1, total_steps))
                    progress_cb(
                        pct,
                        "执行逆向回滚",
                        f"正在按逆序执行第 {step_no}/{total_steps} 条回滚 ({inv_op})...",
                        step_no,
                        total_steps,
                    )
                    affected, _, _ = self._exec_single_dml(conn, profile, rb_exec, rb_params)
                    if inv_op in ("UPDATE", "DELETE") and affected >= 0:
                        if affected == 0:
                            raise RowMatchConflictError(
                                f"回滚第 {step_no} 步 ({inv_op}) 未命中目标记录（提交后数据可能已被再次修改），整批回滚已安全中止",
                                row_ref=str(raw_ir.get("row_ref") or ""),
                                item_index=int(raw_ir.get("item_index") or 0),
                                matched_rows=0,
                            )
                        if affected > 1:
                            raise RowMatchConflictError(
                                f"回滚第 {step_no} 步 ({inv_op}) 命中 {affected} 条记录（超出单行守卫上限），整批回滚已安全中止",
                                row_ref=str(raw_ir.get("row_ref") or ""),
                                item_index=int(raw_ir.get("item_index") or 0),
                                matched_rows=affected,
                            )
                    rb_affected.append(max(1, affected) if affected >= 0 else 1)
                    rb_planned.append(
                        PlannedDmlItem(
                            item_index=idx_r,
                            op_type=inv_op,
                            row_ref=str(raw_ir.get("row_ref") or ""),
                            locator_tier=str(raw_ir.get("locator_tier") or ""),
                            locator_columns=_safe_json_loads(raw_ir.get("locator_columns_json"), []),
                            needs_preflight_count=False,
                            preflight_sql="",
                            preflight_params=[],
                            forward_sql_exec=rb_exec,
                            forward_params=rb_params,
                            forward_sql_display=str(raw_ir.get("rollback_sql") or rb_exec),
                            rollback_sql_exec="",
                            rollback_params=[],
                            rollback_sql_display=str(raw_ir.get("forward_sql") or ""),
                            before_row=_safe_json_loads(raw_ir.get("after_row_json"), {}),
                            after_row=_safe_json_loads(raw_ir.get("before_row_json"), {}),
                            changed_columns=_safe_json_loads(raw_ir.get("changed_columns_json"), []),
                        )
                    )
                if hasattr(conn, "commit"):
                    conn.commit()
            except Exception as exc:
                if hasattr(conn, "rollback"):
                    try:
                        conn.rollback()
                    except Exception:
                        pass
                elapsed_ms = (time.perf_counter() - t0) * 1000.0
                self.ctx.store.add_log(
                    "ERROR",
                    f"数据回滚 [{profile.name}]",
                    f"批次 {bid} 回滚失败 ({elapsed_ms:.1f} ms): {exc}",
                    sql_text=orig["rollback_sql_text"][:2000],
                )
                raise

        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        rb_batch = self._persist_audit_batch(
            profile=profile,
            meta=meta,
            batch_kind="ROLLBACK",
            planned=rb_planned,
            affected_list=rb_affected,
            elapsed_ms=elapsed_ms,
            note=note or f"一键回滚批次 {bid}",
            rollback_of_batch_id=bid,
        )
        now = _now_str()
        with self.ctx.store.module_db("private") as conn:
            conn.execute(
                """
                UPDATE explorer_edit_batches
                SET status = 'ROLLED_BACK', rolled_back_by_batch_id = ?, rolled_back_at = ?
                WHERE batch_id = ?
                """,
                (rb_batch["batch_id"], now, bid),
            )

        msg = f"已成功回滚批次 {bid}（共还原 {len(rb_planned)} 条变更，耗时 {elapsed_ms:.1f} ms）"
        self.ctx.store.add_log(
            "INFO",
            f"数据回滚 [{profile.name}]",
            msg,
            sql_text=rb_batch["forward_sql_text"][:2000],
        )
        return {
            "rollback_batch": rb_batch,
            "original_batch": self.get_edit_batch_detail(bid),
            "message": msg,
            "elapsed_ms": elapsed_ms,
        }
