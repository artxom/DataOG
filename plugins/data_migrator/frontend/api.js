/**
 * Data.O.G「数据迁移」插件 API 客户端 (api.js)
 * 仅从平台底座 /js/core/http.js 导入通信原语。
 */

import { downloadApiFile, requestJson } from "/js/core/http.js";

const BASE = "/api/modules/data_migrator";

export const migratorApi = {
  overview: () => requestJson(`${BASE}/overview`),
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

  inspectArchive: (archivePath, verifyChecksums = false) =>
    requestJson(`${BASE}/archive/inspect`, {
      method: "POST",
      body: { archive_path: archivePath, verify_checksums: verifyChecksums },
    }),

  preflight: (payload) =>
    requestJson(`${BASE}/preflight`, {
      method: "POST",
      body: payload,
    }),

  startJob: (payload) =>
    requestJson(`${BASE}/jobs/start`, {
      method: "POST",
      body: payload,
    }),

  getJob: (jobId) => requestJson(`${BASE}/jobs/${encodeURIComponent(jobId)}`),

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
  downloadReceipt: (receiptId, fmt = "html") =>
    downloadApiFile(
      `${BASE}/receipts/${encodeURIComponent(receiptId)}/download?fmt=${encodeURIComponent(fmt)}`,
      `${receiptId}.${fmt}`
    ),

  listIndexBackups: (pendingOnly = false) =>
    requestJson(`${BASE}/index-backups?pending_only=${pendingOnly ? "true" : "false"}`),
  restoreIndexBackup: (backupId) =>
    requestJson(`${BASE}/index-backups/${encodeURIComponent(backupId)}/restore`, {
      method: "POST",
    }),
};
