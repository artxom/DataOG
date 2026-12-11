/**
 * Data.O.G「数据比对」库对维护、历史收件箱、相似度智能匹配与四级模板导入弹窗集合
 * 严格遵循安全 DOM 工厂与原生 <dialog> (Modal.open) 规范。
 */

import { badge, clearEl, el, svgIcon } from "../../core/dom.js";
import { Modal } from "../../ui/modal.js";
import { Toast } from "../../ui/toast.js";
import { comparatorApi } from "./api.js";

function simBadgeTone(score) {
  if (score >= 100) return "success";
  if (score >= 70) return "info";
  return "warn";
}

function simBarColor(score) {
  if (score >= 100) return "var(--status-success)";
  if (score >= 70) return "var(--os-accent)";
  return "var(--status-warn)";
}

function renderSimMeter(score) {
  const pct = Math.max(0, Math.min(100, Number(score || 0)));
  return el(
    "div",
    { className: "cmp-sim-meter" },
    el(
      "div",
      { className: "cmp-sim-track" },
      el("div", {
        className: "cmp-sim-fill",
        style: { width: `${pct}%`, background: simBarColor(pct) },
      })
    ),
    badge(`${pct}%`, simBadgeTone(pct))
  );
}

/**
 * 1. 添加映射表对弹窗（默认：表名混合相似度智能匹配 + 手动选表）
 */
