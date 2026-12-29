"""DataOG 全局命名数据源连接中心 (ConnectionHub).

所有功能模块一律通过 `connection_id` 引用数据源，严禁业务模块私自维护账号密码。
"""

from __future__ import annotations

import contextlib
import json
import select
import socket
import threading
import time
import uuid
from typing import Any, Dict, Generator, List, Optional, Tuple

from core.platform.diagnostics_hub import annotate_current_span, trace_span
from core.platform.dialects.adaptation import (
    normalize_adaptation_policy,
    summarize_adaptation_policy,
)
from core.platform.driver_manager import DriverManager, JdbcConnectionAdapter
from core.platform.inceptor_client import InceptorThriftClient
from core.platform.models import ConnectionProfile, normalize_ignored_schemas
from core.platform.standard_catalog import VALID_FORMAT_PROFILE_VALUES
from core.platform.storage import PlatformStateStore


class ConnectionHub:
    """统一管理命名数据源档案、密码安全留存、连通性探测与连接会话分发."""

    def __init__(
        self,
        store: PlatformStateStore,
        driver_manager: DriverManager,
        *,
        warm_ttl_sec: float = 60.0,
        activity_hub: Any = None,
    ) -> None:
        self.store = store
        self.driver_manager = driver_manager
        self.warm_ttl_sec = max(0.0, float(warm_ttl_sec))
        self._activity_hub: Any = activity_hub
        self._warm_lock = threading.Lock()
        self._warm_pool: Dict[str, Dict[str, Any]] = {}
        self._pool_hits = 0
        self._pool_misses = 0
        self._active_sessions = 0

    def set_activity_hub(self, activity_hub: Any) -> None:
        self._activity_hub = activity_hub

    def _io_scope(self, detail: str, metadata: Optional[Dict[str, Any]] = None):
        hub = self._activity_hub
        if hub is not None and hasattr(hub, "io_scope"):
            return hub.io_scope("db", detail=detail, metadata=metadata)
        return contextlib.nullcontext()

    def get_pool_stats(self) -> Dict[str, Any]:
        with self._warm_lock:
            return {
                "warm_ttl_sec": self.warm_ttl_sec,
                "active_sessions": int(self._active_sessions),
                "active_pooled_connections": len(self._warm_pool),
                "pool_hits": int(self._pool_hits),
                "pool_misses": int(self._pool_misses),
            }

    @staticmethod
    def _profile_fingerprint(profile: ConnectionProfile) -> Tuple[Any, ...]:
        return (
            profile.driver_track,
            profile.db_type,
            profile.host,
            int(profile.port or 0),
            profile.dbname,
            profile.default_schema,
            profile.user,
            profile.password,
            profile.sslmode,
            profile.auth_mode,
            profile.sqlite_path,
            profile.jdbc_driver_id,
            profile.jdbc_url,
            profile.jdbc_driver_class,
            json.dumps(profile.extra_props or {}, sort_keys=True, ensure_ascii=False),
        )

    @staticmethod
    def _safe_close_conn(conn: Any) -> None:
        if conn is None:
            return
        try:
            conn.close()
        except Exception:
            pass

    @staticmethod
    def _is_conn_alive(conn: Any) -> bool:
        if conn is None:
            return False
        try:
            if getattr(conn, "closed", 0) != 0:
                return False
            if not getattr(conn, "open", True):
                return False
            if getattr(conn, "is_broken", False):
                return False
            if isinstance(conn, InceptorThriftClient):
                cancel_ev = getattr(conn, "_cancel_requested", None)
                if (
                    cancel_ev is not None
                    and callable(getattr(cancel_ev, "is_set", None))
                    and cancel_ev.is_set()
                ):
                    return False
                if hasattr(conn, "_sock"):
                    sock = getattr(conn, "_sock")
                    if sock is None:
                        return False
                    if isinstance(sock, socket.socket):
                        try:
                            if sock.fileno() < 0:
                                return False
                            rlist, _, xlist = select.select([sock], [], [sock], 0.0)
                            if xlist:
                                return False
                            if rlist:
                                prev_to = sock.gettimeout()
                                try:
                                    sock.settimeout(0.0)
                                    peek_flags = getattr(socket, "MSG_PEEK", 0)
                                    if hasattr(socket, "MSG_DONTWAIT"):
                                        peek_flags |= socket.MSG_DONTWAIT
                                    data = sock.recv(1, peek_flags)
                                    if not data:
                                        return False
                                    # 空闲 Thrift 套接字出现未读残留字节，说明流已错位，禁止复用
                                    return False
                                except BlockingIOError:
                                    pass
                                except OSError:
                                    return False
                                finally:
                                    try:
                                        sock.settimeout(prev_to)
                                    except OSError:
                                        pass
                        except (OSError, ValueError):
                            return False
            if isinstance(conn, JdbcConnectionAdapter):
                raw = getattr(conn, "raw_jdbc_conn", None)
                if raw is not None and hasattr(raw, "isClosed") and raw.isClosed():
                    return False
        except Exception:
            return False
        return True

    @staticmethod
    def _build_extra_timeout_kwargs(
        *,
        connect_timeout_sec: Optional[int] = None,
        rpc_timeout_sec: Optional[int] = None,
        statement_timeout_sec: Optional[int] = None,
    ) -> Dict[str, Any]:
        extra: Dict[str, Any] = {}
        if connect_timeout_sec is not None:
            extra["connect_timeout_sec"] = int(connect_timeout_sec)
        if rpc_timeout_sec is not None:
            extra["rpc_timeout_sec"] = int(rpc_timeout_sec)
        if statement_timeout_sec is not None:
            extra["statement_timeout_sec"] = int(statement_timeout_sec)
        return extra

    def close_warm_connections(self, connection_id: Optional[str] = None) -> None:
        to_close: List[Any] = []
        with self._warm_lock:
            if connection_id is None:
                to_close = [
                    entry["conn"]
                    for entry in self._warm_pool.values()
                    if entry.get("conn") is not None
                ]
                self._warm_pool.clear()
            else:
                entry = self._warm_pool.pop(connection_id, None)
                if entry and entry.get("conn") is not None:
                    to_close.append(entry["conn"])
        for conn in to_close:
            self._safe_close_conn(conn)

    def list_profiles(self) -> List[Dict[str, Any]]:
        return [p.to_public_dict() for p in self.store.list_connection_profiles()]

    def get_profile(self, connection_id: str) -> Optional[ConnectionProfile]:
        return self.store.get_connection_profile(connection_id)

    def require_profile(self, connection_id: str) -> ConnectionProfile:
        profile = self.get_profile(connection_id)
        if not profile:
            raise ValueError(f"未找到数据源连接档案 ({connection_id})，请先在数据源中心创建或选择有效连接")
        return profile

    def build_profile_from_payload(
        self, payload: Dict[str, Any], connection_id: Optional[str] = None
    ) -> ConnectionProfile:
        cid = (connection_id or payload.get("connection_id") or "").strip() or f"conn-{uuid.uuid4().hex[:10]}"
        existing = self.store.get_connection_profile(cid)

        db_type = str(payload.get("db_type") or (existing.db_type if existing else "DWS")).strip().upper()
        tpl = self.driver_manager.get_template(db_type)
        driver_track = str(
            payload.get("driver_track")
            or (existing.driver_track if existing else "")
            or tpl.get("driver_track", "NATIVE")
        ).strip().upper()

        host = str(payload.get("host") if "host" in payload else (existing.host if existing else "")).strip()
        raw_port = payload.get("port")
        if raw_port is None or raw_port == "":
            port = existing.port if existing else int(tpl.get("default_port") or 0)
        else:
            port = int(raw_port)

        dbname = str(
            payload.get("dbname") if "dbname" in payload else (existing.dbname if existing else "")
        ).strip()
        fallback_schema = (
            (dbname or "default")
            if db_type == "INCEPTOR"
            else (
                "main"
                if db_type == "SQLITE"
                else (
                    dbname
                    if db_type in ("MYSQL", "MARIADB", "OCEANBASE", "DORIS", "STARROCKS", "TIDB")
                    else "public"
                )
            )
        )
        default_schema = str(
            payload.get("default_schema")
            or payload.get("schema_name")
            or (existing.default_schema if existing else "")
            or tpl.get("default_schema")
            or fallback_schema
        ).strip()
        user = str(
            payload.get("user") if "user" in payload else (existing.user if existing else "")
        ).strip()

        incoming_pwd = payload.get("password")
        clear_pwd = bool(payload.get("clear_password", False))
        if clear_pwd:
            password = ""
        elif incoming_pwd is not None and str(incoming_pwd) != "":
            password = str(incoming_pwd)
        elif existing is not None:
            password = existing.password
        else:
            password = ""

        sqlite_path = str(
            payload.get("sqlite_path")
            if "sqlite_path" in payload
            else (existing.sqlite_path if existing else "")
        ).strip()
        if db_type == "SQLITE" and not sqlite_path and dbname:
            sqlite_path = dbname
        if db_type == "SQLITE" and sqlite_path and not dbname:
            dbname = sqlite_path

        name = str(payload.get("name") or "").strip()
        if not name:
            if existing and existing.name:
                name = existing.name
            elif db_type == "SQLITE":
                name = f"SQLite [{sqlite_path or ':memory:'}]"
            else:
                name = f"{db_type} · {host}:{port}/{dbname}" if dbname else f"{db_type} · {host}:{port}"

        return ConnectionProfile(
            connection_id=cid,
            name=name,
            driver_track=driver_track,
            db_type=db_type,
            host=host,
            port=port,
            dbname=dbname,
            default_schema=default_schema,
            user=user,
            password=password,
            sslmode=str(payload.get("sslmode") or (existing.sslmode if existing else "prefer")).strip(),
            auth_mode=str(payload.get("auth_mode") or (existing.auth_mode if existing else "LDAP")).strip().upper(),
            sqlite_path=sqlite_path,
            jdbc_driver_id=str(
                payload.get("jdbc_driver_id")
                if "jdbc_driver_id" in payload
                else (existing.jdbc_driver_id if existing else "")
            ).strip(),
            jdbc_url=str(
                payload.get("jdbc_url")
                if "jdbc_url" in payload
                else (existing.jdbc_url if existing else "")
            ).strip(),
            jdbc_driver_class=str(
                payload.get("jdbc_driver_class")
                if "jdbc_driver_class" in payload
                else (existing.jdbc_driver_class if existing else "")
            ).strip(),
            extra_props=dict(payload.get("extra_props") or (existing.extra_props if existing else {})),
            standard_format=self._resolve_valid_standard_format(
                payload.get("standard_format") if "standard_format" in payload else None,
                fallback=existing.standard_format if existing else "AUTO",
            ),
            ignored_schemas=(
                normalize_ignored_schemas(payload.get("ignored_schemas"))
                if "ignored_schemas" in payload
                else (list(existing.ignored_schemas) if existing else [])
            ),
            adaptation_policy=(
                normalize_adaptation_policy(payload.get("adaptation_policy"))
                if "adaptation_policy" in payload
                else (
                    normalize_adaptation_policy(existing.adaptation_policy)
                    if existing
                    else normalize_adaptation_policy(None)
                )
            ),
            created_at=existing.created_at if existing else "",
        )

    @staticmethod
    def _resolve_valid_standard_format(
        raw_value: Optional[str], fallback: str = "AUTO"
    ) -> str:
        if raw_value is None:
            candidate = (fallback or "AUTO").strip() or "AUTO"
        else:
            candidate = str(raw_value).strip()
            if not candidate:
                raise ValueError(f"不支持的数据标准格式选项: {raw_value}")
        if candidate not in VALID_FORMAT_PROFILE_VALUES:
            raise ValueError(f"不支持的数据标准格式选项: {candidate}")
        return candidate

    def update_standard_format(
        self, connection_id: str, standard_format: str
    ) -> ConnectionProfile:
        fmt = self._resolve_valid_standard_format(standard_format, fallback="AUTO")
        existing = self.get_profile(connection_id)
        if not existing:
            raise LookupError(f"未找到数据源连接档案 ({connection_id})")
        existing.standard_format = fmt
        saved = self.store.upsert_connection_profile(existing)
        self.store.add_log(
            "INFO",
            "连接中心",
            f"已更新数据源 [{saved.name}] 默认数据标准格式为 [{saved.standard_format}]",
        )
        return saved

    def update_ignored_schemas(
        self, connection_id: str, ignored_schemas: Any
    ) -> ConnectionProfile:
        existing = self.get_profile(connection_id)
        if not existing:
            raise LookupError(f"未找到数据源连接档案 ({connection_id})")
        existing.ignored_schemas = normalize_ignored_schemas(ignored_schemas)
        saved = self.store.upsert_connection_profile(existing)
        desc = "、".join(saved.ignored_schemas) if saved.ignored_schemas else "无"
        self.store.add_log(
            "INFO",
            "连接中心",
            f"已更新数据源 [{saved.name}] 忽略 Schema 清单（共 {len(saved.ignored_schemas)} 项：{desc}）",
        )
        return saved

    def update_adaptation_policy(
        self, connection_id: str, adaptation_policy: Any
    ) -> ConnectionProfile:
        existing = self.get_profile(connection_id)
        if not existing:
            raise LookupError(f"未找到数据源连接档案 ({connection_id})")
        existing.adaptation_policy = normalize_adaptation_policy(adaptation_policy)
        saved = self.store.upsert_connection_profile(existing)
        sm = summarize_adaptation_policy(saved.adaptation_policy)
        self.store.add_log(
            "INFO",
            "连接中心",
            f"已更新数据源 [{saved.name}] 动态落标适配策略为 [{sm['name']}]（{sm['summary_text']}）",
        )
        return saved

    def save_profile(
        self, payload: Dict[str, Any], connection_id: Optional[str] = None
    ) -> ConnectionProfile:
        profile = self.build_profile_from_payload(payload, connection_id=connection_id)
        saved = self.store.upsert_connection_profile(profile)
        self.close_warm_connections(saved.connection_id)
        self.store.add_log(
            "INFO",
            "连接中心",
            f"已保存数据源连接档案 [{saved.name}] ({saved.db_type} / {saved.driver_track})",
        )
        return saved

    def delete_profile(self, connection_id: str) -> bool:
        self.close_warm_connections(connection_id)
        ok = self.store.delete_connection_profile(connection_id)
        if ok:
            self.store.add_log("INFO", "连接中心", f"已移除数据源连接档案 [{connection_id}] 及其本地元数据缓存")
        return ok

    @contextlib.contextmanager
    def session(
        self,
        connection_id: str,
        timeout_sec: int = 12,
        *,
        connect_timeout_sec: Optional[int] = None,
        rpc_timeout_sec: Optional[int] = None,
        statement_timeout_sec: Optional[int] = None,
    ) -> Generator[Any, None, None]:
        """按 connection_id 获取安全托管的数据库连接上下文，退出时自动关闭."""
        profile = self.require_profile(connection_id)
        extra_to = self._build_extra_timeout_kwargs(
            connect_timeout_sec=connect_timeout_sec,
            rpc_timeout_sec=rpc_timeout_sec,
            statement_timeout_sec=statement_timeout_sec,
        )
        with self._io_scope(
            f"{profile.name} ({profile.db_type})",
            {"connection_id": connection_id, "db_type": profile.db_type, "mode": "rw"},
        ):
            with trace_span("db", "session_open", {"connection_id": connection_id, "db_type": profile.db_type}):
                conn = self.driver_manager.open_connection(
                    profile, timeout_sec=timeout_sec, **extra_to
                )
            with self._warm_lock:
                self._active_sessions += 1
            try:
                yield conn
            finally:
                with self._warm_lock:
                    self._active_sessions = max(0, self._active_sessions - 1)
                try:
                    conn.close()
                except Exception:
                    pass

    @contextlib.contextmanager
    def probe_session(
        self,
        connection_id: str,
        timeout_sec: int = 15,
        *,
        connect_timeout_sec: Optional[int] = None,
        rpc_timeout_sec: Optional[int] = None,
        statement_timeout_sec: Optional[int] = None,
    ) -> Generator[Any, None, None]:
        """按 connection_id 获取用于只读元数据探查的温连接复用会话（异常销毁，正常回滚后归还）."""
        profile = self.require_profile(connection_id)
        extra_to = self._build_extra_timeout_kwargs(
            connect_timeout_sec=connect_timeout_sec,
            rpc_timeout_sec=rpc_timeout_sec,
            statement_timeout_sec=statement_timeout_sec,
        )
        if profile.db_type == "SQLITE" and not getattr(self, "_pool_sqlite_for_test", False):
            with self.session(connection_id, timeout_sec=timeout_sec, **extra_to) as conn:
                yield conn
            return

        with self._io_scope(
            f"探查 {profile.name} ({profile.db_type})",
            {"connection_id": connection_id, "db_type": profile.db_type, "mode": "probe"},
        ):
            with trace_span(
                "db",
                "probe_session_acquire",
                {"connection_id": connection_id, "db_type": profile.db_type},
            ):
                fp = self._profile_fingerprint(profile)
                cur_open_fn = self.driver_manager.open_connection
                now = time.monotonic()
                stale_conns: List[Any] = []
                pooled_conn: Any = None

                with self._warm_lock:
                    expired_ids = [
                        cid
                        for cid, entry in self._warm_pool.items()
                        if (now - float(entry.get("last_used", 0.0))) > self.warm_ttl_sec
                    ]
                    for cid in expired_ids:
                        exp_entry = self._warm_pool.pop(cid, None)
                        if exp_entry and exp_entry.get("conn") is not None:
                            stale_conns.append(exp_entry["conn"])

                    entry = self._warm_pool.pop(connection_id, None)
                    if entry is not None:
                        if entry.get("fingerprint") == fp and entry.get("open_fn") == cur_open_fn:
                            pooled_conn = entry.get("conn")
                        elif entry.get("conn") is not None:
                            stale_conns.append(entry["conn"])

                for stale in stale_conns:
                    self._safe_close_conn(stale)

                conn = pooled_conn
                if conn is not None and not self._is_conn_alive(conn):
                    self._safe_close_conn(conn)
                    conn = None

                pool_hit = conn is not None
                with self._warm_lock:
                    if pool_hit:
                        self._pool_hits += 1
                    else:
                        self._pool_misses += 1
                annotate_current_span(pool_hit=pool_hit)

                if conn is None:
                    conn = cur_open_fn(profile, timeout_sec=timeout_sec, **extra_to)
                elif hasattr(conn, "set_statement_timeout"):
                    eff_stmt = (
                        statement_timeout_sec
                        if statement_timeout_sec is not None
                        else timeout_sec
                    )
                    try:
                        conn.set_statement_timeout(float(eff_stmt))
                    except Exception:
                        pass

            with self._warm_lock:
                self._active_sessions += 1
            try:
                yield conn
            except BaseException:
                self._safe_close_conn(conn)
                raise
            finally:
                with self._warm_lock:
                    self._active_sessions = max(0, self._active_sessions - 1)

            try:
                if hasattr(conn, "rollback") and not getattr(conn, "autocommit", False):
                    conn.rollback()
            except Exception:
                self._safe_close_conn(conn)
                return

            if not self._is_conn_alive(conn):
                self._safe_close_conn(conn)
                return

            put_back = False
            with self._warm_lock:
                if connection_id not in self._warm_pool:
                    self._warm_pool[connection_id] = {
                        "conn": conn,
                        "fingerprint": fp,
                        "open_fn": cur_open_fn,
                        "last_used": time.monotonic(),
                    }
                    put_back = True
            if not put_back:
                self._safe_close_conn(conn)

    @contextlib.contextmanager
    def readonly_session(
        self,
        connection_id: str,
        timeout_sec: int = 12,
        *,
        connect_timeout_sec: Optional[int] = None,
        rpc_timeout_sec: Optional[int] = None,
        statement_timeout_sec: Optional[int] = None,
    ) -> Generator[Any, None, None]:
        """按 connection_id 获取硬件级只读隔离会话上下文，退出时无条件执行 rollback() 并关闭连接."""
        profile = self.require_profile(connection_id)
        extra_to = self._build_extra_timeout_kwargs(
            connect_timeout_sec=connect_timeout_sec,
            rpc_timeout_sec=rpc_timeout_sec,
            statement_timeout_sec=statement_timeout_sec,
        )
        with self._io_scope(
            f"只读 {profile.name} ({profile.db_type})",
            {"connection_id": connection_id, "db_type": profile.db_type, "mode": "ro"},
        ):
            with trace_span(
                "db",
                "readonly_session_open",
                {"connection_id": connection_id, "db_type": profile.db_type},
            ):
                conn = self.driver_manager.open_connection(
                    profile, timeout_sec=timeout_sec, readonly=True, **extra_to
                )
            with self._warm_lock:
                self._active_sessions += 1
            try:
                yield conn
            finally:
                with self._warm_lock:
                    self._active_sessions = max(0, self._active_sessions - 1)
                if hasattr(conn, "rollback"):
                    try:
                        conn.rollback()
                    except Exception:
                        pass
                try:
                    conn.close()
                except Exception:
                    pass

    def test_profile(self, profile: ConnectionProfile) -> Dict[str, Any]:
        """执行真实数据库握手与版本/探针查询（绝不记录或返回明文密码）."""
        with trace_span(
            "db",
            "test_profile",
            {"connection_id": profile.connection_id, "db_type": profile.db_type},
        ):
            t0 = time.perf_counter()
            conn = self.driver_manager.open_connection(profile, timeout_sec=10)
            server_version = ""
            try:
                if isinstance(conn, InceptorThriftClient):
                    rows = conn.execute_query("SHOW DATABASES", max_rows=20)
                    server_version = f"Inceptor/HiveServer2 (可见库 {len(rows)} 个)"
                elif isinstance(conn, JdbcConnectionAdapter):
                    dbmd = conn.raw_jdbc_conn.getMetaData()
                    prod = str(dbmd.getDatabaseProductName() or profile.db_type)
                    ver = str(dbmd.getDatabaseProductVersion() or "")
                    server_version = f"{prod} {ver}".strip()
                elif profile.db_type == "SQLITE":
                    cur = conn.execute("SELECT sqlite_version()")
                    row = cur.fetchone()
                    server_version = f"SQLite {row[0] if row else ''}".strip()
                else:
                    cur = conn.cursor()
                    try:
                        cur.execute("SELECT VERSION()")
                        row = cur.fetchone()
                        server_version = str(row[0] if row else "").splitlines()[0][:120]
                    finally:
                        cur.close()
            finally:
                try:
                    conn.close()
                except Exception:
                    pass

            elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
            return {
                "ok": True,
                "connection_id": profile.connection_id,
                "name": profile.name,
                "db_type": profile.db_type,
                "driver_track": profile.driver_track,
                "server_version": server_version,
                "elapsed_ms": elapsed_ms,
                "message": f"连接成功 ({elapsed_ms} ms)" + (f" · {server_version}" if server_version else ""),
            }

    def test_connection_by_id(self, connection_id: str) -> Dict[str, Any]:
        profile = self.require_profile(connection_id)
        return self.test_profile(profile)
