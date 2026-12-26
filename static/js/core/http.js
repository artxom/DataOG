/**
 * Data.O.G 前端统一 HTTP 通信原语 (http.js)
 *
 * 3.0 新模块开发规范：新业务模块仅从本文件导入传输原语 (`requestJson` / `uploadFormData` /
 * `downloadApiFile` / `withRequestOpts` / `isAbortError`) 并在自身目录维护独立 API 客户端，
 * 严禁继续向 `core/platform_api.js` 堆积业务模块端点。
 */

import { downloadBlob } from "./dom.js";
import { perfMonitor } from "./perf_monitor.js";

const _httpActivityHooks = {
  onStart: null,
  onEnd: null,
  getActiveApp: null,
};

const PASSIVE_ACTIVITY_PATH_PREFIXES = [
  "/api/platform/activity",
  "/api/platform/tasks",
  "/api/platform/import-progress",
  "/api/platform/vcs/status",
  "/api/platform/vcs/progress",
  "/api/platform/diagnostics/ping",
  "/api/platform/auth/status",
  "/api/platform/logs",
  "/api/platform/bootstrap",
  "/api/platform/wiki/status",
  "/api/platform/updates/status",
  "/api/health",
  "/health",
];

/**
 * 注册全局 HTTP 活动感知钩子（零循环依赖，由 activity_hub.js / main.js 注入）
 * @param {{ onStart?: Function | null, onEnd?: Function | null, getActiveApp?: Function | null }} hooks
 */
export function registerHttpActivityHooks(hooks = {}) {
  if (!hooks || typeof hooks !== "object") return;
  if ("onStart" in hooks) {
    _httpActivityHooks.onStart = typeof hooks.onStart === "function" ? hooks.onStart : null;
  }
  if ("onEnd" in hooks) {
    _httpActivityHooks.onEnd = typeof hooks.onEnd === "function" ? hooks.onEnd : null;
  }
  if ("getActiveApp" in hooks) {
    _httpActivityHooks.getActiveApp =
      typeof hooks.getActiveApp === "function" ? hooks.getActiveApp : null;
  }
}

function _normalizePathname(rawUrl) {
  const s = String(rawUrl || "").trim();
  if (!s) return "/";
  try {
    return new URL(s, "http://127.0.0.1").pathname || "/";
  } catch (_e) {
    const q = s.indexOf("?");
    return q >= 0 ? s.slice(0, q) : s;
  }
}

function _shouldTrackHttpActivity(url, trackInRing) {
  if (trackInRing === false) return false;
  const pathname = _normalizePathname(url);
  if (!pathname.startsWith("/api/")) return false;
  for (const prefix of PASSIVE_ACTIVITY_PATH_PREFIXES) {
    if (pathname === prefix || pathname.startsWith(`${prefix}/`)) {
      return false;
    }
  }
  return true;
}

function _inferSourceAppFromUrl(url) {
  const pathname = _normalizePathname(url);
  const modMatch = pathname.match(/^\/api\/(?:modules|plugins)\/([a-zA-Z0-9_-]+)/);
  if (modMatch && modMatch[1]) {
    return modMatch[1].toLowerCase();
  }
  try {
    const active = _httpActivityHooks.getActiveApp?.();
    return active ? String(active).trim().toLowerCase() : "";
  } catch (_e) {
    return "";
  }
}

function _getHeaderCaseInsensitive(headers, targetName) {
  if (!headers || typeof headers !== "object") return "";
  const low = targetName.toLowerCase();
  for (const [k, v] of Object.entries(headers)) {
    if (String(k).toLowerCase() === low && v !== undefined && v !== null) {
      return String(v);
    }
  }
  return "";
}

