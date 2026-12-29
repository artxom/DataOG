# Data.O.G 项目记忆与架构工程规范 (AGENTS.md)

## 1. 项目定位与核心设计哲学
- **官方品牌与产物**：**`Data.O.G`**（GitHub 仓库：`https://github.com/artxom/DataOG.git`，Windows 独立打包文件名 `DataOG.exe`），基于 `FastAPI` + `Pydantic` + 零构建原生 ES Modules 构建的 **macOS 桌面级多功能数据工程与治理一体化系统**。
- **核心设计原则**：
  1. **强底座共享**：连接档案、自定义 JDBC 驱动、只读/通用 SQL 执行、库表字段元数据缓存、全局数据标准字典 (`StandardCatalog`)、AI 大模型接入 (`LLMHub`)、离线激活授权 (`LicenseHub`) 及三层分离工作区持久化均由底座提供，一次配置、全模块零延迟共享。
  2. **macOS 桌面化模块隔离**：桌面保持纯净留白，底部居中悬浮毛玻璃 **Dock 栏**承载五大独立业务应用，支持红黄绿窗口生命周期（🔴关闭销毁重置、🟡最小化收纳至 Dock 分隔线右侧 100% 保留现场、🟢最大化全屏切换并自动下沉 Dock）；业务模块间严格**零私有互引**，跨模块协作一律通过 `PlatformContext` 数据契约或 `PlatformStateStore` 完成。

## 2. 核心分层与模块化铁律
所有迭代必须严格遵循 **「平台微内核底座 (`core/platform/`) + macOS 桌面外壳与组件 (`static/`) + 独立插件模块 (`modules/<module_id>/`)」** 架构：

### 2.1 全局共享底座层 (`core/platform/`)
业务模块严禁私自管理数据库密码、AI Key 或重复编写目录 SQL，一律通过 `PlatformContext` 注入调用七大中枢：
1. **双轨驱动与全局连接 (`DriverManager` & `ConnectionHub`)**：原生通道免 Java 覆盖 PG/华为 DWS/openGauss/金仓 (`psycopg2`)、MySQL/OceanBase/Doris/StarRocks/TiDB (`PyMySQL`)、`sqlite3` 及纯 Python `InceptorThriftClient`；扩展通道通过按需懒加载 `JPype1` + `URLClassLoader` 加载安全校验后的自定义 JDBC `.jar`（达梦 DM8/Oracle/DB2/GBase 等）；无 JRE 时绝不影响原生驱动运行；支持 `(db_type, host, port, dbname)` / `jdbc_url` 端点指纹匹配与 `readonly_session` / `probe_session` 60s 温连接复用。
2. **元数据共享与缓存检索 (`MetadataHub`)**：统一 `Schema → Table/View/MatView → ColumnMeta` 模型，深度库走批量高性能系统目录探查 + 锁超时降级 + 四层视图血缘穿透，自定义 JDBC 回退标准 `DatabaseMetaData`；持久化至 SQLite 支持 `120s` 缺失表负缓存、`⌘K` Spotlight 检索。
3. **通用查询与只读沙箱 (`QueryEngine` & `ReadOnlySqlGuard`)**：输出标准 `QueryResult`（默认 `LIMIT 500`/上限 `5000`、超时保护、CSV/Excel 导出），内置双模态词法白名单（`readonly_guard.py`）与会话级硬件只读执行通道。
4. **AI 大模型接入 (`LLMHub`)**：零额外依赖标准库实现 OpenAI 兼容协议管理 `llm_providers`（内置 DeepSeek、Gemini、自定义网关，连通性检测、模型列表拉取、结构化 JSON 输出）。
5. **壁纸与自定义图标 (`AssetStore`)**：光栅魔数头校验（PNG/JPEG/WebP/GIF，阻断 SVG）、UUID 重命名安全落盘与 `/favicon.ico` 联动。
6. **三层分离存储、标准字典与团队工作区 (`StoragePaths` / `PlatformStateStore` / `WorkspaceManager` / `StandardCatalog` / `Dialects` / `ExcelIO`)**：
   - **Layer 1 无状态程序包**：安装目录（`DataOG.exe`、`_internal/`、`static/`）严禁存放或写入运行期 `data/`，覆盖安装绝不丢失用户配置与进度。
   - **Layer 2 本地私有保险箱**（OS 混淆用户隐藏目录，支持 `DATAOG_HOME` 覆盖，**严禁在 UI/API/日志中暴露路径**）：隔离存放激活码/时钟水印、`llm_providers`、`connection_credentials`、`jdbc_drivers`、桌面壁纸图标资产、本地 `execution_logs`、`explorer_sessions`/`explorer_messages`、`kb_documents`/`kb_chunks`/`kb_embeddings`、`ai_assistant_*` 及 `workspaces` 注册表。
   - **Layer 3 团队共享工作区 (`*.dataog.db`)**：结构上物理剔除密码/API Key/激活码（含 `workspace_meta`、无密码 `connection_topology`、`standard_dictionary`、`field_standard_bindings`、`cross_table_bindings`、`cross_column_bindings`、`migration_items` 及可选 `meta_*` 缓存）；`WorkspaceManager` (`/workspaces*`) 提供新建/克隆/重命名/热切换/删除、零密钥 `VACUUM` 导出、安全导入与三步引导式增量合并（`mode=ro&immutable=1` + `query_only=ON`、端点指纹重映射、`supplement`/`newer`/`overwrite` 策略及表对差异预览）。
   - `StandardCatalog` 以 `std_code` 为主键管理 46 列标准字典、`field_standard_bindings` 与三级落标判定；`Dialects` 统一提供标识符清洗、跨方言类型归一化/转换与长度包络诊断、`analyze_item_changes`/`item_requires_table_rebuild`（严防仅注释差异误触发重建）、四层视图穿透及 Excel 公式求值/`#N/A` 置空。
