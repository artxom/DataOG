/**
 * Data.O.G「数据迁移」插件 API 客户端 (api.js)
 * 仅从平台底座 /js/core/http.js 导入通信原语。
 */

import {
  downloadApiFile,
  isAbortError,
  requestJson,
  streamSseGet,
  uploadFormData,
  withRequestOpts,
} from "/js/core/http.js";

const BASE = "/api/modules/data_migrator";

export { isAbortError };

export const migratorApi = {
  overview: (opts = {}) => requestJson(`${BASE}/overview`, withRequestOpts({}, opts)),
  getCompareCatalog: (opts = {}) => requestJson(`${BASE}/compare/catalog`, withRequestOpts({}, opts)),
  importCompareSpecs: (payload) =>
    requestJson(`${BASE}/compare/import-specs`, {
      method: "POST",
      body: payload,
    }),
  getTargetCatalog: (connectionId, { schemaName = "", query = "", limit = 200 } = {}, opts = {}) => {
    const qs = new URLSearchParams({
      connection_id: String(connectionId || ""),
      schema_name: String(schemaName || ""),
      query: String(query || ""),
      limit: String(limit || 200),
    });
    return requestJson(`${BASE}/target/catalog?${qs.toString()}`, withRequestOpts({ trackInRing: false }, opts));
  },
  getTargetTableMeta: (connectionId, schemaName, tableName, opts = {}) => {
    const qs = new URLSearchParams({
      connection_id: String(connectionId || ""),
      schema_name: String(schemaName || ""),
      table_name: String(tableName || ""),
    });
    return requestJson(`${BASE}/target/table-meta?${qs.toString()}`, withRequestOpts({ trackInRing: false }, opts));
  },
  smartMatchColumns: (payload) =>
    requestJson(`${BASE}/mapping/smart-match`, {
      method: "POST",
      body: payload,
    }),
  browseCsv: () =>
    requestJson(`${BASE}/csv/browse`, {
      method: "POST",
    }),
  uploadCsv: (file, onUploadProgress = null) => {
    const fd = new FormData();
    fd.append("file", file, file?.name || "import.csv");
    return uploadFormData(`${BASE}/csv/upload`, fd, { onUploadProgress });
  },
  inspectCsv: (payload, opts = {}) =>
    requestJson(
      `${BASE}/csv/inspect`,
      withRequestOpts(
        {
          method: "POST",
          body: payload,
        },
        opts
      )
    ),
  smartMatchCsvColumns: (payload) =>
    requestJson(`${BASE}/csv/smart-match`, {
      method: "POST",
      body: payload,
    }),
  previewMappedCsv: (payload, opts = {}) =>
    requestJson(
      `${BASE}/csv/preview-mapped`,
      withRequestOpts(
        {
          method: "POST",
          body: payload,
        },
        opts
      )
    ),
  pickCsvExportOutput: (payload) =>
    requestJson(`${BASE}/csv-export/pick-output`, {
      method: "POST",
      body: payload,
    }),
  previewCsvExport: (payload, opts = {}) =>
    requestJson(
      `${BASE}/csv-export/preview`,
      withRequestOpts(
        {
          method: "POST",
          body: payload,
        },
        opts
      )
    ),
  revealCsvExportOutput: (payload) =>
    requestJson(`${BASE}/csv-export/reveal-output`, {
      method: "POST",
      body: payload,
    }),
  downloadCsvExport: (jobId, { part = null, fallbackName = "export.csv" } = {}) => {
    const qs = part !== null && part !== undefined && part !== "" ? `?part=${encodeURIComponent(part)}` : "";
    return downloadApiFile(`${BASE}/jobs/${encodeURIComponent(jobId)}/csv-export/download${qs}`, {
      fallbackName,
    });
  },
  listGuards: () => requestJson(`${BASE}/guards`),
  updateGuard: (connectionId, payload) =>
    requestJson(`${BASE}/guards/${encodeURIComponent(connectionId)}`, {
      method: "PUT",
      body: payload,
    }),

  getSidecar: () => requestJson(`${BASE}/sidecar`),
  updateSidecar: (payload) =>
    requestJson(`${BASE}/sidecar`, {
      method: "PUT",
      body: payload,
    }),
  uploadSidecar: (file, onUploadProgress = null) => {
    const fd = new FormData();
    fd.append("file", file, file?.name || "data-migrator-worker");
    return uploadFormData(`${BASE}/sidecar/upload`, fd, { onUploadProgress });
  },
  buildSidecar: () =>
    requestJson(`${BASE}/sidecar/build`, {
      method: "POST",
    }),
  getSidecarBuildStatus: (opts = {}) =>
    requestJson(`${BASE}/sidecar/build-status`, withRequestOpts({ trackInRing: false }, opts)),
  selftestSidecar: () =>
    requestJson(`${BASE}/sidecar/selftest`, {
      method: "POST",
    }),
  probeSidecarConnection: (connectionId) =>
    requestJson(`${BASE}/sidecar/probe-connection`, {
      method: "POST",
      body: { connection_id: connectionId },
    }),

  getDiagnosticSettings: () => requestJson(`${BASE}/diagnostic-settings`),
  updateDiagnosticSettings: (payload) =>
    requestJson(`${BASE}/diagnostic-settings`, {
      method: "PUT",
      body: payload,
    }),
  purgeDiagnosticTraces: (keepLatest = 0) =>
    requestJson(`${BASE}/diagnostic-traces?keep_latest=${encodeURIComponent(keepLatest)}`, {
      method: "DELETE",
    }),

  inspectArchive: (archivePath, verifyChecksums = false, opts = {}) =>
    requestJson(
      `${BASE}/archive/inspect`,
      withRequestOpts(
        {
          method: "POST",
          body: { archive_path: archivePath, verify_checksums: verifyChecksums },
        },
        opts
      )
    ),

  preflight: (payload, opts = {}) =>
    requestJson(
      `${BASE}/preflight`,
      withRequestOpts(
        {
          method: "POST",
          body: payload,
        },
        opts
      )
    ),

  startJob: (payload, opts = {}) =>
    requestJson(
      `${BASE}/jobs/start`,
      withRequestOpts(
        {
          method: "POST",
          body: payload,
        },
        opts
      )
    ),

  getJob: (jobId, opts = {}) =>
    requestJson(
      `${BASE}/jobs/${encodeURIComponent(jobId)}`,
      withRequestOpts({ trackInRing: false, cache: "no-store" }, opts)
    ),

  getJobDiagnosticLog: (jobId, { includeTrace = true, maxEvents = 4000, ...opts } = {}) => {
    const qs = new URLSearchParams({
      include_trace: includeTrace ? "true" : "false",
      max_events: String(maxEvents || 4000),
    });
    return requestJson(
      `${BASE}/jobs/${encodeURIComponent(jobId)}/diagnostic-log?${qs.toString()}`,
      withRequestOpts({ trackInRing: false, cache: "no-store" }, opts)
    );
  },

  downloadJobDiagnosticLog: (jobId, fmt = "log", scope = "all") => {
    const qs = new URLSearchParams({ fmt: String(fmt || "log"), scope: String(scope || "all") });
    const suffix = scope === "slow_errors" ? "_slow_errors" : "";
    return downloadApiFile(
      `${BASE}/jobs/${encodeURIComponent(jobId)}/diagnostic-log/download?${qs.toString()}`,
      { fallbackName: `${jobId}_diagnostic${suffix}.${fmt}` }
    );
  },

  streamJobEvents: (jobId, { signal = undefined, onEvent = null } = {}) =>
    streamSseGet(`${BASE}/jobs/${encodeURIComponent(jobId)}/events`, {
      signal,
      onEvent,
      trackInRing: false,
    }),

  stopJob: (jobId, mode = "graceful") =>
    requestJson(`${BASE}/jobs/${encodeURIComponent(jobId)}/stop`, {
      method: "POST",
      body: { mode },
    }),

  resumeJob: (jobId, mode = "unfinished") =>
    requestJson(`${BASE}/jobs/${encodeURIComponent(jobId)}/resume`, {
      method: "POST",
      body: { mode },
    }),

  reconcile: (payload) =>
    requestJson(`${BASE}/reconcile`, {
      method: "POST",
      body: payload,
    }),

  listPlans: () => requestJson(`${BASE}/plans`),
  savePlan: (payload) =>
    requestJson(`${BASE}/plans`, {
      method: "POST",
      body: payload,
    }),
  deletePlan: (planId) =>
    requestJson(`${BASE}/plans/${encodeURIComponent(planId)}`, {
      method: "DELETE",
    }),
  runPlan: (planId, variables = {}) =>
    requestJson(`${BASE}/plans/${encodeURIComponent(planId)}/run`, {
      method: "POST",
      body: { variables },
    }),
  refreshPlanCompare: (planId) =>
    requestJson(`${BASE}/plans/${encodeURIComponent(planId)}/refresh-compare`, {
      method: "POST",
    }),
  exportPlanCli: (planId) =>
    requestJson(`${BASE}/plans/${encodeURIComponent(planId)}/cli-export`),
  updateSchedule: (planId, payload) =>
    requestJson(`${BASE}/plans/${encodeURIComponent(planId)}/schedule`, {
      method: "PUT",
      body: payload,
    }),

  listReceipts: (limit = 60, actionType = "") =>
    requestJson(
      `${BASE}/receipts?limit=${encodeURIComponent(limit)}&action_type=${encodeURIComponent(actionType)}`
    ),
  downloadReceipt: (receiptId, fmt = "html", scope = "all") => {
    const qs = new URLSearchParams({ fmt: String(fmt || "html"), scope: String(scope || "all") });
    const suffix = scope === "slow_errors" ? "_slow_errors" : "";
    return downloadApiFile(
      `${BASE}/receipts/${encodeURIComponent(receiptId)}/download?${qs.toString()}`,
      { fallbackName: `${receiptId}${suffix}.${fmt}` }
    );
  },

  listIndexBackups: (pendingOnly = false) =>
    requestJson(`${BASE}/index-backups?pending_only=${pendingOnly ? "true" : "false"}`),
  restoreIndexBackup: (backupId) =>
    requestJson(`${BASE}/index-backups/${encodeURIComponent(backupId)}/restore`, {
      method: "POST",
    }),
};
