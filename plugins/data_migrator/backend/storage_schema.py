"""Data.O.G 4.0 数据迁移插件三层隔离 SQLite 表结构注册与幂等演进 (storage_schema.py)."""

from __future__ import annotations

from typing import Any

WORKSPACE_TABLES = (
    "plg_data_migrator_plans",
    "plg_data_migrator_plan_tables",
    "plg_data_migrator_schedules",
)

PRIVATE_TABLES = (
    "plg_data_migrator_conn_guards",
    "plg_data_migrator_jobs",
    "plg_data_migrator_shards",
    "plg_data_migrator_index_backups",
    "plg_data_migrator_audit_receipts",
    "plg_data_migrator_settings",
)

WORKSPACE_META_KEYS = (
    "data_migrator_last_src_conn_id",
    "data_migrator_last_tgt_conn_id",
    "data_migrator_last_plan_id",
)


def ensure_migrator_schema(store: Any) -> None:
    """幂等注册全部工作区共享表与本机私有表（严格零凭据落入工作区表）."""
    # ---------- Layer 3: Workspace Tables (团队共享，零凭据) ----------
    store.register_table_schema(
        "plg_data_migrator_plans",
        """
        CREATE TABLE IF NOT EXISTS plg_data_migrator_plans (
            plan_id TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            description TEXT NOT NULL DEFAULT '',
            job_mode TEXT NOT NULL DEFAULT 'db2db',
            src_conn_id TEXT NOT NULL DEFAULT '',
            tgt_conn_id TEXT NOT NULL DEFAULT '',
            archive_path TEXT NOT NULL DEFAULT '',
            archive_compression TEXT NOT NULL DEFAULT 'gzip',
            write_mode TEXT NOT NULL DEFAULT 'append',
            perf_preset TEXT NOT NULL DEFAULT 'balanced',
            variables_json TEXT NOT NULL DEFAULT '{}',
            advanced_json TEXT NOT NULL DEFAULT '{}',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        """,
        [
            ("description", "TEXT NOT NULL DEFAULT ''"),
            ("job_mode", "TEXT NOT NULL DEFAULT 'db2db'"),
            ("src_conn_id", "TEXT NOT NULL DEFAULT ''"),
            ("tgt_conn_id", "TEXT NOT NULL DEFAULT ''"),
            ("archive_path", "TEXT NOT NULL DEFAULT ''"),
            ("archive_compression", "TEXT NOT NULL DEFAULT 'gzip'"),
            ("write_mode", "TEXT NOT NULL DEFAULT 'append'"),
            ("perf_preset", "TEXT NOT NULL DEFAULT 'balanced'"),
            ("variables_json", "TEXT NOT NULL DEFAULT '{}'"),
            ("advanced_json", "TEXT NOT NULL DEFAULT '{}'"),
            ("created_at", "TEXT NOT NULL DEFAULT ''"),
            ("updated_at", "TEXT NOT NULL DEFAULT ''"),
        ],
        scope="workspace",
    )

    store.register_table_schema(
        "plg_data_migrator_plan_tables",
        """
        CREATE TABLE IF NOT EXISTS plg_data_migrator_plan_tables (
            item_id TEXT PRIMARY KEY,
            plan_id TEXT NOT NULL,
            seq_no INTEGER NOT NULL DEFAULT 0,
            src_schema TEXT NOT NULL DEFAULT '',
            src_table TEXT NOT NULL,
            tgt_schema TEXT NOT NULL DEFAULT '',
            tgt_table TEXT NOT NULL,
            write_mode TEXT NOT NULL DEFAULT '',
            where_sql TEXT NOT NULL DEFAULT '',
            delete_where_sql TEXT NOT NULL DEFAULT '',
            shard_strategy TEXT NOT NULL DEFAULT 'auto',
            shard_column TEXT NOT NULL DEFAULT '',
            shard_count INTEGER NOT NULL DEFAULT 0,
            custom_predicates_json TEXT NOT NULL DEFAULT '[]',
            key_columns_json TEXT NOT NULL DEFAULT '[]',
            column_mappings_json TEXT NOT NULL DEFAULT '[]',
            derived_columns_json TEXT NOT NULL DEFAULT '[]',
            reconcile_columns_json TEXT NOT NULL DEFAULT '[]',
            auto_create_target INTEGER NOT NULL DEFAULT 1
        );
        """,
        [
            ("seq_no", "INTEGER NOT NULL DEFAULT 0"),
            ("src_schema", "TEXT NOT NULL DEFAULT ''"),
            ("tgt_schema", "TEXT NOT NULL DEFAULT ''"),
            ("write_mode", "TEXT NOT NULL DEFAULT ''"),
            ("where_sql", "TEXT NOT NULL DEFAULT ''"),
            ("delete_where_sql", "TEXT NOT NULL DEFAULT ''"),
            ("shard_strategy", "TEXT NOT NULL DEFAULT 'auto'"),
            ("shard_column", "TEXT NOT NULL DEFAULT ''"),
            ("shard_count", "INTEGER NOT NULL DEFAULT 0"),
            ("custom_predicates_json", "TEXT NOT NULL DEFAULT '[]'"),
            ("key_columns_json", "TEXT NOT NULL DEFAULT '[]'"),
            ("column_mappings_json", "TEXT NOT NULL DEFAULT '[]'"),
            ("derived_columns_json", "TEXT NOT NULL DEFAULT '[]'"),
            ("reconcile_columns_json", "TEXT NOT NULL DEFAULT '[]'"),
            ("auto_create_target", "INTEGER NOT NULL DEFAULT 1"),
        ],
        scope="workspace",
    )

    store.register_table_schema(
        "plg_data_migrator_schedules",
        """
        CREATE TABLE IF NOT EXISTS plg_data_migrator_schedules (
            schedule_id TEXT PRIMARY KEY,
            plan_id TEXT NOT NULL,
            cron_expr TEXT NOT NULL DEFAULT '30 2 * * *',
            enabled INTEGER NOT NULL DEFAULT 0,
            skip_if_running INTEGER NOT NULL DEFAULT 1,
            variables_json TEXT NOT NULL DEFAULT '{}',
            last_run_at TEXT NOT NULL DEFAULT '',
            last_job_id TEXT NOT NULL DEFAULT '',
            last_status TEXT NOT NULL DEFAULT '',
            next_run_at TEXT NOT NULL DEFAULT '',
            updated_at TEXT NOT NULL
        );
        """,
        [
            ("cron_expr", "TEXT NOT NULL DEFAULT '30 2 * * *'"),
            ("enabled", "INTEGER NOT NULL DEFAULT 0"),
            ("skip_if_running", "INTEGER NOT NULL DEFAULT 1"),
            ("variables_json", "TEXT NOT NULL DEFAULT '{}'"),
            ("last_run_at", "TEXT NOT NULL DEFAULT ''"),
            ("last_job_id", "TEXT NOT NULL DEFAULT ''"),
            ("last_status", "TEXT NOT NULL DEFAULT ''"),
            ("next_run_at", "TEXT NOT NULL DEFAULT ''"),
            ("updated_at", "TEXT NOT NULL DEFAULT ''"),
        ],
        scope="workspace",
    )

    # ---------- Layer 2: Private Tables (本机隔离状态、护栏与审计) ----------
    store.register_table_schema(
        "plg_data_migrator_conn_guards",
        """
        CREATE TABLE IF NOT EXISTS plg_data_migrator_conn_guards (
            connection_id TEXT PRIMARY KEY,
            env_tier TEXT NOT NULL DEFAULT 'UNCLASSIFIED',
            write_locked INTEGER NOT NULL DEFAULT 1,
            unlock_until_at TEXT NOT NULL DEFAULT '',
            note TEXT NOT NULL DEFAULT '',
            updated_at TEXT NOT NULL
        );
        """,
        [
            ("env_tier", "TEXT NOT NULL DEFAULT 'UNCLASSIFIED'"),
            ("write_locked", "INTEGER NOT NULL DEFAULT 1"),
            ("unlock_until_at", "TEXT NOT NULL DEFAULT ''"),
            ("note", "TEXT NOT NULL DEFAULT ''"),
            ("updated_at", "TEXT NOT NULL DEFAULT ''"),
        ],
        scope="private",
    )

    store.register_table_schema(
        "plg_data_migrator_jobs",
        """
        CREATE TABLE IF NOT EXISTS plg_data_migrator_jobs (
            job_id TEXT PRIMARY KEY,
            fingerprint TEXT NOT NULL DEFAULT '',
            plan_id TEXT NOT NULL DEFAULT '',
            title TEXT NOT NULL DEFAULT '',
            job_mode TEXT NOT NULL DEFAULT 'db2db',
            src_conn_id TEXT NOT NULL DEFAULT '',
            src_label TEXT NOT NULL DEFAULT '',
            tgt_conn_id TEXT NOT NULL DEFAULT '',
            tgt_label TEXT NOT NULL DEFAULT '',
            write_mode TEXT NOT NULL DEFAULT 'append',
            perf_preset TEXT NOT NULL DEFAULT 'balanced',
            engine_used TEXT NOT NULL DEFAULT 'builtin',
            status TEXT NOT NULL DEFAULT 'running',
            is_resume INTEGER NOT NULL DEFAULT 0,
            total_tables INTEGER NOT NULL DEFAULT 0,
            done_tables INTEGER NOT NULL DEFAULT 0,
            total_shards INTEGER NOT NULL DEFAULT 0,
            done_shards INTEGER NOT NULL DEFAULT 0,
            failed_shards INTEGER NOT NULL DEFAULT 0,
            total_rows INTEGER NOT NULL DEFAULT 0,
            total_bytes INTEGER NOT NULL DEFAULT 0,
            avg_mb_per_sec REAL NOT NULL DEFAULT 0.0,
            elapsed_ms INTEGER NOT NULL DEFAULT 0,
            config_json TEXT NOT NULL DEFAULT '{}',
            summary_json TEXT NOT NULL DEFAULT '{}',
            reconcile_json TEXT NOT NULL DEFAULT '{}',
            error_msg TEXT NOT NULL DEFAULT '',
            started_at TEXT NOT NULL,
            finished_at TEXT NOT NULL DEFAULT ''
        );
        """,
        [
            ("fingerprint", "TEXT NOT NULL DEFAULT ''"),
            ("plan_id", "TEXT NOT NULL DEFAULT ''"),
            ("title", "TEXT NOT NULL DEFAULT ''"),
            ("job_mode", "TEXT NOT NULL DEFAULT 'db2db'"),
            ("src_conn_id", "TEXT NOT NULL DEFAULT ''"),
            ("src_label", "TEXT NOT NULL DEFAULT ''"),
            ("tgt_conn_id", "TEXT NOT NULL DEFAULT ''"),
            ("tgt_label", "TEXT NOT NULL DEFAULT ''"),
            ("write_mode", "TEXT NOT NULL DEFAULT 'append'"),
            ("perf_preset", "TEXT NOT NULL DEFAULT 'balanced'"),
            ("engine_used", "TEXT NOT NULL DEFAULT 'builtin'"),
            ("status", "TEXT NOT NULL DEFAULT 'running'"),
            ("is_resume", "INTEGER NOT NULL DEFAULT 0"),
            ("total_tables", "INTEGER NOT NULL DEFAULT 0"),
            ("done_tables", "INTEGER NOT NULL DEFAULT 0"),
            ("total_shards", "INTEGER NOT NULL DEFAULT 0"),
            ("done_shards", "INTEGER NOT NULL DEFAULT 0"),
            ("failed_shards", "INTEGER NOT NULL DEFAULT 0"),
            ("total_rows", "INTEGER NOT NULL DEFAULT 0"),
            ("total_bytes", "INTEGER NOT NULL DEFAULT 0"),
            ("avg_mb_per_sec", "REAL NOT NULL DEFAULT 0.0"),
            ("elapsed_ms", "INTEGER NOT NULL DEFAULT 0"),
            ("config_json", "TEXT NOT NULL DEFAULT '{}'"),
            ("summary_json", "TEXT NOT NULL DEFAULT '{}'"),
            ("reconcile_json", "TEXT NOT NULL DEFAULT '{}'"),
            ("error_msg", "TEXT NOT NULL DEFAULT ''"),
            ("started_at", "TEXT NOT NULL DEFAULT ''"),
            ("finished_at", "TEXT NOT NULL DEFAULT ''"),
        ],
        scope="private",
    )

    store.register_table_schema(
        "plg_data_migrator_shards",
        """
        CREATE TABLE IF NOT EXISTS plg_data_migrator_shards (
            shard_id TEXT PRIMARY KEY,
            job_id TEXT NOT NULL,
            fingerprint TEXT NOT NULL DEFAULT '',
            table_key TEXT NOT NULL,
            shard_idx INTEGER NOT NULL DEFAULT 0,
            shard_label TEXT NOT NULL DEFAULT '',
            predicate_sql TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL DEFAULT 'pending',
            rows_done INTEGER NOT NULL DEFAULT 0,
            bytes_done INTEGER NOT NULL DEFAULT 0,
            elapsed_ms INTEGER NOT NULL DEFAULT 0,
            error_msg TEXT NOT NULL DEFAULT '',
            updated_at TEXT NOT NULL
        );
        """,
        [
            ("fingerprint", "TEXT NOT NULL DEFAULT ''"),
            ("shard_label", "TEXT NOT NULL DEFAULT ''"),
            ("predicate_sql", "TEXT NOT NULL DEFAULT ''"),
            ("status", "TEXT NOT NULL DEFAULT 'pending'"),
            ("rows_done", "INTEGER NOT NULL DEFAULT 0"),
            ("bytes_done", "INTEGER NOT NULL DEFAULT 0"),
            ("elapsed_ms", "INTEGER NOT NULL DEFAULT 0"),
            ("error_msg", "TEXT NOT NULL DEFAULT ''"),
            ("updated_at", "TEXT NOT NULL DEFAULT ''"),
        ],
        scope="private",
    )

    store.register_table_schema(
        "plg_data_migrator_index_backups",
        """
        CREATE TABLE IF NOT EXISTS plg_data_migrator_index_backups (
            backup_id TEXT PRIMARY KEY,
            connection_id TEXT NOT NULL,
            schema_name TEXT NOT NULL DEFAULT '',
            table_name TEXT NOT NULL,
            job_id TEXT NOT NULL DEFAULT '',
            indexes_json TEXT NOT NULL DEFAULT '[]',
            status TEXT NOT NULL DEFAULT 'pending_restore',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            restored_at TEXT NOT NULL DEFAULT ''
        );
        """,
        [
            ("job_id", "TEXT NOT NULL DEFAULT ''"),
            ("indexes_json", "TEXT NOT NULL DEFAULT '[]'"),
            ("status", "TEXT NOT NULL DEFAULT 'pending_restore'"),
            ("created_at", "TEXT NOT NULL DEFAULT ''"),
            ("updated_at", "TEXT NOT NULL DEFAULT ''"),
            ("restored_at", "TEXT NOT NULL DEFAULT ''"),
        ],
        scope="private",
    )

    store.register_table_schema(
        "plg_data_migrator_audit_receipts",
        """
        CREATE TABLE IF NOT EXISTS plg_data_migrator_audit_receipts (
            receipt_id TEXT PRIMARY KEY,
            job_id TEXT NOT NULL DEFAULT '',
            action_type TEXT NOT NULL,
            env_tier TEXT NOT NULL DEFAULT '',
            engine_used TEXT NOT NULL DEFAULT '',
            source_label TEXT NOT NULL DEFAULT '',
            target_label TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL DEFAULT 'ok',
            elapsed_ms INTEGER NOT NULL DEFAULT 0,
            summary_json TEXT NOT NULL DEFAULT '{}',
            reconcile_json TEXT NOT NULL DEFAULT '{}',
            sha256_digest TEXT NOT NULL,
            created_at TEXT NOT NULL
        );
        """,
        [
            ("job_id", "TEXT NOT NULL DEFAULT ''"),
            ("env_tier", "TEXT NOT NULL DEFAULT ''"),
            ("engine_used", "TEXT NOT NULL DEFAULT ''"),
            ("source_label", "TEXT NOT NULL DEFAULT ''"),
            ("target_label", "TEXT NOT NULL DEFAULT ''"),
            ("status", "TEXT NOT NULL DEFAULT 'ok'"),
            ("elapsed_ms", "INTEGER NOT NULL DEFAULT 0"),
            ("summary_json", "TEXT NOT NULL DEFAULT '{}'"),
            ("reconcile_json", "TEXT NOT NULL DEFAULT '{}'"),
            ("sha256_digest", "TEXT NOT NULL DEFAULT ''"),
            ("created_at", "TEXT NOT NULL DEFAULT ''"),
        ],
        scope="private",
    )

    store.register_table_schema(
        "plg_data_migrator_settings",
        """
        CREATE TABLE IF NOT EXISTS plg_data_migrator_settings (
            setting_key TEXT PRIMARY KEY,
            setting_val TEXT NOT NULL DEFAULT '',
            updated_at TEXT NOT NULL
        );
        """,
        [
            ("setting_val", "TEXT NOT NULL DEFAULT ''"),
            ("updated_at", "TEXT NOT NULL DEFAULT ''"),
        ],
        scope="private",
    )
