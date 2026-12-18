"""Data.O.G 分区表与数据分布倾斜统计计算引擎 (partition_metrics.py).

纯计算零 IO 模块，负责：
1. 跨数据库容量字符串（Doris/StarRocks/Inceptor 如 "12.5 MB" / "1.2 GiB"）到字节数的精准解析；
2. 分区间与物理节点/分桶/Tablet 间倾斜指标计算：
   - 峰值均值比 (Max/Avg)、峰值中位比 (Max/Med)、变异系数 (CV)、基尼系数 (Gini)、
     节点倾斜率 ((Max-Min)/Max)、最大偏离度 ((Max-Avg)/Avg)、Top1 与 Top10% 帕累托集中度；
3. 统一的分区健康分级（空分区 / 极小 / 正常 / 偏高 / 热点）与综合倾斜评分 (0-100)；
4. 面向 DBA 的简明单行诊断结论生成（严禁文字墙）。
"""

from __future__ import annotations

import math
import re
from typing import Any, Dict, List, Optional, Sequence, Tuple

_SIZE_UNIT_MULT = {
    "": 1,
    "B": 1,
    "BYTE": 1,
    "BYTES": 1,
    "K": 1024,
    "KB": 1024,
    "KIB": 1024,
    "M": 1024 ** 2,
    "MB": 1024 ** 2,
    "MIB": 1024 ** 2,
    "G": 1024 ** 3,
    "GB": 1024 ** 3,
    "GIB": 1024 ** 3,
    "T": 1024 ** 4,
    "TB": 1024 ** 4,
    "TIB": 1024 ** 4,
    "P": 1024 ** 5,
    "PB": 1024 ** 5,
    "PIB": 1024 ** 5,
}
_SIZE_RE = re.compile(r"^\s*([+-]?\d+(?:\.\d+)?)\s*([A-Za-z]*)\s*$")


def parse_human_size_to_bytes(raw: Any) -> Optional[int]:
    """将数字或人类可读容量字符串（如 '12.5 MB', '1.08 GB', '0.000 '）规范化为非负整数 Bytes."""
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return max(0, raw)
    if isinstance(raw, float):
        if math.isnan(raw) or math.isinf(raw):
            return None
        return max(0, int(round(raw)))
    text = str(raw).strip()
    if not text or text.lower() in ("null", "none", "n/a", "-", "unknown"):
        return None
    text = text.replace(",", "")
    m = _SIZE_RE.match(text)
    if not m:
        return None
    try:
        num = float(m.group(1))
    except ValueError:
        return None
    if math.isnan(num) or math.isinf(num) or num < 0:
        return None
    unit = (m.group(2) or "").upper()
    mult = _SIZE_UNIT_MULT.get(unit)
    if mult is None:
        return None
    return max(0, int(round(num * mult)))


def safe_nonneg_int(raw: Any) -> Optional[int]:
    """将数据库返回的标量安全解析为非负整数；无效或缺失返回 None."""
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return max(0, raw)
    if isinstance(raw, float):
        if math.isnan(raw) or math.isinf(raw):
            return None
        return max(0, int(round(raw)))
    s = str(raw).strip().replace(",", "")
    if not s or s.lower() in ("null", "none", "n/a", "-"):
        return None
    try:
        val = float(s)
    except ValueError:
        return None
    if math.isnan(val) or math.isinf(val) or val < 0:
        return None
    return max(0, int(round(val)))


def format_bytes_human(num_bytes: Optional[int]) -> str:
    """将字节数格式化为简洁可读容量字符串."""
    if num_bytes is None:
        return "-"
    b = max(0, int(num_bytes))
    if b < 1024:
        return f"{b} B"
    for unit in ("KB", "MB", "GB", "TB", "PB"):
        b_f = b / 1024.0
        if b_f < 1024.0 or unit == "PB":
            return f"{b_f:.2f} {unit}" if b_f < 100 else f"{b_f:.1f} {unit}"
        b = b_f  # type: ignore[assignment]
    return f"{num_bytes} B"


