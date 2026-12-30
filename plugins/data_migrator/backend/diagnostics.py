"""Data.O.G「数据迁移」插件结构化异常诊断、执行日志脱敏与详细报告渲染 (diagnostics.py).

核心职责：
1. 从数据库驱动异常 (psycopg2 / PyMySQL / JDBC / SQLite / Inceptor / Rust Sidecar) 中提取
   SQLSTATE、底层诊断详情 (detail/hint/context/column/constraint)、失败阶段、失败 SQL 与精简堆栈；
2. 自动匹配常见数仓迁移故障根因与排查建议（主键冲突、非空约束、字段超长、精度溢出、权限、网络超时等）；
3. 严格脱敏数据库连接密码、凭据参数与本机私有目录路径，确保零敏感信息进入日志、回执或导出文件；
4. 渲染可供查看、复制与离线归档的详细 `.log` 文本报告与 `.md` Markdown 诊断摘要。
"""

from __future__ import annotations

import datetime
import os
import re
import traceback
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple


STAGE_LABELS: Dict[str, str] = {
    "preflight": "前置体检",
    "connect": "连接/握手",
    "prepare": "目标建表/清理",
    "index_drop": "卸载二级索引",
    "extract": "源端读取",
    "transform": "字段转换/脱敏",
    "write": "目标写入",
    "commit": "事务提交",
    "backpressure": "背压等待",
    "spill": "硬盘中转",
    "copy_pipe": "COPY 直通",
    "merge": "临时表合并",
    "archive_write": "归档写入",
    "archive_read": "归档读取",
    "csv_read": "CSV 读取/解析",
    "csv_export": "CSV 极速导出",
    "sidecar": "Rust 引擎",
    "fallback": "通道降级",
    "index_restore": "恢复二级索引",
    "finish": "作业收尾",
    "unknown": "执行异常",
}

_SENSITIVE_KV_RE = re.compile(
    r"(?i)\b(password|passwd|pwd|secret|access_key|secret_key|api_key|token)\s*([=:])\s*([^\s,;'\"]+)"
)
_URL_CRED_RE = re.compile(r"([a-zA-Z][a-zA-Z0-9+.-]*://[^:\s/@]+:)([^@\s/]+)(@)")
_PRIVATE_VAULT_RE = re.compile(r"(?i)([A-Za-z]:\\[^\s'\"]*\.dataog[^\s'\"]*|/[^\s'\"]*\.dataog[^\s'\"]*)")
_SQLSTATE_RE = re.compile(r"\b(?:SQLSTATE\s*[:=]?\s*|\[)?([0-9A-Z]{5}|ORA-\d{5}|HY\d{3})(?:\])?\b")


def now_ts_str() -> str:
    return datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def stage_label(stage: str) -> str:
    key = str(stage or "").strip().lower()
    return STAGE_LABELS.get(key, key or STAGE_LABELS["unknown"])


def sanitize_diagnostic_text(text: Any, *, secrets: Sequence[str] = ()) -> str:
    """脱敏诊断文本中的显式连接密码、凭据键值对、URL 密码段与私有目录路径."""
    raw = str(text or "")
    if not raw:
        return ""
    out = raw
    for sec in secrets or ():
        s = str(sec or "")
        if len(s) >= 3 and s in out:
            out = out.replace(s, "***")
    out = _SENSITIVE_KV_RE.sub(r"\1\2***", out)
    out = _URL_CRED_RE.sub(r"\1***\3", out)
    out = _PRIVATE_VAULT_RE.sub("<private>", out)
    return out