export function openAddPairSimilarityModal({
  link,
  sourceTables = [],
  targetTables = [],
  onAdded = null,
} = {}) {
  let tab = "suggest"; // suggest | manual
  let srcSchema = link?.default_source_schema || "";
  let tgtSchema = link?.default_target_schema || "";
  let minSimilarity = 50;
  let suggestions = [];
  let filteredOutCount = 0;
  let srcSchemas = Array.from(new Set(sourceTables.map((t) => t.schema_name).filter(Boolean))).sort();
  let tgtSchemas = Array.from(new Set(targetTables.map((t) => t.schema_name).filter(Boolean))).sort();
  let loadingSuggest = false;
  let loadError = "";
  const chosenCandIdx = new Map(); // suggestion index -> candidate index
  const selectedIdx = new Set();

  // Manual tab state
  let manSrcSchema = link?.default_source_schema || "";
  let manSrcTable = "";
  let manTgtSchema = link?.default_target_schema || "";
  let manTgtTable = "";
  let srcKw = "";
  let tgtKw = "";

  const segMount = el("div", { className: "seg-group" });
  const toolbarMount = el("div", { className: "cmp-modal-bar" });
  const contentMount = el("div", { style: { minHeight: "310px" } });
  const primaryBtn = el("button", {
    type: "button",
    className: "mac-btn mac-btn-primary",
    text: "添加表对",
  });

  const getChosenCand = (s, idx) => {
    const cands = Array.isArray(s.candidates) && s.candidates.length ? s.candidates : null;
    if (!cands) {
      return {
        target_schema: s.target_schema,
        target_table: s.target_table,
        target_comment: s.target_comment || "",
        similarity: Number(s.similarity ?? 100),
        match_tier: s.match_tier || "exact",
        match_reason: s.match_reason || "",
        already_exists: Boolean(s.already_exists),
      };
    }
    const ci = chosenCandIdx.get(idx) ?? 0;
    return cands[ci] || cands[0];
  };

  const syncPrimaryLabel = () => {
    if (tab === "manual") {
      primaryBtn.textContent = "添加表对";
    } else {
      primaryBtn.textContent = `确认添加 (${selectedIdx.size})`;
    }
  };

  const fetchSuggestions = async () => {
    if (!link?.link_id) return;
    loadingSuggest = true;
    loadError = "";
    renderContent();
    try {
      const res = await comparatorApi.suggestPairs(link.link_id, {
        source_schema: srcSchema,
        target_schema: tgtSchema,
        min_similarity: minSimilarity,
        limit: 200,
        top_k: 3,
      });
      suggestions = res.suggestions || [];
      filteredOutCount = Number(res.filtered_out_count || 0);
      if (Array.isArray(res.source_schemas) && res.source_schemas.length) srcSchemas = res.source_schemas;
      if (Array.isArray(res.target_schemas) && res.target_schemas.length) tgtSchemas = res.target_schemas;
      chosenCandIdx.clear();
      selectedIdx.clear();
      suggestions.forEach((s, idx) => {
        chosenCandIdx.set(idx, 0);
        // 严格规则：仅 100% 完全同名且尚未存在的表默认打勾；50%~99% 交由用户判断
        if (s.default_checked && !s.already_exists) {
          selectedIdx.add(idx);
        }
      });
    } catch (err) {
      suggestions = [];
      filteredOutCount = 0;
      loadError = err.message || "扫描相似表失败";
    } finally {
      loadingSuggest = false;
      renderToolbar();
      renderContent();
      syncPrimaryLabel();
    }
  };

  const renderSeg = () => {
    clearEl(
      segMount,
      ...[
        { id: "suggest", label: "智能相似度匹配" },
        { id: "manual", label: "手动选表" },
      ].map((t) =>
        el("button", {
          type: "button",
          className: `seg-btn ${tab === t.id ? "is-active" : ""}`,
          text: t.label,
          onClick: () => {
            tab = t.id;
            renderSeg();
            renderToolbar();
            renderContent();
            syncPrimaryLabel();
          },
        })
      )
    );
  };

  const renderToolbar = () => {
    if (tab !== "suggest") {
      clearEl(toolbarMount, segMount);
      return;
    }

    const srcSchSel = el(
      "select",
      {
        className: "mac-input input-xs",
        style: { maxWidth: "145px" },
        title: "限定来源 Schema",
        onChange: (e) => {
          srcSchema = e.target.value;
          fetchSuggestions();
        },
      },
      el("option", { value: "", text: "源: 全部 Schema", selected: !srcSchema }),
      ...srcSchemas.map((s) => el("option", { value: s, text: `源: ${s}`, selected: s === srcSchema }))
    );

    const tgtSchSel = el(
      "select",
      {
        className: "mac-input input-xs",
        style: { maxWidth: "145px" },
        title: "限定目标 Schema",
        onChange: (e) => {
          tgtSchema = e.target.value;
          fetchSuggestions();
        },
      },
      el("option", { value: "", text: "目: 全部 Schema", selected: !tgtSchema }),
      ...tgtSchemas.map((s) => el("option", { value: s, text: `目: ${s}`, selected: s === tgtSchema }))
    );

    const thrLabel = el("span", {
      className: "mono cmp-tabular",
      style: { fontSize: "12px", fontWeight: "600", minWidth: "34px" },
      text: `${minSimilarity}%`,
    });
    const thrSlider = el("input", {
      type: "range",
      min: "30",
      max: "90",
      step: "5",
      value: String(minSimilarity),
      style: { width: "86px" },
      onInput: (e) => {
        minSimilarity = Number(e.target.value || 50);
        thrLabel.textContent = `${minSimilarity}%`;
      },
      onChange: () => fetchSuggestions(),
    });

    clearEl(
      toolbarMount,
      segMount,
      el(
        "div",
        { style: { display: "flex", alignItems: "center", gap: "8px", flexWrap: "wrap" } },
        srcSchSel,
        tgtSchSel,
        el(
          "label",
          { style: { display: "inline-flex", alignItems: "center", gap: "6px", fontSize: "12px", color: "var(--os-text-secondary)" } },
          el("span", { text: "最低阈值" }),
          thrSlider,
          thrLabel
        )
      )
    );
  };

  const renderTierSection = (title, tone, indices, extraBtn = null) => {
    if (!indices.length) return null;
    return el(
      "div",
      { className: "cmp-sim-section" },
      el(
        "div",
        { className: "cmp-sim-sec-head" },
        el(
          "div",
          { style: { display: "flex", alignItems: "center", gap: "8px" } },
          el("span", { className: "cmp-sim-sec-title", text: title }),
          badge(`${indices.length} 对`, tone)
        ),
        extraBtn
      ),
      el(
        "div",
        { className: "cmp-sim-list" },
        ...indices.map((idx) => {
          const s = suggestions[idx];
          const cand = getChosenCand(s, idx);
          const cands = Array.isArray(s.candidates) ? s.candidates : [];
          const isChk = selectedIdx.has(idx);

          const tgtNode =
            cands.length > 1
              ? el(
                  "select",
                  {
                    className: "mac-input input-xs mono",
                    style: { width: "100%", fontWeight: "600" },
                    onChange: (e) => {
                      chosenCandIdx.set(idx, Number(e.target.value || 0));
                      renderContent();
                    },
                  },
                  ...cands.map((c, ci) =>
                    el("option", {
                      value: String(ci),
                      text: `${c.target_schema}.${c.target_table} (${c.similarity}%)`,
                      selected: ci === (chosenCandIdx.get(idx) ?? 0),
                    })
                  )
                )
              : el("div", {
                  className: "mono cmp-sim-tbl",
                  title: `${cand.target_schema}.${cand.target_table}`,
                  text: `${cand.target_schema}.${cand.target_table}`,
                });

          return el(
            "div",
            { className: `cmp-sim-row ${isChk ? "is-checked" : ""}` },
            el("input", {
              type: "checkbox",
              checked: isChk,
              onChange: (e) => {
                if (e.target.checked) selectedIdx.add(idx);
                else selectedIdx.delete(idx);
                syncPrimaryLabel();
                renderContent();
              },
            }),
            el(
              "div",
              { className: "cmp-sim-pair-grid" },
              el(
                "div",
                { style: { minWidth: "0" } },
                el("div", {
                  className: "mono cmp-sim-tbl",
                  title: `${s.source_schema}.${s.source_table}`,
                  text: `${s.source_schema}.${s.source_table}`,
                }),
                el("div", { className: "cmp-sim-sub", text: s.source_comment || "—" })
              ),
              el("span", { className: "mono", style: { color: "var(--os-muted)", fontSize: "12px" }, text: "→" }),
              el(
                "div",
                { style: { minWidth: "0" } },
                tgtNode,
                el("div", {
                  className: "cmp-sim-sub",
                  text: [cand.target_comment, cand.match_reason].filter(Boolean).join(" · ") || "—",
                })
              )
            ),
            el(
              "div",
              { style: { display: "flex", alignItems: "center", gap: "6px", flexShrink: "0" } },
              cand.already_exists ? badge("已存在", "neutral") : null,
              renderSimMeter(cand.similarity)
            )
          );
        })
      )
    );
  };

  const renderContent = () => {
    if (tab === "manual") {
      const filterList = (list, kw) => {
        const q = (kw || "").trim().toLowerCase();
        return list
          .filter((t) => {
            if (!q) return true;
            return `${t.schema_name || ""}.${t.table_name || ""} ${t.table_comment || ""}`
              .toLowerCase()
              .includes(q);
          })
          .slice(0, 80);
      };

      const sListMount = el("div", { className: "cmp-cand-box" });
      const tListMount = el("div", { className: "cmp-cand-box" });
      const sInput = el("input", {
        className: "mac-input mono",
        placeholder: "来源 schema.table",
        value: manSrcTable ? `${manSrcSchema}.${manSrcTable}`.replace(/^\./, "") : "",
        onInput: (e) => {
          const v = e.target.value.trim();
          if (v.includes(".")) {
            const [s, t] = v.split(".", 2);
            manSrcSchema = s;
            manSrcTable = t;
          } else {
            manSrcTable = v;
          }
        },
      });
      const tInput = el("input", {
        className: "mac-input mono",
        placeholder: "目标 schema.table",
        value: manTgtTable ? `${manTgtSchema}.${manTgtTable}`.replace(/^\./, "") : "",
        onInput: (e) => {
          const v = e.target.value.trim();
          if (v.includes(".")) {
            const [s, t] = v.split(".", 2);
            manTgtSchema = s;
            manTgtTable = t;
          } else {
            manTgtTable = v;
          }
        },
      });

      const fillSide = (mount, list, kw, side) => {
        const items = filterList(list, kw);
        if (!items.length) {
          clearEl(mount, el("div", { className: "cmp-group-sub", style: { padding: "14px", textAlign: "center" }, text: "无缓存表（可直接手动输入表名）" }));
          return;
        }
        clearEl(
          mount,
          ...items.map((item) => {
            const isSel =
              side === "source"
                ? item.table_name === manSrcTable && item.schema_name === manSrcSchema
                : item.table_name === manTgtTable && item.schema_name === manTgtSchema;
            return el(
              "button",
              {
                type: "button",
                className: `cmp-cand-chip ${isSel ? "is-selected" : ""}`,
                onClick: () => {
                  if (side === "source") {
                    manSrcSchema = item.schema_name || "";
                    manSrcTable = item.table_name || "";
                    sInput.value = `${manSrcSchema}.${manSrcTable}`.replace(/^\./, "");
                  } else {
                    manTgtSchema = item.schema_name || "";
                    manTgtTable = item.table_name || "";
                    tInput.value = `${manTgtSchema}.${manTgtTable}`.replace(/^\./, "");
                  }
                  fillSide(mount, list, kw, side);
                },
              },
              el("span", { className: "mono", style: { fontSize: "12px" }, text: `${item.schema_name}.${item.table_name}` }),
              el("span", { style: { fontSize: "11px", color: "var(--os-muted)" }, text: item.table_comment || "" })
            );
          })
        );
      };

      fillSide(sListMount, sourceTables, srcKw, "source");
      fillSide(tListMount, targetTables, tgtKw, "target");

      clearEl(
        contentMount,
        el(
          "div",
          { style: { display: "grid", gridTemplateColumns: "1fr 1fr", gap: "14px" } },
          el(
            "div",
            { style: { display: "flex", flexDirection: "column", gap: "8px" } },
            el("div", { className: "cmp-group-lbl", text: `来源表 · ${link?.source_connection_name || "未绑定"}` }),
            sInput,
            el("input", {
              className: "mac-input input-xs",
              type: "search",
              placeholder: "筛选来源库表...",
              value: srcKw,
              onInput: (e) => {
                srcKw = e.target.value;
                fillSide(sListMount, sourceTables, srcKw, "source");
              },
            }),
            sListMount
          ),
          el(
            "div",
            { style: { display: "flex", flexDirection: "column", gap: "8px" } },
            el("div", { className: "cmp-group-lbl", text: `目标表 · ${link?.target_connection_name || "未绑定"}` }),
            tInput,
            el("input", {
              className: "mac-input input-xs",
              type: "search",
              placeholder: "筛选目标库表...",
              value: tgtKw,
              onInput: (e) => {
                tgtKw = e.target.value;
                fillSide(tListMount, targetTables, tgtKw, "target");
              },
            }),
            tListMount
          )
        )
      );
      return;
    }

    if (loadingSuggest) {
      clearEl(contentMount, el("div", { className: "cmp-empty-state", text: "正在按表名混合相似度计算跨库匹配..." }));
      return;
    }
    if (loadError) {
      clearEl(contentMount, el("div", { className: "cmp-empty-state", text: loadError }));
      return;
    }
    if (!suggestions.length) {
      clearEl(
        contentMount,
        el(
          "div",
          { className: "cmp-empty-state" },
          el("div", { text: `未发现相似度 ≥ ${minSimilarity}% 的匹配表对` }),
          el("div", {
            className: "cmp-group-sub",
            text: filteredOutCount
              ? `已过滤 ${filteredOutCount} 张低于 ${minSimilarity}% 的源表；可切到「全部 Schema」或手动选表`
              : "请确认来源库与目标库已完成元数据目录缓存刷新，或切至「手动选表」",
          })
        )
      );
      return;
    }

    const exactIdx = [];
    const highIdx = [];
    const midIdx = [];
    suggestions.forEach((s, idx) => {
      const sc = getChosenCand(s, idx).similarity;
      if (sc >= 100) exactIdx.push(idx);
      else if (sc >= 70) highIdx.push(idx);
      else midIdx.push(idx);
    });

    const highToggleBtn = el("button", {
      type: "button",
      className: "mac-btn mac-btn-sm mac-btn-ghost",
      style: { color: "var(--os-accent)" },
      text: "一键勾选全部高相似",
      onClick: () => {
        highIdx.forEach((i) => {
          if (!getChosenCand(suggestions[i], i).already_exists) selectedIdx.add(i);
        });
        syncPrimaryLabel();
        renderContent();
      },
    });

    clearEl(
      contentMount,
      el(
        "div",
        { className: "cmp-sim-scroll" },
        renderTierSection("完全一致 100%（默认已勾选）", "success", exactIdx),
        renderTierSection("高相似 70%–99%（待确认，未默认勾选）", "info", highIdx, highToggleBtn),
        renderTierSection(`中等相似 ${minSimilarity}%–69%（人工判断 · 支持下拉换选候选）`, "warn", midIdx),
        el("div", {
          className: "cmp-group-sub",
          style: { padding: "6px 2px 0" },
          text: `已自动忽略 ${filteredOutCount} 张相似度低于 ${minSimilarity}% 的表`,
        })
      )
    );
  };

  primaryBtn.addEventListener("click", async () => {
    try {
      let pairs = [];
      if (tab === "manual") {
        if (!manSrcTable && !manTgtTable) {
          Toast.error("请输入或选择来源表与目标表");
          return;
        }
        pairs = [
          {
            source_schema: manSrcSchema || link?.default_source_schema || "public",
            source_table: manSrcTable || manTgtTable,
            target_schema: manTgtSchema || link?.default_target_schema || "public",
            target_table: manTgtTable || manSrcTable,
          },
        ];
      } else {
        pairs = Array.from(selectedIdx)
          .map((i) => {
            const s = suggestions[i];
            if (!s) return null;
            const c = getChosenCand(s, i);
            return {
              source_schema: s.source_schema,
              source_table: s.source_table,
              target_schema: c.target_schema,
              target_table: c.target_table,
            };
          })
          .filter(Boolean);
        if (!pairs.length) {
          Toast.error("请至少勾选一对表");
          return;
        }
      }
      const res = await comparatorApi.batchCreatePairs(link.link_id, pairs);
      Modal.close();
      Toast.success(`已添加 ${res.created_count} 对映射表至「${link.name}」`);
      onAdded?.(res);
    } catch (err) {
      Toast.error(err.message);
    }
  });

  renderSeg();
  renderToolbar();
  renderContent();
  syncPrimaryLabel();

  Modal.open({
    title: `添加映射表对 · ${link?.source_connection_name || "未选源库"} → ${link?.target_connection_name || "未选目标库"}`,
    body: el("div", { style: { display: "flex", flexDirection: "column", gap: "12px" } }, toolbarMount, contentMount),
    footer: [
      el("button", { type: "button", className: "mac-btn", text: "取消", onClick: () => Modal.close() }),
      primaryBtn,
    ],
    width: "820px",
  });

  // 立即扫描智能相似度匹配
  if (link?.source_connection_id && link?.target_connection_id) {
    fetchSuggestions();
  } else {
    tab = "manual";
    renderSeg();
    renderToolbar();
    renderContent();
    syncPrimaryLabel();
  }
}

