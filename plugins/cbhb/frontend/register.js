/**
 * Data.O.G 4.0 插件前端入口清单 (register.js)
 */

import { registerDesktopApp } from "/js/core/app_registry.js";

registerDesktopApp({
  id: "cbhb",
  title: "渤海银行行内平台对接",
  defaultSummary: "按 Schema 导出渤海银行 PG/DWS 元数据登记模板",
  iconName: "cbhb",
  iconPath: "M4 19h16M7 16V9m5 7V5m5 11v-4",
  iconGradient: "linear-gradient(145deg, #2563eb, #1d4ed8)",
  stylesheets: ["/plugins/cbhb/style.css"],
  resetOnWorkspaceSwitch: true,
  order: 70,
  loader: async () => {
    const mod = await import("./view.js");
    return new mod.PluginView();
  },
});