def classify_error_hint(message: str, sqlstate: str = "", db_detail: str = "") -> Tuple[str, str]:
    """根据 SQLSTATE 与错误正文自动归类故障原因并给出可执行排查建议."""
    code = str(sqlstate or "").strip().upper()
    hay = f"{code} {message} {db_detail}".lower()

    if code == "23505" or "duplicate key" in hay or "unique constraint" in hay or "duplicate entry" in hay or "ora-00001" in hay:
        return (
            "主键或唯一约束冲突",
            "目标表已存在相同主键/唯一键记录。建议切换「清表重灌」「按日期先删后写」或「主键合并 (STAGE_UPSERT)」，或在续跑前核对未完成分片边界。",
        )
    if code == "23502" or "not-null constraint" in hay or "cannot be null" in hay or "not null constraint" in hay or "ora-01400" in hay:
        return (
            "目标表非空列收到空值",
            "目标表存在 NOT NULL 且无默认值的列未赋值或源数据含 NULL。建议在「映射与切片」中为必填列补充常量/派生列，或在源端表达式使用 COALESCE 兜底。",
        )
    if code == "23503" or "foreign key constraint" in hay or "ora-02291" in hay:
        return (
            "外键约束冲突",
            "目标表存在外键依赖，请先同步父表或在写入前核对目标表外键约束。",
        )
    if code == "23514" or "check constraint" in hay or "ora-02290" in hay:
        return (
            "检查约束 (CHECK) 不满足",
            "源端存在不满足目标表 CHECK 约束的数据行，建议在「源端过滤」或列转换表达式中清洗异常值。",
        )
    if (
        code == "22001"
        or "value too long" in hay
        or "data too long" in hay
        or "string data, right truncation" in hay
        or "ora-12899" in hay
    ):
        return (
            "字段长度超限截断",
            "源值超过目标列 VARCHAR/CHAR 宽度（UTF-8 中文通常占 3 字节）。建议调大目标列宽度，或在列映射中调整类型/添加 SUBSTR 截断表达式。",
        )
    if code == "22003" or "numeric field overflow" in hay or "out of range" in hay or "ora-01438" in hay:
        return (
            "数值精度或范围溢出",
            "源端数值超过目标列 DECIMAL(p,s) 精度或整型范围（如 SMALLINT/INT 越界）。建议拓宽目标列类型（如 BIGINT 或更高精度 DECIMAL）。",
        )
    if (
        code in ("22P02", "22007", "22008", "22018")
        or "invalid input syntax" in hay
        or "incorrect datetime" in hay
        or "incorrect integer" in hay
        or "invalid number" in hay
        or "ora-01722" in hay
        or "ora-01861" in hay
    ):
        return (
            "数据类型转换失败",
            "源列值格式与目标列类型不兼容（例如空串转数值/非法日期格式）。建议在「映射与切片」中为该列开启源端 CAST / NULLIF 清洗表达式。",
        )
    if code == "22021" or "0x00" in hay or "invalid byte sequence" in hay or "nul" in hay and "utf8" in hay:
        return (
            "字符编码或空字节 (0x00) 异常",
            "源数据包含目标库不支持的 NUL (\\x00) 或非法编码字节。建议开启源端清洗表达式或检查数据库字符集编码配置。",
        )
    if (
        code == "42P01"
        or ("relation" in hay and "does not exist" in hay)
        or "doesn't exist" in hay
        or "no such table" in hay
        or "table not found" in hay
        or "ora-00942" in hay
    ):
        return (
            "库表对象不存在",
            "目标或源端未找到指定 Schema.Table。请核对 Schema 大小写、目标库是否已建表，或在映射弹窗中切换为「新建目标表」。",
        )
    if (
        code == "42703"
        or ("column" in hay and ("does not exist" in hay or "unknown column" in hay or "not found" in hay or "has no column" in hay or "no such column" in hay))
        or "invalid table alias or column reference" in hay
        or "ora-00904" in hay
    ):
        return (
            "字段列不存在或不匹配",
            "目标表或源表缺少对应列名。建议刷新连接元数据缓存，重新进入「映射与切片」点击「智能配对」校正列名。",
        )
    if (
        code == "42501"
        or "permission denied" in hay
        or "access denied" in hay
        or "insufficient privileges" in hay
        or "hiveaccesscontrolexception" in hay
        or ("does not have" in hay and "privilege" in hay)
        or "ora-01031" in hay
    ):
        return (
            "数据库权限不足",
            "当前连接账号缺少所需操作权限（如 SELECT / INSERT / CREATE / TRUNCATE / COPY / Guardian 权限）。请联系 DBA 授予权限或更换有权限账号。",
        )
    if (
        "20014" in hay
        or "stargate_nonexist_static_partition" in hay
        or "non-existence partit" in hay
        or "non-existent partit" in hay
        or "nonexist_static_partition" in hay
    ):
        return (
            "星环 Stargate 分区不存在或静态写入受限 (20014)",
            "目标星环 Stargate/Holodesk 分区表拒绝向不存在的静态分区直接写入。系统会自动尝试 ADD IF NOT EXISTS PARTITION 或切换 Stargate 动态分区；若仍报错，请核查账号是否具备目标表 ALTER/INSERT 权限，或目标表是否为 RANGE 范围分区表。",
        )
    if (
        "does not map to any" in hay
        or "doesn't match any partition" in hay
        or "no partition for" in hay
        or "11424" in hay
        or "invalid_op_on_rangepartition" in hay
        or ("inserted partition key" in hay and "partition" in hay)
    ):
        return (
            "目标范围分区表缺少覆盖分区或操作受限",
            "待写入数据的分区键值超出目标 RANGE/LIST 范围分区表已有分区边界，或执行了范围分区表不支持的分区 DDL (11424)。请先在目标库执行 ALTER TABLE ... ADD PARTITION ... VALUES LESS THAN (...) 补充对应区间分区后重试。",
        )
    if (
        "10044" in hay
        or "target_table_column_mismatch" in hay
        or "column number/types are different" in hay
    ):
        return (
            "目标表字段数或类型不匹配 (10044)",
            "写入字段数量、顺序或类型与目标星环表结构不一致。请刷新目标连接元数据缓存，在「映射与切片」中核对目标列类型与分区键映射后重试。",
        )
    if (
        "hive.crud.dynamic.partition" in hay
        or "crud.dynamic.partition" in hay
        or "transaction.type" in hay
        or "20132" in hay
        or "cannot modify" in hay and "at runtime" in hay
        or "confwhitelist" in hay
    ):
        return (
            "星环事务或动态分区会话参数受限",
            "目标星环事务/分区表要求会话启用对应参数（如 transaction.type=inceptor / stargate.dynamic.partition.enabled=true / hive.crud.dynamic.partition=true），若提示 Cannot modify ... at runtime，说明集群 SQLStdAuth/Guardian 参数白名单 (confwhitelist) 禁止会话级 SET，请联系 DBA 在服务端放行或预设参数。",
        )
    if "cannot truncate non-managed table" in hay:
        return (
            "外部表不支持 TRUNCATE 清空",
            "目标星环表为 EXTERNAL 外部表，Inceptor 禁止执行 TRUNCATE TABLE。请改用「追加写入」或先在外部存储清理数据后再执行同步。",
        )
    if (
        "need to specify partition" in hay
        or "10062" in hay
        or "10965" in hay
        or "dynamic.partition" in hay
        or ("partition" in hay and "insert" in hay and ("code=10" in hay or "semanticexception" in hay))
    ):
        return (
            "分区表写入或分区语法异常",
            "目标分区表的分区键需通过 PARTITION (...) 子句写入且不能缺失映射。请刷新目标表元数据缓存，在「映射与切片」中确认分区键已正确映射（或补充常量派生列）后重试。",
        )
    if (
        "only allow to single insert" in hay
        or "10797" in hay
        or "non-transactional" in hay
        or ("transactional" in hay and "not supported" in hay)
    ):
        return (
            "目标表事务/存储格式写入受限",
            "目标星环 Inceptor 表为非事务 ORC/Text 表或受单条事务 DML 限制。建议改用普通追加/清空写入，或将目标表建为 ORC 事务表 (TORC) / Holodesk。",
        )
    if (
        code == "42601"
        or "syntax error" in hay
        or "parseexception" in hay
        or "semanticexception" in hay
        or "compile failed" in hay
        or "ora-00933" in hay
        or "ora-00936" in hay
    ):
        return (
            "SQL 语法或编译异常",
            "请核对下方失败 SQL（重点检查自定义 WHERE 条件、源端列转换表达式、分区谓词、方言模式或自动生成的建表 DDL）。",
        )
    if code == "42000":
        return (
            "SQL 编译或引擎执行异常 (42000)",
            "请结合上方完整错误正文与下方关联失败 SQL 排查：常见原因包括语法/语义校验失败、权限受限、非事务表执行 INSERT/DELETE 或高并发会话触及集群队列限制（可尝试调低读/写并发数）。",
        )
    if (
        code in ("40P01", "55P03")
        or "deadlock" in hay
        or "lock timeout" in hay
        or "lock wait timeout" in hay
        or "database is locked" in hay
        or "lockexception" in hay
        or "unable to acquire lock" in hay
        or "failed to acquire lock" in hay
        or "bulk_transaction" in hay
        or "transaction conflict" in hay
    ):
        return (
            "数据库锁争用或死锁",
            "目标表正被其它作业持有排他锁或高并发写入引发锁冲突。建议适当降低写入并发数、错峰执行或重试未完成分片。",
        )
    if code in ("53100", "53200") or "no space left" in hay or "disk full" in hay or "out of memory" in hay or "tablespace" in hay:
        return (
            "存储空间或内存资源不足",
            "数据库磁盘/表空间不足或本机内存受限。建议清理目标库空间、调低高级调优中的「本机内存配额」与并发数后重试。",
        )
    if (
        code in ("28P01", "28000")
        or "authentication" in hay
        or "password" in hay and ("failed" in hay or "denied" in hay or "invalid" in hay)
        or "pg_hba" in hay
        or "tls" in hay
        or "ssl" in hay
        or "certificate" in hay
    ):
        return (
            "连接认证或 TLS 握手失败",
            "请检查数据源账号密码、白名单 (pg_hba) 与 SSL/TLS 加密模式，可在「执行引擎」弹窗中使用「握手诊断」核验。",
        )
    if (
        "10060" in hay
        or "timed out" in hay
        or "timeout" in hay
        or "connection reset" in hay
        or "broken pipe" in hay
        or "unexpected eof" in hay
        or "读取中断" in hay
        or "lost connection" in hay
    ):
        return (
            "网络连接中断或查询超时",
            "长查询或大表传输期间遭遇网络抖动、网关空闲断流或服务端超时。建议开启按分区/主键切分、适当降低并发，并点击「续跑未完成分片」接着传输。",
        )
    if "强行中止" in hay or "aborted" in hay:
        return (
            "任务已人工中止",
            "本次作业已响应强行中止指令，未完成分片已回滚保留断点，可随时点击「续跑未完成分片」继续。",
        )
    return (
        "执行异常",
        "请展开下方完整报错正文、关联 SQL 与执行时间线定位具体失败步骤，排查后可直接点击「续跑未完成分片」。",
    )


