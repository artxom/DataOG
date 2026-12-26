/**
 * Data.O.G SVN / Git 团队分发更新与插件提醒弹窗控制器 (vcs_dist_prompt.js)
 *
 * 架构红线：
 * - 位于 static/js/ui/，仅依赖 ../core/* 与 ./modal.js / ./restart_manager.js / ./toast.js；
 * - 100% 使用安全 DOM 工厂 (el / clearEl)，零原始 HTML 注入，零阻塞弹窗；
 * - 遵循 Apple HIG 极简行动线：聚焦单步确认 -> 平静安装态 -> 清晰完成回执与一键重启；
 * - 明确提供三态选择：「立即更新 / 安装」、「现在不安装（本次暂不提醒）」、「不再提示（持久化静默）」。
 */

import { activityHub } from "../core/activity_hub.js";
import { badge, clearEl, el, formatBytes, svgIcon } from "../core/dom.js";
import { vcsApi } from "../core/platform_api.js";
import { store } from "../core/state.js";
import { Modal } from "./modal.js";
import { triggerBackendRestart } from "./restart_manager.js";
import { Toast } from "./toast.js";

const sessionSnoozed = new Set();
let promptOpen = false;

function itemSignature(item) {
  return `${String(item?.item_key || "")}:${String(item?.sha256 || item?.rel_path || "")}`;
}

export function getUnseenPendingItems(distSummary) {
  const list = Array.isArray(distSummary?.pending_items) ? distSummary.pending_items : [];
  return list.filter((it) => it && it.rel_path && !sessionSnoozed.has(itemSignature(it)));
}

export function clearDistributionSessionSnooze() {
  sessionSnoozed.clear();
}

export function snoozeDistributionItemsForSession(items = []) {
  for (const it of items) {
    if (it) sessionSnoozed.add(itemSignature(it));
  }
}

function isAnyBlockingDialogOpen() {
  if (typeof document === "undefined") return false;
  for (const id of ["global-modal", "spotlight-modal", "logs-modal"]) {
    const dlg = document.getElementById(id);
    if (dlg && dlg.open) return true;
  }
  const loginGate = document.getElementById("os-login-gate");
  if (loginGate && !loginGate.hidden) return true;
  return false;
}

function syncStoreFromResponse(res) {
  if (res?.vcs_sync && typeof res.vcs_sync === "object") {
    store.updateVcsSync(res.vcs_sync);
  }
  if (res?.update_summary && typeof res.update_summary === "object") {
    store.updateUpdateSummary(res.update_summary);
  }
  if (res?.plugin_summary && typeof res.plugin_summary === "object") {
    store.updatePluginSummary(res.plugin_summary);
  }
}

function buildVersionPillText(item) {
  const ver = String(item?.version || "").replace(/^v/i, "");
  const cur = String(item?.current_version || "").replace(/^v/i, "");
  if (item?.kind === "update") {
    return cur ? `v${cur} → v${ver}` : `v${ver}`;
  }
  if (item?.action_kind === "upgrade" && cur) {
    return `v${cur} → v${ver}`;
  }
  return `v${ver}`;
}

function buildDismissPayloadForItem(item) {
  if (item?.kind === "plugin" && item?.action_kind === "install") {
    return {
      action: "mute_plugin",
      kind: "plugin",
      target_id: item.plugin_id || item.target_id || "",
      version: item.version || "",
      title: item.name || item.plugin_id || "",
      scope: "plugin",
    };
  }
  return {
    action: "dismiss_version",
    kind: item?.kind || "update",
    target_id: item?.target_id || (item?.kind === "update" ? "dataog" : ""),
    version: item?.version || "",
    title: item?.name || "",
    scope: "version",
  };
}

function dismissLabelForItem(item) {
  if (item?.kind === "plugin" && item?.action_kind === "install") {
    return "不再提示此插件";
  }
  return "不再提示此版本";
}