def _percentile(sorted_vals: Sequence[float], q: float) -> float:
    """线性插值百分位数 (0 <= q <= 1)."""
    n = len(sorted_vals)
    if n == 0:
        return 0.0
    if n == 1:
        return float(sorted_vals[0])
    pos = max(0.0, min(1.0, q)) * (n - 1)
    lo = int(math.floor(pos))
    hi = int(math.ceil(pos))
    if lo == hi:
        return float(sorted_vals[lo])
    frac = pos - lo
    return float(sorted_vals[lo]) * (1.0 - frac) + float(sorted_vals[hi]) * frac


def _compute_gini(sorted_vals: Sequence[float]) -> float:
    """计算标准基尼系数 [0, 1]（0=完全均匀，趋近 1=高度集中倾斜）."""
    n = len(sorted_vals)
    if n <= 1:
        return 0.0
    total = float(sum(sorted_vals))
    if total <= 0.0:
        return 0.0
    weighted_sum = 0.0
    for idx, val in enumerate(sorted_vals, start=1):
        weighted_sum += (2 * idx - n - 1) * float(val)
    gini = weighted_sum / (n * total)
    return max(0.0, min(1.0, gini))


def _build_lorenz_points(sorted_vals: Sequence[float], max_points: int = 24) -> List[Dict[str, float]]:
    """生成用于集中度可视化的洛伦兹曲线采样点 (x: 累积分区占比%, y: 累积数据占比%)."""
    n = len(sorted_vals)
    total = float(sum(sorted_vals))
    if n == 0 or total <= 0.0:
        return [{"x": 0.0, "y": 0.0}, {"x": 100.0, "y": 100.0}]
    cum_vals: List[float] = []
    acc = 0.0
    for v in sorted_vals:
        acc += float(v)
        cum_vals.append(acc)
    points: List[Dict[str, float]] = [{"x": 0.0, "y": 0.0}]
    if n <= max_points:
        indices = list(range(1, n + 1))
    else:
        step = n / float(max_points)
        indices = sorted({min(n, max(1, int(round(i * step)))) for i in range(1, max_points + 1)})
        if indices[-1] != n:
            indices.append(n)
    for k in indices:
        points.append(
            {
                "x": round((k / float(n)) * 100.0, 2),
                "y": round((cum_vals[k - 1] / total) * 100.0, 2),
            }
        )
    return points


def _classify_health(
    *,
    count: int,
    total: float,
    gini: float,
    max_avg_ratio: float,
    cv: float,
    node_skew_pct: float,
    max_deviation_pct: float,
    stats_reliable: bool,
    is_mpp_node: bool,
) -> Tuple[str, str, int]:
    """根据多维指标判定倾斜健康等级与 0-100 倾斜指数（越大越倾斜）."""
    if count == 0:
        return "unavailable", "无分区数据", 0
    if not stats_reliable or total <= 0.0:
        return "unavailable", "待实测", 0
    if count == 1:
        return "single", "单对象", 0

    if is_mpp_node:
        # MPP 物理节点/分桶（如 DWS DN / Doris BE）对倾斜敏感度远高于时间分区
        # DWS 行业标准：<5% 均衡，5%~15% 轻度，15%~30% 中度，>30% 严重
        eff = max(node_skew_pct, max_deviation_pct)
        score = int(round(max(0.0, min(100.0, eff * 1.8))))
        if eff >= 30.0 or max_avg_ratio >= 1.5:
            return "severe", "严重倾斜", max(score, 75)
        if eff >= 15.0 or max_avg_ratio >= 1.25:
            return "moderate", "中度倾斜", max(min(score, 74), 48)
        if eff >= 5.0 or max_avg_ratio >= 1.08:
            return "mild", "轻度倾斜", max(min(score, 47), 22)
        return "healthy", "分布均衡", min(score, 21)

    # 分区间倾斜综合评分（融合 Gini、Max/Avg 与 CV，避免单一指标误判）
    gini_comp = min(1.0, gini / 0.72)
    ratio_comp = min(1.0, max(0.0, (max_avg_ratio - 1.0) / 4.5))
    cv_comp = min(1.0, cv / 1.4)
    raw_score = int(round(max(0.0, min(100.0, (0.45 * gini_comp + 0.35 * ratio_comp + 0.20 * cv_comp) * 100.0))))

    if gini >= 0.62 or max_avg_ratio >= 5.0 or raw_score >= 72:
        return "severe", "严重倾斜", max(raw_score, 72)
    if gini >= 0.40 or max_avg_ratio >= 2.8 or raw_score >= 46:
        return "moderate", "中度倾斜", max(min(raw_score, 71), 46)
    if gini >= 0.20 or max_avg_ratio >= 1.65 or raw_score >= 22:
        return "mild", "轻度倾斜", max(min(raw_score, 45), 22)
    return "healthy", "分布均衡", min(raw_score, 21)


