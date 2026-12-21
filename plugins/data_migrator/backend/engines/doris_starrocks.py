"""Apache Doris / StarRocks 协议适配器：纯标准库 HTTP Stream Load 高速导入 + MySQL 协议回退 (engines/doris_starrocks.py)."""

from __future__ import annotations

import base64
import csv
import http.client
import io
import json
import uuid
from typing import Any, Sequence

from .mysql_family import MysqlFamilyAdapter


class DorisStarRocksAdapter(MysqlFamilyAdapter):
    dialect_name = "DORIS"
    max_writer_concurrency = 16

    def __init__(self, dialect_name: str = "DORIS") -> None:
        super().__init__(dialect_name=dialect_name)

    def write_batch(
        self,
        raw_conn: Any,
        schema_name: str,
        table_name: str,
        target_cols: Sequence[str],
        rows: Sequence[Sequence[Any]],
        *,
        profile: Any = None,
    ) -> int:
        """优先通过 FE HTTP Stream Load 通道高吞吐灌入；若未配 HTTP 端口或不可达则平滑回退多行批量 INSERT."""
        if not rows:
            return 0
        host = str(getattr(profile, "host", "") or "").strip() if profile else ""
        extra = getattr(profile, "extra_props", None) or {}
        http_port = int(extra.get("http_port") or extra.get("fe_http_port") or 8030)
        db = schema_name or (str(getattr(profile, "dbname", "") or "") if profile else "")

        if host and db and extra.get("disable_stream_load") is not True:
            try:
                return self._stream_load_http(
                    host=host,
                    http_port=http_port,
                    user=str(getattr(profile, "user", "root") or "root"),
                    password=str(getattr(profile, "password", "") or ""),
                    db=db,
                    table=table_name,
                    target_cols=target_cols,
                    rows=rows,
                )
            except Exception:
                # 优雅降级至 MySQL 协议多行批量写
                pass

        return super().write_batch(raw_conn, schema_name, table_name, target_cols, rows, profile=profile)

    def _stream_load_http(
        self,
        *,
        host: str,
        http_port: int,
        user: str,
        password: str,
        db: str,
        table: str,
        target_cols: Sequence[str],
        rows: Sequence[Sequence[Any]],
    ) -> int:
        buf = io.StringIO()
        writer = csv.writer(buf, delimiter="\x1f", lineterminator="\n")
        def _fmt_doris_cell(v: Any) -> str:
            if v is None:
                return r"\N"
            if isinstance(v, (bytes, bytearray, memoryview)):
                raw_b = bytes(v)
                return ("\\x" + raw_b.hex()) if raw_b else ""
            return str(v)

        for r in rows:
            writer.writerow([_fmt_doris_cell(v) for v in r])
        payload = buf.getvalue().encode("utf-8")

        auth = base64.b64encode(f"{user}:{password}".encode("utf-8")).decode("ascii")
        headers = {
            "Authorization": f"Basic {auth}",
            "Expect": "100-continue",
            "label": f"dog_mig_{uuid.uuid4().hex[:14]}",
            "column_separator": "\x1f",
            "columns": ",".join(target_cols),
            "format": "csv",
        }
        path = f"/api/{db}/{table}/_stream_load"
        conn = http.client.HTTPConnection(host, http_port, timeout=120)
        try:
            conn.request("PUT", path, body=payload, headers=headers)
            resp = conn.getresponse()
            if resp.status in (301, 302, 307):
                loc = resp.getheader("Location") or ""
                resp.read()
                if loc.startswith("http://"):
                    target_part = loc[7:]
                    be_hp, be_path = target_part.split("/", 1)
                    be_host, _, be_port_s = be_hp.partition(":")
                    be_conn = http.client.HTTPConnection(be_host, int(be_port_s or 8040), timeout=120)
                    try:
                        be_conn.request("PUT", "/" + be_path, body=payload, headers=headers)
                        resp = be_conn.getresponse()
                        body = resp.read().decode("utf-8", errors="replace")
                    finally:
                        be_conn.close()
                else:
                    raise RuntimeError(f"不支持的 Stream Load 重定向地址: {loc}")
            else:
                body = resp.read().decode("utf-8", errors="replace")
            data = json.loads(body or "{}")
            status = str(data.get("Status") or "").lower()
            if status not in ("success", "publish timeout"):
                raise RuntimeError(f"Stream Load 失败: {data.get('Message') or body[:200]}")
            return len(rows)
        finally:
            conn.close()