/**
 * 2. 历史未归属映射对收件箱弹窗（支持元数据缓存自动推断归组 + 手动勾选归入）
 */
export function openLegacyInboxModal({
  links = [],
  connections = [],
  onChanged = null,
} = {}) {
  let items = [];
  let curLinks = [...links];
  let loading = true;
  const selected = new Set();
  let assignMode = curLinks.length ? "existing" : "new_conns"; // existing | new_conns
  let targetLinkId = curLinks[0]?.link_id || "";
  let newSrcCid = connections[0]?.connection_id || "";
  let newTgtCid = connections.length > 1 ? connections[1].connection_id : connections[0]?.connection_id || "";

  const bodyMount = el("div", { style: { display: "flex", flexDirection: "column", gap: "12px", minHeight: "260px" } });
  const footMount = el("div", { style: { display: "flex", alignItems: "center", justifyContent: "space-between", width: "100%", gap: "10px", flexWrap: "wrap" } });

  const loadItems = async () => {
    loading = true;
    render();
    try {
      const res = await comparatorApi.listUnassignedPairs();
      items = res.pairs || [];
      if (Array.isArray(res.links) && res.links.length) {
        curLinks = res.links;
        if (!targetLinkId || !curLinks.some((l) => l.link_id === targetLinkId)) {
          targetLinkId = curLinks[0].link_id;
        }
      }
      selected.clear();
    } catch (err) {
      Toast.error(err.message);
    } finally {
      loading = false;
      render();
    }
  };

  const render = () => {
    if (loading) {
      clearEl(bodyMount, el("div", { className: "cmp-empty-state", text: "正在扫描历史未归属表对并反查元数据缓存..." }));
      clearEl(footMount, el("button", { type: "button", className: "mac-btn", style: { marginLeft: "auto" }, text: "关闭", onClick: () => Modal.close() }));
      return;
    }

    if (!items.length) {
      clearEl(
        bodyMount,
        el(
          "div",
          { className: "cmp-empty-state" },
          svgIcon("check", 28),
          el("div", { style: { fontWeight: "600", color: "var(--os-text)" }, text: "所有历史映射对均已清晰归属至对应库对" })
        )
      );
      clearEl(
        footMount,
        el("button", {
          type: "button",
          className: "mac-btn mac-btn-primary",
          style: { marginLeft: "auto" },
          text: "完成",
          onClick: () => {
            Modal.close();
            onChanged?.();
          },
        })
      );
      return;
    }

    const inferableKeys = items
      .filter((it) => it.inferred_source_connection_id && it.inferred_target_connection_id && it.inferred_confidence !== "none")
      .map((it) => it.std_table_key);

    const topRow = el(
      "div",
      { style: { display: "flex", alignItems: "center", justifyContent: "space-between", gap: "10px", flexWrap: "wrap" } },
      el(
        "label",
        { style: { display: "inline-flex", alignItems: "center", gap: "8px", fontSize: "12.5px", cursor: "pointer" } },
        el("input", {
          type: "checkbox",
          checked: selected.size === items.length && items.length > 0,
          onChange: (e) => {
            selected.clear();
            if (e.target.checked) items.forEach((it) => selected.add(it.std_table_key));
            render();
          },
        }),
        el("span", { text: `全选 (${selected.size}/${items.length})` })
      ),
      el(
        "div",
        { style: { display: "flex", gap: "8px", flexWrap: "wrap" } },
        inferableKeys.length
          ? el("button", {
              type: "button",
              className: "mac-btn mac-btn-sm mac-btn-primary",
              text: `一键按元数据推断归组 (${inferableKeys.length})`,
              onClick: async () => {
                try {
                  const res = await comparatorApi.autoAssignUnassignedPairs(inferableKeys);
                  Toast.success(
                    `已自动归组 ${res.assigned_count} 对历史表${res.created_links?.length ? `（新建 ${res.created_links.length} 条库对）` : ""}`
                  );
                  await loadItems();
                  onChanged?.();
                } catch (err) {
                  Toast.error(err.message);
                }
              },
            })
          : null,
        selected.size > 0
          ? el("button", {
              type: "button",
              className: "mac-btn mac-btn-sm mac-btn-danger",
              text: `删除所选 (${selected.size})`,
              onClick: async () => {
                try {
                  const res = await comparatorApi.batchDeletePairs(Array.from(selected));
                  Toast.success(`已删除 ${res.deleted_count} 对历史表`);
                  await loadItems();
                  onChanged?.();
                } catch (err) {
                  Toast.error(err.message);
                }
              },
            })
          : null
      )
    );

    const listEl = el(
      "div",
      { className: "cmp-sim-scroll", style: { maxHeight: "340px" } },
      ...items.map((it) => {
        const isChk = selected.has(it.std_table_key);
        const hasInf = Boolean(it.inferred_source_connection_id && it.inferred_target_connection_id);
        return el(
          "label",
          { className: `cmp-inbox-row ${isChk ? "is-checked" : ""}` },
          el("input", {
            type: "checkbox",
            checked: isChk,
            onChange: (e) => {
              if (e.target.checked) selected.add(it.std_table_key);
              else selected.delete(it.std_table_key);
              render();
            },
          }),
          el(
            "div",
            { style: { flex: "1", minWidth: "0" } },
            el(
              "div",
              { style: { display: "flex", alignItems: "center", justifyContent: "space-between", gap: "8px", flexWrap: "wrap" } },
              el("span", {
                className: "mono",
                style: { fontSize: "13px", fontWeight: "600" },
                text: `${it.source_schema || ""}.${it.source_table || ""}  →  ${it.target_schema || ""}.${it.target_table || ""}`.replace(/^\./, ""),
              }),
              badge(`${it.paired_count || it.column_count || 0} 列映射`, "neutral")
            ),
            el(
              "div",
              { style: { display: "flex", alignItems: "center", gap: "8px", flexWrap: "wrap", marginTop: "5px" } },
              hasInf
                ? badge(
                    `推断归属：${it.inferred_link_name}${it.inferred_will_create_link ? " (将新建)" : ""}`,
                    "success"
                  )
                : badge("需手动指定库对", "warn"),
              el("span", { className: "cmp-group-sub", style: { marginTop: "0" }, text: it.inferred_reason || "" })
            )
          )
        );
      })
    );

    clearEl(bodyMount, topRow, listEl);

    const modeSel = el(
      "select",
      {
        className: "mac-input input-xs",
        onChange: (e) => {
          assignMode = e.target.value;
          render();
        },
      },
      el("option", { value: "existing", text: "归入已有库对", selected: assignMode === "existing" }),
      el("option", { value: "new_conns", text: "按源/目标库新建并归入", selected: assignMode === "new_conns" })
    );

    let targetPickerNode;
    if (assignMode === "existing") {
      targetPickerNode = el(
        "select",
        {
          className: "mac-input input-xs",
          style: { maxWidth: "240px" },
          onChange: (e) => {
            targetLinkId = e.target.value;
          },
        },
        ...curLinks.map((lk) => {
          const ep = `${lk.source_connection_name || "未选"} → ${lk.target_connection_name || "未选"}`;
          const label = lk.name && lk.name !== ep ? `${ep} (${lk.name})` : ep;
          return el("option", {
            value: lk.link_id,
            text: label,
            selected: lk.link_id === targetLinkId,
          });
        })
      );
    } else {
      const sSel = el(
        "select",
        {
          className: "mac-input input-xs",
          style: { maxWidth: "150px" },
          onChange: (e) => {
            newSrcCid = e.target.value;
          },
        },
        ...connections.map((c) => el("option", { value: c.connection_id, text: `源: ${c.name}`, selected: c.connection_id === newSrcCid }))
      );
      const tSel = el(
        "select",
        {
          className: "mac-input input-xs",
          style: { maxWidth: "150px" },
          onChange: (e) => {
            newTgtCid = e.target.value;
          },
        },
        ...connections.map((c) => el("option", { value: c.connection_id, text: `目: ${c.name}`, selected: c.connection_id === newTgtCid }))
      );
      targetPickerNode = el("div", { style: { display: "flex", gap: "6px", alignItems: "center" } }, sSel, el("span", { text: "→" }), tSel);
    }

    clearEl(
      footMount,
      el(
        "div",
        { style: { display: "flex", alignItems: "center", gap: "8px", flexWrap: "wrap" } },
        modeSel,
        targetPickerNode,
        el("button", {
          type: "button",
          className: "mac-btn mac-btn-sm mac-btn-primary",
          disabled: selected.size === 0,
          text: `归入所选 (${selected.size})`,
          onClick: async () => {
            if (!selected.size) return;
            try {
              const payload =
                assignMode === "existing"
                  ? { table_keys: Array.from(selected), target_link_id: targetLinkId }
                  : { table_keys: Array.from(selected), source_connection_id: newSrcCid, target_connection_id: newTgtCid };
              const res = await comparatorApi.batchMovePairs(payload);
              Toast.success(`已归组 ${res.moved_count} 对映射表`);
              await loadItems();
              onChanged?.(res.target_link_id || "");
            } catch (err) {
              Toast.error(err.message);
            }
          },
        })
      ),
      el("button", {
        type: "button",
        className: "mac-btn mac-btn-sm",
        text: "关闭",
        onClick: () => Modal.close(),
      })
    );
  };

  Modal.open({
    title: "历史未归属映射对收件箱",
    body: bodyMount,
    footer: [footMount],
    width: "820px",
  });

  loadItems();
}

