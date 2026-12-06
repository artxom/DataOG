"""工作区级常用参数模板管理服务 (scope='workspace') (presets.py)."""

from __future__ import annotations

import datetime
import json
import uuid
from typing import Any, Dict, List

PRESETS_TABLE = "plg_toolkit_presets"


def _now_str() -> str:
    return datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


class PresetService:
    """团队/工作区级参数模板持久化（随工作区切换与导出共享）."""

    def __init__(self, store: Any) -> None:
        self.store = store
        self.ensure_schema(store)

    @staticmethod
    def ensure_schema(store: Any) -> None:
        store.register_table_schema(
            PRESETS_TABLE,
            f"""
            CREATE TABLE IF NOT EXISTS {PRESETS_TABLE} (
                preset_id TEXT PRIMARY KEY,
                tool_id TEXT NOT NULL,
                name TEXT NOT NULL,
                description TEXT NOT NULL DEFAULT '',
                connection_id TEXT NOT NULL DEFAULT '',
                config_json TEXT NOT NULL DEFAULT '{{}}',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_plg_toolkit_presets_tool ON {PRESETS_TABLE}(tool_id, updated_at DESC);
            """,
            [
                ("description", "TEXT NOT NULL DEFAULT ''"),
                ("connection_id", "TEXT NOT NULL DEFAULT ''"),
                ("config_json", "TEXT NOT NULL DEFAULT '{}'"),
                ("created_at", "TEXT NOT NULL DEFAULT ''"),
                ("updated_at", "TEXT NOT NULL DEFAULT ''"),
            ],
            scope="workspace",
        )

    @staticmethod
    def _hydrate(row: Dict[str, Any]) -> Dict[str, Any]:
        out = dict(row)
        try:
            out["config"] = json.loads(out.get("config_json") or "{}")
        except Exception:
            out["config"] = {}
        return out

    def list_presets(self, tool_id: str = "") -> List[Dict[str, Any]]:
        with self.store.module_db(scope="workspace") as conn:
            if tool_id:
                rows = conn.execute(
                    f"SELECT * FROM {PRESETS_TABLE} WHERE tool_id = ? ORDER BY updated_at DESC",
                    (tool_id.strip(),),
                ).fetchall()
            else:
                rows = conn.execute(f"SELECT * FROM {PRESETS_TABLE} ORDER BY updated_at DESC").fetchall()
        return [self._hydrate(dict(r)) for r in rows]

    def save_preset(
        self,
        *,
        tool_id: str,
        name: str,
        config: Dict[str, Any],
        description: str = "",
        connection_id: str = "",
        preset_id: str = "",
    ) -> Dict[str, Any]:
        clean_name = str(name or "").strip()
        if not clean_name:
            raise ValueError("模板名称不能为空")
        pid = str(preset_id or "").strip() or f"PST-{uuid.uuid4().hex[:8]}"
        now = _now_str()
        cfg_str = json.dumps(config or {}, ensure_ascii=False)
        with self.store.module_db(scope="workspace") as conn:
            exists = conn.execute(f"SELECT created_at FROM {PRESETS_TABLE} WHERE preset_id = ?", (pid,)).fetchone()
            created_at = str(exists["created_at"]) if exists else now
            conn.execute(
                f"""
                INSERT INTO {PRESETS_TABLE} (
                    preset_id, tool_id, name, description, connection_id, config_json, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(preset_id) DO UPDATE SET
                    tool_id = excluded.tool_id,
                    name = excluded.name,
                    description = excluded.description,
                    connection_id = excluded.connection_id,
                    config_json = excluded.config_json,
                    updated_at = excluded.updated_at
                """,
                (
                    pid,
                    str(tool_id or "copy_date").strip(),
                    clean_name,
                    str(description or "").strip(),
                    str(connection_id or "").strip(),
                    cfg_str,
                    created_at,
                    now,
                ),
            )
        return {
            "preset_id": pid,
            "tool_id": str(tool_id or "copy_date").strip(),
            "name": clean_name,
            "description": str(description or "").strip(),
            "connection_id": str(connection_id or "").strip(),
            "config": config or {},
            "created_at": created_at,
            "updated_at": now,
        }

    def delete_preset(self, preset_id: str) -> bool:
        with self.store.module_db(scope="workspace") as conn:
            cur = conn.execute(f"DELETE FROM {PRESETS_TABLE} WHERE preset_id = ?", (preset_id,))
            return bool(cur.rowcount)
