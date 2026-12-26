/**
 * Data.O.G 全局高价值操作撤销与确认中枢 (undo_hub.js)
 *
 * 设计目标：
 * - 为目录树忽略/批量勾选、单元格草稿编辑、落标绑定、字段映射与配置表单等关键变更提供统一撤销/重做栈；
 * - 按 `scopeAppId` 隔离窗口操作历史，同时兼容无 scope (`null`) 的全局/共享组件操作；
 * - 执行 `requestUndo()` 时通过 Apple HIG 风格 `Modal.open()` 清晰展示待撤销明细（原值 → 当前值），
 *   由用户按 Enter 或点击确认后再执行，严防误触 Ctrl/⌘+Z 造成静默数据回退；
 * - 100% 安全 DOM 构造（零 innerHTML / 零阻塞弹窗），完整兼容 Node.js MockNode 运行环境。
 */

import { el } from "./dom.js";
import { Modal } from "../ui/modal.js";
import { Toast } from "../ui/toast.js";

const MAX_DISPLAY_DETAILS = 60;
const DEFAULT_MERGE_WINDOW_MS = 1500;

function formatTimeNow(ts = Date.now()) {
  try {
    const d = new Date(ts);
    const hh = String(d.getHours()).padStart(2, "0");
    const mm = String(d.getMinutes()).padStart(2, "0");
    const ss = String(d.getSeconds()).padStart(2, "0");
    return `${hh}:${mm}:${ss}`;
  } catch (_e) {
    return "";
  }
}

function normalizeScope(scopeAppId) {
  if (scopeAppId === null || scopeAppId === undefined) return null;
  const s = String(scopeAppId).trim().toLowerCase();
  return s || null;
}

function normalizeDetailItem(raw) {
  if (raw === null || raw === undefined) return null;
  if (typeof raw === "string") {
    const label = raw.trim();
    if (!label) return null;
    return {
      label,
      hasBefore: false,
      hasAfter: false,
      before: "",
      after: "",
      tone: "neutral",
    };
  }
  if (typeof raw === "object") {
    const label = String(raw.label ?? raw.name ?? "").trim();
    const hasBefore =
      Object.prototype.hasOwnProperty.call(raw, "before") &&
      raw.before !== undefined &&
      raw.before !== null;
    const hasAfter =
      Object.prototype.hasOwnProperty.call(raw, "after") &&
      raw.after !== undefined &&
      raw.after !== null;
    const before = hasBefore ? String(raw.before) : "";
    const after = hasAfter ? String(raw.after) : "";
    const rawTone = String(raw.tone || "neutral").toLowerCase();
    const tone =
      rawTone === "warn" || rawTone === "danger" || rawTone === "accent"
        ? rawTone
        : "neutral";
    if (!label && !hasBefore && !hasAfter) return null;
    return {
      label: label || "变更项",
      hasBefore,
      hasAfter,
      before,
      after,
      tone,
    };
  }
  return null;
}

function normalizeDetails(details, summary = "") {
  const list = Array.isArray(details)
    ? details.map(normalizeDetailItem).filter(Boolean)
    : [];
  if (!list.length && summary) {
    list.push({
      label: String(summary),
      hasBefore: false,
      hasAfter: false,
      before: "",
      after: "",
      tone: "neutral",
    });
  }
  return list;
}

function isMacEnv() {
  try {
    const nav = typeof navigator !== "undefined" ? navigator : null;
    const plat = String(nav?.userAgentData?.platform || nav?.platform || nav?.userAgent || "");
    return /mac|iphone|ipad|ipod/i.test(plat);
  } catch (_e) {
    return false;
  }
}

export class UndoManager {
  constructor({ maxEntries = 60, maxPerScope = 30 } = {}) {
    this.maxEntries = Math.max(10, Number(maxEntries) || 60);
    this.maxPerScope = Math.max(5, Number(maxPerScope) || 30);
    this._undoStack = [];
    this._redoStack = [];
    this._listeners = new Set();
    this._seq = 0;
    this._busy = false;
  }

  subscribe(fn) {
    if (typeof fn !== "function") return () => {};
    this._listeners.add(fn);
    return () => {
      this._listeners.delete(fn);
    };
  }

  _emit(reason, entry = null) {
    for (const fn of this._listeners) {
      try {
        fn({
          reason,
          entry,
          undoCount: this._undoStack.length,
          redoCount: this._redoStack.length,
        });
      } catch (_err) {
        // 避免单个监听异常阻断通知
      }
    }
  }

