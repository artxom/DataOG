"""插件内轻量 Cron 定时调度器（纯标准库解析 + 防并发重入锁 + 下次触发推算） (scheduler.py)."""

from __future__ import annotations

import datetime
import json
import threading
import uuid
from typing import Any, Callable, Dict, List, Optional, Set


def _parse_cron_field(field: str, min_val: int, max_val: int) -> Set[int]:
    txt = str(field or "*").strip()
    out: Set[int] = set()
    for part in txt.split(","):
        p = part.strip()
        if not p:
            continue
        step = 1
        if "/" in p:
            base, step_s = p.split("/", 1)
            step = max(1, int(step_s))
        else:
            base = p
        if base == "*":
            lo, hi = min_val, max_val
        elif "-" in base:
            a, b = base.split("-", 1)
            lo, hi = int(a), int(b)
        else:
            lo = hi = int(base)
        lo = max(min_val, lo)
        hi = min(max_val, hi)
        for v in range(lo, hi + 1, step):
            out.add(v)
    if not out:
        raise ValueError(f"无效 Cron 字段: {field!r}")
    return out


def validate_cron_expr(expr: str) -> Dict[str, Set[int]]:
    parts = str(expr or "").strip().split()
    if len(parts) != 5:
        raise ValueError("Cron 表达式必须为标准 5 段格式：分 时 日 月 周（例如 30 2 * * *）")
    return {
        "minute": _parse_cron_field(parts[0], 0, 59),
        "hour": _parse_cron_field(parts[1], 0, 23),
        "day": _parse_cron_field(parts[2], 1, 31),
        "month": _parse_cron_field(parts[3], 1, 12),
        "weekday": _parse_cron_field(parts[4], 0, 6),  # 0=Sunday..6=Saturday
    }


def cron_matches(expr: str, dt: datetime.datetime) -> bool:
    parsed = validate_cron_expr(expr)
    # Python weekday(): Mon=0..Sun=6 -> Cron: Sun=0..Sat=6
    cron_wd = (dt.weekday() + 1) % 7
    return (
        dt.minute in parsed["minute"]
        and dt.hour in parsed["hour"]
        and dt.day in parsed["day"]
        and dt.month in parsed["month"]
        and cron_wd in parsed["weekday"]
    )


def compute_next_run_str(expr: str, *, after: Optional[datetime.datetime] = None) -> str:
    parsed = validate_cron_expr(expr)
    cur = (after or datetime.datetime.now()).replace(second=0, microsecond=0) + datetime.timedelta(minutes=1)
    # 最多向后扫描 45 天
    limit = cur + datetime.timedelta(days=45)
    while cur <= limit:
        if cur.month not in parsed["month"]:
            # 跳到下个月 1 日 00:00
            nm = cur.month + 1
            ny = cur.year + (1 if nm > 12 else 0)
            cur = cur.replace(year=ny, month=1 if nm > 12 else nm, day=1, hour=0, minute=0)
            continue
        cron_wd = (cur.weekday() + 1) % 7
        if cur.day not in parsed["day"] or cron_wd not in parsed["weekday"]:
            cur = (cur + datetime.timedelta(days=1)).replace(hour=0, minute=0)
            continue
        if cur.hour not in parsed["hour"]:
            cur = (cur + datetime.timedelta(hours=1)).replace(minute=0)
            continue
        if cur.minute in parsed["minute"]:
            return cur.strftime("%Y-%m-%d %H:%M")
        cur += datetime.timedelta(minutes=1)
    return ""


