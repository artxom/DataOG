/**
 * Data.O.G 分区表与数据倾斜纯 SVG 可视化组件库 (partition_charts.js)
 *
 * 严格遵循安全与 Apple HIG 规范：
 * - 100% 原生 DOM / createElementNS("http://www.w3.org/2000/svg")，零 innerHTML / 零第三方 CDN；
 * - 全部配色走 --os-* / --status-* CSS 变量，原生无缝适配浅色/深色主题；
 * - 全部数值采用 tabular-nums 对齐，支持悬浮玻璃卡片提示与点击联动。
 */

import { clearEl, el } from "../../core/dom.js";

const SVG_NS = "http://www.w3.org/2000/svg";

function svgEl(tag, attrs = {}, ...children) {
  const node = document.createElementNS(SVG_NS, tag);
  for (const [k, v] of Object.entries(attrs || {})) {
    if (v === undefined || v === null || v === false) continue;
    if (k === "text") {
      node.textContent = String(v);
    } else if (k.startsWith("on") && typeof v === "function") {
      node.addEventListener(k.slice(2).toLowerCase(), v);
    } else {
      node.setAttribute(k, String(v));
    }
  }
  for (const ch of children) {
    if (ch === undefined || ch === null || ch === false) continue;
    if (Array.isArray(ch)) {
      ch.forEach((c) => c && node.appendChild(c));
    } else if (ch instanceof Node) {
      node.appendChild(ch);
    }
  }
  return node;
}

/**
 * 将整数行数格式化为紧凑中文/千分位格式
 */
export function formatCompactNumber(val) {
  if (val === null || val === undefined || Number.isNaN(Number(val))) return "-";
  const n = Number(val);
  const abs = Math.abs(n);
  if (abs >= 1e8) return `${(n / 1e8).toFixed(2)} 亿`;
  if (abs >= 1e4) return `${(n / 1e4).toFixed(abs >= 1e6 ? 1 : 2)} 万`;
  return Math.round(n).toLocaleString("zh-CN");
}

export function formatExactNumber(val) {
  if (val === null || val === undefined || Number.isNaN(Number(val))) return "-";
  return Math.round(Number(val)).toLocaleString("zh-CN");
}

export function formatStorageBytes(bytes) {
  if (bytes === null || bytes === undefined || Number.isNaN(Number(bytes))) return "-";
  const n = Math.max(0, Number(bytes));
  if (n === 0) return "0 B";
  if (n < 1024) return `${Math.round(n)} B`;
  const units = ["KB", "MB", "GB", "TB", "PB"];
  let val = n;
  for (const u of units) {
    val /= 1024;
    if (val < 1024 || u === "PB") {
      return `${val >= 100 ? val.toFixed(1) : val.toFixed(2)} ${u}`;
    }
  }
  return `${Math.round(n)} B`;
}

export function healthToneClass(level) {
  if (level === "healthy") return "is-ok";
  if (level === "mild") return "is-info";
  if (level === "moderate") return "is-warn";
  if (level === "severe") return "is-danger";
  return "is-muted";
}

export function statusColorVar(tag) {
  if (tag === "hotspot") return "var(--status-danger)";
  if (tag === "elevated") return "var(--status-warn)";
  if (tag === "empty") return "var(--os-border-strong)";
  if (tag === "tiny") return "color-mix(in srgb, var(--os-accent) 42%, var(--os-muted))";
  if (tag === "unknown") return "var(--os-muted)";
  return "var(--os-accent)";
}

export function healthColorVar(level) {
  if (level === "healthy") return "var(--status-success)";
  if (level === "mild") return "var(--os-accent)";
  if (level === "moderate") return "var(--status-warn)";
  if (level === "severe") return "var(--status-danger)";
  return "var(--os-muted)";
}

function shortLabel(text, maxLen = 14) {
  const s = String(text || "").trim();
  if (s.length <= maxLen) return s;
  return `${s.slice(0, maxLen - 1)}…`;
}

/**
 * 1. 分区数据分布柱状图（交互式纯 SVG + 均值/中位参考线 + 玻璃悬浮提示 + 点击联动）
 */