def _extract_pg_diag_summary(exc: BaseException) -> Tuple[str, str]:
    """提取 psycopg2 / PostgreSQL / DWS 异常中的 pgcode 与详细 diag 字段."""
    sqlstate = str(getattr(exc, "pgcode", "") or "").strip()
    parts: List[str] = []
    diag = getattr(exc, "diag", None)
    if diag is not None:
        for attr, label in (
            ("message_primary", "主要信息"),
            ("message_detail", "详细说明"),
            ("message_hint", "数据库提示"),
            ("context", "上下文"),
            ("schema_name", "Schema"),
            ("table_name", "表名"),
            ("column_name", "字段"),
            ("constraint_name", "约束"),
            ("datatype_name", "数据类型"),
        ):
            try:
                val = getattr(diag, attr, None)
            except Exception:
                val = None
            if val:
                sval = str(val).strip()
                if sval:
                    parts.append(f"{label}: {sval}")
    if not sqlstate:
        # PyMySQL: exc.args = (errno, msg)
        args = getattr(exc, "args", ()) or ()
        if args and isinstance(args[0], int) and args[0] > 0:
            sqlstate = f"MYSQL-{args[0]}"
        elif hasattr(exc, "getSQLState"):
            try:
                st = exc.getSQLState()
                if st:
                    sqlstate = str(st).strip()
            except Exception:
                pass
    return sqlstate, " | ".join(parts)


def _format_compact_traceback(exc: BaseException, *, secrets: Sequence[str] = ()) -> str:
    """提取精简堆栈尾部（仅保留文件名与行号，绝不泄露本机绝对路径或敏感目录）."""
    tb = getattr(exc, "__traceback__", None)
    if tb is None:
        return ""
    try:
        frames = traceback.extract_tb(tb)
    except Exception:
        return ""
    if not frames:
        return ""
    lines: List[str] = []
    for fr in frames[-6:]:
        fname = os.path.basename(fr.filename or "") or "<unknown>"
        line_code = sanitize_diagnostic_text((fr.line or "").strip(), secrets=secrets)
        entry = f"  at {fname}:{fr.lineno} in {fr.name}"
        if line_code:
            entry += f" -> {line_code[:140]}"
        lines.append(entry)
    return "\n".join(lines)


def extract_exception_diagnostics(
    exc: BaseException,
    *,
    stage: str = "unknown",
    table_key: str = "",
    tgt_key: str = "",
    shard_idx: Optional[int] = None,
    shard_label: str = "",
    partition_name: str = "",
    predicate_sql: str = "",
    sql: str = "",
    rows_read: int = 0,
    rows_done: int = 0,
    elapsed_ms: int = 0,
    secrets: Sequence[str] = (),
) -> Dict[str, Any]:
    """将任意 Python/数据库异常转化为结构化、脱敏、可读的诊断字典."""
    eff_stage = str(getattr(exc, "_dm_stage", "") or stage or "unknown").strip().lower()
    eff_sql = str(sql or getattr(exc, "_dm_failed_sql", "") or "").strip()
    raw_msg = str(exc or "").strip() or type(exc).__name__
    sqlstate, db_detail = _extract_pg_diag_summary(exc)

    cause_exc = getattr(exc, "__cause__", None) or getattr(exc, "__context__", None)
    cause_txt = ""
    if cause_exc is not None and cause_exc is not exc:
        c_msg = str(cause_exc or "").strip()
        if c_msg and c_msg != raw_msg:
            cause_txt = f"{type(cause_exc).__name__}: {c_msg}"
        if not sqlstate:
            c_state, c_detail = _extract_pg_diag_summary(cause_exc)
            if c_state:
                sqlstate = c_state
            if c_detail and not db_detail:
                db_detail = c_detail

    if not sqlstate:
        m = _SQLSTATE_RE.search(raw_msg)
        if m:
            sqlstate = m.group(1)

    clean_msg = sanitize_diagnostic_text(raw_msg, secrets=secrets)
    clean_detail = sanitize_diagnostic_text(db_detail, secrets=secrets)
    clean_cause = sanitize_diagnostic_text(cause_txt, secrets=secrets)
    clean_sql = sanitize_diagnostic_text(eff_sql, secrets=secrets)[:4000]
    clean_pred = sanitize_diagnostic_text(predicate_sql, secrets=secrets)[:1000]
    tb_tail = _format_compact_traceback(exc, secrets=secrets)
    category, hint = classify_error_hint(clean_msg, sqlstate=sqlstate, db_detail=clean_detail)

    return {
        "ts": now_ts_str(),
        "stage": eff_stage,
        "stage_label": stage_label(eff_stage),
        "table_key": str(table_key or ""),
        "tgt_key": str(tgt_key or ""),
        "shard_idx": int(shard_idx) if shard_idx is not None else None,
        "shard_label": str(shard_label or ""),
        "partition_name": str(partition_name or ""),
        "predicate_sql": clean_pred,
        "error_type": type(exc).__name__,
        "sqlstate": sqlstate,
        "category": category,
        "hint": hint,
        "message": clean_msg[:3000],
        "db_detail": clean_detail[:2000],
        "cause": clean_cause[:1500],
        "sql": clean_sql,
        "rows_read": int(rows_read or 0),
        "rows_done": int(rows_done or 0),
        "elapsed_ms": int(elapsed_ms or 0),
        "traceback_tail": tb_tail[:2000],
    }


def build_error_detail_from_text(
    message: str,
    *,
    stage: str = "sidecar",
    table_key: str = "",
    tgt_key: str = "",
    shard_idx: Optional[int] = None,
    shard_label: str = "",
    partition_name: str = "",
    predicate_sql: str = "",
    sql: str = "",
    rows_read: int = 0,
    rows_done: int = 0,
    elapsed_ms: int = 0,
    error_type: str = "ExecutionError",
    secrets: Sequence[str] = (),
) -> Dict[str, Any]:
    """将 Rust Sidecar 或外部文本错误消息构造成统一结构化诊断字典."""
    clean_msg = sanitize_diagnostic_text(str(message or "").strip(), secrets=secrets)
    sqlstate = ""
    m = _SQLSTATE_RE.search(clean_msg)
    if m:
        sqlstate = m.group(1)
    eff_stage = str(stage or "unknown").strip().lower()
    low = clean_msg.lower()
    if eff_stage == "sidecar":
        if "copy in" in low or "写入" in low or "insert" in low:
            eff_stage = "write"
        elif "copy to stdout" in low or "fetchresults" in low or "读取" in low:
            eff_stage = "extract"
        elif "merge" in low or "upsert" in low or "临时表" in low:
            eff_stage = "merge"
        elif "create table" in low or "truncate" in low or "delete from" in low or "建表" in low:
            eff_stage = "prepare"
    category, hint = classify_error_hint(clean_msg, sqlstate=sqlstate)
    return {
        "ts": now_ts_str(),
        "stage": eff_stage,
        "stage_label": stage_label(eff_stage),
        "table_key": str(table_key or ""),
        "tgt_key": str(tgt_key or ""),
        "shard_idx": int(shard_idx) if shard_idx is not None else None,
        "shard_label": str(shard_label or ""),
        "partition_name": str(partition_name or ""),
        "predicate_sql": sanitize_diagnostic_text(predicate_sql, secrets=secrets)[:1000],
        "error_type": str(error_type or "ExecutionError"),
        "sqlstate": sqlstate,
        "category": category,
        "hint": hint,
        "message": clean_msg[:3000],
        "db_detail": "",
        "cause": "",
        "sql": sanitize_diagnostic_text(sql, secrets=secrets)[:4000],
        "rows_read": int(rows_read or 0),
        "rows_done": int(rows_done or 0),
        "elapsed_ms": int(elapsed_ms or 0),
        "traceback_tail": "",
    }