function _attachDataogAppHeader(headers, url) {
  if (!headers || typeof headers !== "object") return;
  if (_getHeaderCaseInsensitive(headers, "X-DataOG-App")) return;
  let activeApp = "";
  try {
    activeApp = String(_httpActivityHooks.getActiveApp?.() || "").trim().toLowerCase();
  } catch (_e) {
    activeApp = "";
  }
  if (!activeApp) {
    activeApp = _inferSourceAppFromUrl(url);
  }
  if (activeApp) {
    headers["X-DataOG-App"] = activeApp;
  }
}

function _notifyHttpStart(reqId, { method, url, kind, taskId = "", trackInRing = true }) {
  if (!_httpActivityHooks.onStart || !_shouldTrackHttpActivity(url, trackInRing)) return false;
  const upperMethod = String(method || "GET").toUpperCase();
  const isStreaming = kind === "sse_post" || kind === "sse_get";
  const isMutating =
    ["POST", "PUT", "PATCH", "DELETE"].includes(upperMethod) ||
    kind === "xhr_upload" ||
    kind === "fetch_upload" ||
    kind === "download";
  try {
    _httpActivityHooks.onStart({
      reqId,
      method: upperMethod,
      url: _normalizePathname(url),
      rawUrl: String(url || ""),
      kind,
      taskId: String(taskId || "").trim(),
      sourceApp: _inferSourceAppFromUrl(url),
      isStreaming,
      isMutating,
      startedAt: Date.now(),
    });
    return true;
  } catch (_e) {
    return false;
  }
}

function _notifyHttpEnd(reqId, tracked, { ok = true, status = 0, error = "" } = {}) {
  if (!tracked || !_httpActivityHooks.onEnd) return;
  try {
    _httpActivityHooks.onEnd({
      reqId,
      ok: Boolean(ok),
      status: Number(status || 0),
      error: ok ? "" : String(error || ""),
      endedAt: Date.now(),
    });
  } catch (_e) {
    // 忽略活动钩子异常，绝不影响业务请求
  }
}

async function parseJsonOrThrow(resp) {
  let payload = null;
  const ct = resp.headers.get("content-type") || "";
  if (ct.includes("application/json")) {
    payload = await resp.json();
  } else {
    const txt = await resp.text();
    try {
      payload = JSON.parse(txt);
    } catch (_e) {
      payload = { ok: resp.ok, error: txt || `HTTP ${resp.status}` };
    }
  }
  if (!resp.ok || (payload && payload.ok === false)) {
    if (
      resp.status === 401 ||
      (payload && payload.code === "LICENSE_REQUIRED")
    ) {
      if (typeof window !== "undefined" && typeof window.dispatchEvent === "function") {
        window.dispatchEvent(
          new CustomEvent("dataog:auth-required", { detail: payload || {} })
        );
      }
    }
    const msg =
      (payload && (payload.error || payload.detail || payload.message)) ||
      `请求失败 (HTTP ${resp.status})`;
    const err = new Error(typeof msg === "string" ? msg : JSON.stringify(msg));
    err.status = resp.status;
    err.data = payload;
    err.payload = payload;
    err.code = payload?.code || "";
    err.detail = payload?.detail || payload?.error || (typeof msg === "string" ? msg : "");
    err._headers = resp.headers || null;
    throw err;
  }
  return payload;
}

export function withRequestOpts(base = {}, opts = {}) {
  const next = { ...base };
  if (opts && typeof opts === "object") {
    if (opts.signal !== undefined) next.signal = opts.signal;
    if (opts.taskId) next.taskId = opts.taskId;
    if (opts.cache !== undefined && next.cache === undefined) next.cache = opts.cache;
    if (opts.trackInRing !== undefined) next.trackInRing = opts.trackInRing;
  }
  return next;
}

export function isAbortError(err) {
  return Boolean(
    err && (err.name === "AbortError" || String(err.message || "").includes("AbortError"))
  );
}

