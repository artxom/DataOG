/**
 * 更多工具面板 (views/roadmap_panel.js)
 * Apple Utilities 风格 2x2 应用卡片网格：简洁图标、状态胶囊、一句话说明与按需详情
 */

import { clearEl, el } from "/js/core/dom.js";

const TOOL_VISUALS = {
  copy_date: { glyph: "⇄", tone: "primary" },
  ddl_extract_restore: { glyph: "⊞", tone: "info" },
  dws_session_guard: { glyph: "⚡", tone: "warning" },
  table_physical_tuning: { glyph: "◎", tone: "success" },
};

const SHORT_SUBS = {
  copy_date: "多方言按日切片补数与分区维护",
  ddl_extract_restore: "结构化批量提取并跨方言重建",
  dws_session_guard: "跨 CN 表锁监听、静默清场守护与审计留痕",
  table_physical_tuning: "分区、索引、聚簇键与分布键诊断",
};

export class RoadmapPanel {
  constructor({ getTools, onOpenActiveTool }) {
    this.getTools = getTools;
    this.onOpenActiveTool = onOpenActiveTool;
    this.root = el("div", { className: "tk-canvas-scroll" });
  }

  destroy() {}

  render() {
    const tools = this.getTools() || [];
    const activeCount = tools.filter((t) => t.status === "active").length;
    const plannedCount = tools.length - activeCount;

    const headerBar = el(
      "div",
      { className: "tk-stage-bar" },
      el("h2", { className: "tk-stage-title", text: "工具箱应用" }),
      el("span", { className: "tk-muted-line tabular-nums", text: `${activeCount} 可用 · ${plannedCount} 规划中` })
    );

    const cards = tools.map((t) => {
      const isActive = t.status === "active";
      const vis = TOOL_VISUALS[t.tool_id] || { glyph: "◆", tone: "primary" };
      const dialects = (t.supported_dialects || []).slice(0, 6).join(" · ");
      const subText = SHORT_SUBS[t.tool_id] || t.summary || "";

      return el(
        "article",
        { className: "tk-apple-card tk-app-card" },
        el(
          "div",
          { className: "tk-app-card-top" },
          el("div", { className: `tk-app-squircle is-${vis.tone}`, text: vis.glyph }),
          el("span", {
            className: `tk-pill ${isActive ? "is-success" : "is-neutral"}`,
            text: isActive ? "可用" : "规划中",
          })
        ),
        el(
          "div",
          { className: "tk-app-card-body" },
          el("div", { className: "tk-app-title", text: t.name }),
          el("div", { className: "tk-app-sub", text: subText }),
          dialects ? el("div", { className: "tk-app-dialects", text: dialects }) : null
        ),
        isActive
          ? el("button", {
              type: "button",
              className: "mac-btn mac-btn-primary tk-app-open-btn",
              text: "打开",
              onClick: () => this.onOpenActiveTool?.(t.tool_id),
            })
          : el(
              "details",
              { className: "tk-details-quiet" },
              el("summary", { text: "规划详情" }),
              el(
                "div",
                { className: "tk-details-body" },
                el("div", { className: "tk-muted-line mono", text: `${t.tool_id} · v${t.version}` }),
                t.roadmap_notes ? el("div", { className: "tk-muted-line", text: t.roadmap_notes }) : null
              )
            )
      );
    });

    clearEl(
      this.root,
      el("div", { className: "tk-center-stage tk-stage-enter" }, headerBar, el("div", { className: "tk-app-grid" }, cards))
    );
  }
}
