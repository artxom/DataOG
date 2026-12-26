---
name: dataog-plugin-dev
description: >-
  Guide for developing, testing, validating, previewing, and packaging a Data.O.G 4.0
  external plugin module in this standalone workspace.
---

# Data.O.G 4.0 独立插件开发标准工作流

> **重要执行约定**：用户不会自行手动运行终端命令。Antigravity 在完成代码编辑后必须主动代为调用 `validate_plugin.py`、`unittest`、需要预览时启动 `dev_host.py --no-browser`，以及按需运行 `pack_plugin.py --check-only` 或签名打包。

1. 先阅读 `AGENTS.md`、`.dataog_sdk/CONTRACT.md` 与 `plugin.json`，确认 `plugin_id`、`api_prefix` (`/api/modules/<plugin_id>`) 与所需存储表 (`storage.workspace_tables` / `storage.private_tables`)。
2. 编辑 `backend/`：
   - 若使用业务表，在 `backend/service.py` 通过 `ctx.store.register_table_schema(..., scope="workspace" | "private")` 建表，用 `ctx.store.module_db(scope=...)` 读写。
   - 查询数据库只用 `ctx.query_engine.execute_readonly_sql(...)` 或 `ctx.connection_hub.readonly_session(...)`。
   - 长耗时任务使用 `core.platform.http_utils.run_tracked_task`。
   - 内部文件引用一律使用相对导入（`from .service import ...`）。
3. 编辑 `frontend/`：
   - `register.js` 调用 `registerDesktopApp({ id, title, iconPath, iconGradient, stylesheets: ["/plugins/<plugin_id>/style.css"], loader: ... })`。
   - 仅从 `/js/core/*` 与 `/js/ui/*` 导入，100% 使用 `el()` / `clearEl()` 构造 DOM，弹窗使用 `Modal`，提示使用 `Toast`；有左侧分栏时复用 `/js/ui/sidebar_resizer.js`。
4. 测试与单仓规范：
   - `tests/test_plugin.py` 必须优先读取 `DATAOG_SDK_DIR` 环境变量（回退 `_ROOT/.dataog_sdk`），以原生兼容主仓 `python3 tools/ci_plugin_runner.py verify <plugin_id>` 与 GitHub Actions 零漂移校验。
   - 单仓模式下 `.dataog_sdk/`、`.dataog_dev_data/`、`dist/` 与客户样本 `*.xlsx` 均严禁提交入库；需要刷新本地 SDK 时在主仓执行 `python3 tools/ci_plugin_runner.py sync-sdk <plugin_id>`。
5. 主动验证、签名打包与强制自动发版（改完即全自动执行，无需用户催促）：
   - 按 SemVer 递增 `plugin.json` 及受影响工具版本号（修复升 `PATCH`，新特性升 `MINOR`）；
   - 运行 `python3 .dataog_sdk/validate_plugin.py`、`python3 -m unittest discover -s tests -p "test_*.py" -v`，并在主仓运行 `python3 tools/ci_plugin_runner.py verify toolkit --expect-tag plugin/toolkit/vX.Y.Z`；
   - 需要视觉验证时运行 `python3 .dataog_sdk/dev_host.py --port 18090 --no-browser` 并打开浏览器预览；
   - 立即在主仓执行签名打包 `python3 tools/ci_plugin_runner.py pack toolkit --output-dir plugins/toolkit/dist --sign-key .keygen_secrets/master_ed25519.key --skip-verify`（`dist/` 与私钥严禁入库）；
   - 仅暂存 `plugins/toolkit/` 变更并提交推送至 `main`，随即创建并推送附注标签 `git tag -a plugin/toolkit/vX.Y.Z -m "..."` 与 `git push origin plugin/toolkit/vX.Y.Z`，触发 GitHub Actions 自动发布官方插件 GitHub Release。
