/**
 * Data.O.G v5.0.0 独立桌面应用「数据比对」注册清单 (apps/comparator/register.js)
 */

import { registerDesktopApp } from "../../core/app_registry.js";

registerDesktopApp({
  id: "comparator",
  title: "数据比对",
  defaultSummary: "跨库 · 同库 · 结构 · 全量对账",
  iconName: "comparator",
  iconPath:
    "M4 6a2 2 0 0 1 2-2h3.5a2 2 0 0 1 2 2v12a2 2 0 0 1-2 2H6a2 2 0 0 1-2-2V6zm10.5 0a2 2 0 0 1 2-2H18a2 2 0 0 1 2 2v12a2 2 0 0 1-2 2h-1.5a2 2 0 0 1-2-2V6zM9.5 9h5m0 0-2-2m2 2-2 2m2 4h-5m0 0 2-2m-2 2 2 2",
  iconGradient: "linear-gradient(145deg, #0ea5e9, #2563eb)",
  stylesheets: ["/js/apps/comparator/style.css"],
  resetOnWorkspaceSwitch: true,
  order: 35,
  legacyRoutes: {
    cross_comparator: {},
  },
  loader: async () => {
    const mod = await import("./view.js");
    return new mod.ComparatorView();
  },
});