export async function requestJson(
  url,
  {
    method = "GET",
    body = undefined,
    headers = undefined,
    cache = undefined,
    signal = undefined,
    taskId = "",
    trackInRing = true,
  } = {}
) {
  const opts = {
    method,
    headers: { Accept: "application/json", ...(headers && typeof headers === "object" ? headers : {}) },
  };
  if (cache) {
    opts.cache = cache;
  }
  if (signal) {
    opts.signal = signal;
  }
  const normalizedTaskId = taskId ? String(taskId).trim() : "";
  if (normalizedTaskId) {
    opts.headers["X-Task-Id"] = normalizedTaskId;
  }
  _attachDataogAppHeader(opts.headers, url);
  if (body !== undefined) {
    if (!_getHeaderCaseInsensitive(opts.headers, "Content-Type")) {
      opts.headers["Content-Type"] = "application/json";
    }
    opts.body = typeof body === "string" ? body : JSON.stringify(body);
  }
  const reqId = perfMonitor.beginRequest({ method, url, kind: "fetch", trackInRing });
  const activityTracked = _notifyHttpStart(reqId, {
    method,
    url,
    kind: "fetch",
    taskId: normalizedTaskId,
    trackInRing,
  });
  let fetchDoneMs = null;
  let respHeaders = null;
  let respStatus = 0;
  try {
    const resp = await fetch(url, opts);
    fetchDoneMs = perfMonitor.now();
    respHeaders = resp?.headers || null;
    respStatus = Number(resp?.status || 0);
    const parsed = await parseJsonOrThrow(resp);
    perfMonitor.finishRequest(reqId, {
      status: respStatus,
      ok: true,
      fetchDoneMs,
      bodyDoneMs: perfMonitor.now(),
      headers: respHeaders,
    });
    _notifyHttpEnd(reqId, activityTracked, { ok: true, status: respStatus });
    return parsed;
  } catch (err) {
    perfMonitor.finishRequest(reqId, {
      status: err?.status || respStatus,
      ok: false,
      error: err?.message || String(err),
      fetchDoneMs,
      bodyDoneMs: perfMonitor.now(),
      headers: err?._headers || respHeaders,
    });
    _notifyHttpEnd(reqId, activityTracked, {
      ok: false,
      status: err?.status || respStatus,
      error: err?.message || String(err),
    });
    throw err;
  }
}

