---
name: release-and-ship
description: >-
  Use whenever finishing code, frontend, packaging, or runtime changes in DataOG
  to execute the mandatory SemVer version bump, GitHub Flow merge to main,
  annotated vX.Y.Z tag creation and push that triggers GitHub Actions
  Windows DataOG.exe compilation and Release publishing.
---

# Data.O.G 发版与自动编译打包闭环规范 (Release & Ship)

在 Data.O.G 仓库中，`.github/workflows/ci.yml` 仅在推送 `v*` 标签或手动触发 `workflow_dispatch` 时运行，专注于纯 Windows 打包（`python build_exe.py --skip-tests`）与 2 秒极速启动冒烟自检（`DataOG.exe --smoke-test`），并自动发布至 GitHub Releases；全量自动化单元测试均在**发布合入 `main` 前于本地完成**。因此，**任何涉及代码、前端、打包配置或运行时行为的变更合入 `main` 后，必须执行本发版闭环**。

## 1. 确定下一个 SemVer 版本号

1. 查看当前最新正式标签：
   ```bash
   git tag -l --sort=-v:refname | head -n 5
   ```
2. 按变更性质确定 `X.Y.Z`：
   - **缺陷修复、性能优化、文档或交互收敛**：递增修订号 `PATCH + 1`（例如 `v2.7.0` → `v2.7.1`）。
   - **新增独立功能特性或模块能力**：递增次版本号 `MINOR + 1, PATCH = 0`（例如 `v2.7.1` → `v2.8.0`）。
   - **架构或持久化结构重大升级**：递增主版本号 `MAJOR + 1, MINOR = 0, PATCH = 0`。

## 2. 实景 Wiki 手册同步门禁 (`tools/wiki_studio/`)

每次发版前必须核验实景操作手册 (`wiki/`) 与当前代码的一致性，杜绝手册与功能漂移：

- **`MINOR` / `MAJOR` 重要功能迭代或界面重构（强制更新 Wiki）**：
  1. 执行 `python3 tools/wiki_studio/cli.py status`（基于 `tools/wiki_studio/chapter_map.json` 精准识别受影响的 1–2 个章节）；
  2. 同步更新受影响章节的分镜动作/解说文案（新增大型模块时注册新章节），运行 `cli.py record --stale` 定向重录受影响章节（按文本哈希复用未改句配音缓存，单章约 70 秒）并执行 `verify_wiki_e2e.py` 双模式巡检；
  3. 提交更新后的 `wiki/`、`tools/wiki_studio/manifests/` 与 `tools/wiki_studio/studio_state.json`。
- **`PATCH` 修订版本（纯缺陷修复、性能优化、打包配置或无界面流程变更）**：
  - 无需盲目重录大体积视频；执行 `python3 tools/wiki_studio/cli.py build-data --version X.Y.Z` 与 `python3 tools/wiki_studio/cli.py verify-assets` 同步版本元信息并校验资产完整性即可。

## 3. 同步版本声明（必查清单）

将新版本号 `X.Y.Z` 精确同步到以下位置（CI 会在每次 `v*` 标签自动发布四类产物：精简免权限安装包 `DataOG-Setup-Windows-x64-vX.Y.Z.exe`、精简便携包 `DataOG-Windows-x64-vX.Y.Z.zip`、独立离线可融合手册包 `DataOG-Wiki-Offline-vX.Y.Z.zip` 与签名同系列增量升级包 `DataOG-Update-vX.Y.Z.zip`）：

1. `app.py` 与 `core/app_kernel.py`：`app.py` 中的 `BASE_APP_VERSION = "X.Y.Z"`，以及 `core/app_kernel.py` 中的 `APP_VERSION = "X.Y.Z"`（`FastAPI(version=APP_VERSION)` 与启动横幅共用该常量）。
2. `core/platform/context.py` 与 `core/platform/plugin_sdk_exporter.py`：`self.app_version = "X.Y.Z"`、`build_platform_bootstrap()` 返回字典中的 `"version": "X.Y.Z"` 及兜底版本。
3. `static/index.html`、`static/js/ui/system_menu.js`、`static/js/views/updates_view.js` 与 `wiki/index.html` / `wiki/assets/js/wiki_app.js` / `wiki/assets/js/wiki_data.js`：同步界面与手册版本元信息。
4. `CHANGELOG.md`：将 `## [Unreleased]` 下已完成的变更归并至新建章节 `## [X.Y.Z] - YYYY-MM-DD`（同类型 `### Added` / `### Changed` / `### Fixed` / `### Security` 合并去重），并保留空的 `## [Unreleased]` 标题供下一次迭代使用。
5. `README.md`：更新顶部一级标题 `Data.O.G vX.Y.Z`、目录速览中的 `app.py` 版本注释、「里程碑版本演进记录」表格（将新版本行标为 `当前正式版` 并移除上一版本的该标记），以及自动化测试总项数。
6. `AGENTS.md`：更新第 5 节当前主干版本为 `vX.Y.Z` 与测试总数（单文件上限为 `10 MB`，不再设置 `24,000` 字节限制）。

> [!CAUTION]
> **严禁误改工作区文件格式协议版本号**：`core/platform/workspace_hub.py` 中的 `WORKSPACE_FORMAT_VERSION` 代表 `.dataog.db` 团队共享工作区底层结构兼容协议，**不得**随常规代码发版改动；仅当工作区表结构或导入合并协议发生不兼容演进时才按协议变更规则调整。

## 4. 本地双门禁全量校验（合并前必过）

版本声明与文档同步完成后，在本地运行全量自动化测试与极速启动冒烟自检，确认无回归：

```bash
python3 -m unittest discover -s tests -p "test_*.py" -v
python3 app.py --smoke-test
```

同步执行 `git status -sb` 与 `git diff --stat`，确认工作区干净、无未跟踪临时文件、无 `.db` 状态库或私钥文件。

## 5. 提交、合入 `main`、打标推送与收尾

1. 在工作分支提交并合并回 `main`：
   ```bash
   git add .
   git commit -m "chore(release): 发布 vX.Y.Z 版本"
   git checkout main
   git merge --no-ff <working-branch> -m "Merge <working-branch>: 发布 vX.Y.Z"
   ```
2. 若需，在 `main` 上确认双门禁通过后推送 `main`，并创建推送附注标签触发 GitHub Actions Windows 打包与 Release 发布：
   ```bash
   git push origin main
   git tag -a vX.Y.Z -m "Release vX.Y.Z: <简明版本特性与修复摘要>"
   git push origin vX.Y.Z
   ```
3. 清理已合并的临时工作分支，并验证远端分支与标签就位：
   ```bash
   git branch -d <working-branch>
   git ls-remote --tags origin vX.Y.Z
   ```