  _matchesScope(record, scopeAppId) {
    const norm = normalizeScope(scopeAppId);
    if (norm === null) {
      return record.scopeAppId === null;
    }
    return record.scopeAppId === norm || record.scopeAppId === null;
  }

  _enforceLimits(scopeAppId) {
    const norm = normalizeScope(scopeAppId);
    let scopeCount = 0;
    for (let i = this._undoStack.length - 1; i >= 0; i -= 1) {
      if (this._undoStack[i].scopeAppId === norm) {
        scopeCount += 1;
        if (scopeCount > this.maxPerScope) {
          this._undoStack.splice(i, 1);
        }
      }
    }
    while (this._undoStack.length > this.maxEntries) {
      this._undoStack.shift();
    }
    while (this._redoStack.length > this.maxEntries) {
      this._redoStack.shift();
    }
  }

  /**
   * 压入一条可撤销记录
   * @param {{
   *   scopeAppId?: string | null,
   *   scopeLabel?: string,
   *   title: string,
   *   summary?: string,
   *   details?: Array<string | { label: string, before?: string, after?: string, tone?: 'neutral'|'warn'|'danger'|'accent' }>,
   *   undo: () => void | Promise<void>,
   *   redo?: () => void | Promise<void>,
   *   mergeKey?: string,
   *   mergeWindowMs?: number,
   * }} entry
   */
  push(entry) {
    if (!entry || typeof entry.undo !== "function") return null;
    const now = Date.now();
    const scopeAppId = normalizeScope(entry.scopeAppId);
    const scopeLabel = String(entry.scopeLabel || (scopeAppId || "全局")).trim() || "全局";
    const title = String(entry.title || "最近操作").trim() || "最近操作";
    const summary = String(entry.summary || "").trim();
    const details = normalizeDetails(entry.details, summary);
    const mergeKey = entry.mergeKey ? String(entry.mergeKey).trim() : "";
    const mergeWindowMs = Math.max(
      0,
      Number(entry.mergeWindowMs ?? DEFAULT_MERGE_WINDOW_MS) || DEFAULT_MERGE_WINDOW_MS
    );

    // 任意新操作清空同一作用域下的重做栈
    this._redoStack = this._redoStack.filter((item) => item.scopeAppId !== scopeAppId);

    // 支持高频连续微调按 mergeKey 在时间窗内合并（保留最早的 undo 还原点，更新最新 redo 与详情）
    if (mergeKey && this._undoStack.length > 0) {
      for (let i = this._undoStack.length - 1; i >= 0; i -= 1) {
        const prev = this._undoStack[i];
        if (prev.scopeAppId !== scopeAppId) continue;
        if (prev.mergeKey === mergeKey && now - prev.updatedAt <= mergeWindowMs) {
          prev.title = title;
          prev.summary = summary || prev.summary;
          if (typeof entry.redo === "function") {
            prev.redo = entry.redo;
          }
          if (details.length === 1 && prev.details.length === 1 && details[0].label === prev.details[0].label) {
            prev.details = [
              {
                ...details[0],
                hasBefore: prev.details[0].hasBefore || details[0].hasBefore,
                before: prev.details[0].hasBefore ? prev.details[0].before : details[0].before,
              },
            ];
          } else if (details.length > 0) {
            prev.details = details;
          }
          prev.updatedAt = now;
          prev.timestamp = formatTimeNow(now);
          this._emit("merge", prev);
          return prev;
        }
        break;
      }
    }

    const record = {
      id: `undo_${++this._seq}`,
      scopeAppId,
      scopeLabel,
      title,
      summary,
      details,
      undo: entry.undo,
      redo: typeof entry.redo === "function" ? entry.redo : null,
      mergeKey,
      createdAt: now,
      updatedAt: now,
      timestamp: formatTimeNow(now),
    };

    this._undoStack.push(record);
    this._enforceLimits(scopeAppId);
    this._emit("push", record);
    return record;
  }

  peek(scopeAppId = null) {
    for (let i = this._undoStack.length - 1; i >= 0; i -= 1) {
      if (this._matchesScope(this._undoStack[i], scopeAppId)) {
        return this._undoStack[i];
      }
    }
    return null;
  }