export function renderPartitionBarChart({
  partitions = [],
  skew = null,
  metricKey = "row_count", // "row_count" | "size_bytes"
  sortBy = "ordinal", // "ordinal" | "desc"
  maxBars = 36,
  selectedKey = "",
  onSelect = null,
} = {}) {
  const leaf = (partitions || []).filter((p) => !p.is_intermediate);
  if (!leaf.length) {
    return el(
      "div",
      { className: "part-chart-empty" },
      el("span", { className: "part-chart-empty-title", text: "暂无分区分布数据" })
    );
  }

  const getVal = (p) => {
    const raw = metricKey === "size_bytes" ? p.size_bytes : p.row_count;
    return Math.max(0, Number(raw || 0));
  };
  const fmtVal = (v) => (metricKey === "size_bytes" ? formatStorageBytes(v) : formatCompactNumber(v));

  let ordered = [...leaf];
  if (sortBy === "desc") {
    ordered.sort((a, b) => getVal(b) - getVal(a));
  } else {
    ordered.sort((a, b) => Number(a.ordinal || 0) - Number(b.ordinal || 0));
  }

  const capped = maxBars > 0 && ordered.length > maxBars;
  const visible = capped ? ordered.slice(0, maxBars) : ordered;

  const vals = visible.map(getVal);
  const meanVal = Number(skew?.mean || 0);
  const medVal = Number(skew?.active_median || skew?.median || 0);
  const maxVal = Math.max(1, ...vals, meanVal, medVal);

  const count = visible.length;
  const shouldScroll = count > 24;
  const padL = 60;
  const padR = 46;
  const padT = 20;
  const padB = count > 10 ? 60 : 40;
  const plotW = shouldScroll ? count * 22 : Math.max(460, count * 36);
  const svgW = padL + plotW + padR;
  const plotH = 224;
  const svgH = padT + plotH + padB;

  const yOf = (v) => padT + plotH - (Math.max(0, v) / maxVal) * plotH;

  const svg = svgEl("svg", {
    class: `part-bar-svg ${shouldScroll ? "is-scroll" : "is-fit"}`,
    viewBox: `0 0 ${svgW} ${svgH}`,
    width: shouldScroll ? String(svgW) : null,
    height: shouldScroll ? String(svgH) : null,
    role: "img",
    "aria-label": "分区数据分布柱状图",
  });

  // 水平网格线（4 档）
  const gridTicks = 4;
  for (let i = 0; i <= gridTicks; i += 1) {
    const ratio = i / gridTicks;
    const tickVal = maxVal * ratio;
    const y = yOf(tickVal);
    svg.appendChild(
      svgEl("line", {
        x1: padL,
        y1: y.toFixed(1),
        x2: padL + plotW,
        y2: y.toFixed(1),
        class: i === 0 ? "part-axis-base" : "part-grid-line",
      })
    );
    svg.appendChild(
      svgEl("text", {
        x: padL - 8,
        y: (y + 3.5).toFixed(1),
        "text-anchor": "end",
        class: "part-axis-label",
        text: i === 0 ? "0" : fmtVal(tickVal),
      })
    );
  }

  // 悬浮提示容器
  const tooltip = el("div", { className: "part-tooltip", hidden: true });
  const wrap = el("div", { className: "part-chart-stage" });
  const scrollHost = el("div", { className: "part-chart-scroll" });

  const showTooltip = (ev, item) => {
    const name = item.subpartition_name
      ? `${item.partition_name} / ${item.subpartition_name}`
      : item.partition_name;
    const v = getVal(item);
    clearEl(
      tooltip,
      el("div", { className: "part-tip-title mono", text: name }),
      item.boundary && item.boundary !== "-"
        ? el("div", { className: "part-tip-bound mono", text: shortLabel(item.boundary, 52) })
        : null,
      el(
        "div",
        { className: "part-tip-grid" },
        el("span", { className: "part-tip-k", text: "行数" }),
        el("span", { className: "part-tip-v tnum", text: formatExactNumber(item.row_count) }),
        item.size_bytes !== null && item.size_bytes !== undefined
          ? [
              el("span", { className: "part-tip-k", text: "容量" }),
              el("span", { className: "part-tip-v tnum", text: formatStorageBytes(item.size_bytes) }),
            ]
          : null,
        el("span", { className: "part-tip-k", text: "占比" }),
        el("span", { className: "part-tip-v tnum", text: `${Number(item.share_pct || 0).toFixed(2)}%` }),
        Number(item.ratio_to_avg || 0) > 0
          ? [
              el("span", { className: "part-tip-k", text: "均值倍" }),
              el("span", { className: "part-tip-v tnum", text: `${Number(item.ratio_to_avg).toFixed(2)}×` }),
            ]
          : null
      )
    );
    tooltip.hidden = false;
    const rect = wrap.getBoundingClientRect();
    const relX = ev.clientX - rect.left;
    const relY = ev.clientY - rect.top;
    const tipW = 216;
    const left = Math.max(8, Math.min(rect.width - tipW - 8, relX + 14));
    const top = Math.max(8, relY - 84);
    tooltip.style.left = `${left}px`;
    tooltip.style.top = `${top}px`;
    if (v < 0) tooltip.hidden = true;
  };

  const hideTooltip = () => {
    tooltip.hidden = true;
  };

  // 绘制柱体
  const slotW = plotW / count;
  const barW = Math.max(6, Math.min(34, slotW * 0.62));
  const labelStride = count <= 14 ? 1 : count <= 28 ? 2 : Math.ceil(count / 14);

  visible.forEach((item, idx) => {
    const v = getVal(item);
    const cx = padL + idx * slotW + slotW / 2;
    const bx = cx - barW / 2;
    const rawH = (v / maxVal) * plotH;
    const barH = v > 0 ? Math.max(3, rawH) : 3;
    const by = padT + plotH - barH;
    const itemKey = item.subpartition_name
      ? `${item.partition_name}::${item.subpartition_name}`
      : String(item.partition_name || item.ordinal);
    const isSelected = selectedKey && selectedKey === itemKey;
    const isEmpty = v <= 0;
    const fill = statusColorVar(item.status_tag || "normal");

    const grp = svgEl("g", {
      class: `part-bar-group ${isSelected ? "is-selected" : ""}`.trim(),
      tabindex: "0",
      role: "button",
      "aria-label": `${item.partition_name}: ${fmtVal(v)}`,
      onMouseenter: (e) => showTooltip(e, item),
      onMousemove: (e) => showTooltip(e, item),
      onMouseleave: hideTooltip,
      onClick: () => onSelect?.(item, itemKey),
      onKeydown: (e) => {
        if (e.key === "Enter" || e.key === " ") {
          e.preventDefault();
          onSelect?.(item, itemKey);
        }
      },
    });

    // 隐形宽命中区（提升细柱点击与悬浮体验）
    grp.appendChild(
      svgEl("rect", {
        x: (padL + idx * slotW).toFixed(1),
        y: padT,
        width: slotW.toFixed(1),
        height: plotH,
        fill: "transparent",
      })
    );

    if (isSelected) {
      grp.appendChild(
        svgEl("rect", {
          x: (bx - 3).toFixed(1),
          y: padT,
          width: (barW + 6).toFixed(1),
          height: plotH,
          rx: "6",
          class: "part-bar-sel-bg",
        })
      );
    }

    grp.appendChild(
      svgEl("rect", {
        x: bx.toFixed(1),
        y: by.toFixed(1),
        width: barW.toFixed(1),
        height: barH.toFixed(1),
        rx: barW >= 12 ? "4" : "2.5",
        fill: isEmpty ? "transparent" : fill,
        stroke: isEmpty ? "var(--os-border-strong)" : isSelected ? "var(--os-text)" : "none",
        "stroke-width": isEmpty ? "1.2" : isSelected ? "1.5" : "0",
        "stroke-dasharray": isEmpty ? "2 2" : null,
        class: "part-bar-rect",
      })
    );

    if (idx % labelStride === 0 || idx === count - 1 || isSelected) {
      const dispName = item.subpartition_name || item.partition_name || `#${idx + 1}`;
      const lblY = padT + plotH + (count > 12 ? 14 : 18);
      const lbl = svgEl("text", {
        x: cx.toFixed(1),
        y: lblY.toFixed(1),
        "text-anchor": count > 12 ? "end" : "middle",
        transform: count > 12 ? `rotate(-32 ${cx.toFixed(1)} ${lblY.toFixed(1)})` : null,
        class: `part-axis-label ${isSelected ? "is-selected" : ""}`.trim(),
        text: shortLabel(dispName, count > 12 ? 13 : 11),
      });
      grp.appendChild(lbl);
    }

    svg.appendChild(grp);
  });

  // 均值与中位参考线（智能错位标签防重叠）
  const showMean = Boolean(meanVal > 0 && skew?.stats_reliable);
  const showMed = Boolean(
    medVal > 0 &&
      skew?.stats_reliable &&
      (!showMean || Math.abs(medVal - meanVal) / maxVal >= 0.015)
  );
  const my = showMean ? yOf(meanVal) : 0;
  const medy = showMed ? yOf(medVal) : 0;
  const labelsClose = showMean && showMed && Math.abs(medy - my) < 13;

  if (showMean) {
    const meanLblY = labelsClose ? (my <= medy ? my - 2 : my + 9) : my + 3.5;
    svg.appendChild(
      svgEl("line", {
        x1: padL,
        y1: my.toFixed(1),
        x2: padL + plotW,
        y2: my.toFixed(1),
        class: "part-ref-mean",
      })
    );
    svg.appendChild(
      svgEl("text", {
        x: padL + plotW + 6,
        y: meanLblY.toFixed(1),
        class: "part-ref-label part-ref-label-mean",
        text: "均值",
      })
    );
  }

  if (showMed) {
    const medLblY = labelsClose ? (medy > my ? medy + 9 : medy - 2) : medy + 3.5;
    svg.appendChild(
      svgEl("line", {
        x1: padL,
        y1: medy.toFixed(1),
        x2: padL + plotW,
        y2: medy.toFixed(1),
        class: "part-ref-med",
      })
    );
    svg.appendChild(
      svgEl("text", {
        x: padL + plotW + 6,
        y: medLblY.toFixed(1),
        class: "part-ref-label part-ref-label-med",
        text: "中位",
      })
    );
  }

  scrollHost.appendChild(svg);
  wrap.appendChild(scrollHost);
  wrap.appendChild(tooltip);

  if (capped) {
    wrap.appendChild(
      el("div", {
        className: "part-chart-footnote",
        text: `已展示前 ${maxBars} / ${ordered.length} 个分区，完整列表请切换至「分区明细」`,
      })
    );
  }
  return wrap;
}

