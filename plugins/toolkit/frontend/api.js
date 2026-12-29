/**
 * 便利工具箱专属前端 API 客户端 (api.js)
 * 严格仅从平台 /js/core/http.js 导入传输原语。
 */

import { downloadApiFile, requestJson, withRequestOpts } from "/js/core/http.js";

const BASE = "/api/modules/toolkit";

export const toolkitApi = {
  overview: () => requestJson(`${BASE}/overview`, { cache: "no-store" }),

  listTools: () => requestJson(`${BASE}/tools`, { cache: "no-store" }),

  suggestDateColumns: (connectionId, tables = []) =>
    requestJson(`${BASE}/tools/copy-date/suggest-columns`, {
      method: "POST",
      body: { connection_id: connectionId, tables },
    }),

  planCopyDate: (payload, opts = {}) =>
    requestJson(
      `${BASE}/tools/copy-date/plan`,
      withRequestOpts({ method: "POST", body: payload }, opts)
    ),

  executeCopyDate: (payload, opts = {}) => {
    const { asyncMode = true, ...reqOpts } = opts || {};
    const qs = asyncMode ? "?async_mode=true" : "";
    return requestJson(
      `${BASE}/tools/copy-date/execute${qs}`,
      withRequestOpts({ method: "POST", body: payload }, reqOpts)
    );
  },

  getCopyDateProgress: (taskId, runId = "") => {
    const cleanRunId = String(runId || "").trim();
    const qs = cleanRunId ? `?run_id=${encodeURIComponent(cleanRunId)}` : "";
    return requestJson(`${BASE}/tools/copy-date/progress/${encodeURIComponent(taskId)}${qs}`, {
      cache: "no-store",
      trackInRing: false,
    });
  },

  scanKillLock: (payload, opts = {}) =>
    requestJson(
      `${BASE}/tools/kill-lock/scan`,
      withRequestOpts({ method: "POST", body: payload }, opts)
    ),

  executeKillLock: (payload, opts = {}) =>
    requestJson(
      `${BASE}/tools/kill-lock/execute`,
      withRequestOpts({ method: "POST", body: payload }, opts)
    ),

  getKillLockProgress: (taskId) =>
    requestJson(`${BASE}/tools/kill-lock/progress/${encodeURIComponent(taskId)}`, {
      cache: "no-store",
      trackInRing: false,
    }),

  planDdlSync: (payload, opts = {}) =>
    requestJson(
      `${BASE}/tools/ddl-sync/plan`,
      withRequestOpts({ method: "POST", body: payload }, opts)
    ),

  executeDdlSync: (payload, opts = {}) => {
    const { asyncMode = true, ...reqOpts } = opts || {};
    const qs = asyncMode ? "?async_mode=true" : "";
    return requestJson(
      `${BASE}/tools/ddl-sync/execute${qs}`,
      withRequestOpts({ method: "POST", body: payload }, reqOpts)
    );
  },

  getDdlSyncProgress: (taskId, runId = "") => {
    const cleanRunId = String(runId || "").trim();
    const qs = cleanRunId ? `?run_id=${encodeURIComponent(cleanRunId)}` : "";
    return requestJson(`${BASE}/tools/ddl-sync/progress/${encodeURIComponent(taskId)}${qs}`, {
      cache: "no-store",
      trackInRing: false,
    });
  },

  listDdlBackups: (payload) =>
    requestJson(`${BASE}/tools/ddl-sync/backups/list`, {
      method: "POST",
      body: payload,
    }),

  cleanupDdlBackups: (payload, opts = {}) =>
    requestJson(
      `${BASE}/tools/ddl-sync/backups/cleanup`,
      withRequestOpts({ method: "POST", body: payload }, opts)
    ),

  listDdlSnapshots: (limit = 50) =>
    requestJson(`${BASE}/tools/ddl-sync/snapshots?limit=${encodeURIComponent(String(limit))}`, {
      cache: "no-store",
    }),

  getDdlSnapshot: (snapshotId) =>
    requestJson(`${BASE}/tools/ddl-sync/snapshots/${encodeURIComponent(snapshotId)}`, {
      cache: "no-store",
    }),

  importDdlSnapshot: (payload) =>
    requestJson(`${BASE}/tools/ddl-sync/snapshots/import`, {
      method: "POST",
      body: payload,
    }),

  deleteDdlSnapshot: (snapshotId) =>
    requestJson(`${BASE}/tools/ddl-sync/snapshots/${encodeURIComponent(snapshotId)}`, {
      method: "DELETE",
    }),

  exportDdlSnapshot: (snapshotId, fmt = "sql") =>
    downloadApiFile(
      `${BASE}/tools/ddl-sync/snapshots/${encodeURIComponent(snapshotId)}/export?fmt=${encodeURIComponent(fmt)}`,
      { fallbackName: `ddl_snapshot_${snapshotId}.${fmt}` }
    ),

  listAuditRuns: ({
    toolId = "",
    connectionId = "",
    status = "",
    keyword = "",
    page = 1,
    pageSize = 30,
  } = {}) => {
    const qs = new URLSearchParams({
      page: String(page),
      page_size: String(pageSize),
    });
    if (toolId) qs.set("tool_id", toolId);
    if (connectionId) qs.set("connection_id", connectionId);
    if (status) qs.set("status", status);
    if (keyword) qs.set("keyword", keyword);
    return requestJson(`${BASE}/audit/runs?${qs.toString()}`, { cache: "no-store" });
  },

  getAuditRun: (runId) =>
    requestJson(`${BASE}/audit/runs/${encodeURIComponent(runId)}`, { cache: "no-store" }),

  terminateAuditRun: (runId) =>
    requestJson(`${BASE}/audit/runs/${encodeURIComponent(runId)}/terminate`, {
      method: "POST",
    }),

  abortTask: (taskId, { keepalive = false } = {}) => {
    const id = String(taskId || "").trim();
    if (!id) return Promise.resolve({ ok: false });
    const url = `${BASE}/tasks/${encodeURIComponent(id)}/abort`;
    if (keepalive) {
      try {
        return fetch(url, {
          method: "POST",
          keepalive: true,
          headers: { "Content-Type": "application/json" },
        }).catch(() => {});
      } catch (_err) {
        return Promise.resolve();
      }
    }
    return requestJson(url, { method: "POST" });
  },

  exportAuditRun: (runId, fmt = "xlsx") =>
    downloadApiFile(
      `${BASE}/audit/runs/${encodeURIComponent(runId)}/export?fmt=${encodeURIComponent(fmt)}`,
      { fallbackName: `toolkit_audit_${runId}.${fmt}` }
    ),

  listPresets: (toolId = "") => {
    const qs = toolId ? `?tool_id=${encodeURIComponent(toolId)}` : "";
    return requestJson(`${BASE}/presets${qs}`, { cache: "no-store" });
  },

  savePreset: (payload) =>
    requestJson(`${BASE}/presets`, { method: "POST", body: payload }),

  deletePreset: (presetId) =>
    requestJson(`${BASE}/presets/${encodeURIComponent(presetId)}`, { method: "DELETE" }),

  aiAssistParams: (instruction, connectionId = "") =>
    requestJson(`${BASE}/ai/assist-params`, {
      method: "POST",
      body: { instruction, connection_id: connectionId },
    }),

  aiAnalyzePlan: (planResult) =>
    requestJson(`${BASE}/ai/analyze-plan`, {
      method: "POST",
      body: { plan_result: planResult },
    }),

  aiDiagnoseRun: (runId) =>
    requestJson(`${BASE}/ai/diagnose-run`, {
      method: "POST",
      body: { run_id: runId },
    }),
};