/**
 * 3. 批量转移表对至其他/新建库对弹窗
 */
export function openBatchMoveModal({
  tableKeys = [],
  currentLinkId = "",
  links = [],
  connections = [],
  onMoved = null,
} = {}) {
  const otherLinks = links.filter((l) => l.link_id !== currentLinkId);
  let mode = otherLinks.length ? "existing" : "new_conns"; // existing | new_conns | unassigned
  let targetLinkId = otherLinks[0]?.link_id || "";
  let srcCid = connections[0]?.connection_id || "";
  let tgtCid = connections.length > 1 ? connections[1].connection_id : connections[0]?.connection_id || "";

  const body = el("div", { style: { display: "flex", flexDirection: "column", gap: "12px" } });

  const render = () => {
    const modeSeg = el(
      "div",
      { className: "seg-group" },
      ...[
        ...(otherLinks.length ? [{ id: "existing", label: "移入已有库对" }] : []),
        ...(connections.length ? [{ id: "new_conns", label: "指定源/目标库新建" }] : []),
        { id: "unassigned", label: "移至未归属收件箱" },
      ].map((m) =>
        el("button", {
          type: "button",
          className: `seg-btn ${mode === m.id ? "is-active" : ""}`,
          text: m.label,
          onClick: () => {
            mode = m.id;
            render();
          },
        })
      )
    );

    let detail = null;
    if (mode === "existing") {
      detail = el(
        "select",
        {
          className: "mac-input",
          onChange: (e) => {
            targetLinkId = e.target.value;
          },
        },
        ...otherLinks.map((lk) => {
          const ep = `${lk.source_connection_name || "未选"} → ${lk.target_connection_name || "未选"}`;
          const label = lk.name && lk.name !== ep ? `${ep} · ${lk.name}` : ep;
          return el("option", {
            value: lk.link_id,
            text: label,
            selected: lk.link_id === targetLinkId,
          });
        })
      );
    } else if (mode === "new_conns") {
      detail = el(
        "div",
        { style: { display: "grid", gridTemplateColumns: "1fr auto 1fr", gap: "8px", alignItems: "center" } },
        el(
          "select",
          {
            className: "mac-input",
            onChange: (e) => {
              srcCid = e.target.value;
            },
          },
          ...connections.map((c) => el("option", { value: c.connection_id, text: `${c.name} (${c.db_type})`, selected: c.connection_id === srcCid }))
        ),
        el("span", { className: "mono", text: "→" }),
        el(
          "select",
          {
            className: "mac-input",
            onChange: (e) => {
              tgtCid = e.target.value;
            },
          },
          ...connections.map((c) => el("option", { value: c.connection_id, text: `${c.name} (${c.db_type})`, selected: c.connection_id === tgtCid }))
        )
      );
    } else {
      detail = el("div", {
        className: "cmp-group-sub",
        text: "所选表对将从当前库对移出，暂存于顶部「历史未归属表对」收件箱，字段映射完整保留。",
      });
    }

    clearEl(
      body,
      el("div", { className: "cmp-group-sub", text: `已选择 ${tableKeys.length} 对表，转移后字段映射与主键设置将完整保留。` }),
      modeSeg,
      detail
    );
  };

  render();

  Modal.open({
    title: `批量转移表对 (${tableKeys.length})`,
    body,
    footer: [
      el("button", { type: "button", className: "mac-btn", text: "取消", onClick: () => Modal.close() }),
      el("button", {
        type: "button",
        className: "mac-btn mac-btn-primary",
        text: "确认转移",
        onClick: async () => {
          try {
            const payload =
              mode === "unassigned"
                ? { table_keys: tableKeys, target_link_id: "__unassigned__" }
                : mode === "existing"
                ? { table_keys: tableKeys, target_link_id: targetLinkId }
                : { table_keys: tableKeys, source_connection_id: srcCid, target_connection_id: tgtCid };
            const res = await comparatorApi.batchMovePairs(payload);
            Modal.close();
            Toast.success(`已转移 ${res.moved_count} 对表`);
            onMoved?.(res);
          } catch (err) {
            Toast.error(err.message);
          }
        },
      }),
    ],
    width: "540px",
  });
}