/**
 * 2. Apple Health / Activity 风格倾斜健康弧形仪表盘 + 堆叠构成条 + 6 格核心统计
 */
export function renderSkewGaugePanel({ skew = null, isMpp = false } = {}) {
  const s = skew || {};
  const score = Math.max(0, Math.min(100, Number(s.skew_score || 0)));
  const level = s.health_level || "unavailable";
  const label = s.health_label || "待实测";
  const strokeColor = healthColorVar(level);

  // 220° 开口圆弧几何计算
  const cx = 96;
  const cy = 88;
  const r = 64;
  const startDeg = 160;
  const sweepDeg = 220;
  const toRad = (d) => (d * Math.PI) / 180;
  const arcPath = (degStart, degEnd) => {
    const x1 = cx + r * Math.cos(toRad(degStart));
    const y1 = cy + r * Math.sin(toRad(degStart));
    const x2 = cx + r * Math.cos(toRad(degEnd));
    const y2 = cy + r * Math.sin(toRad(degEnd));
    const largeArc = degEnd - degStart > 180 ? 1 : 0;
    return `M ${x1.toFixed(2)} ${y1.toFixed(2)} A ${r} ${r} 0 ${largeArc} 1 ${x2.toFixed(2)} ${y2.toFixed(2)}`;
  };

  const trackD = arcPath(startDeg, startDeg + sweepDeg);
  const activeSweep = level === "unavailable" || level === "single" ? 0 : Math.max(6, (score / 100) * sweepDeg);
  const gaugeSvg = svgEl(
    "svg",
    {
      class: "part-gauge-svg",
      viewBox: "0 0 192 132",
      width: "192",
      height: "132",
      role: "img",
      "aria-label": `倾斜评级: ${label}`,
    },
    svgEl("path", {
      d: trackD,
      fill: "none",
      stroke: "var(--os-seg-track)",
      "stroke-width": "11",
      "stroke-linecap": "round",
    }),
    activeSweep > 0
      ? svgEl("path", {
          d: arcPath(startDeg, startDeg + activeSweep),
          fill: "none",
          stroke: strokeColor,
          "stroke-width": "11",
          "stroke-linecap": "round",
        })
      : null,
    svgEl("text", {
      x: String(cx),
      y: "82",
      "text-anchor": "middle",
      class: "part-gauge-label",
      fill: strokeColor,
      text: label,
    }),
    svgEl("text", {
      x: String(cx),
      y: "105",
      "text-anchor": "middle",
      class: "part-gauge-sub",
      text: level === "unavailable" || level === "single" ? "无倾斜对比" : `倾斜指数 ${score}`,
    })
  );

  // Apple Storage 风格构成条
  const bs = s.bucket_summary || {};
  const totalCnt = Math.max(1, Number(s.count || 0));
  const segDefs = [
    { key: "hotspot", label: "热点", color: "var(--status-danger)", count: Number(bs.hotspot || 0) },
    { key: "elevated", label: "偏高", color: "var(--status-warn)", count: Number(bs.elevated || 0) },
    { key: "normal", label: isMpp ? "均衡" : "正常", color: "var(--os-accent)", count: Number(bs.normal || 0) },
    { key: "tiny", label: isMpp ? "偏低" : "极小", color: "color-mix(in srgb, var(--os-accent) 42%, var(--os-muted))", count: Number(bs.tiny || 0) },
    { key: "empty", label: "空", color: "var(--os-border-strong)", count: Number(bs.empty || 0) },
  ];
  const stackBar = el(
    "div",
    { className: "part-stack-bar", role: "presentation" },
    ...segDefs
      .filter((d) => d.count > 0)
      .map((d) =>
        el("span", {
          className: "part-stack-seg",
          style: {
            width: `${Math.max(3, (d.count / totalCnt) * 100)}%`,
            background: d.color,
          },
          title: `${d.label}: ${d.count}`,
        })
      )
  );
  const stackLegend = el(
    "div",
    { className: "part-stack-legend" },
    ...segDefs
      .filter((d) => d.count > 0)
      .map((d) =>
        el(
          "span",
          { className: "part-legend-item" },
          el("span", { className: "part-legend-dot", style: { background: d.color } }),
          el("span", { text: `${d.label} ${d.count}` })
        )
      )
  );

  const statItems = isMpp
    ? [
        { k: "节点倾斜率", v: s.stats_reliable ? `${Number(s.node_skew_pct || 0).toFixed(1)}%` : "-" },
        { k: "最大正偏离", v: s.stats_reliable ? `+${Number(s.max_deviation_pct || 0).toFixed(1)}%` : "-" },
        { k: "峰值 / 均值", v: s.max_avg_ratio ? `${Number(s.max_avg_ratio).toFixed(2)}×` : "-" },
        { k: "基尼系数", v: s.stats_reliable ? Number(s.gini || 0).toFixed(3) : "-" },
      ]
    : [
        { k: "峰值 / 均值", v: s.max_avg_ratio ? `${Number(s.max_avg_ratio).toFixed(2)}×` : "-" },
        { k: "峰值 / 中位", v: s.max_median_ratio ? `${Number(s.max_median_ratio).toFixed(2)}×` : "-" },
        { k: "基尼系数", v: s.stats_reliable ? Number(s.gini || 0).toFixed(3) : "-" },
        { k: "变异系数 CV", v: s.stats_reliable ? Number(s.cv || 0).toFixed(2) : "-" },
        { k: "Top 10% 占比", v: s.stats_reliable ? `${Number(s.top10_pct_share || 0).toFixed(1)}%` : "-" },
        { k: "空分区占比", v: s.count ? `${Number(s.empty_pct || 0).toFixed(1)}%` : "-" },
      ];

  const statsGrid = el(
    "div",
    { className: "part-stat-grid" },
    ...statItems.map((st) =>
      el(
        "div",
        { className: "part-stat-cell" },
        el("span", { className: "part-stat-k", text: st.k }),
        el("span", { className: "part-stat-v tnum", text: st.v })
      )
    )
  );

  return el(
    "div",
    { className: "part-gauge-wrap" },
    el("div", { className: "part-gauge-top" }, gaugeSvg),
    segDefs.some((d) => d.count > 0) ? el("div", { className: "part-stack-wrap" }, stackBar, stackLegend) : null,
    statsGrid
  );
}

