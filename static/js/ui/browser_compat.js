/**
 * Data.O.G 浏览器环境兼容检测与建议提示组件 (browser_compat.js)
 * 严格遵循零 XSS (零 innerHTML) 与公共组件零业务反向依赖红线。
 */

import { badge, el } from "../core/dom.js";

export const BROWSER_MIN_VERSIONS = Object.freeze({
  chrome: 111,
  edge: 111,
  firefox: 121,
});

export const BROWSER_ADVICE_TEXT =
  "建议下载最新的 Chrome 或 FireFox 浏览器，使用旧版浏览器可能导致部分功能异常或 UI 界面错乱";

export const BROWSER_MIN_VERSION_TEXT =
  "建议最低运行版本：Chrome 111+ / FireFox 121+（兼容 Edge 111+）";

export const BROWSER_FULL_NOTICE = `${BROWSER_ADVICE_TEXT} · ${BROWSER_MIN_VERSION_TEXT}`;

function parseMajorVersion(ua, regex) {
  const m = regex.exec(ua);
  if (!m || !m[1]) return null;
  const num = Number.parseInt(m[1], 10);
  return Number.isFinite(num) && num > 0 ? num : null;
}

/**
 * 解析当前运行浏览器内核与主版本号，并结合关键现代 CSS 特性检测是否低于建议最低版本。
 */
export function detectBrowserCompatibility(
  userAgent = typeof navigator !== "undefined" ? navigator.userAgent : "",
  cssSupportsFn = typeof globalThis !== "undefined" && typeof globalThis.CSS?.supports === "function"
    ? (prop, val) => (val === undefined ? globalThis.CSS.supports(prop) : globalThis.CSS.supports(prop, val))
    : null
) {
  const ua = String(userAgent || "");
  let engine = "unknown";
  let label = "当前浏览器";
  let version = null;

  if (/Edg\//i.test(ua)) {
    engine = "edge";
    label = "Microsoft Edge";
    version = parseMajorVersion(ua, /Edg\/(\d+)/i);
  } else if (/Firefox\//i.test(ua) && !/Seamonkey\//i.test(ua)) {
    engine = "firefox";
    label = "FireFox";
    version = parseMajorVersion(ua, /Firefox\/(\d+)/i);
  } else if (/(?:Chrome|CriOS)\//i.test(ua) && !/OPR\//i.test(ua)) {
    engine = "chrome";
    label = "Chrome";
    version = parseMajorVersion(ua, /(?:Chrome|CriOS)\/(\d+)/i);
  } else if (/Version\/\d+.*Safari\//i.test(ua)) {
    engine = "safari";
    label = "Safari";
    version = parseMajorVersion(ua, /Version\/(\d+)/i);
  }

  const minVersion = BROWSER_MIN_VERSIONS[engine] ?? null;
  const missingFeatures = [];
  if (typeof cssSupportsFn === "function") {
    try {
      if (!cssSupportsFn("color", "color-mix(in srgb, red 50%, blue)")) {
        missingFeatures.push("color-mix()");
      }
    } catch (_e) {
      // 忽略异常
    }
    try {
      if (!cssSupportsFn("selector(:has(*))")) {
        missingFeatures.push(":has()");
      }
    } catch (_e) {
      // 忽略异常
    }
  }

  const versionTooOld = Boolean(minVersion && version !== null && version < minVersion);
  const outdated = versionTooOld || missingFeatures.length > 0;
  return {
    engine,
    label,
    version,
    minVersion,
    missingFeatures,
    outdated,
    supported: !outdated,
  };
}

/**
 * 构建登录/激活页底部精简浏览器环境建议卡片（遵循 Apple HIG 呼吸感与克制层级）。
 */
export function createBrowserAdviceBanner(compat = detectBrowserCompatibility()) {
  const isOutdated = Boolean(compat?.outdated);
  const verHint =
    compat?.version && compat?.label
      ? isOutdated
        ? `当前检测到 ${compat.label} ${compat.version}（低于建议版本）`
        : `当前环境：${compat.label} ${compat.version}`
      : "";

  return el(
    "aside",
    {
      className: `auth-browser-advice ${isOutdated ? "is-outdated" : ""}`.trim(),
      role: isOutdated ? "alert" : "note",
      "aria-label": "浏览器版本建议",
    },
    el(
      "div",
      { className: "auth-browser-advice-head" },
      badge(isOutdated ? "浏览器版本过旧" : "浏览器建议", isOutdated ? "warn" : "info"),
      verHint ? el("span", { className: "auth-browser-advice-ver", text: verHint }) : null
    ),
    el("div", { className: "auth-browser-advice-text", text: BROWSER_ADVICE_TEXT }),
    el("div", { className: "auth-browser-advice-min", text: BROWSER_MIN_VERSION_TEXT })
  );
}