/**
 * 4. 字段级混合相似度分级确认弹窗
 */
export function openSmartColumnMatchModal({
  sourceColumns = [],
  targetColumns = [],
  sourceStdMap = {},
  targetStdMap = {},
  onConfirm = null,
} = {}) {
  let minSimilarity = 50;
  let suggestions = [];
  let filteredOut = 0;
  let loading = true;
  const chosenIdx = new Map();
  const selected = new Set();

  const barMount = el("div", { className: "cmp-modal-bar" });
  const listMount = el("div", { style: { minHeight: "240px" } });
  const confirmBtn = el("button", {
    type: "button",
    className: "mac-btn mac-btn-primary",
    text: "确认配对 (0)",
  });

  const getCand = (s, idx) => {
    const cands = Array.isArray(s.candidates) && s.candidates.length ? s.candidates : null;
    if (!cands) return s;
    return cands[chosenIdx.get(idx) ?? 0] || cands[0];
  };

  const syncBtn = () => {
    confirmBtn.textContent = `确认配对 (${selected.size})`;
    confirmBtn.disabled = selected.size === 0;
  };

  const scan = async () => {
    loading = true;
    render();
    try {
      const res = await comparatorApi.autoMatchColumns({
        source_columns: sourceColumns,
        target_columns: targetColumns,
        existing_pairs: [],
        source_std_map: sourceStdMap,
        target_std_map: targetStdMap,
        min_similarity: minSimilarity,
        top_k: 3,
      });
      suggestions = res.suggestions || res.pairings || [];
      filteredOut = Number(res.filtered_out_count || 0);
      chosenIdx.clear();
      selected.clear();
      suggestions.forEach((s, idx) => {
        chosenIdx.set(idx, 0);
        if (s.default_checked || Number(s.similarity) >= 100) {
          selected.add(idx);
        }
      });
    } catch (err) {
      Toast.error(err.message);
      suggestions = [];
    } finally {
      loading = false;
      render();
      syncBtn();
    }
  };

  const render = () => {
    const thrLabel = el("span", { className: "mono cmp-tabular", style: { fontWeight: "600", minWidth: "34px" }, text: `${minSimilarity}%` });
    const thrInput = el("input", {
      type: "range",
      min: "30",
      max: "90",
      step: "5",
      value: String(minSimilarity),
      style: { width: "92px" },
      onInput: (e) => {
        minSimilarity = Number(e.target.value || 50);
        thrLabel.textContent = `${minSimilarity}%`;
      },
      onChange: () => scan(),
    });

    clearEl(
      barMount,
      el("span", { className: "cmp-group-sub", style: { marginTop: "0" }, text: "100% 同名/同数标默认勾选，50%–99% 请核对确认" }),
      el(
        "div",
        { style: { display: "flex", alignItems: "center", gap: "10px" } },
        el("label", { style: { display: "inline-flex", alignItems: "center", gap: "6px", fontSize: "12px" } }, el("span", { text: "最低阈值" }), thrInput, thrLabel),
        suggestions.length
          ? el("button", {
              type: "button",
              className: "mac-btn mac-btn-sm mac-btn-ghost",
              style: { color: "var(--os-accent)" },
              text: "一键全选高相似 (≥70%)",
              onClick: () => {
                suggestions.forEach((s, idx) => {
                  if (Number(getCand(s, idx).similarity || 0) >= 70) selected.add(idx);
                });
                syncBtn();
                render();
              },
            })
          : null
      )
    );

    if (loading) {
      clearEl(listMount, el("div", { className: "cmp-empty-state", text: "正在计算未配对字段相似度..." }));
      return;
    }
    if (!suggestions.length) {
      clearEl(
        listMount,
        el("div", {
          className: "cmp-empty-state",
          text: `未找到相似度 ≥ ${minSimilarity}% 的字段对（已忽略 ${filteredOut} 个低相似字段），可在表格中直接行内点选配对`,
        })
      );
      return;
    }

    clearEl(
      listMount,
      el(
        "div",
        { className: "cmp-sim-scroll" },
        ...suggestions.map((s, idx) => {
          const cand = getCand(s, idx);
          const cands = Array.isArray(s.candidates) ? s.candidates : [];
          const isChk = selected.has(idx);
          const tgtControl =
            cands.length > 1
              ? el(
                  "select",
                  {
                    className: "mac-input input-xs mono",
                    style: { width: "100%", fontWeight: "600" },
                    onChange: (e) => {
                      chosenIdx.set(idx, Number(e.target.value || 0));
                      render();
                    },
                  },
                  ...cands.map((c, ci) =>
                    el("option", {
                      value: String(ci),
                      text: `${c.target_col} (${c.similarity}%)`,
                      selected: ci === (chosenIdx.get(idx) ?? 0),
                    })
                  )
                )
              : el("div", { className: "mono cmp-sim-tbl", text: cand.target_col || s.target_col });

          return el(
            "div",
            { className: `cmp-sim-row ${isChk ? "is-checked" : ""}` },
            el("input", {
              type: "checkbox",
              checked: isChk,
              onChange: (e) => {
                if (e.target.checked) selected.add(idx);
                else selected.delete(idx);
                syncBtn();
                render();
              },
            }),
            el(
              "div",
              { className: "cmp-sim-pair-grid" },
              el(
                "div",
                { style: { minWidth: "0" } },
                el("div", { className: "mono cmp-sim-tbl", text: `${s.source_col} ${s.source_type ? `· ${s.source_type}` : ""}` }),
                el("div", { className: "cmp-sim-sub", text: s.source_comment || "—" })
              ),
              el("span", { className: "mono", style: { color: "var(--os-muted)", fontSize: "12px" }, text: "→" }),
              el(
                "div",
                { style: { minWidth: "0" } },
                tgtControl,
                el("div", {
                  className: "cmp-sim-sub",
                  text: [cand.target_type, cand.target_comment, cand.match_reason].filter(Boolean).join(" · ") || "—",
                })
              )
            ),
            renderSimMeter(cand.similarity ?? s.similarity)
          );
        }),
        filteredOut > 0
          ? el("div", {
              className: "cmp-group-sub",
              style: { padding: "6px 2px 0" },
              text: `已自动忽略 ${filteredOut} 个相似度低于 ${minSimilarity}% 的源字段`,
            })
          : null
      )
    );
  };

  confirmBtn.addEventListener("click", () => {
    const picked = [];
    const usedTgt = new Set();
    for (const idx of selected) {
      const s = suggestions[idx];
      if (!s) continue;
      const cand = getCand(s, idx);
      const tName = String(cand.target_col || s.target_col || "");
      if (!tName || usedTgt.has(tName.toLowerCase())) continue;
      usedTgt.add(tName.toLowerCase());
      picked.push({
        source_col: s.source_col,
        target_col: tName,
        source_std_code: s.source_std_code || "",
        target_std_code: cand.target_std_code || s.target_std_code || "",
        lineage_source: cand.lineage_source || s.lineage_source || "auto_name",
        confidence: Number((cand.similarity ?? s.similarity ?? 90) / 100),
        is_key: Boolean(s.is_key),
      });
    }
    Modal.close();
    onConfirm?.(picked);
  });

  Modal.open({
    title: "字段级智能相似度配对",
    body: el("div", { style: { display: "flex", flexDirection: "column", gap: "12px" } }, barMount, listMount),
    footer: [
      el("button", { type: "button", className: "mac-btn", text: "取消", onClick: () => Modal.close() }),
      confirmBtn,
    ],
    width: "780px",
  });

  scan();
}