function buildModalTitle(items) {
  if (items.length === 1) {
    const it = items[0];
    if (it.kind === "update") return `发现新版本 v${it.version}`;
    return it.action_kind === "upgrade" ? "发现插件新版本" : "发现新应用插件";
  }
  const hasUpd = items.some((x) => x.kind === "update");
  const hasPlg = items.some((x) => x.kind === "plugin");
  if (hasUpd && hasPlg) return `发现团队更新与插件 (${items.length})`;
  if (hasUpd) return `发现系统新版本 (${items.length})`;
  return `发现团队应用插件 (${items.length})`;
}

/**
 * 展示 Apple HIG 极简团队分发确认弹窗：
 * 支持单选/批量安装、「现在不安装（本次暂不提醒）」、「不再提示（持久化静默）」及安装完成一键重启。
 */
export function openVcsDistributionPromptModal({
  items = [],
  provider = "svn",
  autoTriggered = false,
  onAfterChange = null,
} = {}) {
  const initialList = Array.isArray(items) ? items.filter((x) => x && x.rel_path) : [];
  if (!initialList.length) return false;
  if (promptOpen && autoTriggered) return false;

  promptOpen = true;
  let remaining = initialList.slice();
  let phase = "review"; // "review" | "installing" | "receipt"
  let installReceipt = null;
  let busyKey = "";
  const provLabel = String(provider || "svn").toUpperCase();

  const renderModal = () => {
    if (phase === "installing") {
      const installingBody = el(
        "div",
        { className: "restart-progress-wrap" },
        el(
          "div",
          { className: "restart-progress-icon" },
          el("span", { className: "restart-spinner", "aria-hidden": "true" })
        ),
        el("div", { className: "restart-status-title", text: "正在验签并安装" }),
        el("div", {
          className: "restart-status-sub",
          text: `正在从 ${provLabel} 同步副本校验数字签名并写入本机保险箱…`,
        })
      );
      Modal.open({
        title: "安装团队分发内容",
        body: installingBody,
        footer: [],
        width: "min(440px, 92vw)",
        onClose: () => {
          promptOpen = false;
        },
      });
      Modal.setCloseLocked(true);
      return;
    }

    if (phase === "receipt" && installReceipt) {
      const results = Array.isArray(installReceipt.results) ? installReceipt.results : [];
      const needRestart = Boolean(installReceipt.restart_required);
      const hasFail = Number(installReceipt.failed_count || 0) > 0;

      const receiptRows = el(
        "div",
        { className: "vcs-dist-prompt-list" },
        ...results.map((r) =>
          el(
            "div",
            { className: "vcs-dist-prompt-row" },
            el(
              "span",
              {
                className: `vcs-dist-type-icon ${r.ok ? "is-success" : "is-danger"}`,
                "aria-hidden": "true",
              },
              svgIcon(r.ok ? "check" : "stop", 14)
            ),
            el(
              "div",
              { className: "vcs-dist-prompt-info" },
              el(
                "div",
                { className: "vcs-dist-prompt-head" },
                el("strong", { text: r.name || r.rel_path }),
                r.version ? badge(`v${r.version}`, r.ok ? "success" : "danger") : null
              ),
              el("div", {
                className: "vcs-dist-prompt-desc",
                text: r.ok ? r.message || "已安装就绪" : r.error || "安装失败",
              })
            )
          )
        )
      );

      const receiptBody = el(
        "div",
        { className: "vcs-dist-prompt-body" },
        el(
          "div",
          { className: "vcs-dist-receipt-hero" },
          el(
            "div",
            { className: `restart-prompt-icon ${hasFail ? "is-accent" : "is-success"}` },
            svgIcon("check", 20)
          ),
          el(
            "div",
            { className: "restart-prompt-copy" },
            el("div", {
              className: "restart-prompt-title",
              text: needRestart ? "安装就绪，重启后台后生效" : "安装完成",
            }),
            el("div", {
              className: "restart-prompt-desc",
              text: needRestart
                ? "原有工作区、数据源与本地配置 100% 保留，重启耗时约 2–4 秒。"
                : installReceipt.message || "所有选定内容已就绪。",
            })
          )
        ),
        receiptRows
      );

      const footerBtns = needRestart
        ? [
            el("button", {
              type: "button",
              className: "mac-btn",
              text: "稍后重启",
              onClick: () => Modal.close("later"),
            }),
            el("button", {
              type: "button",
              className: "mac-btn mac-btn-primary",
              autofocus: true,
              text: "立即重启生效",
              onClick: async () => {
                Modal.close("restart");
                await triggerBackendRestart({ reason: "vcs_dist_installed" });
              },
            }),
          ]
        : [
            el("button", {
              type: "button",
              className: "mac-btn mac-btn-primary",
              autofocus: true,
              text: "完成",
              onClick: () => Modal.close("done"),
            }),
          ];

      Modal.open({
        title: "安装回执",
        body: receiptBody,
        footer: footerBtns,
        width: "min(500px, 92vw)",
        onClose: () => {
          promptOpen = false;
        },
      });
      return;
    }

    // phase === "review"
    const runInstall = async (targetItems) => {
      if (!targetItems.length || busyKey) return;
      phase = "installing";
      renderModal();
      try {
        const res = await vcsApi.installDistribution(
          targetItems.map((it) => ({ rel_path: it.rel_path, sha256: it.sha256 || "" }))
        );
        syncStoreFromResponse(res);
        installReceipt = res;
        phase = "receipt";
        Modal.setCloseLocked(false);
        renderModal();
        onAfterChange?.(res);
      } catch (err) {
        Modal.setCloseLocked(false);
        phase = "review";
        renderModal();
        Toast.error(err?.message || "安装失败");
      }
    };

    const runDismissOne = async (item) => {
      if (busyKey) return;
      busyKey = item.item_key;
      renderModal();
      try {
        const payload = buildDismissPayloadForItem(item);
        const res = await vcsApi.setDistributionPreference(payload);
        syncStoreFromResponse(res);
        remaining = remaining.filter((x) => x.item_key !== item.item_key);
        Toast.info(res?.message || "已设置不再提示");
        onAfterChange?.(res);
        if (!remaining.length) {
          Modal.close("dismissed");
          return;
        }
      } catch (err) {
        Toast.error(err?.message || "保存忽略偏好失败");
      } finally {
        busyKey = "";
        if (remaining.length && phase === "review") {
          renderModal();
        }
      }
    };

    const runDismissAll = async () => {
      if (busyKey || !remaining.length) return;
      busyKey = "__all__";
      renderModal();
      try {
        const batch = remaining.map((it) => {
          const p = buildDismissPayloadForItem(it);
          return {
            kind: p.kind,
            target_id: p.target_id,
            version: p.version,
            title: p.title,
            scope: p.scope,
          };
        });
        const res = await vcsApi.setDistributionPreference({
          action: "dismiss_batch",
          items: batch,
        });
        syncStoreFromResponse(res);
        Toast.info("已设为不再提示，后续可在「版本同步 → 团队分发」恢复");
        onAfterChange?.(res);
        Modal.close("dismiss_all");
      } catch (err) {
        busyKey = "";
        renderModal();
        Toast.error(err?.message || "保存忽略偏好失败");
      }
    };

    const listEl = el(
      "div",
      { className: "vcs-dist-prompt-list" },
      ...remaining.map((item) => {
        const isUpdate = item.kind === "update";
        const isUpgrade = item.action_kind === "upgrade";
        const typeTone = isUpdate ? "info" : isUpgrade ? "warn" : "success";
        const typeLabel = isUpdate ? "系统更新" : isUpgrade ? "插件升级" : "新插件";
        const metaParts = [
          item.size_bytes ? formatBytes(item.size_bytes) : "",
          item.published_by ? `推送人 ${item.published_by}` : "",
          item.published_at ? item.published_at.slice(5, 16) : "",
        ].filter(Boolean);
        const noteText = item.release_note || item.summary || "";
        const disabled = Boolean(busyKey);

        return el(
          "div",
          { className: "vcs-dist-prompt-row" },
          el(
            "span",
            {
              className: `vcs-dist-type-icon ${isUpdate ? "is-update" : "is-plugin"}`,
              "aria-hidden": "true",
            },
            svgIcon(isUpdate ? "download" : "plug", 15)
          ),
          el(
            "div",
            { className: "vcs-dist-prompt-info" },
            el(
              "div",
              { className: "vcs-dist-prompt-head" },
              el("strong", { text: item.name }),
              badge(typeLabel, typeTone),
              badge(buildVersionPillText(item), "neutral")
            ),
            noteText
              ? el("div", { className: "vcs-dist-prompt-desc", text: noteText })
              : null,
            metaParts.length
              ? el("div", { className: "vcs-dist-prompt-meta mono", text: metaParts.join(" · ") })
              : null
          ),
          remaining.length > 1
            ? el(
                "div",
                { className: "vcs-dist-prompt-row-actions" },
                el("button", {
                  type: "button",
                  className: "btn btn-xs mac-btn-primary",
                  disabled,
                  text: isUpdate ? "更新" : "安装",
                  onClick: () => runInstall([item]),
                }),
                el("button", {
                  type: "button",
                  className: "btn btn-xs btn-ghost",
                  disabled,
                  title: dismissLabelForItem(item),
                  text: "不再提示",
                  onClick: () => runDismissOne(item),
                })
              )
            : null
        );
      })
    );

    const body = el(
      "div",
      { className: "vcs-dist-prompt-body" },
      el(
        "div",
        { className: "vcs-dist-prompt-sub" },
        svgIcon("shield", 14),
        el("span", {
          text: `来自 ${provLabel} 团队仓库 · 已通过数字签名与当前版本兼容性校验`,
        })
      ),
      listEl
    );

    const single = remaining.length === 1 ? remaining[0] : null;
    const primaryLabel = single
      ? single.kind === "update"
        ? "立即更新"
        : "立即安装"
      : `全部安装 (${remaining.length})`;
    const dismissAllLabel = single ? dismissLabelForItem(single) : "全部不再提示";

    const footer = [
      el("button", {
        type: "button",
        className: "mac-btn mac-btn-ghost",
        style: { marginRight: "auto" },
        disabled: Boolean(busyKey),
        text: dismissAllLabel,
        onClick: () => runDismissAll(),
      }),
      el("button", {
        type: "button",
        className: "mac-btn",
        disabled: Boolean(busyKey),
        text: "现在不安装",
        onClick: () => {
          snoozeDistributionItemsForSession(remaining);
          Modal.close("snooze");
          Toast.info("本次暂不安装，稍后可点击顶部「团队更新」随时安装");
        },
      }),
      el("button", {
        type: "button",
        className: "mac-btn mac-btn-primary",
        autofocus: true,
        disabled: Boolean(busyKey),
        text: primaryLabel,
        onClick: () => runInstall(remaining.slice()),
      }),
    ];

    Modal.open({
      title: buildModalTitle(remaining),
      body,
      footer,
      width: "min(560px, 92vw)",
      onClose: (val) => {
        if (val !== "restart" && val !== "done" && val !== "dismissed" && val !== "dismiss_all" && val !== "snooze") {
          // 点击右上角关闭或按 Esc 等同于「现在不安装」，避免后台轮询反复打断
          if (phase === "review" && remaining.length) {
            snoozeDistributionItemsForSession(remaining);
          }
        }
        promptOpen = false;
      },
    });
  };

  renderModal();
  return true;
}

/**
 * 若当前已启用仓库同步且发现尚未在本次会话忽略的兼容更新/插件，在无遮挡弹窗时自动弹出提醒。
 */
export function maybeAutoPromptVcsDistribution(vcsSummary) {
  if (!vcsSummary?.enabled) return false;
  if (promptOpen || isAnyBlockingDialogOpen()) return false;
  if (activityHub.hasBlockingActivity()) return false;
  const unseen = getUnseenPendingItems(vcsSummary.distribution);
  if (!unseen.length) return false;
  return openVcsDistributionPromptModal({
    items: unseen,
    provider: vcsSummary.provider || "svn",
    autoTriggered: true,
  });
}