export async function uploadFormData(url, formData, { onUploadProgress = null } = {}) {
  if (typeof XMLHttpRequest !== "undefined") {
    const reqId = perfMonitor.beginRequest({ method: "POST", url, kind: "xhr_upload" });
    const activityTracked = _notifyHttpStart(reqId, {
      method: "POST",
      url,
      kind: "xhr_upload",
      trackInRing: true,
    });
    return new Promise((resolve, reject) => {
      const xhr = new XMLHttpRequest();
      const collectXhrHeaders = () => ({
        get: (name) => {
          try {
            return xhr.getResponseHeader(name);
          } catch (_e) {
            return null;
          }
        },
      });
      xhr.open("POST", url, true);
      xhr.setRequestHeader("Accept", "application/json");
      const xhrHdrs = {};
      _attachDataogAppHeader(xhrHdrs, url);
      if (xhrHdrs["X-DataOG-App"]) {
        xhr.setRequestHeader("X-DataOG-App", xhrHdrs["X-DataOG-App"]);
      }
      if (typeof onUploadProgress === "function" && xhr.upload) {
        let reportedDone = false;
        xhr.upload.addEventListener("progress", (ev) => {
          if (ev.lengthComputable && ev.total > 0) {
            if (ev.loaded >= ev.total) reportedDone = true;
            onUploadProgress(ev.loaded / ev.total, ev.loaded, ev.total);
          }
        });
        xhr.upload.addEventListener("load", () => {
          if (!reportedDone) {
            reportedDone = true;
            onUploadProgress(1, 1, 1);
          }
        });
      }
      xhr.addEventListener("load", () => {
        const doneMs = perfMonitor.now();
        const rawText = xhr.responseText || "";
        let payload = null;
        try {
          payload = rawText ? JSON.parse(rawText) : { ok: xhr.status >= 200 && xhr.status < 300 };
        } catch (_e) {
          payload = {
            ok: xhr.status >= 200 && xhr.status < 300,
            error: rawText || `HTTP ${xhr.status}`,
          };
        }
        const httpOk = xhr.status >= 200 && xhr.status < 300;
        const hdrs = collectXhrHeaders();
        if (!httpOk || (payload && payload.ok === false)) {
          if (
            xhr.status === 401 ||
            (payload && payload.code === "LICENSE_REQUIRED")
          ) {
            if (typeof window !== "undefined" && typeof window.dispatchEvent === "function") {
              window.dispatchEvent(
                new CustomEvent("dataog:auth-required", { detail: payload || {} })
              );
            }
          }
          const msg =
            (payload && (payload.error || payload.detail || payload.message)) ||
            `请求失败 (HTTP ${xhr.status})`;
          const errMsg = typeof msg === "string" ? msg : JSON.stringify(msg);
          perfMonitor.finishRequest(reqId, {
            status: xhr.status,
            ok: false,
            error: errMsg,
            fetchDoneMs: doneMs,
            bodyDoneMs: doneMs,
            headers: hdrs,
          });
          _notifyHttpEnd(reqId, activityTracked, { ok: false, status: xhr.status, error: errMsg });
          const err = new Error(errMsg);
          err.status = xhr.status;
          err.data = payload;
          err.payload = payload;
          err.code = payload?.code || "";
          err.detail = payload?.detail || payload?.error || errMsg;
          reject(err);
          return;
        }
        perfMonitor.finishRequest(reqId, {
          status: xhr.status,
          ok: true,
          fetchDoneMs: doneMs,
          bodyDoneMs: doneMs,
          headers: hdrs,
        });
        _notifyHttpEnd(reqId, activityTracked, { ok: true, status: xhr.status });
        resolve(payload);
      });
      xhr.addEventListener("error", () => {
        const errMsg = "网络请求中断，请检查本地服务是否正在运行";
        perfMonitor.finishRequest(reqId, { status: 0, ok: false, error: errMsg });
        _notifyHttpEnd(reqId, activityTracked, { ok: false, status: 0, error: errMsg });
        reject(new Error(errMsg));
      });
      xhr.addEventListener("abort", () => {
        const errMsg = "上传已取消";
        perfMonitor.finishRequest(reqId, { status: 0, ok: false, error: errMsg });
        _notifyHttpEnd(reqId, activityTracked, { ok: false, status: 0, error: errMsg });
        reject(new Error(errMsg));
      });
      xhr.send(formData);
    });
  }

  const reqId = perfMonitor.beginRequest({ method: "POST", url, kind: "fetch_upload" });
  const activityTracked = _notifyHttpStart(reqId, {
    method: "POST",
    url,
    kind: "fetch_upload",
    trackInRing: true,
  });
  let fetchDoneMs = null;
  let respHeaders = null;
  let respStatus = 0;
  try {
    const uploadHeaders = {};
    _attachDataogAppHeader(uploadHeaders, url);
    const resp = await fetch(url, {
      method: "POST",
      headers: uploadHeaders,
      body: formData,
    });
    fetchDoneMs = perfMonitor.now();
    respHeaders = resp?.headers || null;
    respStatus = Number(resp?.status || 0);
    const parsed = await parseJsonOrThrow(resp);
    perfMonitor.finishRequest(reqId, {
      status: respStatus,
      ok: true,
      fetchDoneMs,
      bodyDoneMs: perfMonitor.now(),
      headers: respHeaders,
    });
    _notifyHttpEnd(reqId, activityTracked, { ok: true, status: respStatus });
    return parsed;
  } catch (err) {
    perfMonitor.finishRequest(reqId, {
      status: err?.status || respStatus,
      ok: false,
      error: err?.message || String(err),
      fetchDoneMs,
      bodyDoneMs: perfMonitor.now(),
      headers: err?._headers || respHeaders,
    });
    _notifyHttpEnd(reqId, activityTracked, {
      ok: false,
      status: err?.status || respStatus,
      error: err?.message || String(err),
    });
    throw err;
  }
}