def compute_distribution_skew(
    items: Sequence[Dict[str, Any]],
    *,
    value_key: str = "row_count",
    name_key: str = "partition_name",
    stats_reliable: bool = True,
    is_mpp_node: bool = False,
) -> Tuple[Dict[str, Any], List[Dict[str, Any]]]:
    """计算分区或物理节点序列的分布与倾斜统计，同时返回带占比与状态标签的增强副本列表."""
    enriched: List[Dict[str, Any]] = [dict(it) for it in items]
    n = len(enriched)
    if n == 0:
        return (
            {
                "metric_key": value_key,
                "count": 0,
                "active_count": 0,
                "empty_count": 0,
                "empty_pct": 0.0,
                "total": 0,
                "mean": 0.0,
                "active_mean": 0.0,
                "median": 0.0,
                "active_median": 0.0,
                "min": 0,
                "active_min": 0,
                "max": 0,
                "p90": 0.0,
                "p95": 0.0,
                "stddev": 0.0,
                "max_avg_ratio": 0.0,
                "max_median_ratio": 0.0,
                "cv": 0.0,
                "gini": 0.0,
                "node_skew_pct": 0.0,
                "max_deviation_pct": 0.0,
                "top1_name": "",
                "top1_value": 0,
                "top1_share_pct": 0.0,
                "top3_share_pct": 0.0,
                "top10_pct_share": 0.0,
                "skew_score": 0,
                "health_level": "unavailable",
                "health_label": "无数据",
                "stats_reliable": bool(stats_reliable),
                "bucket_summary": {
                    "hotspot": 0,
                    "elevated": 0,
                    "normal": 0,
                    "tiny": 0,
                    "empty": 0,
                },
                "lorenz_points": [{"x": 0.0, "y": 0.0}, {"x": 100.0, "y": 100.0}],
            },
            enriched,
        )

    vals: List[float] = []
    for item in enriched:
        v = safe_nonneg_int(item.get(value_key))
        vals.append(float(v if v is not None else 0))

    total = float(sum(vals))
    sorted_vals = sorted(vals)
    active_vals = [v for v in sorted_vals if v > 0.0]
    active_count = len(active_vals)
    empty_count = n - active_count
    empty_pct = round((empty_count / float(n)) * 100.0, 2) if n else 0.0

    mean = total / float(n)
    active_mean = (total / float(active_count)) if active_count > 0 else 0.0
    median = _percentile(sorted_vals, 0.5)
    active_median = _percentile(active_vals, 0.5) if active_vals else 0.0
    min_val = sorted_vals[0]
    active_min = active_vals[0] if active_vals else 0.0
    max_val = sorted_vals[-1]
    p90 = _percentile(sorted_vals, 0.90)
    p95 = _percentile(sorted_vals, 0.95)

    variance = sum((v - mean) ** 2 for v in vals) / float(n) if n else 0.0
    stddev = math.sqrt(max(0.0, variance))
    cv = (stddev / mean) if mean > 0.0 else 0.0
    gini = _compute_gini(sorted_vals)

    max_avg_ratio = (max_val / mean) if mean > 0.0 else 0.0
    max_median_ratio = (max_val / active_median) if active_median > 0.0 else 0.0
    node_skew_pct = ((max_val - min_val) / max_val * 100.0) if max_val > 0.0 else 0.0
    max_deviation_pct = ((max_val - mean) / mean * 100.0) if mean > 0.0 else 0.0

    desc_pairs = sorted(
        ((vals[i], str(enriched[i].get(name_key) or f"#{i + 1}")) for i in range(n)),
        key=lambda x: x[0],
        reverse=True,
    )
    top1_value, top1_name = desc_pairs[0]
    top1_share_pct = (top1_value / total * 100.0) if total > 0.0 else 0.0
    top3_sum = sum(p[0] for p in desc_pairs[:3])
    top3_share_pct = (top3_sum / total * 100.0) if total > 0.0 else 0.0
    top10_k = max(1, int(math.ceil(n * 0.10)))
    top10_sum = sum(p[0] for p in desc_pairs[:top10_k])
    top10_pct_share = (top10_sum / total * 100.0) if total > 0.0 else 0.0

    health_level, health_label, skew_score = _classify_health(
        count=n,
        total=total,
        gini=gini,
        max_avg_ratio=max_avg_ratio,
        cv=cv,
        node_skew_pct=node_skew_pct,
        max_deviation_pct=max_deviation_pct,
        stats_reliable=stats_reliable,
        is_mpp_node=is_mpp_node,
    )

    bucket_summary = {"hotspot": 0, "elevated": 0, "normal": 0, "tiny": 0, "empty": 0}
    ref_mean = active_mean if (active_mean > 0.0 and not is_mpp_node) else mean

    for idx, item in enumerate(enriched):
        v = vals[idx]
        share = round((v / total) * 100.0, 2) if total > 0.0 else 0.0
        ratio_avg = round(v / mean, 2) if mean > 0.0 else 0.0
        dev_pct = round(((v - mean) / mean) * 100.0, 1) if mean > 0.0 else 0.0

        if not stats_reliable or total <= 0.0:
            tag, label = ("unknown", "待实测") if not stats_reliable else ("empty", "空")
            if tag == "empty":
                bucket_summary["empty"] += 1
        elif v <= 0.0:
            tag, label = "empty", "空分区" if not is_mpp_node else "空节点"
            bucket_summary["empty"] += 1
        elif is_mpp_node:
            if dev_pct >= 25.0:
                tag, label = "hotspot", "热点"
                bucket_summary["hotspot"] += 1
            elif dev_pct >= 10.0:
                tag, label = "elevated", "偏高"
                bucket_summary["elevated"] += 1
            elif dev_pct <= -25.0:
                tag, label = "tiny", "偏低"
                bucket_summary["tiny"] += 1
            else:
                tag, label = "normal", "均衡"
                bucket_summary["normal"] += 1
        else:
            if n >= 3 and (
                (ref_mean > 0.0 and v >= 3.0 * ref_mean)
                or (n >= 4 and share >= 35.0)
            ):
                tag, label = "hotspot", "热点"
                bucket_summary["hotspot"] += 1
            elif n >= 3 and ref_mean > 0.0 and v >= 1.8 * ref_mean:
                tag, label = "elevated", "偏高"
                bucket_summary["elevated"] += 1
            elif n >= 3 and ref_mean >= 100.0 and v <= 0.1 * ref_mean:
                tag, label = "tiny", "极小"
                bucket_summary["tiny"] += 1
            else:
                tag, label = "normal", "正常"
                bucket_summary["normal"] += 1

        item["share_pct"] = share
        item["ratio_to_avg"] = ratio_avg
        item["deviation_pct"] = dev_pct
        item["status_tag"] = tag
        item["status_label"] = label

    metrics = {
        "metric_key": value_key,
        "count": n,
        "active_count": active_count,
        "empty_count": empty_count,
        "empty_pct": empty_pct,
        "total": int(round(total)),
        "mean": round(mean, 2),
        "active_mean": round(active_mean, 2),
        "median": round(median, 2),
        "active_median": round(active_median, 2),
        "min": int(round(min_val)),
        "active_min": int(round(active_min)),
        "max": int(round(max_val)),
        "p90": round(p90, 2),
        "p95": round(p95, 2),
        "stddev": round(stddev, 2),
        "max_avg_ratio": round(max_avg_ratio, 2),
        "max_median_ratio": round(max_median_ratio, 2),
        "cv": round(cv, 3),
        "gini": round(gini, 3),
        "node_skew_pct": round(node_skew_pct, 1),
        "max_deviation_pct": round(max_deviation_pct, 1),
        "top1_name": top1_name,
        "top1_value": int(round(top1_value)),
        "top1_share_pct": round(top1_share_pct, 2),
        "top3_share_pct": round(top3_share_pct, 2),
        "top10_pct_share": round(top10_pct_share, 2),
        "skew_score": skew_score,
        "health_level": health_level,
        "health_label": health_label,
        "stats_reliable": bool(stats_reliable),
        "bucket_summary": bucket_summary,
        "lorenz_points": _build_lorenz_points(sorted_vals),
    }
    return metrics, enriched