def collect_unified_error_details(summary: Dict[str, Any], fallback_error_msg: str = "") -> List[Dict[str, Any]]:
    """统一聚合新旧格式回执/任务中的全部结构化错误明细（兼容历史旧回执无 error_details 场景，严防同一错误重复展开）."""
    out: List[Dict[str, Any]] = []
    seen_sig = set()
    covered_core_msgs: List[str] = []

    def _norm_core(msg: str) -> str:
        s = re.sub(r"\s+", " ", str(msg or "").strip()).lower()
        return s

    def _is_covered(msg: str) -> bool:
        nm = _norm_core(msg)
        if not nm:
            return True
        for existing in covered_core_msgs:
            if not existing:
                continue
            if nm == existing or existing in nm or nm in existing:
                return True
        return False

    def _push(item: Dict[str, Any], *, is_fallback: bool = False) -> None:
        raw_msg = str(item.get("message") or "").strip()
        if not raw_msg:
            return
        if is_fallback and _is_covered(raw_msg):
            return
        sig = (
            str(item.get("table_key") or "").lower(),
            str(item.get("shard_label") or "").lower(),
            str(item.get("stage") or "").lower(),
            _norm_core(raw_msg),
        )
        if sig in seen_sig:
            return
        seen_sig.add(sig)
        covered_core_msgs.append(_norm_core(raw_msg))
        out.append(item)

    # 1. 优先采纳精确结构化 error_details
    for ed in summary.get("error_details") or []:
        if isinstance(ed, dict) and ed.get("message"):
            _push(ed, is_fallback=False)

    for t in summary.get("tables") or []:
        if not isinstance(t, dict):
            continue
        tkey = str(t.get("table_key") or "")
        tgt = str(t.get("tgt_key") or "")
        for ed in t.get("error_details") or []:
            if isinstance(ed, dict) and ed.get("message"):
                _push({**ed, "table_key": ed.get("table_key") or tkey, "tgt_key": ed.get("tgt_key") or tgt}, is_fallback=False)

    # 2. 对旧回执或未产生结构化详情的分片/表错误做智能兜底（已覆盖的同源文案不重复追加）
    for sh in summary.get("failed_shards_detail") or []:
        if not isinstance(sh, dict):
            continue
        emsg = str(sh.get("error_msg") or "").strip()
        if emsg:
            _push(
                build_error_detail_from_text(
                    emsg,
                    stage=str(sh.get("stage") or "unknown"),
                    table_key=str(sh.get("table_key") or ""),
                    shard_idx=sh.get("shard_idx"),
                    shard_label=str(sh.get("shard_label") or sh.get("label") or ""),
                    partition_name=str(sh.get("partition_name") or ""),
                    predicate_sql=str(sh.get("predicate_sql") or ""),
                    sql=str(sh.get("sql") or ""),
                    rows_done=int(sh.get("rows_done") or 0),
                    elapsed_ms=int(sh.get("elapsed_ms") or 0),
                ),
                is_fallback=True,
            )

    for t in summary.get("tables") or []:
        if not isinstance(t, dict):
            continue
        tkey = str(t.get("table_key") or "")
        tgt = str(t.get("tgt_key") or "")
        for raw_e in t.get("errors") or []:
            txt = str(raw_e or "").strip()
            if txt:
                _push(build_error_detail_from_text(txt, stage="unknown", table_key=tkey, tgt_key=tgt), is_fallback=True)

    for raw_e in summary.get("errors") or []:
        txt = str(raw_e or "").strip()
        if txt:
            _push(build_error_detail_from_text(txt, stage="unknown"), is_fallback=True)

    reason = str(summary.get("reason") or "").strip()
    if reason:
        _push(build_error_detail_from_text(reason, stage="prepare", error_type="GuardBlocked"), is_fallback=True)

    if not out and str(fallback_error_msg or "").strip():
        _push(build_error_detail_from_text(str(fallback_error_msg).strip(), stage="unknown"), is_fallback=True)

    return out


def _fmt_bytes_short(nbytes: Any) -> str:
    b = int(nbytes or 0)
    if b <= 0:
        return "-"
    if b >= 1024 * 1024 * 1024:
        return f"{b / (1024 * 1024 * 1024):.2f} GB"
    if b >= 1024 * 1024:
        return f"{b / (1024 * 1024):.2f} MB"
    if b >= 1024:
        return f"{b / 1024:.1f} KB"
    return f"{b} B"


def _is_issue_trace_event(ev: Dict[str, Any], slow_ms: int) -> bool:
    lv = str(ev.get("level") or "").upper()
    op = str(ev.get("op") or "").lower()
    if lv in ("ERROR", "WARN") or bool(ev.get("slow")) or int(ev.get("duration_ms") or 0) >= slow_ms:
        return True
    if str(ev.get("stage") or "").lower() == "fallback":
        return True
    return any(tok in op for tok in ("retry", "fallback", "downgrade", "bisect", "stargate_20014", "failed"))


