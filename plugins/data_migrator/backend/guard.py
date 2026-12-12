"""连接环境分级 (PROD/UAT/DEV) 与内核级默认只读写入保护锁 (guard.py)."""

from __future__ import annotations

import datetime
from typing import Any, Dict, List, Optional

from .audit import record_receipt

VALID_ENV_TIERS = ("UNCLASSIFIED", "PROD", "UAT", "DEV")


class WriteGuardBlockedError(PermissionError):
    """目标连接处于环境只读保护锁时抛出的硬阻断异常."""

    def __init__(self, message: str, *, connection_id: str, env_tier: str) -> None:
        super().__init__(message)
        self.connection_id = connection_id
        self.env_tier = env_tier


def _now() -> datetime.datetime:
    return datetime.datetime.now()


def _fmt_dt(dt: datetime.datetime) -> str:
    return dt.strftime("%Y-%m-%d %H:%M:%S")


def _parse_dt(text: str) -> Optional[datetime.datetime]:
    raw = str(text or "").strip()
    if not raw:
        return None
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S"):
        try:
            return datetime.datetime.strptime(raw[:19], fmt)
        except ValueError:
            continue
    return None


def get_connection_guard(store: Any, connection_id: str) -> Dict[str, Any]:
    """读取单个连接的当前环境分级与生效写锁状态（默认未定级且严格锁定）."""
    cid = str(connection_id or "").strip()
    with store.module_db(scope="private") as conn:
        row = conn.execute(
            "SELECT * FROM plg_data_migrator_conn_guards WHERE connection_id = ?",
            (cid,),
        ).fetchone()

    if not row:
        return {
            "connection_id": cid,
            "env_tier": "UNCLASSIFIED",
            "write_locked": True,
            "unlock_until_at": "",
            "note": "默认只读保护锁（首次作为目标写入前需定级并解锁）",
            "updated_at": "",
            "auto_relocked": False,
        }

    d = dict(row)
    env_tier = str(d.get("env_tier") or "UNCLASSIFIED").upper()
    if env_tier not in VALID_ENV_TIERS:
        env_tier = "UNCLASSIFIED"
    locked = bool(d.get("write_locked", 1))
    unlock_until = str(d.get("unlock_until_at") or "").strip()
    auto_relocked = False

    if not locked and unlock_until:
        exp = _parse_dt(unlock_until)
        if exp is not None and _now() >= exp:
            locked = True
            auto_relocked = True
            with store.module_db(scope="private") as conn:
                conn.execute(
                    """
                    UPDATE plg_data_migrator_conn_guards
                    SET write_locked = 1, unlock_until_at = '', updated_at = ?
                    WHERE connection_id = ?
                    """,
                    (_fmt_dt(_now()), cid),
                )
            unlock_until = ""

    return {
        "connection_id": cid,
        "env_tier": env_tier,
        "write_locked": locked,
        "unlock_until_at": unlock_until,
        "note": str(d.get("note") or ""),
        "updated_at": str(d.get("updated_at") or ""),
        "auto_relocked": auto_relocked,
    }


def list_connection_guards(ctx: Any) -> List[Dict[str, Any]]:
    """合并平台全部连接档案与插件写锁状态，供界面全链路渲染红/琥珀/绿安全标识."""
    profiles = ctx.connection_hub.list_profiles() or []
    result: List[Dict[str, Any]] = []
    for p in profiles:
        cid = str(p.get("connection_id") or "")
        guard = get_connection_guard(ctx.store, cid)
        result.append(
            {
                "connection_id": cid,
                "name": p.get("name") or cid,
                "db_type": str(p.get("db_type") or "").upper(),
                "host": p.get("host") or "",
                "port": p.get("port") or 0,
                "dbname": p.get("dbname") or "",
                "default_schema": p.get("default_schema") or "",
                "env_tier": guard["env_tier"],
                "write_locked": guard["write_locked"],
                "unlock_until_at": guard["unlock_until_at"],
                "note": guard["note"],
                "updated_at": guard["updated_at"],
            }
        )
    return result


def update_connection_guard(
    ctx: Any,
    connection_id: str,
    *,
    env_tier: str,
    write_locked: bool,
    unlock_minutes: int = 0,
    note: str = "",
) -> Dict[str, Any]:
    """设置连接环境分级与写入锁（PROD 切入时默认锁定，临时解锁支持限时自动回锁）."""
    cid = str(connection_id or "").strip()
    prof = ctx.connection_hub.require_profile(cid)
    tier = str(env_tier or "UNCLASSIFIED").strip().upper()
    if tier not in VALID_ENV_TIERS:
        raise ValueError(f"无效环境等级: {tier}（允许 {', '.join(VALID_ENV_TIERS)}）")

    locked = bool(write_locked)
    unlock_until = ""
    if not locked and tier == "PROD":
        mins = max(5, min(240, int(unlock_minutes or 30)))
        unlock_until = _fmt_dt(_now() + datetime.timedelta(minutes=mins))
    elif not locked and unlock_minutes > 0:
        mins = max(5, min(1440, int(unlock_minutes)))
        unlock_until = _fmt_dt(_now() + datetime.timedelta(minutes=mins))

    now_str = _fmt_dt(_now())
    with ctx.store.module_db(scope="private") as conn:
        conn.execute(
            """
            INSERT INTO plg_data_migrator_conn_guards (
                connection_id, env_tier, write_locked, unlock_until_at, note, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(connection_id) DO UPDATE SET
                env_tier = excluded.env_tier,
                write_locked = excluded.write_locked,
                unlock_until_at = excluded.unlock_until_at,
                note = excluded.note,
                updated_at = excluded.updated_at
            """,
            (cid, tier, 1 if locked else 0, unlock_until, str(note or "").strip(), now_str),
        )

    record_receipt(
        ctx.store,
        action_type="guard_change",
        status="ok",
        env_tier=tier,
        engine_used="guard",
        target_label=f"{getattr(prof, 'name', cid)} ({getattr(prof, 'db_type', '')})",
        summary={
            "connection_id": cid,
            "env_tier": tier,
            "write_locked": locked,
            "unlock_until_at": unlock_until,
            "note": str(note or "").strip(),
        },
    )
    return get_connection_guard(ctx.store, cid)


def assert_write_allowed(
    ctx: Any,
    connection_id: str,
    *,
    action: str,
    target_objects: Optional[List[str]] = None,
    source_label: str = "",
) -> Dict[str, Any]:
    """内核级写入门禁：若目标库未解锁则阻断操作并强制落盘不可篡改越权拦截回执."""
    cid = str(connection_id or "").strip()
    prof = ctx.connection_hub.require_profile(cid)
    guard = get_connection_guard(ctx.store, cid)
    if guard["write_locked"]:
        tier = guard["env_tier"]
        conn_name = str(getattr(prof, "name", cid))
        db_type = str(getattr(prof, "db_type", ""))
        msg = (
            f"安全护栏已阻断写入：目标数据源 [{conn_name}] 当前处于「{tier} · 只读保护锁」状态，"
            f"禁止执行 {action}。请先在右上角「环境写锁」中核对环境并显式解锁。"
        )
        record_receipt(
            ctx.store,
            action_type="write_blocked",
            status="blocked",
            env_tier=tier,
            engine_used="guard",
            source_label=source_label,
            target_label=f"{conn_name} ({db_type})",
            summary={
                "connection_id": cid,
                "blocked_action": action,
                "target_objects": list(target_objects or []),
                "reason": msg,
            },
        )
        raise WriteGuardBlockedError(msg, connection_id=cid, env_tier=tier)
    return guard