/**
 * 5. 四级库环境 Excel 模板下载与多库对导入预览弹窗
 */
export function openTemplateImportModal({
  activeLink = null,
  activeTableKey = "",
  onImported = null,
} = {}) {
  let file = null;
  let preview = null;
  let busy = false;
  const envMap = {};

  const bodyMount = el("div", { style: { display: "flex", flexDirection: "column", gap: "12px" } });

  const runPreview = async (f) => {
    file = f;
    busy = true;
    render();
    try {
      preview = await comparatorApi.previewPairingsExcel(f, activeLink?.link_id || "", envMap);
    } catch (err) {
      preview = null;
      Toast.error(err.message);
    } finally {
      busy = false;
      render();
    }
  };

  const commitUpload = async () => {
    if (!file || busy) return;
    if ((preview?.unresolved_envs || []).some((name) => !envMap[name])) {
      Toast.error("请先为所有未识别的库环境名称选择对应的本地数据源连接");
      return;
    }
    busy = true;
    render();
    try {
      const res = await comparatorApi.uploadPairingsExcel(file, {
        linkId: activeLink?.link_id || "",
        envMap,
      });
      Modal.close();
      Toast.success(res.message || "Excel 映射已导入");
      onImported?.(res);
    } catch (err) {
      Toast.error(err.message);
      busy = false;
      render();
    }
  };

  const render = () => {
    const fileInput = el("input", {
      type: "file",
      accept: ".xlsx,.xlsm",
      hidden: true,
      onChange: (e) => {
        const f = e.target.files?.[0];
        if (f) runPreview(f);
      },
    });

    const dlRow = el(
      "div",
      { className: "cmp-tpl-bar" },
      el(
        "div",
        {},
        el("div", { className: "cmp-group-lbl", text: "四级标准模板：来源库环境 → Schema → 表 → 字段  |  目标库环境 → Schema → 表 → 字段" }),
        el("div", { className: "cmp-group-sub", text: "模板内置「可用数据源」下拉校验，支持单份 Excel 混写多组库对，100% 向下兼容老模板" })
      ),
      el(
        "div",
        { style: { display: "flex", gap: "6px", flexWrap: "wrap" } },
        el("button", {
          type: "button",
          className: "mac-btn mac-btn-sm",
          text: "下载空白模板",
          onClick: () => comparatorApi.downloadPairingTemplate({ linkId: activeLink?.link_id || "" }),
        }),
        activeTableKey
          ? el("button", {
              type: "button",
              className: "mac-btn mac-btn-sm",
              text: "导出当前表",
              onClick: () => comparatorApi.downloadPairingTemplate({ tableKey: activeTableKey, linkId: activeLink?.link_id || "" }),
            })
          : null,
        activeLink?.link_id
          ? el("button", {
              type: "button",
              className: "mac-btn mac-btn-sm",
              text: "导出当前库对全量",
              onClick: () => comparatorApi.downloadPairingTemplate({ linkId: activeLink.link_id, exportLinkAll: true }),
            })
          : null
      )
    );

    const dropzone = el(
      "div",
      {
        className: "cmp-dropzone",
        style: { padding: "20px 16px" },
        onClick: () => fileInput.click(),
        onDragover: (e) => {
          e.preventDefault();
          dropzone.classList.add("is-dragover");
        },
        onDragleave: () => dropzone.classList.remove("is-dragover"),
        onDrop: (e) => {
          e.preventDefault();
          dropzone.classList.remove("is-dragover");
          const f = e.dataTransfer?.files?.[0];
          if (f) runPreview(f);
        },
      },
      svgIcon("upload", 22),
      el("div", {
        style: { fontSize: "13px", fontWeight: "600" },
        text: busy ? "正在解析工作簿..." : file ? `已选文件：${file.name}` : "拖入或点击上传映射表 (.xlsx)",
      }),
      fileInput
    );

    let previewEl = null;
    if (preview) {
      const envGroups = preview.env_groups || [];
      const unresolved = preview.unresolved_envs || [];
      const availConns = preview.available_connections || [];

      const unresBox = unresolved.length
        ? el(
            "div",
            { className: "cmp-card", style: { marginBottom: "0", padding: "12px 14px", borderColor: "var(--status-warn)" } },
            el("div", { className: "cmp-group-lbl", style: { marginBottom: "8px" }, text: "请为 Excel 中未匹配的库环境指定本地数据源连接：" }),
            ...unresolved.map((envName) =>
              el(
                "div",
                { className: "cmp-group-row", style: { padding: "6px 0" } },
                el("span", { className: "mono", style: { fontWeight: "600", fontSize: "12.5px" }, text: envName }),
                el(
                  "select",
                  {
                    className: "mac-input input-xs",
                    style: { width: "260px" },
                    onChange: (e) => {
                      envMap[envName] = e.target.value;
                      runPreview(file);
                    },
                  },
                  el("option", { value: "", text: "请选择本地连接...", selected: !envMap[envName] }),
                  ...availConns.map((c) =>
                    el("option", {
                      value: c.connection_id,
                      text: `${c.name} (${c.db_type})`,
                      selected: envMap[envName] === c.connection_id,
                    })
                  )
                )
              )
            )
          )
        : null;

      previewEl = el(
        "div",
        { style: { display: "flex", flexDirection: "column", gap: "10px" } },
        unresBox,
        el(
          "div",
          { className: "cmp-sim-scroll", style: { maxHeight: "260px" } },
          ...envGroups.map((eg) =>
            el(
              "div",
              { className: "cmp-card", style: { marginBottom: "8px", padding: "12px 14px" } },
              el(
                "div",
                { style: { display: "flex", alignItems: "center", justifyContent: "space-between", gap: "8px", flexWrap: "wrap", marginBottom: "6px" } },
                el("span", { style: { fontWeight: "600", fontSize: "13px" }, text: eg.group_key }),
                el(
                  "div",
                  { style: { display: "flex", gap: "6px" } },
                  badge(`${eg.table_count} 表 / ${eg.row_count} 列`, "neutral"),
                  eg.unresolved_envs?.length
                    ? badge("待映射库环境", "warn")
                    : eg.will_create_link
                    ? badge("将自动新建库对", "info")
                    : badge(`归入：${eg.matched_link_name || "当前库对"}`, "success")
                )
              ),
              ...(eg.tables || []).map((t) =>
                el(
                  "div",
                  { className: "cmp-group-sub mono", style: { padding: "2px 0" }, text: `${t.source_schema}.${t.source_table} → ${t.target_schema}.${t.target_table} (${t.column_count} 列)` }
                )
              )
            )
          )
        ),
        el(
          "div",
          { style: { display: "flex", justifyContent: "flex-end", gap: "8px" } },
          el("button", {
            type: "button",
            className: "mac-btn mac-btn-sm",
            text: "重新选择",
            onClick: () => {
              file = null;
              preview = null;
              render();
            },
          }),
          el("button", {
            type: "button",
            className: "mac-btn mac-btn-sm mac-btn-primary",
            disabled: busy || unresolved.some((u) => !envMap[u]),
            text: busy ? "正在导入..." : `确认导入 (${preview.table_count} 表 / ${preview.row_count} 列)`,
            onClick: () => commitUpload(),
          })
        )
      );
    }

    clearEl(bodyMount, dlRow, dropzone, previewEl);
  };

  render();

  Modal.open({
    title: "映射模板与批量导入",
    body: bodyMount,
    footer: [el("button", { type: "button", className: "mac-btn", text: "关闭", onClick: () => Modal.close() })],
    width: "800px",
  });
}