export async function downloadApiFile(
  url,
  {
    method = "GET",
    body = undefined,
    fallbackName = "export.bin",
    taskId = "",
    signal = undefined,
  } = {}
) {
  const opts = { method, headers: {} };
  if (taskId) {
    opts.headers["X-Task-Id"] = taskId;
  }
  _attachDataogAppHeader(opts.headers, url);
  if (signal) {
    opts.signal = signal;
  }
  if (body !== undefined) {
    opts.headers["Content-Type"] = "application/json";
    opts.body = typeof body === "string" ? body : JSON.stringify(body);
  }
  const reqId = perfMonitor.beginRequest({ method, url, kind: "download" });
  const activityTracked = _notifyHttpStart(reqId, {
    method,
    url,
    kind: "download",
    taskId,
    trackInRing: true,
  });
  let fetchDoneMs = null;
  let respHeaders = null;
  let respStatus = 0;
  try {
    const resp = await fetch(url, opts);
    fetchDoneMs = perfMonitor.now();
    respHeaders = resp?.headers || null;
    respStatus = Number(resp?.status || 0);
    if (!resp.ok) {
      await parseJsonOrThrow(resp);
    }
    const disp = resp.headers?.get("content-disposition") || "";
    let filename = fallbackName;
    const utfMatch = disp.match(/filename\*=UTF-8''([^;]+)/i);
    const plainMatch = disp.match(/filename="?([^";]+)"?/i);
    if (utfMatch && utfMatch[1]) {
      filename = decodeURIComponent(utfMatch[1]);
    } else if (plainMatch && plainMatch[1]) {
      filename = plainMatch[1];
    }
    const blob = await resp.blob();
    perfMonitor.finishRequest(reqId, {
      status: respStatus,
      ok: true,
      fetchDoneMs,
      bodyDoneMs: perfMonitor.now(),
      headers: respHeaders,
      responseBytes: Number(blob?.size || 0) || null,
    });
    _notifyHttpEnd(reqId, activityTracked, { ok: true, status: respStatus });
    downloadBlob(blob, filename);
    return filename;
  } catch (err) {
    perfMonitor.finishRequest(reqId, {
      status: err?.status || respStatus,
      ok: false,
      error: err?.message || String(err),
      fetchDoneMs,
      bodyDoneMs: perfMonitor.now(),
      headers: err?._headers || respHeaders,
    });
    _notifyHttpEnd(reqId, activityTracked, {
      ok: false,
      status: err?.status || respStatus,
      error: err?.message || String(err),
    });
    throw err;
  }
}

