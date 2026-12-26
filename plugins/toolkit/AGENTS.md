# Data.O.G 4.0 独立插件开发工作区规范 (AGENTS.md)

本工作区由 **Data.O.G 4.0 Plugin SDK (`v4.4.0` / ABI `v4.0`)** 自动生成，用于在不掺杂 Data.O.G 主仓海量代码与上下文的前提下，独立开发、测试、预览并打包可无缝拼插进 Data.O.G 的应用模块。

> **面向 Gemini Antigravity 的自动执行与强制打包发版铁律（永久生效，必读）**：
> - 开发者（用户）**不会**手动在终端敲写任何校验、单元测试、预览、提交、打包或发版命令，也**不需要**用户再次催促发版。
> - 只要你在本工作区完成任何代码、前端、配置或运行时变更，**必须主动、一次性完整执行以下闭环后才算交付完成**：
>   1. **递增 SemVer 版本号**：按变更性质同步更新 `plugin.json`（修复升 `PATCH`，新特性升 `MINOR`）及受影响工具的 `ToolDescriptor.version`；
>   2. **全量本地门禁校验**：运行 `python3 .dataog_sdk/validate_plugin.py`、`python3 -m unittest discover -s tests -p "test_*.py" -v`，并在主仓执行 `python3 tools/ci_plugin_runner.py verify toolkit` 确认零漂移通过；涉及 UI 改动时同步通过 `dev_host.py --no-browser` 实景验真；
>   3. **立刻本地签名打包**：使用主仓 `.keygen_secrets/master_ed25519.key`（严禁读取打印或提交私钥及 `dist/`）执行 `python3 tools/ci_plugin_runner.py pack toolkit --output-dir plugins/toolkit/dist --sign-key .keygen_secrets/master_ed25519.key --skip-verify`，就地产出已签名 `.dogapp`、`.zip` 与 `SHA256SUMS.txt`；
>   4. **立刻提交、推送并打插件发布标签触发云端 Release**：仅暂存 `plugins/toolkit/` 下已变更源码（绝不混入同仓其他插件未提交改动、`.dataog_sdk/`、`dist/` 或私钥），提交至 `main` 并 `git push origin main`，随即创建并推送附注标签 `git tag -a plugin/toolkit/vX.Y.Z -m "..."` 与 `git push origin plugin/toolkit/vX.Y.Z`，触发 GitHub Actions (`plugins-release.yml`) 自动构建并发布官方插件 GitHub Release（仅用户明确要求“暂不发版”时例外）。

## 0. 本工具初始业务目标与需求描述
我会给你提供一些我已经开发好的存储过程，请你充分理解功能之后，改造成可靠的系统功能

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

## 1.5 UI/UX 设计与 Apple HIG 审美铁律（所有前端页面必遵）
所有新功能界面设计与旧界面重构，必须以 **Apple Inc. 桌面应用（macOS HIG）** 的克制与直觉为标准，严格遵守以下准则（详细执行清单见 `.agents/skills/apple-hig-ux/SKILL.md`）：
1. **行动线优先，禁止单页堆砌**：先按人类直觉梳理操作轨迹，再决定界面元素。严禁将「参数配置 + 预检 + 执行 + 详细日志/报告」堆在同一个长滚动页面里。多阶段任务优先采用 **分步聚焦切换卡片（Stepper + 居中主卡片）**（如 `1. 选定范围 → 2. 核对清单 → 3. 执行进度 → 4. 完成回执`），每步画布中央只突出一张高留白卡片与一个明确主按钮，支持清晰回退修改。
2. **极低文字密度，拒绝解释性文字墙**：主界面严禁出现大段功能介绍、长句说明横幅或冗余徽标；每个标签尽量控制在 2–6 字内，让控件自身与视觉结构完成自解释。涉及「从 A 到 B」的映射/区间（如来源日 → 目标区间、源库 → 目标库），使用左右视觉流向卡片、方向箭头、快捷胶囊与实时数字徽章表达。
3. **次要能力按需收纳**：高级方言参数、模板管理、AI 辅助（自然语言填参/失败归因）、SQL 存证与原文本报告等次要功能，一律收敛到安静的顶栏/角标按钮中，通过 **Apple Sheet / `Modal` 弹窗** 或 **默认折叠区** 按需展开，主画布只保留 80% 高频必选项；严禁在顶栏和侧栏放两套重复导航。
4. **苹果风格总体进度展示（执行态）**：长耗时或批量执行过程必须切换至专注的居中进度视图——核心为平滑的 **环形总体进度（SVG Ring + 大字号 `tabular-nums` 百分比 + 完成步数）**、柔和脉冲当前项提示与预计剩余时间（ETA）、按步/按日亮起的胶囊进度轨道、紧凑逐项队列，以及底部安静的「停止/回滚」按钮。
5. **Apple Pay 风格清晰回执单（结果态）与账单式历史**：任务结束后收敛为一张高可读性回执卡片（顶部状态徽章 + 一句话结论 + 批次号/耗时 + 3–4 格大字号 KPI + 精简逐项结果行与按需「SQL 存证 / AI 诊断」入口 + 存证脚标与导出/重试/再来一笔按钮）；历史审计列表复用同样的「列表 + 同款回执单」主从设计。
6. **大改版先出交互原型**：新增复杂工具或重大 UI 改版时，优先先通过交互原型对齐行动线与信息密度，确认后再落地正式前端代码。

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
