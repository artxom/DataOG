# Data.O.G 4.0 独立插件开发工作区规范 (AGENTS.md)

本工作区由 **Data.O.G 4.0 Plugin SDK (`v4.6.0` / ABI `v4.0`)** 自动生成，用于在不掺杂 Data.O.G 主仓海量代码与上下文的前提下，独立开发、测试、预览并打包可无缝拼插进 Data.O.G 的应用模块。

> **面向 Gemini Antigravity 的自动执行铁律（必读）**：
> - 开发者（用户）**不会**手动在终端敲写任何校验、单元测试、预览或打包命令。
> - 只要你在本工作区完成代码开发、重构或缺陷修复，**必须主动使用命令行/工具自动调用**下方第 2 节的 `validate_plugin.py` 强合约校验与 `unittest` 单元测试，需要可视化验真时主动拉起 `dev_host.py --no-browser`（或配合 `--dev-plugin` 联调），需要交付安装包时主动调用 `pack_plugin.py`，并直接向用户汇报执行结果。

## 0. 本工具初始业务目标与需求描述
通过协同底座里「2. 落标绑定与贯标」 和 「3.跨环境对比」的工作成果，按照渤海银行的模板需求，导出需要填写的模板信息。要利用原有平台底座的信息和 AI api key

## 1. 工作区结构与严苛红线
- `plugin.json`：插件元信息契约清单（`api_version = "4.0"`、`plugin_id`、`desktop_app`、`backend`、`storage`）。
- `backend/`：纯 Python 插件后端（`__init__.py` 导出 `MODULE_SPEC`，`router.py` / `service.py` / `schemas.py`）。
  - **相对导入铁律**：模块内部互引一律使用**相对导入**（`from .service import ...`），确保在离线沙箱与真实 Data.O.G (`dataog_plugins.<plugin_id>`) 中零修改通用。
  - **底座调用铁律**：通过 `core.platform.*` 与 `ctx: PlatformContext = Depends(get_platform_context)` 调用底座能力，详细 API 见 [`.dataog_sdk/CONTRACT.md`](.dataog_sdk/CONTRACT.md) 与 [`.dataog_sdk/stubs/core/platform/`](.dataog_sdk/stubs/core/platform/)。
  - **依赖限制**：严禁在 `backend/` 或 `backend/vendor/` 放入 `.pyd`/`.so`/`.dylib`/`.dll`/`.exe`/`.jar` 等编译态二进制，严禁导入 `modules.*`。
  - **路由安全**：`router.py` 所有 `@router.*` 端点必须注入 `ctx: PlatformContext = Depends(get_platform_context)` 并声明完整类型注解。
- `frontend/`：零构建原生 ES Modules 前端（`register.js`、`api.js`、`view.js`、`style.css`）。
  - **根绝对导入**：导入平台底座前端模块必须使用 `/js/core/*.js` 与 `/js/ui/*.js`（以及 `/plugins/<plugin_id>/style.css`），详见 [`.dataog_sdk/frontend_api.d.ts`](.dataog_sdk/frontend_api.d.ts)。
  - **零 XSS 与非阻塞交互**：严禁出现 `innerHTML`、`outerHTML`、`insertAdjacentHTML`、`document.write`、`eval`、`new Function` 及 `window.alert`/`confirm`/`prompt`；一律使用 `/js/core/dom.js` (`el` / `clearEl`) 与 `/js/ui/modal.js` (`Modal`)。
  - **左侧栏与目录树统一规范**：若界面包含左侧分栏（`.mac-sidebar` / Schema 目录树选单），一律复用 `/js/ui/sidebar_resizer.js` (`SidebarResizer`) 挂载 `.mac-split-resizer` 支持拖拽调宽与持久化；若挂载 `/js/ui/database_tree.js` (`DatabaseTree`)，须接入「忽略」「忽略其他」与已忽略 Schema 恢复能力。

## 2. Antigravity 可直接调用的双轨校验、预览与打包命令
1. **运行强合约与离线 ASGI 冒烟校验（每次改完必跑）**：
   ```bash
   python3 .dataog_sdk/validate_plugin.py
   ```
2. **运行单元测试（离线零主仓依赖，每次改完必跑）**：
   ```bash
   python3 -m unittest discover -s tests -p "test_*.py" -v
   ```
3. **启动离线 macOS 桌面沙箱浏览器预览**（预置 `conn_demo_sqlite` 真实只读库与双库 SQLite 持久化）：
   ```bash
   python3 .dataog_sdk/dev_host.py --port 18090 --no-browser
   ```
4. **热挂载到本机真实 Data.O.G 联调真实数据库 / AI 大模型**（在 Data.O.G 主仓库目录执行）：
   ```bash
   python3 app.py --dev-plugin /path/to/this_plugin_workspace
   ```
5. **发布打包（生成可过银行网关的 `.zip` 与 `.dogapp`）**：
   ```bash
   python3 .dataog_sdk/pack_plugin.py --check-only
   # 生产签名打包（由发布者提供私钥路径或环境变量 DATAOG_UPDATE_SIGNING_KEY）：
   python3 .dataog_sdk/pack_plugin.py --sign-key /path/to/master_ed25519.key --output-dir dist
   ```
