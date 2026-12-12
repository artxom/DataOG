/**
 * Data.O.G 4.0「数据迁移」插件前端入口清单 (register.js)
 */

import { registerDesktopApp } from "/js/core/app_registry.js";

registerDesktopApp({
  id: "data_migrator",
  title: "数据迁移",
  defaultSummary: "异构数据迁移 · 归档摆渡 · 轧差验收",
  iconName: "data_migrator",
  iconPath: "M4 7h11l-3-3m3 3l-3 3M20 17H9l3-3m-3 3l3 3",
  iconGradient: "linear-gradient(145deg, #0071e3, #1d4ed8)",
  stylesheets: ["/plugins/data_migrator/style.css"],
  resetOnWorkspaceSwitch: true,
  order: 70,
  loader: async () => {
    const mod = await import("./view.js");
    return new mod.PluginView();
  },
});