/**
 * 3. MPP 物理节点 / DN / BE 倾斜横向柱状图（带垂直均值基线与偏差胶囊）
 */
export function renderNodeDistributionChart({ nodes = [], nodeSkew = null } = {}) {
  if (!nodes.length) return null;
  const metricKey = nodeSkew?.metric_key === "row_count" ? "row_count" : "size_bytes";
  const getVal = (n) => Math.max(0, Number(n[metricKey] || 0));
  const fmtVal = (v) => (metricKey === "size_bytes" ? formatStorageBytes(v) : formatCompactNumber(v));

  const maxVal = Math.max(1, ...nodes.map(getVal));
  const meanVal = Number(nodeSkew?.mean || 0);
  const meanPct = Math.max(0, Math.min(100, (meanVal / maxVal) * 100));

  const rows = nodes.slice(0, 64).map((nd) => {
    const val = getVal(nd);
    const barPct = Math.max(val > 0 ? 1.5 : 0, Math.min(100, (val / maxVal) * 100));
    const dev = Number(nd.deviation_pct || 0);
    const devStr = `${dev >= 0 ? "+" : ""}${dev.toFixed(1)}%`;
    const devTone =
      nd.status_tag === "hotspot"
        ? "is-danger"
        : nd.status_tag === "elevated"
        ? "is-warn"
        : nd.status_tag === "tiny"
        ? "is-info"
        : "is-muted";
    const fill = statusColorVar(nd.status_tag || "normal");

    return el(
      "div",
      { className: "part-node-row" },
      el("span", { className: "part-node-name mono", title: nd.node_name, text: nd.node_name }),
      el(
        "div",
        { className: "part-node-track" },
        meanVal > 0
          ? el("span", {
              className: "part-node-mean-line",
              style: { left: `${meanPct.toFixed(2)}%` },
              title: `节点均值: ${fmtVal(meanVal)}`,
            })
          : null,
        el("span", {
          className: "part-node-fill",
          style: { width: `${barPct.toFixed(2)}%`, background: fill },
        })
      ),
      el("span", { className: "part-node-val tnum", text: fmtVal(val) }),
      el("span", { className: `part-pill part-pill-xs tnum ${devTone}`, text: devStr })
    );
  });

  return el("div", { className: "part-node-list" }, rows);
}

