/**
 * Data.O.G 数据探查与在线编辑模块独立 API 客户端 (/api/modules/data_explorer)
 */

import { requestJson, withRequestOpts } from "../core/http.js";

export const explorerApi = {
  listSessions: (connectionId = "") => {
    const qs = connectionId ? `?connection_id=${encodeURIComponent(connectionId)}` : "";
    return requestJson(`/api/modules/data_explorer/sessions${qs}`);
  },
  createSession: (payload) =>
    requestJson("/api/modules/data_explorer/sessions", { method: "POST", body: payload }),
  getSession: (sessionId) =>
    requestJson(`/api/modules/data_explorer/sessions/${encodeURIComponent(sessionId)}`),
  updateSession: (sessionId, payload) =>
    requestJson(`/api/modules/data_explorer/sessions/${encodeURIComponent(sessionId)}`, {
      method: "PATCH",
      body: payload,
    }),
  deleteSession: (sessionId, connectionId = "") => {
    const qs = connectionId ? `?connection_id=${encodeURIComponent(connectionId)}` : "";
    return requestJson(
      `/api/modules/data_explorer/sessions/${encodeURIComponent(sessionId)}${qs}`,
      { method: "DELETE" }
    );
  },
  explore: (payload, opts = {}) =>
    requestJson(
      "/api/modules/data_explorer/explore",
      withRequestOpts({ method: "POST", body: payload }, opts)
    ),

  // 在线数据编辑、分页筛选、4 位数字验证码与变更回滚审计
  browseTable: (payload, opts = {}) =>
    requestJson(
      "/api/modules/data_explorer/editor/browse",
      withRequestOpts({ method: "POST", body: payload }, opts)
    ),
  queryEditableSql: (payload, opts = {}) =>
    requestJson(
      "/api/modules/data_explorer/editor/query",
      withRequestOpts({ method: "POST", body: payload }, opts)
    ),
  previewEdits: (payload) =>
    requestJson("/api/modules/data_explorer/editor/preview-changes", {
      method: "POST",
      body: payload,
    }),
  issueChallenge: (payload) =>
    requestJson("/api/modules/data_explorer/editor/challenge", {
      method: "POST",
      body: payload,
    }),
  commitEdits: (payload, opts = {}) =>
    requestJson(
      "/api/modules/data_explorer/editor/commit",
      withRequestOpts({ method: "POST", body: payload }, opts)
    ),
  listEditLogs: ({ connectionId = "", schemaName = "", tableName = "", limit = 80 } = {}) => {
    const sp = new URLSearchParams();
    if (connectionId) sp.set("connection_id", connectionId);
    if (schemaName) sp.set("schema_name", schemaName);
    if (tableName) sp.set("table_name", tableName);
    if (limit) sp.set("limit", String(limit));
    const qs = sp.toString();
    return requestJson(`/api/modules/data_explorer/editor/logs${qs ? `?${qs}` : ""}`, {
      cache: "no-store",
    });
  },
  getEditLogDetail: (batchId) =>
    requestJson(`/api/modules/data_explorer/editor/logs/${encodeURIComponent(batchId)}`, {
      cache: "no-store",
    }),
  rollbackEditBatch: (batchId, payload, opts = {}) =>
    requestJson(
      `/api/modules/data_explorer/editor/logs/${encodeURIComponent(batchId)}/rollback`,
      withRequestOpts({ method: "POST", body: payload }, opts)
    ),

  // 跨库分区表透视、数据分布与倾斜分析
  inspectPartitions: (payload, opts = {}) =>
    requestJson(
      "/api/modules/data_explorer/partitions/inspect",
      withRequestOpts({ method: "POST", body: payload }, opts)
    ),
  profileColumnDistribution: (payload, opts = {}) =>
    requestJson(
      "/api/modules/data_explorer/partitions/profile-column",
      withRequestOpts({ method: "POST", body: payload }, opts)
    ),
  scanSchemaPartitions: (payload, opts = {}) =>
    requestJson(
      "/api/modules/data_explorer/partitions/scan-schema",
      withRequestOpts({ method: "POST", body: payload }, opts)
    ),
};