  peekRedo(scopeAppId = null) {
    for (let i = this._redoStack.length - 1; i >= 0; i -= 1) {
      if (this._matchesScope(this._redoStack[i], scopeAppId)) {
        return this._redoStack[i];
      }
    }
    return null;
  }

  getHistory(scopeAppId = undefined) {
    const out = [];
    const includeAll = scopeAppId === undefined || scopeAppId === "*";
    for (let i = this._undoStack.length - 1; i >= 0; i -= 1) {
      const rec = this._undoStack[i];
      if (includeAll || this._matchesScope(rec, scopeAppId)) {
        out.push(rec);
      }
    }
    return out;
  }

  getRedoHistory(scopeAppId = undefined) {
    const out = [];
    const includeAll = scopeAppId === undefined || scopeAppId === "*";
    for (let i = this._redoStack.length - 1; i >= 0; i -= 1) {
      const rec = this._redoStack[i];
      if (includeAll || this._matchesScope(rec, scopeAppId)) {
        out.push(rec);
      }
    }
    return out;
  }

  clearScope(scopeAppId) {
    const norm = normalizeScope(scopeAppId);
    const prevUndo = this._undoStack.length;
    const prevRedo = this._redoStack.length;
    this._undoStack = this._undoStack.filter((item) => item.scopeAppId !== norm);
    this._redoStack = this._redoStack.filter((item) => item.scopeAppId !== norm);
    if (this._undoStack.length !== prevUndo || this._redoStack.length !== prevRedo) {
      this._emit("clear_scope", null);
    }
  }

  clearAll() {
    if (!this._undoStack.length && !this._redoStack.length) return;
    this._undoStack = [];
    this._redoStack = [];
    this._emit("clear_all", null);
  }

  _buildConfirmBody(entry, scopeCount) {
    const details = Array.isArray(entry.details) ? entry.details : [];
    const visibleDetails = details.slice(0, MAX_DISPLAY_DETAILS);
    const hiddenCount = Math.max(0, details.length - visibleDetails.length);

    const detailNodes = visibleDetails.map((item) => {
      const toneCls =
        item.tone && item.tone !== "neutral" ? ` is-${item.tone}` : "";
      let diffNode = null;
      if (item.hasBefore && item.hasAfter) {
        diffNode = el(
          "div",
          { className: "undo-confirm-diff" },
          el("span", {
            className: "undo-confirm-before",
            title: "撤销后恢复的原值",
            text: item.before !== "" ? item.before : "(空)",
          }),
          el("span", { className: "undo-confirm-arrow", "aria-hidden": "true", text: "←" }),
          el("span", {
            className: "undo-confirm-after",
            title: "即将撤销的当前值",
            text: item.after !== "" ? item.after : "(空)",
          })
        );
      } else if (item.hasBefore) {
        diffNode = el(
          "div",
          { className: "undo-confirm-diff" },
          el("span", {
            className: "undo-confirm-before",
            title: "撤销后恢复",
            text: item.before !== "" ? item.before : "(空)",
          })
        );
      } else if (item.hasAfter) {
        diffNode = el(
          "div",
          { className: "undo-confirm-diff" },
          el("span", {
            className: "undo-confirm-after",
            title: "即将撤销",
            text: item.after !== "" ? item.after : "(空)",
          })
        );
      }

      return el(
        "div",
        { className: `undo-confirm-item${toneCls}` },
        el("span", { className: "undo-confirm-item-label", text: item.label }),
        diffNode
      );
    });

    if (hiddenCount > 0) {
      detailNodes.push(
        el(
          "div",
          { className: "undo-confirm-item" },
          el("span", {
            className: "undo-confirm-item-label",
            text: `另有 ${hiddenCount} 项变更将一并回滚`,
          })
        )
      );
    }

    const sectionTitle =
      details.length > 0
        ? `即将撤销的变更明细（共 ${details.length} 项）`
        : "确认撤销本次操作";

    const redoShortcutLabel = isMacEnv() ? "⇧⌘Z" : "Ctrl+Shift+Z";
    const footnoteParts = [`当前可撤销记录共 ${scopeCount} 步`];
    if (entry.redo) {
      footnoteParts.push(`撤销后可按 ${redoShortcutLabel} 重做`);
    }

    return el(
      "div",
      { className: "undo-confirm-wrap" },
      el(
        "div",
        { className: "undo-confirm-meta" },
        el("span", { className: "undo-confirm-scope", text: entry.scopeLabel }),
        entry.timestamp
          ? el("span", { className: "undo-confirm-time", text: entry.timestamp })
          : null
      ),
      el("div", { className: "undo-confirm-title", text: entry.title }),
      entry.summary && entry.summary !== entry.title
        ? el("div", { className: "undo-confirm-footnote", text: entry.summary })
        : null,
      detailNodes.length > 0
        ? el(
            "div",
            {},
            el("div", { className: "undo-confirm-section-label", text: sectionTitle }),
            el("div", { className: "undo-confirm-list" }, ...detailNodes)
          )
        : null,
      el("div", {
        className: "undo-confirm-footnote",
        text: footnoteParts.join(" · "),
      })
    );
  }