async function _consumeSseStream(resp, { onEvent = null, initialLastEventId = 0 } = {}) {
  const reader = resp.body.getReader();
  const decoder = new TextDecoder("utf-8");
  let buf = "";
  let donePayload = null;
  let terminalPayload = null;
  let streamError = null;
  let latestEventId = Number(initialLastEventId || 0) || 0;

  const dispatchFrames = (flushAll = false) => {
    const parts = buf.split(/\r?\n\r?\n/);
    if (!flushAll) {
      buf = parts.pop() ?? "";
    } else {
      buf = "";
    }
    for (const frame of parts) {
      if (!frame || !frame.trim()) continue;
      const lines = frame.split(/\r?\n/);
      let eventName = "message";
      let frameId = 0;
      const dataLines = [];
      for (const line of lines) {
        if (!line || line.startsWith(":")) continue;
        if (line.startsWith("id:")) {
          const parsedId = Number(line.slice(3).trim());
          if (Number.isFinite(parsedId) && parsedId > 0) {
            frameId = parsedId;
            if (parsedId > latestEventId) {
              latestEventId = parsedId;
            }
          }
        } else if (line.startsWith("event:")) {
          eventName = line.slice(6).trim() || "message";
        } else if (line.startsWith("data:")) {
          dataLines.push(line.slice(5).trimStart());
        }
      }
      if (!dataLines.length) continue;
      const rawData = dataLines.join("\n");
      let parsed = null;
      try {
        parsed = JSON.parse(rawData);
      } catch (_e) {
        parsed = { raw: rawData };
      }
      const effEvent =
        parsed && typeof parsed === "object" && parsed.type
          ? String(parsed.type)
          : eventName;
      if (effEvent === "done") {
        donePayload = parsed;
        terminalPayload = parsed;
      } else if (effEvent === "run_paused" || effEvent === "run_cancelled") {
        terminalPayload = parsed;
      } else if (
        effEvent === "stage_start" ||
        (effEvent === "status" && parsed && parsed.resumed)
      ) {
        // 断点续跑后的新事件覆盖历史暂停/错误终态，防止旧帧误判本次续流已终止
        terminalPayload = null;
        streamError = null;
      }
      if (effEvent === "error") {
        streamError = new Error(
          (parsed && (parsed.error || parsed.message)) || "流式响应发生错误"
        );
        streamError.lastEventId = latestEventId;
      }
      if (typeof onEvent === "function") {
        onEvent(effEvent, parsed, frameId);
      }
    }
  };

  try {
    while (true) {
      const { done, value } = await reader.read();
      if (done) {
        buf += decoder.decode();
        dispatchFrames(true);
        break;
      }
      if (value) {
        buf += decoder.decode(value, { stream: true });
        dispatchFrames(false);
      }
    }
  } finally {
    try {
      reader.releaseLock?.();
    } catch (_e) {
      // ignore release lock error
    }
  }

  return { donePayload, terminalPayload, streamError, latestEventId };
}

export async function streamSsePost(
  url,
  {
    body = undefined,
    signal = undefined,
    taskId = "",
    onEvent = null,
    trackInRing = true,
  } = {}
) {
  const opts = {
    method: "POST",
    headers: { Accept: "text/event-stream" },
  };
  if (signal) {
    opts.signal = signal;
  }
  const normalizedTaskId = taskId ? String(taskId).trim() : "";
  if (normalizedTaskId) {
    opts.headers["X-Task-Id"] = normalizedTaskId;
  }
  _attachDataogAppHeader(opts.headers, url);
  if (body !== undefined) {
    opts.headers["Content-Type"] = "application/json";
    opts.body = typeof body === "string" ? body : JSON.stringify(body);
  }

  const reqId = perfMonitor.beginRequest({ method: "POST", url, kind: "sse_post", trackInRing });
  const activityTracked = _notifyHttpStart(reqId, {
    method: "POST",
    url,
    kind: "sse_post",
    taskId: normalizedTaskId,
    trackInRing,
  });
  let fetchDoneMs = null;
  let respHeaders = null;
  let respStatus = 0;

  try {
    const resp = await fetch(url, opts);
    fetchDoneMs = perfMonitor.now();
    respHeaders = resp?.headers || null;
    respStatus = Number(resp?.status || 0);

    if (!resp.ok) {
      await parseJsonOrThrow(resp);
    }

    const ct = String(resp.headers?.get("content-type") || "").toLowerCase();
    if (!ct.includes("text/event-stream") || !resp.body || typeof resp.body.getReader !== "function") {
      const parsed = await parseJsonOrThrow(resp);
      perfMonitor.finishRequest(reqId, {
        status: respStatus,
        ok: true,
        fetchDoneMs,
        bodyDoneMs: perfMonitor.now(),
        headers: respHeaders,
      });
      _notifyHttpEnd(reqId, activityTracked, { ok: true, status: respStatus });
      return { fallbackJson: parsed };
    }

    const { donePayload, terminalPayload, streamError } = await _consumeSseStream(resp, { onEvent });
    if (streamError && !donePayload && !terminalPayload) {
      throw streamError;
    }
    perfMonitor.finishRequest(reqId, {
      status: respStatus,
      ok: true,
      fetchDoneMs,
      bodyDoneMs: perfMonitor.now(),
      headers: respHeaders,
    });
    _notifyHttpEnd(reqId, activityTracked, { ok: true, status: respStatus });
    return donePayload || terminalPayload || { ok: true };
  } catch (err) {
    perfMonitor.finishRequest(reqId, {
      status: err?.status || respStatus,
      ok: false,
      error: err?.message || String(err),
      fetchDoneMs,
      bodyDoneMs: perfMonitor.now(),
      headers: err?._headers || respHeaders,
    });
    _notifyHttpEnd(reqId, activityTracked, {
      ok: false,
      status: err?.status || respStatus,
      error: err?.message || String(err),
    });
    throw err;
  }
}

