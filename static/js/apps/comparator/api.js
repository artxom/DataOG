/**
 * Data.O.G v5.0.0「数据比对」独立应用 API 客户端 (apps/comparator/api.js)
 * 严格遵循零耦合隔离规范：仅依赖 core/http.js。
 */

import {
  downloadApiFile,
  requestJson,
  streamSseGet,
  uploadFormData,
  withRequestOpts,
} from "../../core/http.js";

const BASE = "/api/modules/cross_comparator";

export const comparatorApi = {
  // 总览与轻量表对加载
  getOverview: (
    {
      tableKey = "",
      linkId = "",
      forceRefresh = false,
      sourceSchema = "",
      sourceTable = "",
      targetSchema = "",
      targetTable = "",
      sourceFormatProfile = "AUTO",
      targetFormatProfile = "AUTO",
    } = {},
    opts = {}
  ) => {
    const qs = new URLSearchParams();
    if (tableKey) qs.set("table_key", tableKey);
    if (linkId) qs.set("link_id", linkId);
    if (forceRefresh) qs.set("force_refresh", "true");
    if (sourceSchema) qs.set("source_schema", sourceSchema);
    if (sourceTable) qs.set("source_table", sourceTable);
    if (targetSchema) qs.set("target_schema", targetSchema);
    if (targetTable) qs.set("target_table", targetTable);
    if (sourceFormatProfile) qs.set("source_format_profile", sourceFormatProfile);
    if (targetFormatProfile) qs.set("target_format_profile", targetFormatProfile);
    return requestJson(`${BASE}/overview?${qs.toString()}`, withRequestOpts({ cache: "no-store" }, opts));
  },

  comparePair: (
    {
      tableKey = "",
      forceRefresh = false,
      sourceSchema = "",
      sourceTable = "",
      targetSchema = "",
      targetTable = "",
      sourceFormatProfile = "AUTO",
      targetFormatProfile = "AUTO",
      sourceConnectionId = "",
      targetConnectionId = "",
    } = {},
    opts = {}
  ) => {
    const qs = new URLSearchParams();
    if (tableKey) qs.set("table_key", tableKey);
    if (forceRefresh) qs.set("force_refresh", "true");
    if (sourceSchema) qs.set("source_schema", sourceSchema);
    if (sourceTable) qs.set("source_table", sourceTable);
    if (targetSchema) qs.set("target_schema", targetSchema);
    if (targetTable) qs.set("target_table", targetTable);
    if (sourceFormatProfile) qs.set("source_format_profile", sourceFormatProfile);
    if (targetFormatProfile) qs.set("target_format_profile", targetFormatProfile);
    if (sourceConnectionId) qs.set("source_connection_id", sourceConnectionId);
    if (targetConnectionId) qs.set("target_connection_id", targetConnectionId);
    return requestJson(`${BASE}/compare-pair?${qs.toString()}`, withRequestOpts({ cache: "no-store" }, opts));
  },

  // 链路 CRUD
  listLinks: () => requestJson(`${BASE}/links`, { cache: "no-store" }),
  createLink: (payload) => requestJson(`${BASE}/links`, { method: "POST", body: payload }),
  updateLink: (linkId, payload) =>
    requestJson(`${BASE}/links/${encodeURIComponent(linkId)}`, { method: "PUT", body: payload }),
  activateLink: (linkId) =>
    requestJson(`${BASE}/links/${encodeURIComponent(linkId)}/activate`, { method: "POST" }),
  deleteLink: (linkId, deletePairs = false) =>
    requestJson(
      `${BASE}/links/${encodeURIComponent(linkId)}?delete_pairs=${deletePairs ? "true" : "false"}`,
      { method: "DELETE" }
    ),

  // 表对管理、未归属收件箱与相似度智能配对
  listLinkPairs: (linkId) =>
    requestJson(`${BASE}/links/${encodeURIComponent(linkId)}/pairs`, { cache: "no-store" }),
  listUnassignedPairs: () =>
    requestJson(`${BASE}/pairs/unassigned`, { cache: "no-store" }),
  batchMovePairs: (payload) =>
    requestJson(`${BASE}/pairs/batch-move`, { method: "POST", body: payload }),
  autoAssignUnassignedPairs: (tableKeys = null) =>
    requestJson(`${BASE}/pairs/auto-assign`, {
      method: "POST",
      body: tableKeys ? { table_keys: tableKeys } : {},
    }),
  batchDeletePairs: (tableKeys) =>
    requestJson(`${BASE}/pairs/batch-delete`, {
      method: "POST",
      body: { table_keys: tableKeys },
    }),
  suggestPairs: (linkId, payload = {}) =>
    requestJson(`${BASE}/links/${encodeURIComponent(linkId)}/pairs/suggest`, {
      method: "POST",
      body: payload,
    }),
  batchCreatePairs: (linkId, pairs) =>
    requestJson(`${BASE}/links/${encodeURIComponent(linkId)}/pairs/batch`, {
      method: "POST",
      body: { pairs },
    }),
  updatePairConfig: (tableKey, payload) =>
    requestJson(`${BASE}/pairs/${encodeURIComponent(tableKey)}/config`, {
      method: "PUT",
      body: payload,
    }),
  deletePair: (tableKey) =>
    requestJson(`${BASE}/pairs/${encodeURIComponent(tableKey)}`, { method: "DELETE" }),
  autoMatchColumns: (payload) =>
    requestJson(`${BASE}/pairs/auto-match`, { method: "POST", body: payload }),

  savePairings: (payload, opts = {}) =>
    requestJson(`${BASE}/pairings/save`, withRequestOpts({ method: "POST", body: payload }, opts)),

  // 结构比对导出 & 联动数据标准
  downloadStructureReportXlsx: ({ onlyBoundTables = true } = {}, opts = {}) =>
    downloadApiFile(
      `${BASE}/report.xlsx?only_bound_tables=${onlyBoundTables ? "true" : "false"}`,
      withRequestOpts({ fallbackName: "DataOG_结构比对报告.xlsx" }, opts)
    ),
  downloadStructureReportHtml: ({ onlyBoundTables = true } = {}, opts = {}) =>
    downloadApiFile(
      `${BASE}/report.html?only_bound_tables=${onlyBoundTables ? "true" : "false"}`,
      withRequestOpts({ fallbackName: "DataOG_结构比对离线报告.html" }, opts)
    ),
  pushToMigrator: (payload = {}, opts = {}) =>
    requestJson(`${BASE}/push-to-migrator`, withRequestOpts({ method: "POST", body: payload }, opts)),

  // 阶段一：四级库环境 Excel 映射模板与导入
  downloadPairingTemplate: ({
    tableKey = "",
    sourceSchema = "",
    sourceTable = "",
    targetSchema = "",
    targetTable = "",
    linkId = "",
    exportLinkAll = false,
  } = {}) => {
    const qs = new URLSearchParams();
    if (tableKey) qs.set("table_key", tableKey);
    if (sourceSchema) qs.set("source_schema", sourceSchema);
    if (sourceTable) qs.set("source_table", sourceTable);
    if (targetSchema) qs.set("target_schema", targetSchema);
    if (targetTable) qs.set("target_table", targetTable);
    if (linkId) qs.set("link_id", linkId);
    if (exportLinkAll) qs.set("export_link_all", "true");
    return downloadApiFile(`${BASE}/pairings/template.xlsx?${qs.toString()}`, {
      fallbackName: "DataOG_跨环境字段映射模板.xlsx",
    });
  },
  previewPairingsExcel: (file, linkId = "", envMap = null) => {
    const fd = new FormData();
    fd.append("file", file);
    if (linkId) fd.append("link_id", linkId);
    if (envMap && Object.keys(envMap).length) {
      fd.append("env_map_json", JSON.stringify(envMap));
    }
    return uploadFormData(`${BASE}/pairings/preview`, fd);
  },
  uploadPairingsExcel: (file, { linkId = "", progressId = "", envMap = null } = {}) => {
    const fd = new FormData();
    fd.append("file", file);
    if (linkId) fd.append("link_id", linkId);
    if (progressId) fd.append("progress_id", progressId);
    if (envMap && Object.keys(envMap).length) {
      fd.append("env_map_json", JSON.stringify(envMap));
    }
    return uploadFormData(`${BASE}/pairings/upload`, fd);
  },

  // 白名单与参数解析
  listWhitelistPresets: () => requestJson(`${BASE}/whitelist/presets`, { cache: "no-store" }),
  extractFilterParams: (filters) =>
    requestJson(`${BASE}/filters/extract-params`, { method: "POST", body: { filters } }),

  // 全量数据核对引擎
  startReconcileRun: (payload) =>
    requestJson(`${BASE}/reconcile/runs`, { method: "POST", body: payload }),
  listReconcileRuns: ({ linkId = "", limit = 50 } = {}) => {
    const qs = new URLSearchParams({ limit: String(limit || 50) });
    if (linkId) qs.set("link_id", linkId);
    return requestJson(`${BASE}/reconcile/runs?${qs.toString()}`, { cache: "no-store" });
  },
  getReconcileRun: (runId) =>
    requestJson(`${BASE}/reconcile/runs/${encodeURIComponent(runId)}`, { cache: "no-store" }),
  streamReconcileRun: (runId, { signal = undefined, onEvent = null } = {}) =>
    streamSseGet(`${BASE}/reconcile/runs/${encodeURIComponent(runId)}/stream`, { signal, onEvent }),
  cancelReconcileRun: (runId) =>
    requestJson(`${BASE}/reconcile/runs/${encodeURIComponent(runId)}/cancel`, { method: "POST" }),
  deleteReconcileRun: (runId) =>
    requestJson(`${BASE}/reconcile/runs/${encodeURIComponent(runId)}`, { method: "DELETE" }),
  downloadReconcileXlsx: (runId, batchCode = "") =>
    downloadApiFile(`${BASE}/reconcile/runs/${encodeURIComponent(runId)}/export.xlsx`, {
      fallbackName: `DataOG_数据核对回执_${batchCode || runId}.xlsx`,
    }),
  downloadReconcileHtml: (runId, batchCode = "") =>
    downloadApiFile(`${BASE}/reconcile/runs/${encodeURIComponent(runId)}/export.html`, {
      fallbackName: `DataOG_数据核对离线回执_${batchCode || runId}.html`,
    }),

  // 阶段二：存储过程 / SQL 代码血缘 AI 解析与追问
  listLineageSessions: ({ linkId = "", limit = 30 } = {}) => {
    const qs = new URLSearchParams({ limit: String(limit || 30) });
    if (linkId) qs.set("link_id", linkId);
    return requestJson(`${BASE}/lineage/sessions?${qs.toString()}`, { cache: "no-store" });
  },
  createLineageSession: (payload, opts = {}) =>
    requestJson(`${BASE}/lineage/sessions`, withRequestOpts({ method: "POST", body: payload }, opts)),
  getLineageSession: (sessionId) =>
    requestJson(`${BASE}/lineage/sessions/${encodeURIComponent(sessionId)}`, { cache: "no-store" }),
  supplyLineageScript: (sessionId, payload, opts = {}) =>
    requestJson(
      `${BASE}/lineage/sessions/${encodeURIComponent(sessionId)}/supply`,
      withRequestOpts({ method: "POST", body: payload }, opts)
    ),
  markLineageTerminal: (sessionId, tableRef) =>
    requestJson(`${BASE}/lineage/sessions/${encodeURIComponent(sessionId)}/terminal`, {
      method: "POST",
      body: { table_ref: tableRef },
    }),
  followupLineage: (sessionId, payload, opts = {}) =>
    requestJson(
      `${BASE}/lineage/sessions/${encodeURIComponent(sessionId)}/followup`,
      withRequestOpts({ method: "POST", body: payload }, opts)
    ),
  commitLineageSession: (sessionId, payload = {}) =>
    requestJson(`${BASE}/lineage/sessions/${encodeURIComponent(sessionId)}/commit`, {
      method: "POST",
      body: payload,
    }),
  deleteLineageSession: (sessionId) =>
    requestJson(`${BASE}/lineage/sessions/${encodeURIComponent(sessionId)}`, { method: "DELETE" }),
};
