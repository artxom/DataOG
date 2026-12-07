/**
 * 渤海银行模板导出插件专属前端 API 客户端 (api.js)
 * 严格仅从平台 /js/core/http.js 导入传输原语。
 */

import {
  downloadApiFile,
  requestJson,
  uploadFormData,
  withRequestOpts,
} from "/js/core/http.js";

const BASE = "/api/modules/cbhb";

export const cbhbApi = {
  overview: () => requestJson(`${BASE}/overview`, { cache: "no-store" }),

  schemaWorkspace: (connectionId, schemaName, includeViews = null) => {
    const params = new URLSearchParams({
      connection_id: connectionId,
      schema_name: schemaName,
    });
    if (includeViews !== null && includeViews !== undefined) {
      params.set("include_views", includeViews ? "true" : "false");
    }
    return requestJson(`${BASE}/schema-workspace?${params.toString()}`, { cache: "no-store" });
  },

  syncSchema: (payload, opts = {}) =>
    requestJson(`${BASE}/schema-sync`, withRequestOpts({ method: "POST", body: payload }, opts)),

  tableDetail: (connectionId, schemaName, tableName, forceRefresh = false) => {
    const params = new URLSearchParams({
      connection_id: connectionId,
      schema_name: schemaName,
      table_name: tableName,
      force_refresh: forceRefresh ? "true" : "false",
    });
    return requestJson(`${BASE}/table-detail?${params.toString()}`, { cache: "no-store" });
  },

  saveTableConfig: (payload) =>
    requestJson(`${BASE}/table-config`, { method: "PUT", body: payload }),

  batchUpdateTables: (payload) =>
    requestJson(`${BASE}/tables-batch-update`, { method: "POST", body: payload }),

  bulkSaveTables: (payload) =>
    requestJson(`${BASE}/tables-bulk-save`, { method: "POST", body: payload }),

  aiInferPreview: (payload, opts = {}) =>
    requestJson(`${BASE}/ai-infer-preview`, withRequestOpts({ method: "POST", body: payload }, opts)),

  aiAdopt: (payload) =>
    requestJson(`${BASE}/ai-adopt`, { method: "POST", body: payload }),

  listRelations: (connectionId, schemaName) => {
    const params = new URLSearchParams({
      connection_id: connectionId,
      schema_name: schemaName,
    });
    return requestJson(`${BASE}/relations?${params.toString()}`, { cache: "no-store" });
  },

  createRelation: (payload) =>
    requestJson(`${BASE}/relations`, { method: "POST", body: payload }),

  updateRelation: (relationId, payload) =>
    requestJson(`${BASE}/relations/${encodeURIComponent(relationId)}`, { method: "PUT", body: payload }),

  deleteRelation: (relationId) =>
    requestJson(`${BASE}/relations/${encodeURIComponent(relationId)}`, { method: "DELETE" }),

  getVocab: () => requestJson(`${BASE}/vocab`, { cache: "no-store" }),

  saveVocab: (vocab) =>
    requestJson(`${BASE}/vocab`, { method: "PUT", body: { vocab } }),

  resetVocab: () =>
    requestJson(`${BASE}/vocab/reset`, { method: "POST" }),

  saveSchemaSettings: (payload) =>
    requestJson(`${BASE}/schema-settings`, { method: "PUT", body: payload }),

  previewDdmImport: (
    file,
    {
      connectionId,
      schemaName,
      mergeMode = "overwrite",
      sourceSchema = "",
      matchScope = "matched_only",
      syncColumnOverrides = true,
      syncRelations = true,
    },
    opts = {}
  ) => {
    const fd = new FormData();
    fd.append("file", file);
    fd.append("connection_id", connectionId);
    fd.append("schema_name", schemaName);
    fd.append("merge_mode", mergeMode);
    if (sourceSchema) fd.append("source_schema", sourceSchema);
    fd.append("match_scope", matchScope);
    fd.append("sync_column_overrides", syncColumnOverrides ? "true" : "false");
    fd.append("sync_relations", syncRelations ? "true" : "false");
    return uploadFormData(`${BASE}/import-ddm-preview`, fd, opts);
  },

  importHistory: (
    file,
    {
      connectionId,
      schemaName,
      mergeMode = "fill_empty",
      sourceSchema = "",
      matchScope = "all",
      selectedTables = null,
      syncColumnOverrides = true,
      syncRelations = true,
      syncVocab = true,
      progressId = "",
    },
    opts = {}
  ) => {
    const fd = new FormData();
    fd.append("file", file);
    fd.append("connection_id", connectionId);
    fd.append("schema_name", schemaName);
    fd.append("merge_mode", mergeMode);
    if (sourceSchema) fd.append("source_schema", sourceSchema);
    if (matchScope) fd.append("match_scope", matchScope);
    if (Array.isArray(selectedTables)) {
      fd.append("selected_tables_json", JSON.stringify(selectedTables));
    }
    fd.append("sync_column_overrides", syncColumnOverrides ? "true" : "false");
    fd.append("sync_relations", syncRelations ? "true" : "false");
    fd.append("sync_vocab", syncVocab ? "true" : "false");
    if (progressId) fd.append("progress_id", progressId);
    return uploadFormData(`${BASE}/import-history`, fd, opts);
  },

  importDdm: (file, params, opts = {}) => cbhbApi.importHistory(file, params, opts),

  exportPreflight: (payload, opts = {}) =>
    requestJson(`${BASE}/export-preflight`, withRequestOpts({ method: "POST", body: payload }, opts)),

  exportExcel: (payload, { taskId = "", signal = undefined, fallbackName = "Model_4_export.xlsx" } = {}) =>
    downloadApiFile(`${BASE}/export-excel`, {
      method: "POST",
      body: payload,
      taskId,
      signal,
      fallbackName,
    }),
};