export async function streamSseGet(
  url,
  {
    signal = undefined,
    lastEventId = 0,
    onEvent = null,
    trackInRing = true,
  } = {}
) {
  const opts = {
    method: "GET",
    headers: { Accept: "text/event-stream" },
  };
  if (signal) {
    opts.signal = signal;
  }
  const parsedInitId = Number(lastEventId || 0) || 0;
  if (parsedInitId > 0) {
    opts.headers["Last-Event-ID"] = String(parsedInitId);
  }
  _attachDataogAppHeader(opts.headers, url);

  const reqId = perfMonitor.beginRequest({ method: "GET", url, kind: "sse_get", trackInRing });
  const activityTracked = _notifyHttpStart(reqId, {
    method: "GET",
    url,
    kind: "sse_get",
    trackInRing,
  });
  let fetchDoneMs = null;
  let respHeaders = null;
  let respStatus = 0;

  try {
    const resp = await fetch(url, opts);
    fetchDoneMs = perfMonitor.now();
    respHeaders = resp?.headers || null;
    respStatus = Number(resp?.status || 0);

    if (!resp.ok) {
      await parseJsonOrThrow(resp);
    }

    const ct = String(resp.headers?.get("content-type") || "").toLowerCase();
    if (!ct.includes("text/event-stream") || !resp.body || typeof resp.body.getReader !== "function") {
      const parsed = await parseJsonOrThrow(resp);
      perfMonitor.finishRequest(reqId, {
        status: respStatus,
        ok: true,
        fetchDoneMs,
        bodyDoneMs: perfMonitor.now(),
        headers: respHeaders,
      });
      _notifyHttpEnd(reqId, activityTracked, { ok: true, status: respStatus });
      return { fallbackJson: parsed, lastEventId: parsedInitId };
    }

    const { donePayload, terminalPayload, streamError, latestEventId } = await _consumeSseStream(
      resp,
      { onEvent, initialLastEventId: parsedInitId }
    );
    if (streamError && !donePayload && !terminalPayload) {
      streamError.lastEventId = latestEventId;
      throw streamError;
    }
    perfMonitor.finishRequest(reqId, {
      status: respStatus,
      ok: true,
      fetchDoneMs,
      bodyDoneMs: perfMonitor.now(),
      headers: respHeaders,
    });
    _notifyHttpEnd(reqId, activityTracked, { ok: true, status: respStatus });
    return {
      ...(donePayload || terminalPayload || { ok: true }),
      lastEventId: latestEventId,
      reachedTerminal: Boolean(donePayload || terminalPayload),
    };
  } catch (err) {
    perfMonitor.finishRequest(reqId, {
      status: err?.status || respStatus,
      ok: false,
      error: err?.message || String(err),
      fetchDoneMs,
      bodyDoneMs: perfMonitor.now(),
      headers: err?._headers || respHeaders,
    });
    _notifyHttpEnd(reqId, activityTracked, {
      ok: false,
      status: err?.status || respStatus,
      error: err?.message || String(err),
    });
    throw err;
  }
}