/**
 * 6. 编辑当前表对基础配置（源/目标 Schema.表名 与过滤条件）
 */
export function openTablePairEditModal({ tableBinding, onSaved = null } = {}) {
  const draft = {
    source_schema: tableBinding?.source_schema || "",
    source_table: tableBinding?.source_table || "",
    target_schema: tableBinding?.target_schema || "",
    target_table: tableBinding?.target_table || "",
    filter_sql: tableBinding?.filter_sql || "",
  };

  const rowInput = (label, key, placeholder) =>
    el(
      "div",
      { className: "cmp-group-row" },
      el("div", { className: "cmp-group-lbl", text: label }),
      el("input", {
        className: "mac-input mono",
        style: { width: "290px" },
        placeholder,
        value: draft[key],
        onInput: (e) => {
          draft[key] = e.target.value.trim();
        },
      })
    );

  const body = el(
    "div",
    { style: { display: "flex", flexDirection: "column", gap: "4px" } },
    rowInput("来源 Schema", "source_schema", "如 ods"),
    rowInput("来源表名", "source_table", "如 t_cust_info"),
    rowInput("目标 Schema", "target_schema", "如 dwd"),
    rowInput("目标表名", "target_table", "如 dwd_cust_info"),
    rowInput("表级默认过滤条件", "filter_sql", "选填，如 etl_dt = '${biz_date}'")
  );

  Modal.open({
    title: "编辑表对配置",
    body,
    footer: [
      el("button", { type: "button", className: "mac-btn", text: "取消", onClick: () => Modal.close() }),
      el("button", {
        type: "button",
        className: "mac-btn mac-btn-primary",
        text: "保存配置",
        onClick: async () => {
          try {
            await comparatorApi.updatePairConfig(tableBinding.std_table_key, draft);
            Modal.close();
            Toast.success("表对配置已更新");
            onSaved?.();
          } catch (err) {
            Toast.error(err.message);
          }
        },
      }),
    ],
    width: "520px",
  });
}