def build_partition_insights(
    *,
    is_partitioned: bool,
    engine_label: str,
    stats_source: str,
    partition_metrics: Dict[str, Any],
    node_metrics: Optional[Dict[str, Any]],
    truncated_partitions: bool = False,
) -> List[Dict[str, Any]]:
    """生成至多 4 条简洁、高信噪比的工程诊断胶囊（拒绝冗长文字墙）."""
    insights: List[Dict[str, Any]] = []

    if is_partitioned and (not partition_metrics.get("stats_reliable") or partition_metrics.get("total", 0) == 0):
        if stats_source != "exact":
            insights.append(
                {
                    "severity": "warn",
                    "text": "系统目录统计行数为 0 或未采集，建议实测精确行数",
                    "action": "run_exact",
                    "action_label": "精确统计",
                }
            )
    elif is_partitioned and partition_metrics.get("count", 0) >= 2:
        lvl = partition_metrics.get("health_level", "")
        top1 = partition_metrics.get("top1_name", "")
        top1_pct = partition_metrics.get("top1_share_pct", 0.0)
        ratio = partition_metrics.get("max_avg_ratio", 0.0)
        if lvl in ("severe", "moderate") and top1:
            insights.append(
                {
                    "severity": "danger" if lvl == "severe" else "warn",
                    "text": f"热点分区 {top1} 占总量 {top1_pct:.1f}%（均值 {ratio:.1f}×）",
                }
            )
        empty_cnt = int(partition_metrics.get("empty_count") or 0)
        empty_pct = float(partition_metrics.get("empty_pct") or 0.0)
        if empty_cnt >= 3 and empty_pct >= 20.0:
            insights.append(
                {
                    "severity": "info",
                    "text": f"存在 {empty_cnt} 个空分区（占 {empty_pct:.1f}%），可评估归档或清理",
                }
            )

    if node_metrics and node_metrics.get("count", 0) >= 2 and node_metrics.get("total", 0) > 0:
        nlvl = node_metrics.get("health_level", "")
        ntop = node_metrics.get("top1_name", "")
        ndev = float(node_metrics.get("max_deviation_pct") or 0.0)
        if nlvl in ("severe", "moderate") and ntop:
            insights.append(
                {
                    "severity": "danger" if nlvl == "severe" else "warn",
                    "text": f"热点节点 {ntop} 负载偏高 (+{ndev:.1f}%)，建议复核分布键",
                }
            )

    if truncated_partitions:
        insights.append(
            {
                "severity": "info",
                "text": f"{engine_label} 分区数超过展示上限，已按安全上限截断展示",
            }
        )

    return insights[:4]
