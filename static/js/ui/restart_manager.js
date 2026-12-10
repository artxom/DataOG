/**
 * Data.O.G 前端后台安全重启与重连控制器 (restart_manager.js)
 *
 * 架构红线：
 * - 位于 static/js/ui/，仅导入 ../core/* 与 ./modal.js / ./toast.js，严禁依赖 views/、api/、apps/；
 * - 100% 使用安全 DOM 工厂 (el / clearEl)，零 innerHTML，零阻塞弹窗；
 * - 遵循 Apple HIG 极简行动线：短文案确认 -> 平静居中进度弹窗（锁定防误关）-> 自动无缓存重载。
 */

import { clearEl, el, svgIcon } from "../core/dom.js";
import { authApi, platformApi } from "../core/platform_api.js";
import { Modal } from "./modal.js";
import { Toast } from "./toast.js";

let restartInFlight = false;

function sleep(ms) {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

async function hardReloadAfterRestart() {
  try {
    if (typeof window !== "undefined" && "caches" in window && window.caches?.keys) {
      const keys = await window.caches.keys();
      await Promise.all(keys.map((k) => window.caches.delete(k)));
    }
  } catch (_err) {
    // 忽略受限上下文下的 Cache Storage 异常
  }
  if (typeof window !== "undefined" && window.location) {
    try {
      const url = new URL(window.location.href);
      url.searchParams.set("_reload", String(Date.now()));
      if (typeof window.location.replace === "function") {
        window.location.replace(url.toString());
        return;
      }
      window.location.href = url.toString();
    } catch (_err) {
      window.location.reload?.();
    }
  }
}

/**
 * 执行后端重启并展示 Apple HIG 平静重连进度弹窗，待新 boot_id 就绪后自动无缓存重载工作台。
 */
export async function triggerBackendRestart({
  reason = "manual",
  title = "正在重启后台服务",
  pollIntervalMs = 400,
  timeoutMs = 35000,
} = {}) {
  if (restartInFlight) return { ok: false, busy: true };
  restartInFlight = true;

  const iconWrap = el(
    "div",
    { className: "restart-progress-icon" },
    el("span", { className: "restart-spinner", "aria-hidden": "true" })
  );
  const titleNode = el("div", { className: "restart-status-title", text: title });
  const subNode = el("div", {
    className: "restart-status-sub",
    text: "正在安全通知后台退出并保存状态…",
  });
  const timerNode = el("div", {
    className: "restart-status-meta mono",
    text: "已等待 0.0s",
  });

  const body = el(
    "div",
    { className: "restart-progress-wrap" },
    iconWrap,
    titleNode,
    subNode,
    timerNode
  );

  Modal.open({
    title: "后台重启",
    body,
    footer: [],
    width: "min(400px, 90vw)",
  });
  Modal.setCloseLocked(true);

  const startedAt = Date.now();
  let oldBootId = "";

  try {
    const res = await platformApi.restartBackend(reason);
    oldBootId = String(res?.boot_id || "");
  } catch (err) {
    restartInFlight = false;
    Modal.setCloseLocked(false);
    Modal.close("error");
    Toast.error(err?.message || "重启后台服务失败");
    return { ok: false, error: err?.message || "restart_failed" };
  }

  subNode.textContent = "后台正在重新启动，等待新服务就绪…";

  const pollUntilReady = async (maxWaitMs) => {
    const phaseStart = Date.now();
    let sawOffline = false;

    while (Date.now() - phaseStart < maxWaitMs) {
      const elapsedSec = ((Date.now() - startedAt) / 1000).toFixed(1);
      timerNode.textContent = `已等待 ${elapsedSec}s`;

      await sleep(pollIntervalMs);

      try {
        const st = await authApi.status();
        if (st && st.ok) {
          const nextBootId = String(st.boot_id || "");
          const bootChanged = Boolean(oldBootId && nextBootId && nextBootId !== oldBootId);
          const reconnectedAfterDrop = Boolean(
            sawOffline && (!oldBootId || !nextBootId || nextBootId !== oldBootId)
          );
          if (bootChanged || reconnectedAfterDrop) {
            return { ready: true, bootId: nextBootId };
          }
        }
      } catch (_err) {
        if (!sawOffline) {
          sawOffline = true;
          subNode.textContent = "后台已停止，正在等待新服务启动…";
        }
      }
    }
    return { ready: false, bootId: "" };
  };

  const result = await pollUntilReady(timeoutMs);
  if (result.ready) {
    iconWrap.classList.add("is-done");
    clearEl(iconWrap, svgIcon("check", 24));
    titleNode.textContent = "后台重启完成";
    subNode.textContent = "新服务已就绪，正在刷新工作台…";
    timerNode.textContent = `耗时 ${((Date.now() - startedAt) / 1000).toFixed(1)}s`;
    await sleep(180);
    restartInFlight = false;
    await hardReloadAfterRestart();
    return { ok: true, bootId: result.bootId };
  }

  // 超时兜底：解除锁定并提供重试或手动刷新，绝不卡死用户
  restartInFlight = false;
  Modal.setCloseLocked(false);
  titleNode.textContent = "等待重连超时";
  subNode.textContent = "后台重启耗时较长，可继续等待重连或手动刷新页面。";

  const closeBtn = el("button", {
    type: "button",
    className: "mac-btn",
    text: "关闭",
    onClick: () => Modal.close("timeout"),
  });
  const reloadBtn = el("button", {
    type: "button",
    className: "mac-btn",
    text: "手动刷新",
    onClick: () => hardReloadAfterRestart(),
  });
  const retryBtn = el("button", {
    type: "button",
    className: "mac-btn mac-btn-primary",
    text: "继续重连",
    onClick: () => triggerBackendRestart({ reason, title, pollIntervalMs, timeoutMs }),
  });

  Modal.open({
    title: "后台重启",
    body,
    footer: [closeBtn, reloadBtn, retryBtn],
    width: "min(420px, 90vw)",
  });
  return { ok: false, timeout: true };
}

/**
 * 左上角系统菜单或横幅点击「重启后台服务」后的简洁确认对话框。
 */
export async function confirmAndRestartBackend({ reason = "system_menu" } = {}) {
  const confirmed = await new Promise((resolve) => {
    const body = el(
      "div",
      { className: "restart-prompt-body" },
      el(
        "div",
        { className: "restart-prompt-hero" },
        el("div", { className: "restart-prompt-icon is-accent", "aria-hidden": "true" }, svgIcon("refresh", 20)),
        el(
          "div",
          { className: "restart-prompt-copy" },
          el("div", { className: "restart-prompt-title", text: "立即重启 Data.O.G 后台服务？" }),
          el("div", {
            className: "restart-prompt-desc",
            text: "已安装的插件或更新包将在重启后生效，耗时约 2–4 秒并自动刷新界面。",
          })
        )
      ),
      el("div", {
        className: "restart-prompt-note",
        text: "请先确认当前无正在执行的数据库贯标或同步任务。",
      })
    );

    const cancelBtn = el("button", {
      type: "button",
      className: "mac-btn",
      text: "取消",
      onClick: () => Modal.close("cancel"),
    });
    const okBtn = el("button", {
      type: "button",
      className: "mac-btn mac-btn-primary",
      autofocus: true,
      text: "立即重启",
      onClick: () => Modal.close("restart"),
    });

    Modal.open({
      title: "重启后台服务",
      body,
      footer: [cancelBtn, okBtn],
      width: "min(440px, 90vw)",
      onClose: (val) => resolve(val === "restart"),
    });
  });

  if (!confirmed) return false;
  await triggerBackendRestart({ reason });
  return true;
}

/**
 * 安装插件包或更新包成功后立即弹出的重启引导对话框。
 */
export async function promptRestartAfterInstall({
  kind = "plugin",
  itemLabel = "",
  version = "",
} = {}) {
  const isUpdate = kind === "update";
  const verSuffix = version ? ` v${String(version).replace(/^v/i, "")}` : "";
  const headline = isUpdate
    ? `增量更新包${verSuffix} 已安装就绪`
    : itemLabel
    ? `插件「${itemLabel}」${verSuffix} 已安装就绪`
    : `应用插件${verSuffix} 已安装就绪`;
  const desc = isUpdate
    ? "是否立即重启后台服务以切换至新版本？原有配置与工作区进度 100% 保留。"
    : "是否立即重启后台服务以加载并启用该插件？重启完成后页面将自动刷新。";

  const shouldRestart = await new Promise((resolve) => {
    const body = el(
      "div",
      { className: "restart-prompt-body" },
      el(
        "div",
        { className: "restart-prompt-hero" },
        el("div", { className: "restart-prompt-icon is-success", "aria-hidden": "true" }, svgIcon("check", 20)),
        el(
          "div",
          { className: "restart-prompt-copy" },
          el("div", { className: "restart-prompt-title", text: headline }),
          el("div", { className: "restart-prompt-desc", text: desc })
        )
      )
    );

    const laterBtn = el("button", {
      type: "button",
      className: "mac-btn",
      text: "稍后重启",
      onClick: () => Modal.close("later"),
    });
    const nowBtn = el("button", {
      type: "button",
      className: "mac-btn mac-btn-primary",
      autofocus: true,
      text: "立即重启后端",
      onClick: () => Modal.close("restart"),
    });

    Modal.open({
      title: isUpdate ? "更新包安装完成" : "插件安装完成",
      body,
      footer: [laterBtn, nowBtn],
      width: "min(450px, 90vw)",
      onClose: (val) => resolve(val === "restart"),
    });
  });

  if (!shouldRestart) return false;
  await triggerBackendRestart({
    reason: isUpdate ? "update_installed" : "plugin_installed",
  });
  return true;
}

/**
 * 左上角系统菜单点击「退出 Data.O.G」后优雅停止隐藏后台服务并提示关闭窗口。
 */
export async function confirmAndShutdownBackend({ reason = "system_menu_quit" } = {}) {
  const confirmed = await new Promise((resolve) => {
    const body = el(
      "div",
      { className: "restart-prompt-body" },
      el(
        "div",
        { className: "restart-prompt-hero" },
        el("div", { className: "restart-prompt-icon is-accent", "aria-hidden": "true" }, svgIcon("lock", 20)),
        el(
          "div",
          { className: "restart-prompt-copy" },
          el("div", { className: "restart-prompt-title", text: "安全退出 Data.O.G？" }),
          el("div", {
            className: "restart-prompt-desc",
            text: "将优雅停止本地后台服务并完整保存工作区与配置，随时可再次从桌面图标打开。",
          })
        )
      )
    );

    const cancelBtn = el("button", {
      type: "button",
      className: "mac-btn",
      text: "取消",
      onClick: () => Modal.close("cancel"),
    });
    const quitBtn = el("button", {
      type: "button",
      className: "mac-btn mac-btn-danger",
      autofocus: true,
      text: "安全退出",
      onClick: () => Modal.close("quit"),
    });

    Modal.open({
      title: "退出 Data.O.G",
      body,
      footer: [cancelBtn, quitBtn],
      width: "min(430px, 90vw)",
      onClose: (val) => resolve(val === "quit"),
    });
  });

  if (!confirmed) return false;

  try {
    await platformApi.shutdownBackend(reason);
  } catch (err) {
    Toast.error(err?.message || "停止后台服务失败");
    return false;
  }

  const doneBody = el(
    "div",
    { className: "restart-progress-wrap" },
    el("div", { className: "restart-progress-icon is-done" }, svgIcon("check", 24)),
    el("div", { className: "restart-status-title", text: "Data.O.G 已安全退出" }),
    el("div", { className: "restart-status-sub", text: "后台服务已停止，您现在可以关闭此应用窗口。" })
  );
  Modal.open({
    title: "已退出",
    body: doneBody,
    footer: [
      el("button", {
        type: "button",
        className: "mac-btn mac-btn-primary",
        text: "关闭窗口",
        onClick: () => {
          try {
            window.close();
          } catch (_e) {
            // 忽略浏览器安全策略限制
          }
          Modal.close("closed");
        },
      }),
    ],
    width: "min(400px, 90vw)",
  });
  try {
    setTimeout(() => {
      try {
        window.close();
      } catch (_e) {
        // ignore
      }
    }, 350);
  } catch (_e) {
    // ignore
  }
  return true;
}