7. **离线非对称激活码与原生防反编译护盾 (`LicenseHub`)**：
   - 嵌有混淆拆分的 Ed25519 公钥（零私钥）+ 编译态 C 动态库 `_license_shield` 64 位挑战-应答 MAC 校验 + Gate 1 (ASGI 中间件) / Gate 2 (`get_platform_context` HMAC 能力令牌) 双层门禁 + 私有库/混淆锚点双位置防时钟回拨密封；内置 60s 验签热缓存与 Gate 2 快速 HMAC 复核；独立 C 生成器位于 `tools/keygen_src/` 与 `tools/build_keygen.py`。

### 2.2 后端插件自动发现与前端应用注册中心 (`modules/` & `static/`)
- 后端采用 `ModuleSpec` 声明式插件自动发现 (`core/platform/module_registry.py`) 与共享任务/下载原语 (`core/platform/http_utils.py`)；新增 3.0 模块只需在 `modules/<module_id>/__init__.py` 导出 `MODULE_SPEC` 并用 `ctx.store.register_table_schema(..., scope=...)` 管理专属表，零改 `app.py`/`storage/`/`workspace_hub.py`/`asset_store.py` 即可自动接入路由、授权、图标槽位与 `.dataog.db` 工作区流转。
- 前端采用**零 Node 构建链**原生 ES Modules + 声明式桌面应用注册中心 (`static/js/core/app_registry.js` + `static/js/apps/index.js`) 按需懒加载 (`main.js` 零静态业务 View 依赖，`static/js/ui/*` 零业务 API 依赖)；新增 3.0 应用在 `static/js/apps/<app_id>/` 自包含 `api.js`/`view.js`/`style.css`/`register.js` 并仅从 `core/http.js` 与 `core/platform_api.js` 导入底座能力（详见 [docs/MODULE_SDK_3_0.md](file:///Users/artxom/code/DataOG/docs/MODULE_SDK_3_0.md)）。
- **左侧栏统一拖拽调宽与目录树铁律**：所有包含左侧分栏（`.mac-sidebar` / Schema 目录树选单）的界面（含「数据落标」「数据探查」「系统配置」「AI 助手」及后续所有新增模块），**一律必须复用 `static/js/ui/sidebar_resizer.js` (`SidebarResizer`)** 挂载 `.mac-split-resizer` 支持拖拽调宽、双击恢复默认、键盘调节与 `localStorage` 持久化；凡挂载 `DatabaseTree` 的界面均须统一接入「忽略」「忽略其他」与已忽略 Schema 管理恢复能力。

### 2.3 前端 UI/UX 设计规范：Apple HIG 极简行动线（强制遵循）
本项目后续所有**新界面设计与前端视图重构**（含交互原型）均必须严格遵循 **Apple Inc. 桌面软件（macOS HIG）** 的直觉、克制与呼吸感标准，动笔前先阅读工作区 [apple-hig-ux Skill](file:///Users/artxom/code/DataOG/.agents/skills/apple-hig-ux/SKILL.md)：
1. **先定行动线，再画界面（Step-Focused Card Flow）**：
   - 动笔前先写出用户的真实操作顺序；**绝不把“填参 + 预检 + 执行 + 详细日志/报告”全部堆砌在同一页长滚动表单中**。
   - 凡包含配置、核对、执行、结果的运维/数据处理工具，优先采用 **分步聚焦切换卡片（Stepper + 居中高留白卡片）**：`1. 选定范围` → `2. 核对清单` → `3. 执行进度` → `4. 完成回执`。
   - 每一屏只聚焦**当前这一件事**，给出**唯一明确的主操作按钮**（Primary CTA），并保留清晰的回退入口（如 `← 修改`）。
2. **极低文字密度与视觉降噪（Zero Wall-of-Text）**：
   - **删除一切解释性文字墙**：主界面禁止整段功能介绍、长句警示横幅、重复性提示文案和密集徽标墙。
   - **短标签自解释**：字段标签、按钮与状态词尽量控制在 **2–6 个字**；用 Apple Inset Grouped List（圆角内嵌分组行）、大留白、清晰字重层级与 `tabular-nums` 等宽对齐数字替代密密麻麻的边框与说明文字。
   - **视觉化表达核心关系**：涉及「从 A 到 B」的映射（如来源日 → 目标区间、源库 → 目标库），用左右卡片 + 方向箭头 + 快捷胶囊 + 实时计数徽章直观呈现，避免纯文本输入框平铺。
   - **严禁重复导航**：同一窗口内只保留一套主视图切换器（如顶栏居中分段控件），侧栏专注数据源/对象树。
3. **次要能力一律按需收纳（Progressive Disclosure）**：
   - 主画布仅保留 80% 高频必选项；高级方言策略、参数模板、AI 辅助（自然语言填参 / 失败归因）、SQL 存证、完整文本报告等次要要素，全部收敛为安静的轻量触发按钮，点击后通过 **Apple Sheet / 模态弹窗（`<dialog>`）** 或 **默认折叠区** 按需呈现。
4. **执行态：苹果风格总体进度界面（Calm Progress Experience）**：
   - 批量或长耗时操作启动后，切换到专用的居中进度卡片，而非角落细条或刷屏日志框：
     - **主视觉锚点**：平滑的 **SVG 环形总进度（大字号 `tabular-nums` 百分比 + 已完成/总步数）**；
     - **当前焦点**：柔和脉冲圆点 + 正在处理的对象名 + 当前子步骤、已耗时与预计剩余时间（ETA）；
     - **微观进度感**：按天/按批次点亮的**胶囊进度轨道** + 下方紧凑的**逐项状态队列**（绿勾已完成 / 蓝点进行中 / 弱化等待中）；
     - **安静中止控制**：底部居中提供克制的次要停止/回滚按钮。
5. **结果态：Apple Pay 风格清晰回执单（Crisp Receipt）**：
   - 执行结束（成功、部分失败或中止）后，收敛为一张一目了然的**回执卡片**：顶部居中状态图标（成功绿勾 / 部分告警 / 失败提示）+ 一句话结果标题 + 单行元信息（批次号 · 数据源 · 耗时）；3–4 格大字号精简 KPI 瓷砖（如成功表数、覆盖天数、写入行数、关键变更数）；紧凑的逐项回执列表（每行 1 句状态摘要 + 按需点击查看「SQL 存证」或「AI 诊断」弹窗）；底部轻量完整性存证脚标（如 SHA-256）+ 清晰收尾操作（导出回执 / 重试失败项 / 再来一笔）。
   - 历史执行记录与审计页面沿用 **Apple Wallet 交易账单式**设计：简洁列表点选后直接展示同款回执单。
6. **落地前先验真**：
   - 重大新界面或交互改版前，优先先用交互原型验证行动线、视觉留白与信息密度，确认无误后再编写正式前端代码；写完后务必在真实浏览器中对照以上 5 条逐屏自检，剔除任何多余文字。

## 3. 安全、数据兼容与打包红线
- **本地隔离与脱敏**：默认监听 `127.0.0.1:18080`（启用 CSP 与 `Sec-Fetch-Site`）；`data/`、`*.db`、`*.log`、`.keygen_secrets/`、`keygen/`、`demo_sandbox/output/`、`demo_sandbox/.demo_home/` 及原生编译产物一律 `.gitignore` 排除，严禁私密凭据、Ed25519 私钥或私有物理路径出现在仓库、安装包、API 响应或日志中；上传驱动/图片强制校验大小、魔数头、`realpath` 边界，资产响应携带 `X-Content-Type-Options: nosniff`。
- **前端零 XSS 与非阻塞交互红线**：严禁出现 `innerHTML`、`outerHTML`、`insertAdjacentHTML` 及阻塞式 `window.alert`/`confirm`/`prompt`，一律通过 `static/js/core/dom.js` 安全节点工厂与 `<dialog>` 渲染（单测静态扫描强守卫）。
- **前后向无损兼容与打包自检**：启动自动检测旧版 `<app_dir>/data/` 并幂等无损迁移至三层分离架构；所有 SQLite 表结构演进须通过 `register_table_schema(..., scope=...)` 幂等自检新增列；保留 Windows CMD 防挂起、UTF-8 流保护、多线程 `attachThreadToJVM()` 与 PyInstaller 轻量裁剪（排除 `openai`/`httpx`/`lxml`/`pytest`/`tools`/`demo_sandbox`），模块零互引校验同时覆盖源码 AST 与冻结态字节码自省。

## 4. 工程交付闭环：文档同步、GitHub Flow 与强制自动发版（必须执行）
每次完成任何开发、重构、缺陷修复或工程变更任务时，**必须完整执行以下闭环**，不得遗漏：
1. **同步项目文档**：
   - **`AGENTS.md`**：更新第 5 节版本与基线摘要（单文件上限为 **10 MB**，不再设置 24,000 字节限制）。
   - **`README.md`**：同步更新标题版本号、目录版本注释、版本演进表与测试总数。
   - **`CHANGELOG.md`**：遵循 Keep a Changelog 规范；涉及代码、前端、打包或运行行为的变更**严禁留在 `[Unreleased]`**，发版前一律晋升归并至正式版本章节 `## [X.Y.Z] - YYYY-MM-DD`。
2. **分支与提交规范**：
   - `main` 始终保持测试全绿、文档与版本号同步、可直接打包发布；工作分支一律从最新 `main` 切出（`feat/<name>` / `fix/<name>` / `refactor/<name>` / `docs/<name>` / `chore/<name>`）。
   - 遵循 Conventional Commits（`<type>(<scope>): <中文简明摘要>`），提交前运行 `git status` 与 `git diff` 核查，严禁混入 `.db`/日志/密钥。
3. **实景 Wiki 手册按需同步、文案风格与 CHANGELOG 感知规范（显式触发）**：
   - 依托 `tools/wiki_studio/`（代码路径与关键词映射 `chapter_map.json` + 基线状态 `studio_state.json` + CHANGELOG 感知增量录制 CLI `cli.py`）：
     - **日常发版零干扰**：常规 `PATCH` / `MINOR` / `MAJOR` 迭代发版**严禁自动重录或修改 `wiki/` 目录**，手册页面保留上次真实录制的基线版本号；
     - **按需显式触发**：仅当用户**明确提出需要录制或更新 Wiki** 时，先执行 `python3 tools/wiki_studio/cli.py status`，由工具结合 `CHANGELOG.md` 中自上次录制版本 (`last_filmed_version`) 以来的新增变更条目与 `git diff` 精准识别受影响的**应用串讲视频**与**操作页步骤微视频**，向用户呈现建议重录清单并确认后，再执行 `cli.py record` 定向重录、完成 `verify-assets` 与双模式视觉验收；
     - **干练务实文案与多音字发音铁律**：Wiki 读者为数仓、DBA、ETL 与数据治理从业者，任何视频解说词、字幕与手册正文均须采用**资深同行演示的平视、干练、务实口吻**——常规工程术语（`Schema`/`DDL`/`ALTER`/`EXPLAIN`/字段精度/血缘/只读会话/事务回滚）直接使用，**既严禁堆砌空泛 PPT 技术辞藻（如“赋能/底座中枢/数智一体化矩阵/桌面美学”），更严禁过度接地气的市井叫卖腔、土味俗语、降智生活比喻与职场讨好话术（如“大白话/秒通/一键活/抓漏网之鱼/拍脑袋/升坏了/不串味/当成一台桌面电脑/向领导证明”）**。动笔修改或录制前**必须先阅读 [wiki-editorial Skill](file:///Users/artxom/code/DataOG/.agents/skills/wiki-editorial/SKILL.md) 与 `tools/wiki_studio/README.md`**，完成双向红线自检并通过 `python3 tools/wiki_studio/cli.py audit-pronunciation --strict` 核验汉语多音字（依托 `pronunciation_lexicon.json` / `pronunciation.py` 实现字幕与口播物理分离、Edge 单音同音字纠偏与 Azure 原生 SSML `<phoneme>` 双轨合成，大范围修改解说词时先交用户审稿确认）后再执行录制。
4. **本地双门禁校验、强制升版打 Tag 与自动编译发版（核心铁律）**：
   - **合并门禁**：全量单元测试严守**发布前本地完成**原则；合入 `main` 前必须在本地 100% 通过 `python3 -m unittest discover -s tests -p "test_*.py" -v` 与 `python3 app.py --smoke-test`。
   - **每次变更强制升版并触发 GitHub Actions 纯打包发版**：`.github/workflows/ci.yml` 仅在推送 `v*` 标签或手动调度时运行，执行 `python build_exe.py --skip-tests` 编译精简 Windows `DataOG.exe`、运行 `DataOG.exe --smoke-test` 后，一次性产出并发布四类产物至 GitHub Release：**免管理员权限安装包 (`DataOG-Setup-Windows-x64-vX.Y.Z.exe`, Inno Setup `PrivilegesRequired=lowest`)**、**精简便携包 (`DataOG-Windows-x64-vX.Y.Z.zip`)**、**独立离线可融合手册包 (`DataOG-Wiki-Offline-vX.Y.Z.zip`)** 与 **加密增量升级包 (`DataOG-Update-vX.Y.Z.zip`)**。因此，**任何涉及后端、前端、构建或运行时行为的变更合入 `main` 时，必须按 SemVer 递增版本号**（修复/优化/微调升 `PATCH`，新特性升 `MINOR`），按 [release-and-ship Skill](file:///Users/artxom/code/DataOG/.agents/skills/release-and-ship/SKILL.md) 同步全部版本声明与文档（**禁止改动 `WORKSPACE_FORMAT_VERSION`**），推送 `main` 后立即创建并推送附注标签 `git tag -a vX.Y.Z -m "..."` 与 `git push origin vX.Y.Z` 触发云端打包发布（仅纯规则/注释调整且用户明确要求不发版时例外）。
   - **分支清理**：合并与打标推送完成后及时删除已使命终结的临时工作分支，确认远端 `main` 与新标签就位。

## 5. 当前代码基线快照
- **当前主干最新正式版本**：**`v5.7.0`**（星环 Inceptor HiveServer2 原生 `runAsync=True` 异步执行 + 自适应退避 `GetOperationStatus` 轮询 + 线程安全 `CancelOperation` 服务端取消、三段解耦超时 `connect_timeout`/`rpc_timeout`/`statement_timeout`、跨平台 TCP Keepalive、`_seq_id`/UNFRAMED/256 MB 帧防护、`readonly=True` 强校验与真分页流式 `iter_query_batches`，全链路贯通 `DriverManager`、`ConnectionHub` 套接字 EOF/损坏探活、`QueryEngine` 超时透传及 4.0 插件 SDK 模板；承接 `v5.6.0` 全局 6 层活动守护 `ActivityHub` / `SystemResourceSampler` / 版本自动同步两阶段硬守护 / Apple HIG「活动监视器」、`v5.5.1` 忽略 Schema 热修复、`v5.5.0` 全局快捷键调度中枢 `ShortcutHub` / `ShortcutHUD` / `UndoManager` / 10 层 `Esc` 级联 / `ContextMenu` / `table_paste_parser.js`、`v5.4.1` 星环超向量并发引擎与 `AcidOutputFormat` 修复、`v5.4.0` 跨库图形化「分区透视」工作台与 `v5.3.0` 同大版本累计增量更新体系 `X.0.0 → X.Y.Z`，保持 `WORKSPACE_FORMAT_VERSION = "2.7.0"` 与 `v5.1.2` 实景 Wiki 基线不变）。
- **核心入口、脚本与工具**：
  - `update_bootstrap.py`（纯标准库 `DGP2` 解密认证 + 同大版本 `X.0.0+` 累计兼容与旧 `X.Y` 清单兼容验签 + `zipimport` 装载器与 Windows 原子替换重试）、`app.py`（`BASE_APP_VERSION = "5.7.0"`，无控制台 `os.devnull` 保护与 Win32 异常弹窗）、`core/app_kernel.py`（FastAPI `5.7.0` 微内核、L2 在途 HTTP/SSE 活动追踪与真流式判定、动态 `/wiki` 零重启融合路由与 `/plugins/{id}/{path}` 静态路由、单实例复用、`--dev-plugin`、`--restart-wait-port`、`--no-shortcut`、`--show-console` 与 `--smoke-test`/`--smoke-test-out` 含内置 SVN 核验）、`wiki/`（`v5.1.2` 基线离线/内嵌双态零 XSS 平行操作手册与实景演示中心：10 支串讲 + 16 章 66 段微视频 + 官方插件专区与影院筛选）、`installer/DataOG.iss` & `installer/ChineseSimplified.isl` & `installer/assets/`（Windows 纯中文免权限 Inno Setup 6 安装包、欢迎页与作者联系卡片、全屏壁纸幕布与低音量 CC0《晨景》音频）、`build_update_pack.py`（默认按同大版本起点 `X.0.0` 构建累计更新包并支持底线覆盖）、`build_exe.py`（默认 `--noconsole` 精简程序包 + `--bundle-wiki` + `build_wiki_offline_zip()` + `build_windows_setup_installer()` 含 `RectangleF` BMP 生成、`Default.isl` 过滤与 BGM 装配 + 内置 SVN 1.15.0 裁剪） / `build_windows.bat` / `.github/workflows/ci.yml` / `.github/workflows/plugins-release.yml`、`requirements.txt`、`docs/PLUGIN_SDK_4_0.md`、`docs/MODULE_SDK_3_0.md`、`knowledge_packs/`。
  - `tools/wiki_studio/`（Wiki 代码与官方插件变更感知 `chapter_map.json v2.1`、核心+插件双录制脚本 `film_videos.py`/`film_videos_plugins.py`、`PingFang SC` 简体字幕引擎、双向红线/多音字门禁与双模式 E2E 巡检产线）、`tools/ci_plugin_runner.py`（官方外置插件统一矩阵发现、`sync-sdk` 派生、`verify` 零漂移校验、`pack` Ed25519 签名打包与 `setup-worktree` 物理隔离）、`tools/export_plugin_sdk.py` & `tools/sdk_templates.py`（底座 SDK 导出器的 CLI 薄包装）、`tools/admin_console/` & `DataOG_Console.command`、`tools/keygen_src/` & `tools/build_keygen.py`、`demo_sandbox/`：全部严格排除于客户安装包之外。
- **全局共享底座 (`core/platform/`，前缀 `/api/platform`) & 核心引擎 (`core/`)**：
  - `module_registry.py`、`desktop_runtime.py`（首次桌面快捷方式、版本感知独立应用窗口启动、Firefox 品牌化加固、浏览器良性 PID 注册、单实例探测、控制台自动隐藏兜底与后台重启/优雅退服控制器）、`plugin_package.py`（`DGAP` 加密混淆 + Ed25519 双重验签 + 契约校验 + 禁二进制扩展）、`plugin_hub.py`（`rt_plg/` 仓、顶层 `.dogapp`/`.zip`/`.dat` 目录吸纳、单插件故障隔离、启停/回退/安全卸载清表）、`plugin_sdk_exporter.py` & `plugin_sdk_templates.py`（零漂移 + 冻结态回退内置 SDK 导出含 `activity_hub.pyi` & `_DevActivityHub` + 源码态 `create_plugin_workspace_in_repo`）、`http_utils.py`（自动补齐 `_auto_<hex>` 任务追踪 ID）、`activity_hub.py`（6 层运行态活动守护、TTL 租约、静默冷却与 `idle_listeners`）、`resource_sampler.py`（纯 `ctypes` 跨平台资源与子进程树采样、分类键控缓存与 60 点环形历史）、`context.py`（`version="5.7.0"`、`boot_id`、`platform_abi="4.0"`、`about` 元信息、Gate 2 复核与 `close()`）、`router.py` + `routes/`（12 领域子路由含 `activity.py` `/activity/*`、`auth_and_system.py` `/system/{restart,shutdown}`、`vcs_sync.py` `/vcs/*` 及 `/vcs/distribution/*`、`workspaces.py` 409 活动守卫、`plugins.py` `/plugins/sdk/{meta,create-workspace,export}`、`standards.py` 含 `/standards/adaptation-{policies,preview}`、`data_sources.py` 含 `/connections/{id}/adaptation-policy`、`updates.py`、`wiki.py` `/wiki/{status,install-path,upload}`、`knowledge.py`、`diagnostics.py`）、`schemas.py`、`models.py`（含 `TableMeta.unique_keys`、`ConnectionProfile.adaptation_policy`）、`diagnostics_hub.py`、`update_hub.py`、`wiki_hub.py`（离线手册状态探测与多布局 `.zip` 安全原子解压至 `<install_dir>/wiki/`）。
  - `storage_paths.py`（含 `rt_upd`/`rt_plg`/`rt_vcs`/`rt_brw` 脱敏防线与 `same_filesystem_path`/`replace_file_with_retry` Windows 锁避让原语）、`storage/`（含 `drop_plugin_tables` 硬保护清表、`standard_adaptation_policies` 与 `cmp_links`）、`workspace_hub.py`（维持 `WORKSPACE_FORMAT_VERSION = "2.7.0"`，内置 `WinError 5` 原子文件轮换与孤立旧文件延迟回收）、`vcs_sync/`（`sharded_bundle.py` 分支同名多小文件分片与只读容错 + `backends.py` Git/SVN 双引擎含 `E720005` 锁自愈与子进程 PID 对称钩子 + `distribution.py` `_dataog_dist/` 团队更新/插件双轨扫描与 Ed25519 验签过滤 + `hub.py` `VcsSyncHub` 自动发现/15 分钟定时提交/两阶段活动硬守护与空闲自动补拉/并发合并/实时进度/版本回退/团队分发）、`license_hub.py` & `_license_native_src/`、`asset_store.py`、`standard_catalog.py`（含库级动态适配落标核验、模板 CRUD 与实时试算）、`offline_report/`、`import_progress.py`、`excel_io.py` & `core/excel_formula.py`、`readonly_guard.py`、`knowledge_hub.py` & `builtin_dialect_kb.py`、`sql_risk_guard.py`、`llm_hub.py`、`driver_manager.py` & `inceptor_client.py`（HiveServer2 异步 `runAsync=True`、自适应轮询、`CancelOperation`、三段超时、TCP Keepalive、`_seq_id`/UNFRAMED/256 MB 帧防护、`readonly=True` 与真分页流式 `iter_query_batches`）、`connection_hub.py`（温连接套接字 EOF/损坏探活与三段超时透传）、`metadata_hub.py`（跨库唯一索引采集）、`query_engine.py`（含只读流式分批 `iter_readonly_batches` 与聚合 `execute_readonly_aggregate`）、`dialects/`（含 `adaptation.py` 动态适配引擎与 `preserve_national_char`）、`core/dws_engine.py`。
- **五大后端预装模块 (`modules/`, 导出 `MODULE_SPEC`, 严格零互引；桌面呈现六大核心 Dock 应用) & 单仓托管官方外置插件 (`plugins/`)**：
  - `modules/standard_migrator/`（含 `sql_rewriter.py`/`sql_rewrite_llm.py`/`xml_rewriter.py`/`xml_rewrite_llm.py`/`xml_rewrite_mixin.py`/`changelog_mixin.py`/`changelog_excel.py`）、`modules/cross_comparator/`（独立桌面应用 `comparator`：含 `similarity.py`/`whitelist.py`/`storage_mixin.py`/`io_and_report_mixin.py`/`reconcile_engine.py`/`reconcile_export.py`/`lineage_service.py`）、`modules/ddl_translator/`、`modules/data_explorer/`（含 `data_editor_sql.py`/`data_editor_service.py`/`partition_dialects.py`/`partition_metrics.py`/`partition_service.py`）、`modules/ai_assistant/`（含 `sql_static_analyzer.py`/`goal_runner.py`）；外置插件源码托管于 `plugins/<plugin_id>/`（已入库 `cbhb`、`toolkit`、`data_migrator`），运行期以 `dataog_plugins.<id>` 隔离加载，与预装应用平权共享桌面与底座。
- **前端 ES Modules 工作台 (`static/`)**：
  - `index.html`（含 `#btn-menubar-shortcuts` 快捷键入口与 `#btn-menubar-activity` 活动监视器实时胶囊）、`manifest.webmanifest`、`dataog.ico`、`assets/`（原版 3000×1965 `default_wallpaper.jpg` 与 `default_logo.jpg`）、`css/tokens.css` & `workbench.css` & `activity_monitor.css`、`js/main.js`（启动加载 `loadExternalPluginApps`、`SystemMenuController`、`shortcutHub.attach`、`shortcutHud`、`activityHub`/`activityMonitor`、`Alt+Shift+A` 快捷键、浏览器兼容提示、顶栏团队分发胶囊、VCS 启动自动拉取短周期补拉与忙碌期延后工作区重载守卫）、`js/core/`（11 个零耦合底座模块，含 `activity_hub.js`、`shortcut_hub.js`、`undo_hub.js`、`table_paste_parser.js` 及 `app_registry.js` 动态外部插件加载）、`js/apps/`（含独立 `comparator/` 与 `ai_assistant/`）、`js/api/`、`js/ui/`（含 `activity_monitor.js`、`shortcut_hud.js`、`context_menu.js`、`browser_compat.js`、`system_menu.js`、`vcs_dist_prompt.js` 三态团队分发提醒弹窗、统一 `sidebar_resizer.js` [含持久化折叠/展开]、`database_tree.js` [5 类节点右键菜单 + Excel 多行表名粘贴批量勾选 + 撤销栈]、`object_picker.js`、`data_grid.js` 与 `sql_code_box.js`）、`js/views/`（含 3 步 `standard_view.js`、`standard_migrator/adaptation_modal.js`、`standard_migrator/changelog_panel.js` & `changelog_modals.js`、`vcs_sync_view.js` 集成至 `settings_view.js`「版本同步」含「团队分发」标签与 409 活动确认重试、`workspace_view.js` & `workspace_merge_wizard.js` 409 活动确认重试、`code_adjust_view.js` & `code_adjust/` Step 3 双子工作台、`explorer/` 在线编辑网格/Excel·CSV 多行粘贴解析与映射弹窗/验证码弹窗/变更回滚日志/跨库图形化分区透视 `partition_charts.js` & `partition_inspector_pane.js`、`plugins_view.js` 等）。
- **自动化测试套件 (`tests/`，共 281 项全绿)**：`test_core.py` (21)、`test_platform.py` (27)、`test_modules_and_api.py` (31)、`test_workspace_separation.py` (12)、`test_license_auth.py` (7)、`test_modular_architecture.py` (7)、`test_ai_assistant_and_kb.py` (10)、`test_diagnostics_benchmark.py` (6)、`test_incremental_updates.py` (9)、`test_migration_risk_and_rollback.py` (6)、`test_sql_script_rewriter.py` (8)、`test_xml_script_rewriter.py` (8)、`test_plugin_platform.py` (10)、`test_data_editor.py` (6)、`test_partition_inspector.py` (6)、`test_vcs_sync.py` (23)、`test_vcs_distribution_and_winlock.py` (7)、`test_desktop_runtime_and_restart.py` (5)、`test_wiki_manual_and_system_menu.py` (8)、`test_admin_console.py` (3)、`test_demo_sandbox.py` (2)、`test_comparator_v5.py` (10)、`test_shortcuts_and_tree_ux.py` (9)、`test_activity_hub.py` (10)、`test_vcs_activity_guard.py` (8)、`test_activity_monitor_ui.py` (4)、`test_activity_e2e_integration.py` (5)、`test_inceptor_async.py` (13)。

## 6. AI 只读探查四道硬隔离铁律
涉及 AI 自动查询必须复用 `QueryEngine.execute_readonly_sql`，严禁仅靠 Prompt 软约束：
1. **双模态词法白名单 (`readonly_guard.py`)**：标准 + 反斜杠转义双模式校验，强制单语句，顶层仅放行纯只读语句，校验 CTE 并封禁写/DDL/锁/`INTO` 与危险系统函数。
2. **会话级硬件只读锁 (`DriverManager.open_connection(..., readonly=True)`)**：SQLite `mode=ro` + `query_only=ON`、PG/DWS `set_session(readonly=True)`、PyMySQL `READ ONLY` 事务、JDBC `setReadOnly(True)`。
3. **零提交与无条件回滚 (`ConnectionHub.readonly_session`)**：只读路径零 `commit()`，退出 `finally` 无条件 `rollback()`。
4. **行数/超时/步数熔断**：单步上限 `200` 行、`12s` 超时，`data_explorer` 单轮最多 `8` 步熔断（`ai_assistant` 常规上限 `10` 步 / Goal 模式 `25` 步）。

## 7. 外置插件单仓托管与发布规范
所有自研/官方外置应用插件均遵循 **「单仓统一托管 × 本地子目录隔离开发 × 独立命名空间标签发布」** 标准（参考 `plugins/cbhb/`、`plugins/toolkit/`、`tools/ci_plugin_runner.py` 与 `.github/workflows/plugins-release.yml`）：
1. **单仓源码布局与运行期天然隔离**：
   - 所有官方/自研插件源码统一托管在主仓 `plugins/<plugin_id>/`，目录名必须与 `plugin.json` 中的 `plugin_id` 严格一致；
   - `core/platform/plugin_hub.py` 的 `scan_install_dir_plugins()` 仅扫描 `plugins/` 顶层 `.dogapp`/`.zip`/`.dat` 文件包，自动忽略源码子目录，开发态源码与客户端运行期安装通道天然隔离。
2. **`.gitignore` 强制防线（防 ABI 漂移与数据泄密）**：
   - 根 `.gitignore` 严格忽略 `plugins/*/.dataog_sdk/`、`plugins/*/.dataog_dev_data/`、`plugins/*/dist/`、`plugins/*/*.xlsx` 与 `plugins/*.{dogapp,zip,dat}`；
   - **严禁将 `.dataog_sdk/` 或真实客户样本文件提交入库**；插件单测 `tests/test_plugin.py` 必须优先读取 `DATAOG_SDK_DIR` 环境变量（回退 `_ROOT/.dataog_sdk`），确保 CI 与本地均使用主仓实时派生的零漂移 SDK。
3. **开发模式（方式 A 优先）与一键脚手架创建**：
   - 源码态启动 Data.O.G 后，通过左上角系统菜单 **「开发新工具…」**（`POST /api/platform/plugins/sdk/create-workspace`）默认直接在主仓 `plugins/<plugin_id>/` 生成完整源码、`.agents/` 与本地 gitignored `.dataog_sdk/`（冻结态 `DataOG.exe` 下 `can_create_in_repo=false`，严禁向安装目录写源码，自动回退为导出 `.zip`）；
   - 日常开发采用 **方式 A**：直接用 Antigravity 打开 `DataOG/plugins/<plugin_id>/` 作为独立工作区（零主仓上下文干扰，Git 自动提交至主仓）；需要刷新最新本地 SDK 时在主仓执行 `python3 tools/ci_plugin_runner.py sync-sdk <plugin_id>`；如需并行独立分支亦可使用方式 B：`python3 tools/ci_plugin_runner.py setup-worktree <plugin_id> --dest ../DataOG-plugin-<plugin_id>`；
   - 联调真实数据库或 AI 模型时，在主仓执行 `python3 app.py --dev-plugin plugins/<plugin_id>`。
4. **统一 CI 校验与独立插件 Release 发布**：
   - 统一由 `tools/ci_plugin_runner.py`（`list` / `detect` / `sync-sdk` / `verify` / `pack`）与 `.github/workflows/plugins-release.yml` 接管；
   - 提交前在主仓执行 `python3 tools/ci_plugin_runner.py verify <plugin_id>` 完成语法、强合约、单元测试与打包预检；
   - 独立发版采用命名空间标签 `plugin/<plugin_id>/v<semver>`（与主程序 `v*` 标签彻底隔离），推送标签后自动触发 GitHub Actions 矩阵校验、复用主仓 `DATAOG_UPDATE_SIGNING_KEY` 执行 Ed25519 加密签名打包并发布独立插件 GitHub Release。