def format_diagnostic_report_text(
    receipt: Dict[str, Any],
    *,
    format_kind: str = "log",
    scope: str = "all",
) -> str:
    """将审计回执或任务详情渲染为人类可读的详细 `.log` 文本或 `.md` Markdown 诊断报告（原生支持诊断模式深度剖析与慢动作/报错聚焦）."""
    is_md = str(format_kind or "log").strip().lower() in ("md", "markdown")
    only_slow_err = str(scope or "all").strip().lower() in ("slow_errors", "slow_and_errors", "issues")
    summary = receipt.get("summary") if isinstance(receipt.get("summary"), dict) else {}
    reconcile = receipt.get("reconcile") if isinstance(receipt.get("reconcile"), dict) else {}
    job_meta = summary.get("job_meta") if isinstance(summary.get("job_meta"), dict) else {}
    tables = summary.get("tables") or receipt.get("table_states") or []
    failed_shards = summary.get("failed_shards_detail") or []
    if not failed_shards and isinstance(receipt.get("shards"), list):
        failed_shards = [s for s in receipt["shards"] if isinstance(s, dict) and s.get("status") == "failed"]
    logs = summary.get("logs") or receipt.get("logs") or []
    fallback_reasons = summary.get("fallback_reasons") or receipt.get("fallback_reasons") or []
    sidecar_stderr = summary.get("sidecar_stderr") or receipt.get("sidecar_stderr") or []
    err_details = collect_unified_error_details(summary, fallback_error_msg=str(receipt.get("error_msg") or ""))

    diag_trace = receipt.get("diagnostic_trace") if isinstance(receipt.get("diagnostic_trace"), dict) else None
    diag_summary = summary.get("diagnostic_summary") if isinstance(summary.get("diagnostic_summary"), dict) else None
    diag_data = diag_trace if (diag_trace and diag_trace.get("enabled")) else (
        diag_summary if (diag_summary and diag_summary.get("enabled")) else None
    )
    diag_enabled = bool(diag_data) or bool(summary.get("diagnostic_mode") or job_meta.get("diagnostic_mode"))
    slow_threshold_ms = int((diag_data or {}).get("slow_threshold_ms") or 1000)

    lines: List[str] = []
    rid = str(receipt.get("receipt_id") or "")
    jid = str(receipt.get("job_id") or "")
    status = str(receipt.get("status") or "")
    src_label = str(receipt.get("source_label") or receipt.get("src_label") or "-")
    tgt_label = str(receipt.get("target_label") or receipt.get("tgt_label") or "-")
    engine = str(receipt.get("engine_used") or "-")
    elapsed_ms = int(receipt.get("elapsed_ms") or 0)
    total_rows = int(summary.get("total_rows") if summary.get("total_rows") is not None else (receipt.get("rows_done") or 0))
    total_bytes = int(summary.get("total_bytes") if summary.get("total_bytes") is not None else (receipt.get("bytes_done") or 0))
    avg_spd = float(summary.get("avg_mb_per_sec") if summary.get("avg_mb_per_sec") is not None else (receipt.get("avg_mb_per_sec") or 0.0))
    done_tables = int(summary.get("done_tables") if summary.get("done_tables") is not None else (receipt.get("done_tables") or 0))
    total_tables = int(summary.get("total_tables") if summary.get("total_tables") is not None else (receipt.get("total_tables") or len(tables)))
    done_shards = int(summary.get("done_shards") if summary.get("done_shards") is not None else (receipt.get("done_shards") or 0))
    failed_shards_cnt = int(summary.get("failed_shards") if summary.get("failed_shards") is not None else (receipt.get("failed_shards") or len(failed_shards)))
    total_shards = int(summary.get("total_shards") if summary.get("total_shards") is not None else (receipt.get("total_shards") or 0))

    def _sec(title: str) -> None:
        if is_md:
            lines.append(f"\n## {title}\n")
        else:
            lines.append("")
            lines.append("=" * 72)
            lines.append(f"[{title}]")
            lines.append("=" * 72)

    scope_tag = "仅慢动作与报错" if only_slow_err else "全量明细"
    if is_md:
        lines.append(f"# Data.O.G 数据迁移详细诊断报告 · {rid or jid}")
    else:
        lines.append("Data.O.G 数据迁移详细诊断日志报告")
        lines.append("=" * 72)

    diag_meta_str = (
        f"开启 (慢动作阈值 ≥ {slow_threshold_ms} ms · 导出范围: {scope_tag})"
        if diag_enabled
        else f"未开启 (导出范围: {scope_tag})"
    )
    meta_pairs = [
        ("回执编号", rid or "-"),
        ("作业编号", jid or "-"),
        ("最终状态", status or "-"),
        ("诊断模式", diag_meta_str),
        ("数据源链路", f"{src_label} -> {tgt_label}"),
        ("数据库方言", f"{job_meta.get('src_db_type') or '-'} -> {job_meta.get('tgt_db_type') or '-'}"),
        ("作业模式 / 写入策略", f"{job_meta.get('job_mode') or receipt.get('job_mode') or '-'} / {job_meta.get('write_mode') or receipt.get('write_mode') or '-'}"),
        ("执行引擎", engine),
        ("并发配置", f"档位={job_meta.get('perf_preset') or '-'} · 读={job_meta.get('reader_concurrency') or '-'} · 写={job_meta.get('writer_concurrency') or '-'} · 表并行={job_meta.get('table_concurrency') or '-'} · 批大小={job_meta.get('batch_size') or '-'}"),
        ("起止时间", f"{job_meta.get('started_at') or receipt.get('started_at') or '-'} ~ {job_meta.get('finished_at') or receipt.get('finished_at') or receipt.get('created_at') or '-'}"),
        ("总耗时", f"{elapsed_ms:,} ms ({elapsed_ms / 1000.0:.2f} s)"),
        ("对象/分片统计", f"表 {done_tables}/{total_tables} 完成 · 分片 {done_shards}/{total_shards} 完成 (失败 {failed_shards_cnt})"),
        ("传输量/吞吐", f"{total_rows:,} 行 · {total_bytes / (1024 * 1024):.2f} MB · 均速 {avg_spd:.2f} MB/s"),
    ]
    if diag_data:
        env = diag_data.get("environment") or {}
        peaks = diag_data.get("peaks") or {}
        counts = diag_data.get("counts") or {}
        if env:
            sc_ver = env.get("sidecar_version") or ("可用" if env.get("sidecar_available") else "未启用")
            meta_pairs.append(
                (
                    "运行环境快照",
                    f"{env.get('os') or '-'} {env.get('arch') or ''} · {env.get('cpu_count') or '-'} CPU · RAM {env.get('host_ram_mb') or '-'} MB · Python {env.get('python_version') or '-'} · 插件 v{env.get('plugin_version') or '-'} · Sidecar {sc_ver}",
                )
            )
            perf_c = env.get("perf_config") or {}
            if perf_c:
                meta_pairs.append(
                    (
                        "通道高级参数",
                        f"内存配额={perf_c.get('memory_budget_mb', '-')}MB · 块={perf_c.get('chunk_bytes_mb', '-')}MB · 提交窗={perf_c.get('commit_bytes_mb', '-')}MB · 硬盘中转={'开' if perf_c.get('disk_spill_enabled') else '关'}({perf_c.get('disk_spill_limit_gb', '-')}GB) · 卸索引={'开' if perf_c.get('drop_indexes') else '关'}",
                    )
                )
        meta_pairs.append(
            (
                "资源峰值与采集计数",
                f"峰值 RSS {peaks.get('rss_mb', 0)} MB · 缓冲 {peaks.get('buffer_mb', 0)} MB · 盘中转 {peaks.get('spill_mb', 0)} MB (溢出 {int(peaks.get('total_spill_chunks') or 0)} 块 / {_fmt_bytes_short(peaks.get('total_spilled_bytes'))}) · 轨迹 {int(counts.get('trace_events') or 0)} 条 (慢 {int(counts.get('slow_events') or 0)} / 报错 {int(counts.get('error_events') or 0)} / 重试 {int(counts.get('retries') or 0)} / 降级 {int(counts.get('fallbacks') or 0)})",
            )
        )
    for k, v in meta_pairs:
        lines.append(f"- **{k}**: {v}" if is_md else f"{k}: {v}")

    # 0. 诊断模式性能瓶颈剖析与底层统计
    if diag_data:
        findings = diag_data.get("findings") or []
        if findings:
            _sec(f"自动性能瓶颈剖析 ({len(findings)} 项结论)")
            for idx, fd in enumerate(findings, start=1):
                sev = str(fd.get("severity") or "info").upper()
                code = str(fd.get("code") or "")
                title = str(fd.get("title") or "")
                ev_txt = str(fd.get("evidence") or "")
                sug = str(fd.get("suggestion") or "")
                if is_md:
                    lines.append(f"### #{idx} [{sev}] {title} (`{code}`)")
                    if ev_txt:
                        lines.append(f"- **依据**: {ev_txt}")
                    if sug:
                        lines.append(f"- **优化建议**: {sug}")
                else:
                    lines.append(f"#{idx} [{sev}] [{code}] {title}")
                    if ev_txt:
                        lines.append(f"  依据: {ev_txt}")
                    if sug:
                        lines.append(f"  建议: {sug}")

        phase_rows = diag_data.get("phase_breakdown") or []
        if phase_rows:
            _sec("阶段耗时分布 (Phase Breakdown · 多线程累计耗时)")
            if is_md:
                lines.append("| 阶段 | 动作次数 | 累计耗时 (ms) | 占比 | 单次最大 (ms) | 慢动作 | 报错 |")
                lines.append("| --- | ---: | ---: | ---: | ---: | ---: | ---: |")
                for pr in phase_rows:
                    lines.append(
                        f"| {pr.get('stage_label') or stage_label(pr.get('stage') or '')} (`{pr.get('stage')}`) | {int(pr.get('count') or 0):,} | {int(pr.get('total_ms') or 0):,} | {float(pr.get('pct_share') or 0.0):.1f}% | {int(pr.get('max_ms') or 0):,} | {int(pr.get('slow_count') or 0)} | {int(pr.get('error_count') or 0)} |"
                    )
            else:
                for pr in phase_rows:
                    lines.append(
                        f"- {pr.get('stage_label') or stage_label(pr.get('stage') or '')} ({pr.get('stage')}): 次数={int(pr.get('count') or 0):,} · 累计={int(pr.get('total_ms') or 0):,}ms ({float(pr.get('pct_share') or 0.0):.1f}%) · 最大={int(pr.get('max_ms') or 0):,}ms · 慢={int(pr.get('slow_count') or 0)} · 错={int(pr.get('error_count') or 0)}"
                    )

        op_stats = diag_data.get("op_stats") or []
        if op_stats:
            _sec(f"底层动作耗时统计 (Op Stats · 共 {len(op_stats)} 类)")
            if is_md:
                lines.append("| 阶段 | 底层动作 | 次数 | 累计 (ms) | 均值 (ms) | P95 (ms) | 最大 (ms) | 慢次 | 报错 | 涉及行数 | 字节 |")
                lines.append("| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |")
                for os_row in op_stats[:40]:
                    lines.append(
                        f"| {os_row.get('stage_label') or stage_label(os_row.get('stage') or '')} | `{os_row.get('op')}` | {int(os_row.get('count') or 0):,} | {int(os_row.get('total_ms') or 0):,} | {float(os_row.get('avg_ms') or 0.0):.1f} | {int(os_row.get('p95_ms') or 0):,} | {int(os_row.get('max_ms') or 0):,} | {int(os_row.get('slow_count') or 0)} | {int(os_row.get('error_count') or 0)} | {int(os_row.get('rows') or 0):,} | {_fmt_bytes_short(os_row.get('bytes'))} |"
                    )
            else:
                for os_row in op_stats[:40]:
                    lines.append(
                        f"- [{os_row.get('stage')}] {os_row.get('op')}: count={int(os_row.get('count') or 0)} total={int(os_row.get('total_ms') or 0)}ms avg={float(os_row.get('avg_ms') or 0.0):.1f}ms p95={int(os_row.get('p95_ms') or 0)}ms max={int(os_row.get('max_ms') or 0)}ms slow={int(os_row.get('slow_count') or 0)} err={int(os_row.get('error_count') or 0)} rows={int(os_row.get('rows') or 0):,} bytes={_fmt_bytes_short(os_row.get('bytes'))}"
                    )

        all_shards = diag_data.get("top_slow_shards") or diag_data.get("shard_profiles") or []
        if only_slow_err:
            filt_shards = [
                s for s in all_shards
                if s.get("status") != "done" or int(s.get("elapsed_ms") or 0) >= slow_threshold_ms or int(s.get("retries") or 0) > 0
            ]
            shown_shards = filt_shards if filt_shards else all_shards[:10]
        else:
            shown_shards = all_shards[:25]
        if shown_shards:
            _sec(f"最慢/异常分片画像 Top {len(shown_shards)} (Shard Profiles)")
            if is_md:
                lines.append("| 表 / 分片 | 状态 | 总耗时(ms) | 建连/池 | 源读(含解码) | 写批 | 提交 | 反压 | 锁等 | 盘中转 | 重试 | 行数 |")
                lines.append("| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |")
                for sp in shown_shards:
                    t_lbl = f"{sp.get('table_key') or '-'} / {sp.get('label') or ('#' + str(sp.get('shard_idx', '')))}"
                    conn_ms = int(sp.get("connect_ms") or 0) + int(sp.get("pool_wait_ms") or 0)
                    spill_ms = int(sp.get("spill_write_ms") or 0) + int(sp.get("spill_read_ms") or 0)
                    dec_ms = int(sp.get("decode_ms") or 0)
                    read_cell = f"{int(sp.get('read_ms') or 0):,}" + (f" (解码 {dec_ms:,})" if dec_ms > 0 else "")
                    lines.append(
                        f"| `{t_lbl}` | {sp.get('status') or '-'} | {int(sp.get('elapsed_ms') or 0):,} | {conn_ms:,} | {read_cell} | {int(sp.get('write_ms') or 0):,} | {int(sp.get('commit_ms') or 0):,} | {int(sp.get('backpressure_wait_ms') or 0):,} | {int(sp.get('lock_wait_ms') or 0):,} | {spill_ms:,} | {int(sp.get('retries') or 0)} | {int(sp.get('rows_done') or 0):,} |"
                    )
            else:
                for sp in shown_shards:
                    t_lbl = f"{sp.get('table_key') or '-'} / {sp.get('label') or ('#' + str(sp.get('shard_idx', '')))}"
                    conn_ms = int(sp.get("connect_ms") or 0) + int(sp.get("pool_wait_ms") or 0)
                    spill_ms = int(sp.get("spill_write_ms") or 0) + int(sp.get("spill_read_ms") or 0)
                    dec_ms = int(sp.get("decode_ms") or 0)
                    dec_seg = f" decode={dec_ms}ms" if dec_ms > 0 else ""
                    lines.append(
                        f"- [{t_lbl}] status={sp.get('status') or '-'} total={int(sp.get('elapsed_ms') or 0)}ms (conn={conn_ms}ms read={int(sp.get('read_ms') or 0)}ms{dec_seg} write={int(sp.get('write_ms') or 0)}ms commit={int(sp.get('commit_ms') or 0)}ms bp={int(sp.get('backpressure_wait_ms') or 0)}ms lock={int(sp.get('lock_wait_ms') or 0)}ms spill={spill_ms}ms) retries={int(sp.get('retries') or 0)} rows={int(sp.get('rows_done') or 0):,}"
                    )
                    if sp.get("error_msg"):
                        lines.append(f"  错误: {sp['error_msg']}")

        slow_ops = diag_data.get("top_slow_ops") or []
        if only_slow_err:
            filt_ops = [o for o in slow_ops if int(o.get("duration_ms") or 0) >= slow_threshold_ms or str(o.get("level") or "").upper() in ("ERROR", "WARN")]
            shown_ops = filt_ops if filt_ops else slow_ops[:15]
        else:
            shown_ops = slow_ops[:30]
        if shown_ops:
            _sec(f"最慢底层动作明细 Top {len(shown_ops)} (Slowest Operations)")
            for idx, op_ev in enumerate(shown_ops, start=1):
                dur_v = int(op_ev.get("duration_ms") or 0)
                src_tag = str(op_ev.get("source") or "python").upper()
                stg_l = op_ev.get("stage_label") or stage_label(op_ev.get("stage") or "")
                sc_str = " / ".join(x for x in (str(op_ev.get("table_key") or ""), str(op_ev.get("shard_label") or "")) if x)
                flag = " [SLOW]" if (op_ev.get("slow") or dur_v >= slow_threshold_ms) else ""
                head = f"#{idx} {dur_v:,} ms{flag} | {src_tag} | {stg_l} | {op_ev.get('op')}" + (f" | {sc_str}" if sc_str else "")
                lines.append(f"- **{head}**" if is_md else f"- {head}")
                lines.append(
                    f"  时间={op_ev.get('ts') or '-'} (T+{int(op_ev.get('t_ms') or 0)}ms) · 行={int(op_ev.get('rows') or 0):,} · 字节={_fmt_bytes_short(op_ev.get('bytes'))}"
                    + (f" · SQL大小={_fmt_bytes_short(op_ev.get('sql_bytes'))}" if int(op_ev.get("sql_bytes") or 0) > 0 else "")
                    + f" · {op_ev.get('message') or ''}"
                )
                if op_ev.get("detail"):
                    lines.append(f"  详情: {op_ev['detail']}")
                if op_ev.get("sql"):
                    if is_md:
                        lines.append("```sql\n" + str(op_ev["sql"]) + "\n```")
                    else:
                        lines.append(f"  SQL: {op_ev['sql']}")

        rf_events = diag_data.get("retry_fallback_events") or []
        if rf_events:
            _sec(f"重试、降级与告警事件 ({len(rf_events)} 条)")
            for ev in rf_events[:80]:
                sc_str = " / ".join(x for x in (str(ev.get("table_key") or ""), str(ev.get("shard_label") or "")) if x)
                lines.append(
                    f"- [{ev.get('ts') or ''}] [{str(ev.get('level') or 'WARN').upper()}] [{str(ev.get('source') or '').upper()}/{ev.get('op') or ''}]"
                    + (f" [{sc_str}]" if sc_str else "")
                    + (f" ({int(ev.get('duration_ms') or 0):,} ms)" if int(ev.get("duration_ms") or 0) > 0 else "")
                    + f" {ev.get('message') or ''}"
                )
                if ev.get("detail"):
                    lines.append(f"  详情: {ev['detail']}")

        tel_series = diag_data.get("telemetry_series") or []
        if tel_series:
            step = max(1, len(tel_series) // 35)
            sampled_tel = tel_series[::step]
            if tel_series[-1] not in sampled_tel:
                sampled_tel.append(tel_series[-1])
            _sec(f"吞吐与资源时间序列采样 (共 {len(tel_series)} 点，展示 {len(sampled_tel)} 点)")
            if is_md:
                lines.append("| 相对时间 | 阶段 | 瞬时速率 (MB/s) | 行/s | 读/写并发 | 队列 | 缓冲/RSS/中转 (MB) | 累计写入行 |")
                lines.append("| ---: | --- | ---: | ---: | --- | ---: | --- | ---: |")
                for pt in sampled_tel:
                    t_sec = int(pt.get("t_ms") or 0) / 1000.0
                    lines.append(
                        f"| +{t_sec:.1f}s | {pt.get('phase') or '-'} | {float(pt.get('mb_per_sec') or 0.0):.2f} | {int(pt.get('rows_per_sec') or 0):,} | R{int(pt.get('active_readers') or 0)}/W{int(pt.get('active_writers') or 0)} | {int(pt.get('queue_depth') or 0)} | {pt.get('buffer_mb', 0)}/{pt.get('rss_mb', 0)}/{pt.get('spill_mb', 0)} | {int(pt.get('rows_done') or 0):,} |"
                    )
            else:
                for pt in sampled_tel:
                    t_sec = int(pt.get("t_ms") or 0) / 1000.0
                    lines.append(
                        f"- +{t_sec:6.1f}s [{pt.get('phase') or '-'}] {float(pt.get('mb_per_sec') or 0.0):.2f} MB/s ({int(pt.get('rows_per_sec') or 0):,} rows/s) R{int(pt.get('active_readers') or 0)}/W{int(pt.get('active_writers') or 0)} Q={int(pt.get('queue_depth') or 0)} buf={pt.get('buffer_mb', 0)}MB rss={pt.get('rss_mb', 0)}MB spill={pt.get('spill_mb', 0)}MB rows={int(pt.get('rows_done') or 0):,}"
                    )

    # 1. 异常诊断明细
    _sec(f"异常诊断明细 ({len(err_details)} 项)")
    if not err_details:
        lines.append("无执行异常记录。")
    else:
        for idx, ed in enumerate(err_details, start=1):
            head_parts = [f"#{idx}", ed.get("category") or "执行异常", f"阶段={ed.get('stage_label') or stage_label(ed.get('stage') or '')}"]
            if ed.get("sqlstate"):
                head_parts.append(f"SQLSTATE={ed['sqlstate']}")
            if ed.get("error_type"):
                head_parts.append(f"类型={ed['error_type']}")
            if ed.get("table_key"):
                obj = ed["table_key"] + (f" -> {ed['tgt_key']}" if ed.get("tgt_key") else "")
                head_parts.append(f"表={obj}")
            if ed.get("shard_label"):
                head_parts.append(f"分片={ed['shard_label']}")
            if is_md:
                lines.append(f"### {' | '.join(head_parts)}")
            else:
                lines.append(f"\n--- {' | '.join(head_parts)} ---")
            if ed.get("ts"):
                lines.append(f"发生时间: {ed['ts']} · 耗时 {int(ed.get('elapsed_ms') or 0)} ms · 已读 {int(ed.get('rows_read') or 0):,} 行 / 已写 {int(ed.get('rows_done') or 0):,} 行")
            if ed.get("partition_name"):
                lines.append(f"涉及分区: {ed['partition_name']}")
            if ed.get("predicate_sql"):
                lines.append(f"分片条件: {ed['predicate_sql']}")
            lines.append(f"错误详情: {ed.get('message') or ''}")
            if ed.get("db_detail"):
                lines.append(f"数据库诊断: {ed['db_detail']}")
            if ed.get("cause"):
                lines.append(f"底层原因: {ed['cause']}")
            if ed.get("hint"):
                lines.append(f"排查建议: {ed['hint']}")
            if ed.get("sql"):
                if is_md:
                    lines.append("关联 SQL:\n```sql\n" + str(ed["sql"]) + "\n```")
                else:
                    lines.append(f"关联 SQL:\n  {ed['sql']}")
            if ed.get("traceback_tail"):
                if is_md:
                    lines.append("调用栈尾部:\n```text\n" + str(ed["traceback_tail"]) + "\n```")
                else:
                    lines.append(f"调用栈尾部:\n{ed['traceback_tail']}")

    # 2. 失败分片明细
    if failed_shards:
        _sec(f"失败分片清单 ({len(failed_shards)} 片)")
        for sh in failed_shards:
            s_lbl = sh.get("shard_label") or sh.get("label") or f"#{sh.get('shard_idx', '')}"
            t_k = sh.get("table_key") or "-"
            pred = sh.get("predicate_sql") or ""
            part = sh.get("partition_name") or ""
            emsg = sh.get("error_msg") or ""
            lines.append(
                f"- [{t_k}] 分片 {s_lbl} (已写 {int(sh.get('rows_done') or 0):,} 行 · 耗时 {int(sh.get('elapsed_ms') or 0)} ms)"
                + (f" · 分区={part}" if part else "")
                + (f" · 条件={pred}" if pred else "")
            )
            if emsg:
                lines.append(f"  错误: {emsg}")

    # 3. 通道降级 / Sidecar 标准错误
    if fallback_reasons or sidecar_stderr:
        _sec("引擎握手降级与 Sidecar 诊断")
        for fb in fallback_reasons:
            lines.append(f"- [降级] {fb}")
        for se in sidecar_stderr:
            lines.append(f"- [stderr] {se}")

    # 4. 对象迁移明细与 SQL 存证
    _sec(f"对象迁移明细 ({len(tables)} 张表)")
    if not tables:
        lines.append("无表级明细。")
    else:
        for t in tables:
            t_key = str(t.get("table_key") or "-")
            tgt_k = str(t.get("tgt_key") or "-")
            st = str(t.get("status") or "-")
            r_done = int(t.get("rows_done") or 0)
            hw = str(t.get("highway") or "-")
            strat = str(t.get("shard_strategy") or "-")
            lines.append(f"- {t_key} -> {tgt_k} | 状态={st} | 写入={r_done:,} 行 | 通道={hw} | 切片={strat}")
            if t.get("fallback_reason"):
                lines.append(f"  Rust 握手降级原因: {t['fallback_reason']}")
            for te in t.get("errors") or []:
                lines.append(f"  [异常] {te}")
            proofs = t.get("sql_proofs") or []
            if proofs and not only_slow_err:
                lines.append(f"  SQL 存证 ({len(proofs)} 条):")
                for sp in proofs[:20]:
                    lines.append(f"    ; {sp}")

    # 5. 底层诊断 Trace 事件明细（仅在开启诊断模式且采集到 trace_events 时输出）
    trace_events = (diag_data or {}).get("trace_events") or []
    if trace_events:
        if only_slow_err:
            filtered_traces = [ev for ev in trace_events if _is_issue_trace_event(ev, slow_threshold_ms)]
        else:
            filtered_traces = trace_events
        max_render = 1200
        truncated_note = ""
        if len(filtered_traces) > max_render:
            shown_traces = filtered_traces[: max_render // 2] + filtered_traces[-(max_render - max_render // 2) :]
            truncated_note = f"（共 {len(filtered_traces)} 条，文本报告展示首尾 {max_render} 条，如需全量无截断请导出 .jsonl）"
        else:
            shown_traces = filtered_traces
        _sec(f"底层诊断 Trace 事件流 ({len(shown_traces)} 条 · {scope_tag}){truncated_note}")
        if not shown_traces:
            lines.append("当前筛选范围内无匹配的底层 Trace 事件。")
        else:
            for ev in shown_traces:
                ts = str(ev.get("ts") or "")
                lv = str(ev.get("level") or "DEBUG").upper()
                src_t = str(ev.get("source") or "py").upper()
                op_n = str(ev.get("op") or "")
                dur_v = int(ev.get("duration_ms") or 0)
                scope_s = " / ".join(x for x in (str(ev.get("table_key") or ""), str(ev.get("shard_label") or "")) if x)
                dur_part = f" [{dur_v}ms{' SLOW' if ev.get('slow') else ''}]" if dur_v > 0 else ""
                lines.append(
                    f"[{ts}] [{lv:<5}] [{src_t}/{op_n}]{dur_part}"
                    + (f" [{scope_s}]" if scope_s else "")
                    + f" {ev.get('message') or ''}"
                )
                if ev.get("detail"):
                    lines.append(f"    详情: {ev['detail']}")
                if ev.get("sql") and (ev.get("slow") or lv in ("ERROR", "WARN")):
                    lines.append(f"    SQL: {ev['sql']}")

    # 6. 完整执行时间线日志
    shown_logs = [
        e for e in logs
        if (not only_slow_err) or (not isinstance(e, dict)) or str(e.get("level") or "INFO").upper() in ("ERROR", "WARN")
    ]
    _sec(f"执行时间线日志 ({len(shown_logs)} 条)")
    if not shown_logs:
        lines.append("无匹配的时间线日志。" if only_slow_err else "无时间线日志（旧版历史回执未采集细粒度时间线）。")
    else:
        for entry in shown_logs:
            if not isinstance(entry, dict):
                lines.append(str(entry))
                continue
            ts = str(entry.get("ts") or "")
            lv = str(entry.get("level") or "INFO").upper()
            stg = str(entry.get("stage_label") or stage_label(entry.get("stage") or ""))
            scope_l = " / ".join(x for x in (str(entry.get("table_key") or ""), str(entry.get("shard_label") or "")) if x)
            msg = str(entry.get("message") or "")
            head = f"[{ts}] [{lv:<5}] [{stg}]" + (f" [{scope_l}]" if scope_l else "")
            lines.append(f"{head} {msg}")
            if entry.get("sqlstate"):
                lines.append(f"    SQLSTATE: {entry['sqlstate']}")
            if entry.get("detail"):
                lines.append(f"    详情: {entry['detail']}")
            if entry.get("hint"):
                lines.append(f"    建议: {entry['hint']}")
            if entry.get("sql"):
                lines.append(f"    SQL: {entry['sql']}")

    # 7. 跨库轧差结果
    if reconcile and isinstance(reconcile.get("tables"), list) and reconcile["tables"]:
        _sec("跨库轧差验收")
        lines.append(f"结论: {'一致' if reconcile.get('matched') else '存在差异'} · 耗时 {int(reconcile.get('elapsed_ms') or 0)} ms")
        for rt in reconcile["tables"]:
            lines.append(
                f"- {rt.get('table_key')}: 源 {rt.get('source_rows', '-')} / 目标 {rt.get('target_rows', '-')} (差 {rt.get('row_diff', '-')}) · {'一致' if rt.get('matched') else '差异'}"
            )

    if receipt.get("sha256_digest"):
        _sec("完整性存证")
        lines.append(f"SHA-256: {receipt.get('sha256_digest')}")
        lines.append(f"验签状态: {'有效' if receipt.get('digest_valid') else '异常'}")

    return "\n".join(lines) + "\n"

    return "\n".join(lines).strip() + "\n"