  _openUndoDialog(entry, scopeCount) {
    const hasModal =
      typeof document !== "undefined" &&
      Boolean(document.getElementById?.("global-modal"));
    if (!hasModal) {
      return Promise.resolve(false);
    }

    return new Promise((resolve) => {
      const cancelBtn = el("button", {
        type: "button",
        className: "mac-btn",
        text: "取消 (Esc)",
        onClick: () => Modal.close("cancel"),
      });
      const okBtn = el("button", {
        type: "button",
        className: "mac-btn mac-btn-primary",
        autofocus: true,
        text: "确认撤销",
        onClick: () => Modal.close("confirm"),
      });

      Modal.open({
        title: "确认撤销操作",
        width: "min(480px, 92vw)",
        body: this._buildConfirmBody(entry, scopeCount),
        footer: [cancelBtn, okBtn],
        onClose: (retVal) => resolve(retVal === "confirm"),
      });
    });
  }

  async _executeUndoRecord(entry) {
    const idx = this._undoStack.findIndex((item) => item.id === entry.id);
    if (idx < 0) return false;
    this._undoStack.splice(idx, 1);

    this._busy = true;
    try {
      await entry.undo();
      if (typeof entry.redo === "function") {
        this._redoStack.push(entry);
        this._enforceLimits(entry.scopeAppId);
      }
      this._emit("undo", entry);
      Toast.success(`已撤销：${entry.title}`);
      return true;
    } catch (err) {
      // 执行失败时保留在撤销栈顶部，避免静默丢失回滚点
      this._undoStack.splice(Math.min(idx, this._undoStack.length), 0, entry);
      this._emit("undo_error", entry);
      Toast.error(`撤销失败：${err?.message || String(err)}`);
      return false;
    } finally {
      this._busy = false;
    }
  }

  /**
   * 发起撤销：弹出 Apple HIG 确认弹窗展示完整变更明细，用户确认后再执行
   * @param {string | null} [scopeAppId]
   * @param {{ skipConfirm?: boolean }} [options]
   */
  async requestUndo(scopeAppId = null, options = {}) {
    if (this._busy) return false;
    const entry = this.peek(scopeAppId);
    if (!entry) {
      Toast.info("当前没有可撤销的操作");
      return false;
    }

    const scopeCount = this.getHistory(scopeAppId).length;
    const approved = options?.skipConfirm
      ? true
      : await this._openUndoDialog(entry, scopeCount);
    if (!approved) return false;

    return this._executeUndoRecord(entry);
  }

  /**
   * 发起重做：重新应用最近一次已撤销且提供 redo 回调的操作
   * @param {string | null} [scopeAppId]
   */
  async requestRedo(scopeAppId = null) {
    if (this._busy) return false;
    const entry = this.peekRedo(scopeAppId);
    if (!entry || typeof entry.redo !== "function") {
      Toast.info("当前没有可重做的操作");
      return false;
    }

    const idx = this._redoStack.findIndex((item) => item.id === entry.id);
    if (idx < 0) return false;
    this._redoStack.splice(idx, 1);

    this._busy = true;
    try {
      await entry.redo();
      this._undoStack.push(entry);
      this._enforceLimits(entry.scopeAppId);
      this._emit("redo", entry);
      Toast.success(`已重做：${entry.title}`);
      return true;
    } catch (err) {
      this._redoStack.splice(Math.min(idx, this._redoStack.length), 0, entry);
      this._emit("redo_error", entry);
      Toast.error(`重做失败：${err?.message || String(err)}`);
      return false;
    } finally {
      this._busy = false;
    }
  }
}

export const undoHub = new UndoManager();