/**
 * 4. 单字段 Top-N 取值倾斜分布横向柱状图（用于未分区表 / SQLite / 分布键试算）
 */
export function renderColumnSkewChart(profile) {
  if (!profile) return null;
  const buckets = profile.buckets || [];
  const total = Math.max(1, Number(profile.total_rows || 0));
  const maxVal = Math.max(1, ...buckets.map((b) => Number(b.row_count || 0)), Number(profile.other_rows || 0));
  const sk = profile.skew || {};

  const summaryRow = el(
    "div",
    { className: "part-col-summary" },
    el(
      "div",
      { className: "part-col-metric" },
      el("span", { className: "part-col-mk", text: "总行数" }),
      el("span", { className: "part-col-mv tnum", text: formatCompactNumber(profile.total_rows) })
    ),
    el(
      "div",
      { className: "part-col-metric" },
      el("span", { className: "part-col-mk", text: "去重基数" }),
      el("span", {
        className: "part-col-mv tnum",
        text: `${formatCompactNumber(profile.distinct_count)} (${Number(profile.cardinality_pct || 0).toFixed(1)}%)`,
      })
    ),
    el(
      "div",
      { className: "part-col-metric" },
      el("span", { className: "part-col-mk", text: "空值率" }),
      el("span", { className: "part-col-mv tnum", text: `${Number(profile.null_pct || 0).toFixed(2)}%` })
    ),
    el(
      "div",
      { className: "part-col-metric" },
      el("span", { className: "part-col-mk", text: "最大单值占比" }),
      el("span", {
        className: "part-col-mv tnum",
        text: `${Number(sk.top1_global_share_pct ?? sk.top1_share_pct ?? 0).toFixed(2)}%`,
      })
    ),
    el("span", {
      className: `part-pill ${healthToneClass(sk.health_level)}`,
      text: sk.health_label || "已分析",
    })
  );

  const list = el("div", { className: "part-node-list" });
  buckets.forEach((b) => {
    const cnt = Number(b.row_count || 0);
    const pct = Number(b.global_share_pct ?? (cnt / total) * 100);
    const barW = Math.max(cnt > 0 ? 1.5 : 0, (cnt / maxVal) * 100);
    const fill = b.is_null ? "var(--status-warn)" : statusColorVar(b.status_tag || "normal");
    list.appendChild(
      el(
        "div",
        { className: "part-node-row" },
        el("span", {
          className: `part-node-name mono ${b.is_null ? "is-null-val" : ""}`.trim(),
          title: b.partition_name,
          text: shortLabel(b.partition_name, 22),
        }),
        el(
          "div",
          { className: "part-node-track" },
          el("span", {
            className: "part-node-fill",
            style: { width: `${barW.toFixed(2)}%`, background: fill },
          })
        ),
        el("span", { className: "part-node-val tnum", text: formatCompactNumber(cnt) }),
        el("span", { className: "part-node-share tnum", text: `${pct.toFixed(1)}%` })
      )
    );
  });

  if (Number(profile.other_rows || 0) > 0) {
    const oCnt = Number(profile.other_rows);
    const oPct = (oCnt / total) * 100;
    const barW = Math.max(1.5, (oCnt / maxVal) * 100);
    list.appendChild(
      el(
        "div",
        { className: "part-node-row is-tail-row" },
        el("span", { className: "part-node-name", text: "其余取值合计" }),
        el(
          "div",
          { className: "part-node-track" },
          el("span", {
            className: "part-node-fill",
            style: { width: `${barW.toFixed(2)}%`, background: "var(--os-border-strong)" },
          })
        ),
        el("span", { className: "part-node-val tnum", text: formatCompactNumber(oCnt) }),
        el("span", { className: "part-node-share tnum", text: `${oPct.toFixed(1)}%` })
      )
    );
  }

  return el("div", { className: "part-col-result" }, summaryRow, list);
}

