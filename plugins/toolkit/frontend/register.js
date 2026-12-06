/**
 * Data.O.G 4.0 插件前端入口清单 (register.js)
 */

import { registerDesktopApp } from "/js/core/app_registry.js";

registerDesktopApp({
  id: "toolkit",
  title: "便利工具箱",
  defaultSummary: "批量日期复制 · 审计日志 · 扩展工具",
  iconName: "toolkit",
  iconPath:
    "M12 3l8 4.5v9L12 21l-8-4.5v-9L12 3zm0 2.3L6.2 8.5 12 11.7l5.8-3.2L12 5.3zm-6 5.2v5l5 2.8v-5l-5-2.8zm12 0l-5 2.8v5l5-2.8v-5z",
  iconGradient: "linear-gradient(145deg, #0ea5e9, #4f46e5)",
  stylesheets: ["/plugins/toolkit/style.css"],
  resetOnWorkspaceSwitch: true,
  order: 70,
  loader: async () => {
    const mod = await import("./view.js");
    return new mod.PluginView();
  },
});