class LocalPlanScheduler:
    """Data.O.G 运行期轻量定时触发器（带方案级防重入锁与分钟级防重复触发）."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._running_plans: Set[str] = set()
        self._last_fired_minute: Dict[str, str] = {}

    def acquire_plan_run(self, plan_id: str, skip_if_running: bool = True) -> bool:
        with self._lock:
            if skip_if_running and plan_id in self._running_plans:
                return False
            self._running_plans.add(plan_id)
            return True

    def release_plan_run(self, plan_id: str) -> None:
        with self._lock:
            self._running_plans.discard(plan_id)

    def tick_due_schedules(
        self,
        store: Any,
        trigger_fn: Callable[[str, Dict[str, Any]], str],
        *,
        now: Optional[datetime.datetime] = None,
    ) -> List[Dict[str, Any]]:
        """检查并触发到期定时方案（支持单元测试注入确定时间点）."""
        dt = now or datetime.datetime.now()
        minute_key = dt.strftime("%Y-%m-%d %H:%M")
        triggered: List[Dict[str, Any]] = []

        with store.module_db(scope="workspace") as conn:
            rows = conn.execute(
                "SELECT * FROM plg_data_migrator_schedules WHERE enabled = 1"
            ).fetchall()

        for r in rows:
            d = dict(r)
            sid = str(d["schedule_id"])
            pid = str(d["plan_id"])
            expr = str(d["cron_expr"] or "")
            skip_if_running = bool(d.get("skip_if_running", 1))
            if not expr:
                continue
            try:
                if not cron_matches(expr, dt):
                    continue
            except Exception:
                continue
            with self._lock:
                if self._last_fired_minute.get(sid) == minute_key:
                    continue
                self._last_fired_minute[sid] = minute_key

            if not self.acquire_plan_run(pid, skip_if_running=skip_if_running):
                triggered.append({"schedule_id": sid, "plan_id": pid, "status": "skipped_running"})
                continue

            try:
                vars_obj = json.loads(d.get("variables_json") or "{}")
            except Exception:
                vars_obj = {}

            try:
                job_id = trigger_fn(pid, vars_obj)
                next_run = compute_next_run_str(expr, after=dt)
                with store.module_db(scope="workspace") as conn:
                    conn.execute(
                        """
                        UPDATE plg_data_migrator_schedules
                        SET last_run_at = ?, last_job_id = ?, last_status = 'triggered', next_run_at = ?, updated_at = ?
                        WHERE schedule_id = ?
                        """,
                        (dt.strftime("%Y-%m-%d %H:%M:%S"), job_id, next_run, dt.strftime("%Y-%m-%d %H:%M:%S"), sid),
                    )
                triggered.append({"schedule_id": sid, "plan_id": pid, "job_id": job_id, "status": "triggered"})
            except Exception as exc:
                self.release_plan_run(pid)
                with store.module_db(scope="workspace") as conn:
                    conn.execute(
                        """
                        UPDATE plg_data_migrator_schedules
                        SET last_run_at = ?, last_status = ?, updated_at = ?
                        WHERE schedule_id = ?
                        """,
                        (dt.strftime("%Y-%m-%d %H:%M:%S"), f"error: {exc}", dt.strftime("%Y-%m-%d %H:%M:%S"), sid),
                    )
                triggered.append({"schedule_id": sid, "plan_id": pid, "status": "error", "error": str(exc)})
        return triggered


LOCAL_SCHEDULER = LocalPlanScheduler()


def upsert_plan_schedule(
    store: Any,
    *,
    plan_id: str,
    cron_expr: str,
    enabled: bool,
    skip_if_running: bool = True,
    variables: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    next_run = compute_next_run_str(cron_expr) if enabled else ""
    now_s = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with store.module_db(scope="workspace") as conn:
        row = conn.execute(
            "SELECT schedule_id FROM plg_data_migrator_schedules WHERE plan_id = ?",
            (plan_id,),
        ).fetchone()
        if row:
            sid = str(row["schedule_id"])
            conn.execute(
                """
                UPDATE plg_data_migrator_schedules
                SET cron_expr = ?, enabled = ?, skip_if_running = ?, variables_json = ?, next_run_at = ?, updated_at = ?
                WHERE schedule_id = ?
                """,
                (
                    cron_expr.strip(),
                    1 if enabled else 0,
                    1 if skip_if_running else 0,
                    json.dumps(variables or {}, ensure_ascii=False),
                    next_run,
                    now_s,
                    sid,
                ),
            )
        else:
            sid = f"SCH-{uuid.uuid4().hex[:8].upper()}"
            conn.execute(
                """
                INSERT INTO plg_data_migrator_schedules (
                    schedule_id, plan_id, cron_expr, enabled, skip_if_running,
                    variables_json, last_run_at, last_job_id, last_status, next_run_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, '', '', '', ?, ?)
                """,
                (
                    sid,
                    plan_id,
                    cron_expr.strip(),
                    1 if enabled else 0,
                    1 if skip_if_running else 0,
                    json.dumps(variables or {}, ensure_ascii=False),
                    next_run,
                    now_s,
                ),
            )
        saved = conn.execute("SELECT * FROM plg_data_migrator_schedules WHERE schedule_id = ?", (sid,)).fetchone()
    d = dict(saved)
    d["enabled"] = bool(d.get("enabled"))
    d["skip_if_running"] = bool(d.get("skip_if_running"))
    d["variables"] = json.loads(d.get("variables_json") or "{}")
    return d