/**
 * 5. Apple HIG 宁静环形进度屏（加载与精确统计期间展示）
 */
export function renderCalmProgressCard({
  title = "正在探查分区",
  stage = "连接数据源",
  detail = "",
  percent = 24,
  onCancel = null,
} = {}) {
  const pct = Math.max(4, Math.min(100, Math.round(Number(percent || 0))));
  const r = 46;
  const circ = 2 * Math.PI * r;
  const dashOffset = circ * (1 - pct / 100);

  const ringSvg = svgEl(
    "svg",
    {
      class: "part-progress-ring",
      viewBox: "0 0 116 116",
      width: "116",
      height: "116",
      role: "progressbar",
      "aria-valuenow": String(pct),
      "aria-valuemin": "0",
      "aria-valuemax": "100",
    },
    svgEl("circle", {
      cx: "58",
      cy: "58",
      r: String(r),
      fill: "none",
      stroke: "var(--os-seg-track)",
      "stroke-width": "7",
    }),
    svgEl("circle", {
      cx: "58",
      cy: "58",
      r: String(r),
      fill: "none",
      stroke: "var(--os-accent)",
      "stroke-width": "7",
      "stroke-linecap": "round",
      "stroke-dasharray": circ.toFixed(2),
      "stroke-dashoffset": dashOffset.toFixed(2),
      transform: "rotate(-90 58 58)",
      class: "part-progress-arc",
    }),
    svgEl("text", {
      x: "58",
      y: "64",
      "text-anchor": "middle",
      class: "part-progress-pct",
      text: `${pct}%`,
    })
  );

  return el(
    "div",
    { className: "part-stage-center" },
    el(
      "div",
      { className: "part-card part-progress-card" },
      ringSvg,
      el("div", { className: "part-progress-title", text: title }),
      el(
        "div",
        { className: "part-progress-focus" },
        el("span", { className: "part-pulse-dot" }),
        el("span", { text: stage || "正在分析..." })
      ),
      detail ? el("div", { className: "part-progress-detail", text: detail }) : null,
      onCancel
        ? el("button", {
            type: "button",
            className: "mac-btn mac-btn-sm",
            style: { marginTop: "8px" },
            text: "取消",
            onClick: onCancel,
          })
        : null
    )
  );
}
