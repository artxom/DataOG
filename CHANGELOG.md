# Changelog

本项目的所有重要版本演进与工程变更均记录于此文件。

格式遵循 [Keep a Changelog](https://keepachangelog.com/zh-CN/1.1.0/) 规范，版本号严格遵循 [语义化版本 (SemVer 2.0.0)](https://semver.org/lang/zh-CN/)。

## [Unreleased]

---

## [5.7.0] - 2026-12-29

> **星环 Inceptor HiveServer2 原生异步执行、主动取消、三段解耦超时、跨平台 TCP 保活与安全加固引擎**：彻底攻克星环 Inceptor 长耗时语句卡死断链、无法取消服务端作业及大结果集流式拉取瓶颈，全链路贯通 `InceptorThriftClient`、`DriverManager`、`ConnectionHub`、`QueryEngine` 与 4.0 插件 SDK 沙箱。

### Added
- **星环 Inceptor HiveServer2 原生异步执行与服务端主动取消 (`core/platform/inceptor_client.py`)**：
  - **HiveServer2 异步提交 (`runAsync=True`) 与自适应心跳轮询 (`GetOperationStatus`)**：采用 `(0.05s → 0.1s → 0.25s → 0.5s → 1.0s → 2.0s)` 阶梯退避轮询作业状态并支持 `on_poll` 回调，长耗时 SQL 不再受单次 Thrift RPC 读取超时阻断，同步兼容无异步响应时的安全降级；
  - **线程安全作业取消 (`cancel()` / `reset_cancel()` / `CancelOperation`)**：执行期间随时响应 `cancel_event` 或跨线程 `client.cancel()`，在 0.5s 接收切片内中断等待并向服务端下发 Thrift `CancelOperation` 与 `CloseOperation` 释放集群资源；
  - **三段解耦超时与跨平台 TCP 保活**：将原单一超时解耦为 `connect_timeout`（建连/握手）、`rpc_timeout`（单次 Thrift RPC 心跳）与 `statement_timeout`（整条语句总时长，支持 `set_statement_timeout` 动态调整）；开启跨平台 `SO_KEEPALIVE`（Linux/macOS/Windows `SIO_KEEPALIVE_VALS`）防内网防火墙与负载均衡静默斩断空闲长连接；
  - **真分页流式批拉取 (`iter_query_batches`)**：按批次分页调用 `FetchResults` 流式产出结果与列元数据，原生支持 `max_rows`、`timeout_sec` 与 `cancel_event` 中断。
- **Thrift 传输安全加固与只读硬隔离 (`core/platform/inceptor_client.py`, `core/platform/driver_manager.py`, `core/platform/connection_hub.py`, `core/platform/query_engine.py`, `core/platform/plugin_sdk_templates.py`)**：
  - **协议帧与序列号强防线**：强化 Thrift 响应 `_seq_id` 严格匹配校验、UNFRAMED 模式完整消息探查、256 MB 单帧上限 (`MAX_FRAME_BYTES`) 与网络不可达快速短路，损坏连接自动置 `is_broken=True` 禁止复投；
  - **`readonly=True` 强制执行护栏**：`InceptorThriftClient(..., readonly=True)` 与 `DriverManager.open_connection(..., readonly=True)` 全面联动 `readonly_guard` 校验（并精准放行 `SHOW LOCKS/TRANSACTIONS/SESSIONS/QUERIES/TBLPROPERTIES/COMPACTIONS` 只读诊断命令）；
  - **`ConnectionHub` 健康探测与全链路超时透传**：`ConnectionHub` 温连接归还/借出前新增非阻塞 `select` + `MSG_PEEK` 套接字 EOF/错位残留字节与 `is_broken`/`_cancel_requested` 探活；`DriverManager.open_connection`、`ConnectionHub.{session,probe_session,readonly_session}` 与 `QueryEngine.{execute_readonly_sql,iter_readonly_batches}`（自动切换真分页流式批拉取）全链路透传三段超时参数；同步更新 `plugin_sdk_templates.py` 中 `_DevConnectionHub` 签名确保 4.0 插件 SDK 零漂移；
  - 新增 `tests/test_inceptor_async.py`（13 项回归用例，基于真实 Loopback TCP 模拟 HiveServer2 覆盖异步轮询、服务端取消、三段超时、TCP Keepalive、`_seq_id`/UNFRAMED/大帧拦截、只读护栏、`iter_query_batches` 及 `ConnectionHub` 损坏连接隔离）。

### Changed
- **全仓版本声明与文档同步 (`app.py`, `core/app_kernel.py`, `core/platform/*`, `static/index.html`, `static/js/ui/system_menu.js`, `static/js/views/updates_view.js`, `README.md`, `AGENTS.md`)**：
  - 升级主程序版本 `5.6.0 -> 5.7.0`（严格保持 `WORKSPACE_FORMAT_VERSION = "2.7.0"` 与 `v5.1.2` 实景 Wiki 基线不变），全仓 **281** 项主仓单测 100% 通过且 `app.py --smoke-test` 校验通过。

---

## [5.6.0] - 2026-12-26

> **全局 6 层插件无关运行态活动守护、零依赖原生系统资源采样、版本自动同步两阶段硬守护与 Apple HIG macOS「活动监视器」**：彻底杜绝版本自动同步与工作区切换打断正在执行的内置模块或外置插件长任务（含 Rust Sidecar / 后台线程 / 长 HTTP / SSE 流），同步开放顶部菜单栏实时活动胶囊与 `Alt+Shift+A` 毛玻璃「活动监视器」工作台。

### Added
- **全局 6 层运行态活动守护中枢与零依赖跨平台系统资源采样器 (`core/platform/activity_hub.py`, `core/platform/resource_sampler.py`, `core/platform/routes/activity.py`, `core/app_kernel.py`, `core/platform/{import_progress,http_utils,connection_hub,llm_hub,metadata_hub,desktop_runtime,context}.py`)**：
  - **6 层纵深无死角感知（即使外置 `.dogapp` 插件完全不配合也能可靠拦截）**：L1 显式任务与带 TTL 心跳保活的租约（含 `ImportProgressHub.list_active()`、`run_tracked_task`/`run_tracked_upload` 自动生成 `_auto_<hex>` 追踪 ID、`GoalRunner` 与 `DataReconcileEngine` 运行态 Provider 及统一终止回调）→ L2 ASGI 自动在途 HTTP 写请求/长读请求 (≥0.5s)/真实 SSE 与分块流追踪（基于 `ContextVar` 实现当前请求自排除与 `category_scope("vcs_sync")` 杜绝自我阻断）→ L3 数据库/大模型/元数据 `io_scope` 共享钩子与连接池活跃会话计数 → L4 原生 OS 子进程树递归发现（自动识别 Rust Sidecar 等 `worker` 阻塞进程，智能豁免浏览器、系统与 `vcs` 子进程）→ L5 `sys._current_frames()` 脱管插件/模块后台线程归因（0.5s 缓存、零误报）→ L6 前端心跳租约（TTL 自动过期）与信息展示型 `open_apps`（绝不阻断自动同步）；
  - **纯标准库 + OS 原生 `ctypes` 零第三方依赖资源采样 (`SystemResourceSampler`)**：macOS 走 `libSystem.B.dylib`（`proc_pidinfo` + Apple Silicon `mach_timebase_info` + `proc_pid_rusage` + `proc_listpids` + `host_statistics64`），Windows 走隔离 `ctypes.WinDLL("kernel32"|"psapi", use_last_error=True)`（64 位 `c_void_p` 句柄安全、`CloseHandle` 严格成对释放、`c_int32` 结构对齐、零轮询子进程拉起防 EDR 卡顿与黑框闪烁），Linux 走 `/proc` 并配通用标准库兜底；提供 1.5s 分类键控缓存（守卫探测实时采样零盲区且不污染趋势曲线）与 60 点内存环形历史；
  - 暴露受 Gate 1 / Gate 2 双重鉴权且携带 `Cache-Control: no-store` 的 `/api/platform/activity/{summary,snapshot,heartbeat,leases,leases/{id}/heartbeat,leases/{id},tasks/{id}/cancel}` REST 端点，内置忙碌转空闲后的静默观察冷却窗 (`idle_cooldown_sec`) 与 `idle_listeners` 自动唤醒机制。
- **版本自动同步两阶段硬守护、空闲自动补同步与手动操作 HTTP 409 确认拦截 (`core/platform/vcs_sync/{hub,backends}.py`, `core/platform/routes/{vcs_sync,workspaces}.py`, `core/platform/schemas.py`)**：
  - **调度器与落盘前两阶段硬门禁**：后台启动拉取与 15 分钟定时自动同步在检测到任意非 `vcs_sync` 阻断活动或处于冷却窗时立刻进入安全延后态 (`deferred_due_to_activity=True`，零 `last_error`、不把下次周期推迟 15 分钟、保留 `_startup_sync_pending`），并在远端拉取后、替换/合并工作区 SQLite 前实施第二阶段竞态复核；待任务结束并度过冷却窗后由 `ActivityHub.on_idle` 立即唤醒 `_wake_event` 自动补跑同步（本地回退审阅态保持最高暂停优先级）；
  - **消除任务期锁风暴与自身子进程自阻断**：活跃任务期间 `get_status(include_dirty_check=True)` 与 `get_bootstrap_summary()` 自动跳过全库 SHA-256 哈希并返回缓存脏态 (`dirty_check_skipped_busy=True`)；`GitBackend`/`SvnBackend` 统一经 `_run_subprocess` 对称注册/反注册子进程 PID 至 `ActivityHub` 且全流程包入 `category_scope("vcs_sync")`，确保同步绝不自我死锁；
  - **手动破坏性操作 409 拦截与强制确认放行**：`POST /vcs/{sync,commit,rollback}` 及 `POST /workspaces{,/{id}/switch,/import,/merge/execute}` 在活跃任务运行期间（冷却窗不拦截手动操作）返回标准 HTTP `409` (`code="ACTIVE_TASKS_RUNNING"`, `blocking_count`, `active_tasks`)，经用户确认后携带 `force=true`（提交接口为 `force_when_busy=true` 完整保留空提交 `force=true` 语义）放行；`PUT /vcs/config` 在 `sync_immediately=true` 遇忙碌时安全保存配置并优雅延后同步。
- **Apple HIG macOS「活动监视器」、顶部菜单栏实时胶囊与前端延后工作区重载守卫 (`static/js/core/activity_hub.js`, `static/js/ui/activity_monitor.js`, `static/css/activity_monitor.css`, `static/js/core/{http,platform_api}.js`, `static/js/ui/{task_activity_bar,system_menu,vcs_dist_prompt}.js`, `static/js/views/{vcs_sync_view,workspace_view,workspace_merge_wizard}.js`, `static/js/main.js`, `static/index.html`)**：
  - 顶部菜单栏新增实时活动胶囊 `#btn-menubar-activity`（空闲 / 蓝点 `N 运行中` / 琥珀 `同步延后`）与系统菜单「活动监视器」入口及 `Alt+Shift+A` 全局快捷键，唤起非阻塞毛玻璃浮动面板（`z-index: 92`，注册 `shortcutHub` `priority: 85` 融入逐层 `Esc` 级联，完美适配浅/深双主题）；
  - 面板采用单一顶栏分段控件（**`运行任务` | `系统资源` | `已打开应用`**）与条件单行版本同步守卫条：支持任务进度条、按 `resolveDesktopAppId` 一键 `定位` 跳转、`<dialog>` 二次确认 `终止`、折叠 `最近完成`、等宽 `tabular-nums` 四卡 KPI、纯 `createElementNS` 防裁切双 SVG CPU/内存趋势图、子进程与 DB 连接池内嵌列表及已打开应用切换/安全关闭；
  - `activityHub` 统一收敛前端在途 HTTP/SSE、`TaskActivityBar` 追踪任务与显式租约（支持心跳合并 `_heartbeatPending`、本端回显 1:1 去重与排除 `/vcs/*`·`/workspaces/*` 杜绝前端心跳自我阻断）；`main.js` 轮询同步在忙碌期传 `include_dirty_check=false` 并暂存 `pendingWorkspaceReload` 绝不销毁活跃窗口，待空闲自动刷新；`vcs_dist_prompt.js` 在任务忙碌时自动延后分发提醒；`VcsSyncView` / `WorkspaceView` / `workspace_merge_wizard.js` / 快捷切工作区全链路接入 `confirmProceedWithActiveTasks` 409 确认重试。
- **4.0 插件 SDK 契约与全链路自动化测试 (`docs/PLUGIN_SDK_4_0.md`, `core/platform/plugin_sdk_{exporter,templates}.py`, `tests/test_activity_{hub,monitor_ui,e2e_integration}.py`, `tests/test_vcs_activity_guard.py`)**：
  - `plugin_sdk_exporter.py` 自动派生 `stubs/core/platform/activity_hub.pyi`、前端 `activityHub`/`activityMonitor`/`activityApi`/`confirmProceedWithActiveTasks` 类型声明与 `CONTRACT.md` 契约说明，`dev_host.py` 同步内置 `_DevActivityHub` 与模拟 `/api/platform/activity/*` 路由；
  - 新增 4 个专项与全链路集成测试文件共 **27** 项新用例（覆盖 6 层活动感知、原生资源采样、两阶段同步守护、409 拦截与无自我死锁、真实 bare Git 仓库端到端自动补拉及 Node.js 前端 UI/心跳/去重验收）。

### Changed
- **全仓版本声明与文档同步 (`app.py`, `core/app_kernel.py`, `core/platform/*`, `static/index.html`, `static/js/ui/system_menu.js`, `static/js/views/updates_view.js`, `README.md`, `AGENTS.md`)**：
  - 升级主程序版本 `5.5.1 -> 5.6.0`（严格保持 `WORKSPACE_FORMAT_VERSION = "2.7.0"` 与 `v5.1.2` 实景 Wiki 基线不变），全仓 **268** 项主仓单测 100% 通过并通过浅/深双色真机无头 Edge 浏览器视觉与交互验收。

---

## [5.5.1] - 2026-12-26

> **热修复 `v5.5.0` 增量更新后忽略 Schema 报错 `platformApi.updateIgnoredSchemas is not a function` 与分区透视任务进度轮询接口错名**：在底座 `platformApi` 暴露向后兼容别名以零重装修复所有已安装旧版 `toolkit` 插件，同步修正 `toolkit` 源码与 `partition_inspector_pane.js`，并补齐覆盖全仓前端与官方插件的底座 API 静态审计防线。

### Fixed
- **修复忽略 Schema 触发 `platformApi.updateIgnoredSchemas is not a function` 缺陷 (`static/js/core/platform_api.js`, `plugins/toolkit/frontend/view.js`)**：
  - 在 `platformApi` 上直接新增 `updateIgnoredSchemas(connId, ignoredSchemas)` 向后兼容别名（直调 `requestJson` 兼容解构调用，与规范方法 `updateConnectionIgnoredSchemas` 共享同一 `PUT /api/platform/connections/{id}/ignored-schemas` 端点及数组参数兜底），确保仅通过 `DataOG-Update-v5.5.1.zip` 增量升级的客户端**无需重装 Setup 或外置插件**即可立即恢复 `DatabaseTree` 悬停/右键「忽略此 Schema」「仅保留此 Schema（忽略其他）」与 `Mod+Z` 撤销闭环；
  - 同步修正 `plugins/toolkit/frontend/view.js` 源码改调 `platformApi.updateConnectionIgnoredSchemas(connectionId, merged)`，并在返回 `res.connections` 时通过 `store.updateConnections(res.connections, res.catalog_tree || null, connectionId)` 同步目录缓存与连接态（保留降级更新兜底）。
- **修复「数据探查 · 分区透视」进度轮询调用未定义 `platformApi.getTaskProgress` 缺陷 (`static/js/views/explorer/partition_inspector_pane.js`)**：
  - 导入 `tasksApi` 并将 `_startTaskPolling(taskId)` 修正为调用 `tasksApi.get(taskId)`（对齐 `/api/platform/tasks/{task_id}` 端点），消除分区探查与精确统计期间每 360ms 静默抛错的问题，恢复实时进度阶段与百分比更新。

### Changed
- **全仓底座 API 调用静态审计防线、增量包静态核验与版本声明同步 (`tests/test_shortcuts_and_tree_ux.py`, `app.py`, `core/app_kernel.py`, `core/platform/*`, `static/index.html`, `static/js/ui/system_menu.js`, `static/js/views/updates_view.js`)**：
  - 在 `tests/test_shortcuts_and_tree_ux.py` 新增 2 项回归用例：验证 `updateConnectionIgnoredSchemas` / `updateIgnoredSchemas` 解构一致载荷与 `DatabaseTree` 忽略 + `Mod+Z` 撤销端到端链路，并对 `static/js/**/*.js` 与 `plugins/*/frontend/**/*.js` 中全部 8 个底座 API 导出对象的方法调用及 `build_update_pack._collect_static_entries()` 实施静态强守卫；
  - 升级主程序版本 `5.5.0 -> 5.5.1`（严格保持 `WORKSPACE_FORMAT_VERSION = "2.7.0"` 与 `v5.1.2` 实景 Wiki 基线不变），全仓 **241** 项主仓单测 100% 通过。

---

## [5.5.0] - 2026-12-26

> **平台级全局快捷键中枢、带确认弹窗的跨模块撤销栈 (`Mod+Z`)、半透明毛玻璃快捷键浮动速查面板 (`F1`)、macOS 逐层 `Esc` 返回、目录树右键上下文菜单与 Excel 多行表名批量粘贴勾选**：全面升级六大核心应用与底座共享 UI 的桌面级键盘与效率体验，所有新增底座模块同步纳入 4.0 插件 SDK 自动类型派生。

### Added
- **全局快捷键调度中枢与半透明毛玻璃浮动速查面板 (`static/js/core/shortcut_hub.js`, `static/js/ui/shortcut_hud.js`, `static/js/main.js`, `static/index.html`, `static/css/workbench.css`)**：
  - Capture 阶段拦截浏览器易冲突快捷键并按 Mac (`⌘ ⌥ ⇧ ↵`) / Windows (`Ctrl Alt Shift Enter`) 自适应展示键帽：`F1` / `Mod+/` / `?`（及顶部菜单栏 `#btn-menubar-shortcuts` 入口）随时呼出半透明毛玻璃浮动 `ShortcutHUD`（`z-index: 98`，背景画布隐约可见、顶部高亮「当前页面」上下文分组、实时搜索过滤、点击高亮条目直接执行）；
  - 统一落地主流工作台快捷键：`Mod+S` 保存进度/提交编辑草稿（兼容带 `data-shortcut-modal-save="1"` 的编辑弹窗且防重复 Toast 提示）、`Mod+Z` / `Mod+Shift+Z`（Win 兼容 `Ctrl+Y`）高价值操作撤销/重做（文本框内严格保留浏览器原生文本撤销绝不劫持）、`Mod+K` Spotlight 检索、`Mod+B` 左侧边栏折叠/展开、`Mod+Enter` 执行当前主操作（自动放行在线编辑网格行内编辑器）、`/` 与 `Mod+F` 聚焦检索、`Alt+1..9` 快速切换 Dock 应用、`Alt+M` 缩略最小化、`Alt+R` 刷新当前视图、`Alt+Shift+F` 切换全屏最大化及 `Mod+Shift+D` 切换深浅外观；
  - 落地 10 层严格优先级的 **macOS 逐层 `Esc` 级联**：IME 组词放行 → 叠加浮层按优先级关闭（`ContextMenu 100` → `ShortcutHUD 90`）→ 原生 `<dialog open>` 放行 → 左上角系统菜单收起 → 行内编辑器取消 → 搜索框一键清空 → 普通输入失焦 → 视图 `onShortcutEscape` 退层 → 退出全屏最大化 → 缩略最小化至 Dock（附轻提示）。
- **带 Apple HIG 变更明细确认弹窗的跨模块撤销/重做中枢 (`static/js/core/undo_hub.js`)**：
  - 提供按 `scopeAppId` 隔离且支持 `mergeKey` 时间窗合并的 `UndoManager` / `undoHub`；发起 `Mod+Z` 撤销时弹出 Apple HIG 确认弹窗，清晰呈现作用域徽标、时间戳与完整 Inset Grouped 变更明细（`原值 ← 当前值` 差异胶囊），支持 `Esc` 取消不回滚、默认聚焦 `确认撤销`（按 `Enter` 确认）及执行失败保留栈顶保护，撤销后可通过 `Mod+Shift+Z` / `Ctrl+Y` 重做。
- **macOS 毛玻璃右键上下文菜单与 Excel 多行表名粘贴批量勾选引擎 (`static/js/ui/context_menu.js`, `static/js/core/table_paste_parser.js`, `static/js/ui/database_tree.js`, `static/js/ui/object_picker.js`)**：
  - 新增单例 Portal 组件 `ContextMenu`（`z-index: 95`，视口边缘防裁切、`.is-context-target` 锚点高亮、`ArrowUp`/`ArrowDown`/`Home`/`End`/`Enter`/`Esc` 键盘导航，自注册叠加层 `priority: 100`）；
  - `DatabaseTree` 全面内置数据源 / Schema / 表 / 字段 / 空白区 5 类节点右键菜单（支持各业务视图通过 `getContextMenuItems(ctx)` 扩展专属动作），并将忽略 Schema、忽略其他、恢复忽略（含 `openIgnoredSchemasModal`）、Schema 全选/取消、仅选单表与批量粘贴全量接入 `undoHub`；`ObjectPicker` 同步过滤已忽略 Schema；
  - 新增纯函数解析匹配引擎 `table_paste_parser.js`（兼容 Excel 单列、两列 `schema\ttable`、三列含序号与中文注释、`schema.table`/`catalog.schema.table`、引号/方括号、中英文逗号/分号/顿号、自动跳过中英文表头、大小写不敏感去重，精确识别同名跨 Schema 与 `in_ignored_schema`）；在 `DatabaseTree` 搜索框及树容器直接粘贴多行表名时，`multi` 模式绕过 300 表渲染上限批量勾选并高亮 `.is-paste-hit`，`single` 模式跨 Schema OR 筛选，配套紧凑 `.tree-paste-bar`、未命中明细弹窗与一键恢复对应忽略 Schema 重配。
- **全平台六大应用视图深度接入与 4.0 插件 SDK 自动契约导出 (`static/js/views/*`, `static/js/apps/*`, `core/platform/plugin_sdk_{exporter,templates}.py`, `tests/test_shortcuts_and_tree_ux.py`)**：
  - **数据探查 (`sql_console_view.js`, `data_editor_grid.js`)**：接入表/Schema 专属右键菜单（预览前 100 行、打开分区透视、加入 AI 探查焦点表、生成 `SELECT * LIMIT 100`、送入多邻国、扫描 Schema 分区表）、SQL 草稿本地持久化、行内编辑标记与单元格/增删/批量粘贴全草稿 `undoHub`、`ObjectPicker` 撤销后实时同步及与顶栏按钮单源统一的 `Mod+B` 侧栏折叠；
  - **数据标准 (`standard_view.js`, `standard_dict_view.js`, `standard_migrator_view.js`, `code_adjust_view.js`) & 多邻国 (`ddl_translator_view.js`)**：全量实现 6 项视图快捷键钩子、落标专属表/Schema 右键菜单、标准字典编辑弹窗 `Mod+S` 快捷保存，以及字典增改删、字段绑标/自动匹配/入队/格式与适配策略、代码改写补丁勾选/清脚本与多邻国清输入/载示例全覆盖 `undoHub`；
  - **数据比对 (`comparator/{view,mapping_pane}.js`)、智能助手 (`ai_assistant/{view,drawer_pane}.js`) 与系统配置 (`settings/connections/vcs_sync/knowledge_view.js`)**：比对侧栏与智能助手抽屉接入 Excel 多行表名粘贴批量勾选与 `.tree-paste-bar` / `.is-paste-hit`，比对侧栏接入表对右键菜单与 8 层 `Esc` 级联（绝不静默中止运行中的核对），字段配对/主键/忽略核对/批量转移、焦点表/待发附件/草稿与系统配置外观/连接/AI/VCS/知识文档启停均接入 `undoHub`，智能助手注册作用域 `Mod+Shift+I` / `Mod+Shift+N` 并统一 `Mod+B` 侧栏折叠；
  - `SidebarResizer` 新增 `toggleCollapse()` / `setCollapsed()` / `isCollapsed()` 持久化折叠状态；`plugin_sdk_exporter.py` 与 `plugin_sdk_templates.py` 自动派生全部新增 `core/` & `ui/` 导出符号至 `frontend_api.d.ts` 与 `CONTRACT.md`。

### Changed
- **全仓版本声明与自动化测试回归同步 (`tests/test_shortcuts_and_tree_ux.py`)**：
  - 升级主程序版本 `5.4.1 -> 5.5.0`（严格保持 `WORKSPACE_FORMAT_VERSION = "2.7.0"` 与 `v5.1.2` 实景 Wiki 基线不变）；
  - 新增 `tests/test_shortcuts_and_tree_ux.py`（7 大项覆盖 `UndoManager`、`ShortcutHub` 10 层 `Esc` 级联、`ShortcutHUD`、`ContextMenu`、`TablePasteParser`、`DatabaseTree` >300 表粘贴绕过与 5 类右键菜单、全应用视图集成联调、零 XSS/隔离防线及 SDK DTS 派生），全仓 **239** 项主仓单测 100% 通过并完成真实 Chromium 浅/深双色端到端视觉验收。

---

## [5.4.1] - 2026-12-21

> **星环 Inceptor 超向量大包并发引擎、自适应大内存+本机硬盘中转与 `AcidOutputFormat` (`Error 10221`) 彻底修复**：同步发布官方外置插件 **`data_migrator v1.5.0`**（Rust Sidecar `v1.5.0` + Python 内置双轨超向量引擎）、**`toolkit v1.2.5`**（日期数据复制星环 ACID 事务表防 `10221` 规划与四轮链式自愈）及主程序 **`v5.4.1`**（`InceptorThriftClient` `TColumn.nulls` 位图/`TBinaryColumn` 精确解码、零重分配 `recv_into` 帧读取与无结果集 `execute_statement` 加速）。

### Added
- **官方外置插件 `data_migrator v1.5.0`（Rust Sidecar `v1.5.0`）：星环 Inceptor 超向量稀疏并发引擎与混合内存+硬盘中转架构 (`plugins/data_migrator/`)**：
  - **`30,000 行 / 8 MB` 超向量稀疏 `LATERAL VIEW explode` 写入引擎 (`sidecar/src/inceptor_wire.rs`, `backend/engines/inceptor.py`)**：
    - 将单条向量化批量容量从 `5,000 行 / 2 MB` 提升至 **`30,000 行 / 8 MB`**（`32 KB` 字符串块，安全低于 Thrift `TFramedTransport` 16 MB 帧上限与 JVM 64 KB 常量池上限），把 35 万行单分区的 Spark 作业提交与 Metastore 锁申请次数从 1,400 次（旧 `UNION ALL`）压缩至约 **12 次**；若遇超宽表触发 Janino/常量池限额，自动二分收窄向量限额且保持超向量一挡不退回 `UNION ALL`；
    - 升级单字符零正则分隔协议（列分隔 `` ` ``、行分隔 `~`、空值 `@`、保留字符 `@<base64>`，命中 OpenJDK `String.split` 单字符快路径），使常规 JSON、逗号 `,`、分号 `;` 与中英文文本 **100% 免 Base64 编码与免 `unbase64()` 解码**；同步按批统计每列真实 `NULL`/转义特征生成极简稀疏投影（非空无转义列直出 `` `_c`[i] `` 或 `` CAST(`_c`[i] AS T) ``，消除冗余 `CASE WHEN`）；
  - **12 路 V12 相位错峰并发写入、同分区互斥与协议热建连 (`sidecar/src/inceptor_wire.rs`, `sidecar/src/pipeline.rs`)**：
    - 星环目标写入并发上限与 `InceptorConnPool` 温会话池由 `6` 路提升至 **`12` 路**（源端读取池上限 `16` 路，聚拢缓冲提升至 `64 MB`），`InceptorConnPool` 记忆首次握手协商成功的 `(FramingMode, protocol_version)` 使第 2..N 条连接一步直连，稳态 `FetchResults` 分页提升至 `25,000` 行；
    - 新增 **V12 槽位相位错峰首次冲刷**（打破多写线程同时向 HMS/ZooKeeper 提交造成的脉冲式波峰停顿）与 `InceptorTableWriteState` **按分区细粒度写互斥锁**（同分区串行消除 Shiva/ZK 锁冲突重试，不同分区 100% 无锁并行）；活跃 I/O 期间平滑速率锚点延长至 `45s`（消除大包 Spark 提交间隙瞬时掉 `0.0 MB/s` 锯齿）；
  - **极速模式自适应吃满宿主机内存缓存 + 自动本机硬盘中转抗反压 (`backend/planner.py`, `backend/engines/base.py`, `sidecar/src/pipeline.rs`, `frontend/views/{sheets,wizard_view}.js`)**：
    - 极速模式 (`turbo`) 自动探测 Windows/macOS/Linux 宿主机物理内存并按 **45%** 动态分配高速内存缓存（默认 `[4096, 16384] MB`，高级调优手动上限提升至 **`32768 MB`**），同时默认开启本机临时硬盘中转（默认上限 `128 GB`、可调至 `512 GB`，64 MB Zstd/二进制块原子落盘，读取即删、结束或异常整目录 `0o700` 物理自毁且零路径暴露），并在 4 核办公云桌面上保留完整 12 路读 / 16 路写远端 I/O 并发；
  - **星环强类型分区裁剪与零扫表 `RANGE` / `LIST` DDL 分片 (`backend/planner.py`)**：
    - 结合 `DESCRIBE FORMATTED` 真实分区列类型生成裁剪谓词（`INT/BIGINT` 免引号防 `UDFToDouble` 全表扫、`DATE` 生成 `CAST('YYYY-MM-DD' AS DATE)` 常量折叠裁剪），扩展 `WHERE` 剪枝识别 `CAST`/`DATE`/`TO_DATE`；对 `SHOW PARTITIONS` 不返回行的 Holodesk/ArgoDB `PARTITIONED BY RANGE/LIST` 表直接解析 `SHOW CREATE TABLE` 零扫表生成无重叠范围/列表分片与 `NULL/DEFAULT` 兜底片。

### Fixed
- **官方外置插件 `toolkit v1.2.5`：彻底修复星环 Inceptor `AcidOutputFormat` 触发 `Code=10221` 覆写异常 (`plugins/toolkit/`)**：
  - **前置识别与安全规划 (`backend/dialects/inceptor.py`)**：`parse_inceptor_create_table_ddl` 与 `inspect_table` 新增识别 `CREATE TRANSACTIONAL TABLE` 与 `AcidOutputFormat`（在未显式关闭 `transactional=false` 时统一归为 `ORC_ACID`）；`ORC_ACID` 单键日期分区表在 `auto` 模式下直接规划 `DELETE FROM ... WHERE + INSERT INTO` 替代 `INSERT OVERWRITE`，从源头规避 `Semantic error [Error 10221] INSERT OVERWRITE not allowed on table with OutputFormat that implements AcidOutputFormat`；
  - **四轮链式自愈与跨日粘性记忆 (`backend/dialects/inceptor.py`, `backend/tools/copy_date.py`, `backend/ai_assistant.py`)**：即使目标表元数据未暴露事务属性导致首步执行 `INSERT OVERWRITE` 抛出 `Code=10221`（含先经 `Code=20014` 自动补建分区后再抛 `10221` 的复合链路），自愈引擎立即捕获 `10221` / `acidoutputformat` / `not allowed`、将表运行期晋升为 ACID 事务表并改写为 `DELETE + INSERT INTO`，同步补齐 `Code=20132` (`SET transaction.type=inceptor`) 自愈、单日最多 4 轮链式恢复与跨日粘性记忆（第 2..N 天直接预建分区并走 `DELETE + INSERT`），AI 失败诊断同步补充 `10221` 专项指引。
- **底座 `InceptorThriftClient` 空值位图、二进制列与无结果集 DML 加速 (`core/platform/inceptor_client.py`)**：
  - `_extract_rows_from_rowset` 完整解析 HiveServer2 列存 `TColumn.nulls` 位图与 `TBinaryColumn` / `TBinaryValue` (`field_id == 8`)，防止 `NULL` 数值/布尔/空串混淆或二进制字节被误按 UTF-8 损坏；
  - 新增 `TCP_NODELAY` + `SO_KEEPALIVE`、基于 `memoryview` + `sock.recv_into` 的零重分配帧接收，以及免多余 `FetchResults` 往返的 `execute_statement(sql)` 接口。

### Changed
- **全仓版本声明与回归测试同步 (`tests/test_core.py`, `plugins/data_migrator/`, `plugins/toolkit/`)**：
  - 升级主程序版本 `5.4.0 -> 5.4.1`、插件 `data_migrator 1.4.5 -> 1.5.0`（Rust Sidecar `1.5.0`）与 `toolkit 1.2.4 -> 1.2.5`（严格保持 `WORKSPACE_FORMAT_VERSION = "2.7.0"` 与 `v5.1.2` 实景 Wiki 基线不变）；
  - 全仓 **232** 项主仓单测、`data_migrator` **39** 项单测、Rust Sidecar **27** 项单测与 `toolkit` **72** 项单测 100% 通过。

---

## [5.4.0] - 2026-12-18

> **「数据探查」新增全库图形化「分区透视」工作台（Apple macOS HIG 风格）**：面向系统内全部主流数据库提供 100% 只读的分区定义、数据分布、分区间倾斜与 MPP 物理节点/分桶倾斜可视化诊断能力，支持目录秒级估算与有界精确重算双模式、Schema 级分区表快速发现、任意字段倾斜试算及全链路 SQL 存证审计。

### Added
- **跨数据库分区与数据倾斜引擎 (`modules/data_explorer/partition_dialects.py`, `partition_metrics.py`, `partition_service.py`)**：
  - **15+ 数据库引擎原生适配与运行时子引擎自动识别**：
    - **华为云 GaussDB(DWS)**：采集 `pg_partition`（含一级/二级复合子分区与 `pg_partition_size` 容错回退）、`pg_get_tabledef`、`pgxc_class` 分布键与 `table_distribution` DataNode (DN) 零扫表物理存储倾斜，精确模式支持批次 `PARTITION (...)` 行数实测与 `xc_node_id` 节点精确行数分布；
    - **PostgreSQL 10+ / openGauss / KingbaseES**：递归 `WITH RECURSIVE` 采集声明式多级分区树（`pg_partitioned_table` + `pg_inherits` + `pg_stat_user_tables` + 数据/索引分离容量），支持 openGauss `pg_partition` 与传统继承分区自动回退，精确模式采用单条 `GROUP BY tableoid` 零循环实测；
    - **星环 Transwarp Inceptor / Hive / Holodesk / Stargate**：解析 `DESCRIBE FORMATTED`、`SHOW CREATE TABLE` 与 `SHOW PARTITIONS`（完整兼容单值、多级 URL 转义、`__HIVE_DEFAULT_PARTITION__` 及 RANGE/LIST 分区与分桶元数据），小分区数直读 Metastore 统计，精确模式支持单条 `GROUP BY` 同步暴露 0 行空分区；
    - **MySQL 家族子引擎自动探测**：通过 `VERSION()` / `@@version_comment` 自动区分 **MySQL / MariaDB / OceanBase / TiDB / Apache Doris / StarRocks**：
      - Doris / StarRocks 原生执行 `SHOW PARTITIONS FROM` + `SHOW TABLETS/TABLET FROM` 聚合 BE 节点与分桶倾斜，并在经 `MYSQL` 模板接入触发 `START TRANSACTION READ ONLY` 不兼容时安全回退只读探查会话；
      - MySQL / MariaDB / OceanBase / TiDB 采集 `information_schema.PARTITIONS`（带精简列回退）、`SHOW CREATE TABLE` 及可选 TiKV Store / OB Leader 节点分布；
    - **Oracle / 达梦 DM8 (JDBC)**：读取 `ALL_PART_TABLES`（兼容无 `INTERVAL` 列回退）、`ALL_PART_KEY_COLUMNS`、`ALL_TAB_PARTITIONS`（严格规避 `LONG` 类型 `HIGH_VALUE` 函数/排序陷阱）、`ALL_TAB_SUBPARTITIONS` 复合子分区、`USER_SEGMENTS` 及可选 `DBMS_METADATA.GET_DDL`（无权限自动合成可读分区 DDL 摘要）；
    - **IBM Db2 / GBase 8a·8s / ClickHouse / SQL Server / SQLite / 自定义 JDBC**：覆盖 Db2 `SYSCAT.DATAPARTITIONS` + DPF 分布键 + `ADMINTABINFO`、GBase 8a `DISTRIBUTED BY` / 8s `sysfragments`、自定义 JDBC 自动嗅探 ClickHouse (`system.parts`) 与 SQL Server (`sys.partitions`)，以及 SQLite/未分区表的优雅降级与任意字段实时分布试算。
  - **严谨统计倾斜与健康评级引擎 (`partition_metrics.py`)**：统一计算峰值/均值比 (`Max/Avg`)、峰值/中位比 (`Max/Med`)、基尼系数 (`Gini`)、变异系数 (`CV`)、MPP 节点倾斜率 (`(Max-Min)/Max`)、Top 1 / Top 10% 帕累托集中度、空分区占比与 0–100 综合倾斜指数，严防目录统计行数为 0 时误判「分布均衡」。
  - **新增 3 项受控只读 API (`modules/data_explorer/router.py`, `schemas.py`)**：`POST /api/modules/data_explorer/partitions/inspect`（支持 `fast` / `exact` 双模式、进度推送与中止）、`POST /api/modules/data_explorer/partitions/profile-column`（带防注入 `WHERE` 过滤的字段 Top-N 倾斜试算）与 `POST /api/modules/data_explorer/partitions/scan-schema`（Schema 级分区表快速发现）。
- **Apple macOS HIG 图形化「分区透视」工作台 (`static/js/views/explorer/partition_charts.js`, `partition_inspector_pane.js`, `sql_console_view.js`, `static/css/workbench.css`)**：
  - 集成于「数据探查」顶栏三段式主切换（**`SQL 查询` | `分区透视` | `AI 探查`**），与左侧 `DatabaseTree` 点击联动（`SQL 查询` 标签栏同步提供 `分区透视 →` 快捷直达）；
  - **纯原生 SVG 交互可视化（零第三方 CDN / 零 XSS / 浅深双色自适应）**：分区数据分布柱状图（支持行数/容量切换、定义序/按大小排序、均值/中位双参考线、毛玻璃悬浮提示与点击联动 `预览此分区 →`）、220° Apple Health 风格倾斜健康弧形仪表盘 + Apple Storage 分区构成堆叠条、MPP 物理节点（DN/BE/Store）横向偏差柱状图、宁静环形进度屏与字段值 Top-N 分布试算图；
  - **三子视图清晰收敛**：`分布与倾斜`（4 格 `tabular-nums` KPI + 可视化图谱 + 字段倾斜试算）、`分区明细`（无失焦实时搜索 + 热点/偏高/正常/空分区胶囊筛选 + 迷你占比条 + 一键分区裁剪预览 SQL）与 `分区定义`（Apple Inset Grouped List + 分区 DDL）；次要能力收纳于顶栏「扫描表」「SQL 存证」（原生 `<dialog>` 展示每条探查 SQL、回退说明与耗时，支持复制/送入编辑器）与「导出」CSV。

### Changed
- **全仓版本声明与自动化回归门禁同步 (`tests/test_partition_inspector.py`)**：
  - 升级主程序版本 `5.3.6 -> 5.4.0`（严格保持 `WORKSPACE_FORMAT_VERSION = "2.7.0"` 与 `v5.1.2` 实景 Wiki 基线不变）；
  - 新增 `tests/test_partition_inspector.py`（6 大项，全面覆盖倾斜数学引擎、15+ 方言识别与解析、真实 SQLite 端到端与注入拦截、DWS/PG/StarRocks/Inceptor/Oracle/Db2/TiDB/DM8/openGauss/ClickHouse/SQL Server/GBase 8s 全引擎仿真、前端零 XSS 扫描及 Node.js 真实 ES Module 渲染），全仓 231 项自动化单测 100% 通过并完成真实浏览器浅色/深色双模式逐屏视觉验收。

---

## [5.3.6] - 2026-12-17

> **星环 Inceptor / Stargate / Holodesk 数据写入第二轮深度边界加固，同步发布 `data_migrator v1.4.5`（Rust Sidecar `v1.3.4`）**：在 `v5.3.5` 根治 `Code=20014` 基础上，进一步消除集群级预开 `hive.crud.dynamic.partition=true`、范围/列表分区动态参数与未映射分区键预检、`MERGE INTO` 禁改分区键、Janino 二分拆批后跨批持久收窄、`ALTER` 权限拒绝跨分区粘性短路、`confwhitelist` 拒 `SET` 透传、无界面 CLI 导出补齐分区元数据、`VARCHAR(>65535)` 超限建表与复杂括号/`TO_DATE` `WHERE` 解析等 12 类生产边界隐患。

### Fixed
- **官方外置插件 `data_migrator v1.4.5`（Rust Sidecar `v1.3.4`）星环全链路第二轮边界加固 (`plugins/data_migrator/`)**：
  - **集群预开 CRUD 动态分区与范围分区自愈 (`engines/inceptor.py`, `sidecar/src/inceptor_wire.rs`)**：
    - 识别集群侧已全局开启 `hive.crud.dynamic.partition=true` 时静态分区写入触发 `Code=11335..11397`，零报错立即切入动态分区并标记后续批次直走动态路径；
    - 针对无单值分区槽位的 Range/List 分区表（如 Holodesk）补齐 `_is_dynamic_partition_config_error` (`10095`/`10096`/`20015`/`stargate.dynamic.partition`/`strict mode`) 会话自愈，并在 `prepare_target_table`/`merge_staging_to_target`/`execute_in_db_pushdown` 全链路统一走 5 轮组合会话参数自愈循环（兼容多参数同时缺失场景）；
  - **持久化自适应批次与 `ALTER` 权限拒绝短路 (`engines/inceptor.py`, `sidecar/src/inceptor_wire.rs`)**：
    - `InceptorTableWriteState` 新增跨线程/跨分区共享的 `alter_partition_denied` 永久短路缓存与 `adaptive_max_rows` 持久上限：一旦宽表触发 Janino/ANTLR 二分拆批，后续所有批次直接沿用安全行上限，400+ 列超宽表最小步长放宽至 `1` 行防卡死；
    - 全量记录因 Guardian / SQLStdAuth 参数白名单 (`confwhitelist` / `Cannot modify ... at runtime`) 失败的会话 `SET` 语句，在最终异常详情中透传「会话参数设置被拒」摘要，避免静默吞错；
  - **`MERGE INTO` / `VARCHAR(>65535)` / CLI 导出 / 范围分区预检与严格语法解析 (`engines/base.py`, `type_mapper.py`, `sidecar_bridge.py`, `service.py`, `compare_bridge.py`, `diagnostics.py`)**：
    - `MERGE INTO` 主键合并（Python 与 Rust 双引擎）自动从 `WHEN MATCHED THEN UPDATE SET` 中剔除 `target_partition_keys`（星环/Hive ACID 严禁在 `UPDATE SET` 更新分区列），仅保留在 `INSERT` 分支；
    - `type_mapper` 将星环 Inceptor 超过 `65535` 字符的 `CHAR`/`VARCHAR` 自动映射为 `STRING`，杜绝建表 DDL 失败；
    - `export_plan_cli_bundle` 导出无界面 CLI 清单时自动补齐已存在星环目标表的 `target_partition_keys` 与 `target_table_columns`，避免离线 worker 触发 `10965`/`10044`；
    - `compare_bridge.parse_inceptor_partition_info` 支持无预设键时从 `PARTITIONED BY RANGE/LIST (...)` 抽取分区列名，`service.preflight` 对未映射的 `RANGE` 分区键同样触发必填分区列告警；
    - 升级 `parse_exact_partition_equality_where` 为严格引号与括号配平解析（支持外层冗余括号与 `TO_DATE('...')`，严格拒绝 `!=`/`<=`/`OR`）；字面量规整保留字符串分区键有意空格，并补齐 `+42`/`.5`/`-.5`/`123.`/`.5e2` 数值边角格式；`diagnostics.py` 新增 `Code=11424` (`INVALID_OP_ON_RANGEPARTITION`) 与 `confwhitelist` 诊断分类。
- **底座 `SHOW CREATE TABLE` 退化路径范围/列表分区提取 (`core/platform/metadata_hub.py`)**：
  - 当星环目标库 `DESCRIBE FORMATTED` 权限受限退化为普通 `DESCRIBE` 时，`_probe_inceptor_table` 从 `SHOW CREATE TABLE` 中同步提取 `PARTITIONED BY [RANGE|LIST] (...)`（兼容无内联类型声明的裸列名）并写入规范 `PARTITION BY RANGE/LIST (...)` 与大小写不敏感去重分区键。

### Changed
- **全仓版本声明与回归测试同步 (`tests/test_core.py`, `plugins/data_migrator/tests/test_plugin.py`, `plugins/data_migrator/sidecar/`)**：
  - 同步升级主程序 `5.3.5 -> 5.3.6`、插件 `data_migrator 1.4.4 -> 1.4.5` 与 Rust Sidecar `1.3.3 -> 1.3.4`（严格保持 `WORKSPACE_FORMAT_VERSION = "2.7.0"` 与 `v5.1.2` 实景 Wiki 基线不变）；
  - 新增 Rust Sidecar `test_inceptor_r2_hardening_cluster_crud_dyn_alter_denied_merge_and_where_edges`（mock Thrift 服务端支持 `SET` 拒错回放）、插件 `test_37_inceptor_r2_hardening_cli_bundle_merge_set_diag_and_range_guard` 与主仓退化路径 `SHOW CREATE TABLE` Range 分区单测，全量 225 项主仓单测、37 项插件单测与 22 项 Rust 单测 100% 通过。

---

## [5.3.5] - 2026-12-17

> **彻底解决星环 Inceptor Stargate / Holodesk 单值分区表写入触发 `Code=20014` (`STARGATE_NONEXIST_STATIC_PARTITION`) 并系统排除星环数据插入全链路障碍，同步发布 `data_migrator v1.4.4`（Rust Sidecar `v1.3.3`）**：在 Rust Sidecar 与 Python 内置写入通道双轨实现「静态分区不存在自动串行幂等建分区 + 粘性新分区预建 + 无 `ALTER` 权限零失真回退 Stargate 动态分区 + CRUD/事务/分桶会话参数按需自愈 + `${` 变量替换隔离 + 宽表自适应行宽与 AST/Janino 超限二分拆批 + Shiva/Hive 锁冲突指数退避重试 + 科学计数法/日期/时区时间戳/二进制全类型规整」，同时加固底座 `# Range/List Partition Information` 识别与 Inceptor 建表类型映射。

### Fixed
- **官方外置插件 `data_migrator v1.4.4`（Rust Sidecar `v1.3.3`）星环 Inceptor / Stargate / Holodesk 全链路写入自愈 (`plugins/data_migrator/`)**：
  - **彻底根治 `Code=20014` (`Stargate partition table doesn't support insert into a non-existence partiton`) (`engines/inceptor.py`, `sidecar/src/inceptor_wire.rs`, `service.py`, `sidecar/src/pipeline.rs`)**：
    - 引入跨并发写入线程共享的 `InceptorTableWriteState`：常规已存在分区与普通 Hive 表零额外 DDL 开销；首次命中 `Code=20014` 时自动加锁串行执行幂等 `ALTER TABLE ... ADD IF NOT EXISTS PARTITION (...)`（兼容老版本无 `IF NOT EXISTS` 语法自动降级 `ADD PARTITION` 并忽略并发 `AlreadyExistsException`）后立即重放静态写入，并粘性开启本表新分区预建避免重复触发 `20014`；
    - 当运行账号缺少 `ALTER` 权限或存储引擎拒绝 `ADD PARTITION` 时，利用各静态分组预先保留的强类型分区列后缀无缝切换至 Stargate 动态分区写入（完整设置 `hive.exec.dynamic.partition=true`、`hive.exec.dynamic.partition.mode=nonstrict`、`stargate.dynamic.partition.enabled=true`、`hive.exec.max.dynamic.partitions=100000` 与 `hive.exec.max.dynamic.partitions.pernode=10000`），且自动标记后续批次直走动态分区避免无效重试；
  - **系统排除星环其余高频插入与准备阶段障碍 (`engines/inceptor.py`, `sidecar/src/inceptor_wire.rs`, `engines/base.py`, `type_mapper.py`)**：
    - **会话参数按需自愈**：命中 `Code=11335..11397` / `hive.crud.dynamic.partition` 时自动执行 `SET hive.crud.dynamic.partition=true` 并锁定该连接严禁混发静态分区语句；命中 `Code=20132` / `transaction.type` 时自动执行 `SET transaction.type=inceptor`（覆盖 `INSERT`/`DELETE`/`MERGE`/同实例直传）；命中分桶排序约束时自动开启 `hive.enforce.bucketing=true` 与 `hive.enforce.sorting=true`；仅当写入 SQL 含 `${` 时按需执行 `SET hive.variable.substitute=false` 防止业务文本被 Hive 变量替换破坏；
    - **宽表与高并发稳定性**：按目标列宽自适应收窄单条 `UNION ALL` 行上限 (`min(100, max(10, 3000 // col_count))`)，遇到 ANTLR `StackOverflowError` 或 Spark/Janino `Method code too large` / `OutOfMemory` 自动二分拆批提交；遇到 Shiva/Holodesk `bulk_transaction`、`LockException` 或瞬态事务冲突执行可中断有界指数退避重试 (`0.3s / 0.8s / 1.5s`)；
    - **全类型字面量与 DDL 兼容**：精确展开科学计数法金融小数（如 `0E-8`、`1.25E-5`，零浮点舍入）并将 `NaN`/`Inf` 规整为 `CAST(NULL AS T)`；整型自动去除 `.00` 尾零；`DATE` 兼容 `YYYY/M/D`、`YYYYMMDD` 与日期时间前缀；`TIMESTAMP` 自动剥离时区偏移 (`+08:00`/`Z`)、替换 ISO `T` 并截断至纳秒 9 位；`BINARY` 兼容 `bytes`/`\x...` 转为 `UNHEX(...)`；修复 `type_mapper.py` 与 `engines/base.py` 将 Inceptor `binary`/`json`/兜底列误映射为 `BLOB`/`TEXT` 及建表附带 `NOT NULL` 的问题；
    - **准备阶段增强**：`parse_exact_partition_equality_where` 兼容 `DATE '...'` 与 `CAST('...' AS DATE|TIMESTAMP|STRING|VARCHAR|CHAR)`；`DROP IF EXISTS PARTITION` 兼容老版本降级 `DROP PARTITION` 并安全忽略分区不存在；无 `WHERE` 整表 `DELETE` 失败自动回退 `TRUNCATE TABLE`，非外部表 `TRUNCATE` 失败回退 `DELETE FROM`；
  - **专项故障诊断升级 (`diagnostics.py`)**：新增 `Code=20014`（Stargate 分区不存在）、范围分区越界、`Code=10044` 目标列数不匹配、`hive.crud.dynamic.partition` / `transaction.type=inceptor`、外部表禁止 `TRUNCATE` 及 Shiva/Hive 锁冲突的精准归因与可操作建议。
- **底座星环元数据分区头精确识别 (`core/platform/metadata_hub.py`, `plugins/data_migrator/backend/compare_bridge.py`)**：
  - 加固 `_probe_inceptor_table` 精确区分 `# Range Partition Information`、`# List Partition Information`、`# Partition Information` 并忽略 `# Not a partitioned table` 与 `# Partition Parameters:`，同步写入合法 `PARTITION BY RANGE/LIST (...)` 供 `compare_bridge` 在 `SHOW CREATE TABLE` 受限时仍能准确识别范围/列表分区，避免误按单值分区语法写入。

### Changed
- **全仓版本声明与回归测试同步 (`tests/test_core.py`, `plugins/data_migrator/tests/test_plugin.py`, `plugins/data_migrator/sidecar/`)**：
  - 同步升级主程序 `5.3.4 -> 5.3.5`、插件 `data_migrator 1.4.3 -> 1.4.4` 与 Rust Sidecar `1.3.2 -> 1.3.3`（严格保持 `WORKSPACE_FORMAT_VERSION = "2.7.0"` 与 `v5.1.2` 实景 Wiki 基线不变）；
  - 新增 Rust Sidecar 3 组模拟 Thrift 服务端测试（覆盖 20014 自动建分区与粘性预建、无 `ALTER` 权限动态分区与 `hive.crud.dynamic.partition` 回退、宽表二分拆批/锁重试/科学计数法/时区时间戳/二进制 `UNHEX`）、插件 `test_36_inceptor_stargate_20014_and_comprehensive_insert_hardening` 与主仓 `# Range Partition Information` / 非分区头单测，全量 225 项主仓单测、36 项插件单测与 21 项 Rust 单测 100% 通过。

---

## [5.3.4] - 2026-12-17

> **彻底修复星环 Inceptor 分区表 (`PARTITIONED BY`) 与非事务表写入触发 `SQLSTATE=42000 / Code=10965` 的语法与表格式限制，同步发布 `data_migrator v1.4.3`（Rust Sidecar `v1.3.2`）**：在插件后端、Rust Sidecar 与平台底座全链路贯通目标表分区元数据 (`partition_keys` / `partition_mode`)，将星环 Inceptor 写入升级为兼容普通非事务 ORC/TextFile、事务表 TORC 与 Holodesk 的强类型分区对齐 `INSERT INTO TABLE ... [PARTITION (...)] SELECT * FROM (... FROM system.dual UNION ALL ...) _dog_u` 通用写入引擎，并补全无 `.cursor()` 内置通道、`DROP PARTITION` 精确等值兜底与漏映射分区键预检护栏。

### Fixed
- **官方外置插件 `data_migrator v1.4.3`（Rust Sidecar `v1.3.2`）星环 Inceptor 分区表与非事务表写入根治 (`plugins/data_migrator/`)**：
  - **元数据分区感知与范围分区区分 (`compare_bridge.py`, `service.py`, `protocol.rs`)**：`try_get_table_metadata` 完整提取并透传 `partition_keys`、`partition_mode` (`none`/`single_value`/`range`) 与 `raw_ddl`（含 `PARTITIONED BY (...)` 括号配平解析及陈旧缓存轻量强刷兜底），精确区分单值分区表与范围分区表 (`PARTITIONED BY RANGE/LIST`)；`preflight` 透传 `target_partition_keys` 与 `target_write_columns` 至 Rust Sidecar `JobEnvelope` 及内置通道，对漏映射的必填分区键提前触发缺失必填列护栏，`recreate` 重建模式与 `STAGE_UPSERT` 临时表阶段自动清零分区键避免误传；
  - **Rust Sidecar & Python 双引擎通用无 `VALUES` 分区写入 (`sidecar/src/inceptor_wire.rs`, `sidecar/src/pipeline.rs`, `backend/engines/inceptor.py`)**：
    - 彻底淘汰在星环非事务 ORC/TextFile 表受限、在单值分区表混入分区列触发 `Code=10965` 的 `INSERT INTO tbl (..., dw_snsh_dt) VALUES (...)` 写法；
    - 统一升级为按目标表真实非分区列序对齐（未映射列自动补 `CAST(NULL AS <type>)`）、免脆弱 `(col_list)`、强类型防 `UNION ALL` `void`/精度错配（`DECIMAL` 字符串 `CAST` 保 38 位金融精度、`DATE` 自动规整 `YYYY-MM-DD`）的 **`INSERT INTO TABLE db.tbl PARTITION (`dw_snsh_dt` = '2026-03-24') SELECT * FROM (SELECT ... FROM system.dual UNION ALL ...) `_dog_u``** 通用批量写入；
    - 同一数据块跨多分区时按静态分区值自动分组批量提交（不受 `hive.exec.dynamic.partition.mode=strict` 限制、有界内存上限 64 组），遇到空值分区键自动开启会话动态分区并切入动态分区语句；若遇纯 Apache Hive 环境无 `system.dual` 自动无缝降级为无 `FROM` 语法；写入失败时精确回传真实执行 SQL 片段供诊断面板展示；
  - **内置 Inceptor 通道无 `.cursor()` 全套适配与 `delete_insert` 兜底 (`engines/inceptor.py`, `engines/base.py`, `diagnostics.py`)**：补全 `InceptorAdapter` 的 `prepare_target_table`、`drop_table_if_exists`、`merge_staging_to_target` 与 Tier 0 同实例内推 `execute_in_db_pushdown`（动态分区列尾对齐）无 `.cursor()` 兼容；`delete_insert` 在非事务分区表不支持 `DELETE FROM` 且 `WHERE` 严格精确匹配全部分区键（零额外条件）时安全等价回退为 `ALTER TABLE ... DROP IF EXISTS PARTITION (...)`；诊断分类新增 `Code=10965`/`10062`/`10797` 分区与非事务写入专项提示。
- **底座星环 Inceptor 元数据分区兜底与 `TStatus` 末级防丢 (`core/platform/metadata_hub.py`, `core/platform/inceptor_client.py`)**：
  - 加固 `_probe_inceptor_table` 的 `# Partition Information` 段边界判定，并在 `DESCRIBE FORMATTED` 退化为 `DESCRIBE` 时自动从 `SHOW CREATE TABLE` 括号配平解析单值 `PARTITIONED BY (...)` 分区键（支持 `VARCHAR(16)` / `DECIMAL(10,0)` 等带括号类型）；
  - 为 `InceptorThriftClient._extract_info_causes` 与 Rust `extract_tstatus_info_causes` 增加末级兜底：当 `errorMessage (field 5)` 为空且 `infoMessages (field 2)` 仅含带 `.java:` 的异常行时仍保留真实错误文本。

### Changed
- **全仓版本声明与回归测试同步 (`tests/test_core.py`, `plugins/data_migrator/tests/test_plugin.py`, `plugins/data_migrator/sidecar/`)**：
  - 同步升级主程序 `5.3.3 -> 5.3.4`、插件 `data_migrator 1.4.2 -> 1.4.3` 与 Rust Sidecar `1.3.1 -> 1.3.2`（严格保持 `WORKSPACE_FORMAT_VERSION = "2.7.0"` 与 `v5.1.2` 实景 Wiki 基线不变）；
  - 新增 Rust Sidecar 分区表分组/缺列对齐/动态空分区/精确等值 `WHERE` 单测、插件 `test_35_inceptor_partitioned_target_write_and_metadata` 与主仓 `SHOW CREATE TABLE` 分区兜底单测，全量 224 项主仓单测、35 项插件单测与 18 项 Rust 单测 100% 通过。

---

## [5.3.3] - 2026-12-16

> **修复星环 Inceptor `TStatus` 错误正文被吞仅报 `42000` 缺陷，并同步发布 `data_migrator v1.4.2`（Rust Sidecar `v1.3.1`）精确失败 SQL/阶段归因与 Inceptor 分区 `WHERE` 剪枝**：根治底座 `InceptorThriftClient` 与 Rust Sidecar 误读 HiveServer2 `TStatus` 第 3 字段 (`sqlState`) 而丢失第 5 字段 (`errorMessage`)、第 4 字段 (`errorCode`) 与第 2 字段 (`infoMessages`) 的缺陷；同步修复 Rust Sidecar 失败诊断盲目挂接 `sql_proofs[-1]` 导致的“展示 SQL 与实际失败语句不符”问题，并加固 Inceptor 分区 `WHERE` 精准剪枝、范围分区误判防御及跨库轧差无 `.cursor()` 兼容。

### Fixed
- **星环 Inceptor Thrift `TStatus` 完整错误信息解析 (`core/platform/inceptor_client.py`, `plugins/data_migrator/sidecar/src/inceptor_wire.rs`)**：
  - 修正 `_check_status` / `check_tstatus` 严格按 `TCLIService.thrift` 读取 `field 5` (`errorMessage`)、`field 4` (`errorCode`)、`field 3` (`sqlState`) 与 `field 2` (`infoMessages` 根因提炼并自动过滤 Java 栈帧)，完整透出 `[SQLSTATE=42000, Code=...] <真实报错详情>`，彻底消除“只剩光秃秃 `42000` 无法排查”的问题；
  - 对齐 Rust Sidecar `InceptorConn` 默认库解析优先级与底座 `DriverManager` 一致（优先非默认 `default_schema`）。
- **官方外置插件 `data_migrator v1.4.2`（Rust Sidecar `v1.3.1`）精准失败归因与 Inceptor 分区剪枝 (`plugins/data_migrator/`)**：
  - 升级 `protocol.rs` / `pipeline.rs` / `service.py`：分片执行失败及 `prepare`/`merge` 失败时精确回传真实失败阶段 (`extract`/`write`/`transform`/`prepare`/`merge`) 与实际失败 SQL（目标写错回传 `COPY`/`INSERT`/`STREAM LOAD`，不再错挂来源 `SELECT`），并彻底移除 `done_errors` 兜底错挂无关 `done_sql_proofs[-1]` 与重复错误卡问题；
  - 完善 `_SIDECAR_NON_FALLBACK_PATTERNS` 与 `diagnostics.py`：明确识别 Inceptor `42000` / `SemanticException` / `ParseException` / `HiveAccessControlException`（Guardian 权限），杜绝真实业务/权限 SQL 报错被误判为握手不兼容触发无效降级；
  - 加固 `planner.py` 星环分区探测：当用户 `WHERE` 条件已限定单分区列（`=` / `IN` / `BETWEEN` / 日期范围且无顶层 `OR`）时精准剪枝至命中分区（如指定单日 `dw_snsh_dt = '2026-07-31'` 收敛为 1 片，不再向无关历史分区与 `__HIVE_DEFAULT_PARTITION__` 发起冗余并发查询）；校验每行分区键签名一致以防御范围分区名误解析，支持剥离外层引号与 Hive URL 编码解码，优化含默认分区的分组 `IN (...) OR (...)` 生成；
  - 修复 `reconciler.py` 跨库轧差在 `InceptorThriftClient`（无 `.cursor()`）下的兼容执行。

### Changed
- **全仓版本声明与回归测试同步 (`tests/test_core.py`, `plugins/data_migrator/tests/test_plugin.py`)**：
  - 同步升级主程序 `5.3.2 -> 5.3.3`、插件 `data_migrator 1.4.1 -> 1.4.2` 与 Rust Sidecar `1.3.0 -> 1.3.1`（严格保持 `WORKSPACE_FORMAT_VERSION = "2.7.0"` 与 `v5.1.2` 实景 Wiki 基线不变）；
  - 新增底座 `TStatus` 全字段提取测试、Rust Sidecar `check_tstatus` 与目标 SQL 归因测试及插件 Inceptor 分区剪枝/范围分区防御/失败 SQL 精准归因/无 cursor 轧差测试，全量 223 项主仓单测、34 项插件单测与 16 项 Rust 单测 100% 通过。

---

## [5.3.2] - 2026-12-16

> **修复指定默认 Schema 后其余 Schema 表数量显示为 0 的多模式采集缺陷**：彻底解除星环 Inceptor 全库刷新仅扫描单个默认模式的限制，新增自定义 JDBC 驱动在连接串指定 schema/catalog（如 `nullCatalogMeansCurrent=true` 或 `schemaPattern=null` 绑定当前模式）时的两阶段多模式自动补采与单模式刷新回退，统一跨方言大小写不敏感 Schema 归并并优化前端目录树空模式即时刷新体验。

### Fixed
- **星环 Inceptor 全模式采集与单模式刷新隔离 (`core/platform/metadata_hub.py`, `core/platform/driver_manager.py`)**：
  - 修复 `_probe_inceptor_catalog` 在全库刷新时仅扫描 `[eff_db]` 单个默认模式、导致 `SHOW DATABASES` 返回的其余全部 Schema 表数量均为 `0` 的缺陷；现置顶用户配置的默认 Schema 并全量扫描其余所有非忽略、非系统 Schema；
  - 逐库扫描自动跳过 `ignored_schemas`、空库跳过多余 `SHOW VIEWS` RPC、支持保留字库名反引号重试与无权限库优雅跳过（仅记录告警不阻断其余库），并实时上报扫描进度；
  - 修复 Inceptor 单模式刷新 (`target_schema`) 时仍调用 `SHOW DATABASES` 并将其余模式计数清零覆盖缓存的问题；优化 `DriverManager` 打开 Inceptor 连接时优先采用有效 `default_schema`，避免误用表单残留 `postgres` 或 `default`。
- **自定义 JDBC 多模式自动补采、单表跨 Catalog 探查与大小写去重 (`core/platform/metadata_hub.py`, `core/platform/storage/platform_repos.py`)**：
  - 增强 `_probe_jdbc_catalog`：识别 MySQL / GBase 8a / DM8 / DB2 / Inceptor JDBC 等驱动在连接串指定 schema/catalog 时 `getTables(None, None, "%", ...)` 仅返回单个当前模式的场景，自动执行 `schemaPattern="%"` 单次补采或逐模式/逐 Catalog 补采其余非忽略模式，并排除 `getCatalogs()` 中的系统目录；
  - 增强 JDBC 单模式刷新与 `_probe_jdbc_table` 的大小写自适应及 Catalog 回退查询；在 PG/DWS、MySQL、Inceptor、JDBC 与 `save_catalog_snapshot` 中统一按大小写不敏感归并 Schema 计数，杜绝大小写差异导致的 `0` 表幽灵条目。

### Changed
- **前端连接配置默认值联动与空 Schema 即时刷新 (`static/js/views/connections_view.js`, `static/js/ui/database_tree.js`)**：
  - 新建连接切换数据库类型时自动联动默认数据库名与「默认 Schema」标签/占位符，避免切换至 Inceptor/MySQL 时残留 `postgres`；
  - `DatabaseTree` 同步按大小写不敏感归并 Schema 节点，并在展开 `0` 表 Schema 时提供安静的内联 `↻ 刷新` 快捷操作。
- **全仓版本声明与回归测试同步 (`tests/test_platform.py`)**：
  - 同步升级 `5.3.1 -> 5.3.2` 至全仓版本声明与文档（严格保持 `WORKSPACE_FORMAT_VERSION = "2.7.0"` 与 `v5.1.2` 实景 Wiki 基线不变）；
  - 新增 Inceptor 多模式全扫/权限跳过/单模式隔离刷新与 JDBC Catalog/Schema 受限自动补采/前端树大小写去重测试，全量 222 项单元测试与 `--smoke-test` 100% 通过。

---

## [5.3.1] - 2026-12-16

> **全面解除数据源目录 3000 张表采集上限、超大 Schema 目录树渐进渲染与单 Schema 按需刷新**：根除 `MetadataHub` 在 PostgreSQL / 华为 DWS / openGauss / 金仓、MySQL / OceanBase / Doris / StarRocks / TiDB、星环 Inceptor 及自定义 JDBC 通道中硬编码的 `3000` 表截断上限，升级 `InceptorThriftClient` 支持真分页循环拉取，优化 `DatabaseTree` 万级库表的分批渐进渲染、防抖全量搜索与单 Schema 刷新，同步随单仓一并发布官方插件 `data_migrator v1.4.0`（数据对比映射复用、自由异构目标表智能配对、全阶段结构化失败诊断日志弹窗与 `.log`/`.md`/`.html`/`.json` 多格式导出）。

### Fixed
- **解除四大数据库家族元数据目录 `3000` 表截断上限 (`core/platform/metadata_hub.py`, `core/platform/inceptor_client.py`, `core/platform/storage/platform_repos.py`)**：
  - 移除 `_probe_pg_dws_catalog`（PG / DWS / openGauss / 金仓）、`_probe_mysql_catalog`（全库与单 Schema）、`_probe_inceptor_catalog`（`SHOW DATABASES` / `SHOW TABLES` / `SHOW VIEWS`）与 `_probe_jdbc_catalog`（达梦 DM8 / Oracle / DB2 等自定义 JDBC）中的 `LIMIT 3000` / `max_rows=3000` / `fetched < 3000` 截断上限，彻底解决大库靠后 Schema 或超 3000 表场景在左侧目录树漏表问题；
  - 为 JDBC `ResultSet` 设置 `setFetchSize(1000)` 加速万级表读取；升级 `InceptorThriftClient.execute_query()` 支持真分页多轮 `FetchResults` 拉取（`max_rows=0`/`None` 不截断）；优化 `save_catalog_snapshot` 过期表/列清理为批量 `executemany`。

### Changed
- **超大目录树流畅渐进渲染与单 Schema 刷新 (`static/js/ui/database_tree.js`, `static/css/workbench.css`)**：
  - Schema 节点计数与全选复选框始终覆盖 100% 实有表，搜索框全量内存秒搜并在库表总数 > 1000 时自动 120ms 防抖；展开超 300 张表的 Schema 时渐进渲染前 300 张并提供 `+500` / `全部` 轻量展开条；
  - Schema 节点悬停操作区新增单 Schema `↻` 刷新按钮，支持仅刷新指定 Schema 目录。
- **官方外置插件 `data_migrator v1.4.0` 单仓同步发版 (`plugins/data_migrator/`)**：
  - 新增「数据对比」映射正/反向导入与手动选表静默自动命中、目标表无截断实时检索（支持 > 500 表）、本地零延迟智能列配对与已有目标表非空/截断护栏；
  - 新增全阶段结构化失败诊断引擎 (`backend/diagnostics.py`)，捕获 SQLSTATE、底层 `pg_diag`、失败阶段、失败 SQL、分片明细、Rust Sidecar `stderr` 与完整执行时间线（严格脱敏密码与私有路径），并在第 4 步回执与历史回执页提供三标签 Apple Sheet 详细日志弹窗与 `.log`/`.md`/`.html`/`.json` 一键导出。
- **全仓版本声明与回归测试同步 (`tests/test_platform.py`, `plugins/data_migrator/tests/test_plugin.py`)**：
  - 同步升级 `5.3.0 -> 5.3.1` 至全仓版本声明与文档（严格保持 `WORKSPACE_FORMAT_VERSION = "2.7.0"` 与 `v5.1.2` 实景 Wiki 基线不变）；
  - 主仓全量 220 项单元测试与 `--smoke-test`、插件 `data_migrator` 32 项单元测试与 `ci_plugin_runner.py verify` 100% 通过。

---

## [5.3.0] - 2026-12-16

> **同大版本起点累计增量更新体系（`X.0.0 → X.Y.Z`）与 GitHub Actions 累计更新包自动化构建校验**：将增量更新兼容性由「同二级版本 (`X.Y.0+`)」正式升级为「**同大版本累计 (`X.0.0+`)**」，例如 `5.3.0` 起发出的增量更新包默认以 `5.0.0` 为起点覆盖整个 `5.x` 大版本，支持跨二级特性版本零重装平滑直升（并保留 `--min-base-version` / `DATAOG_UPDATE_MIN_BASE_VERSION` / `workflow_dispatch` 安全底线覆盖阀以应对底层二进制依赖演进）；同时全面升级团队分发（SVN / Git `_dataog_dist/`）的跨小版本匹配、新旧系列号去重与旧包自动替换逻辑，并 100% 向下兼容历史 `X.Y` 系列号签名包验签。

### Added
- **同大版本起点累计更新包契约与安全底线覆盖阀 (`update_bootstrap.py`, `build_update_pack.py`, `.github/workflows/ci.yml`)**：
  - 将 `format_series()` 升级为大版本系列号 `X`（如 `5.3.0 -> "5"`）、`compute_min_base_version()` 升级为同大版本起点 `X.0.0`（如 `5.3.0 -> "5.0.0"`），`check_version_compatibility()` 允许同大版本内跨二级版本直接升级（`patch.major == base.major` 且 `min_base_version <= base_version <= patch_version`），跨大版本与降级继续严格拦截；
  - `build_update_pack.py` 新增 `resolve_min_base_version()`，支持按「显式 `--min-base-version` → 环境变量 `DATAOG_UPDATE_MIN_BASE_VERSION` → 默认同大版本起点 `X.0.0`」解析最低兼容底座，构建期双重闭环验签校验起点底座 (`min_base_version`) 与目标底座 (`version`)，并在 `UPDATE_README.txt` 自动附带历史 `v5.0.0 ~ v5.2.0` 旧引导器一次性覆盖升级提示；
  - `.github/workflows/ci.yml` 升级为默认以同大版本起点 (`X.0.0 -> X.Y.Z`) 构建 `DataOG-Update-vX.Y.Z.zip`，支持 `workflow_dispatch` 可选输入 `min_base_version` 自定义底线，并在发版前强校验产出包覆盖 `[min_base_version, target_version]` 且严格拒绝跨大版本；
  - `_validate_manifest_dict()` 同时兼容新大版本系列号 `X` 与历史二级系列号 `X.Y` 清单验签，确保老签名包校验零破坏。

### Changed
- **团队分发 (`_dataog_dist/`) 与前端「版本与升级 / 团队分发」同大版本对齐 (`core/platform/update_hub.py`, `core/platform/vcs_sync/distribution.py`, `core/platform/vcs_sync/hub.py`, `static/js/views/updates_view.js`, `static/js/views/vcs_sync_view.js`)**：
  - `UpdateHub.get_bootstrap_summary()` 补充返回 `min_compatible_base`，`distribution.py` 升级扫描缓存键 (`v2:`) 并按大版本系列归一分组去重（仓库同时存在历史 `series="5.2"` 与新版 `series="5"` 更新包时仅推最高兼容版本），`VcsSyncHub` 推送新更新包开启「替换同大版本旧更新包」时精准替换同大版本旧包而不误删其他大版本；
  - 更新「系统配置 → 版本与升级」与「版本同步 → 团队分发」的系列徽章（`系列 5.x`）、适用范围（`v5.0.0+`）与规则说明文案。
- **全仓版本声明与回归测试同步 (`tests/test_incremental_updates.py`, `tests/test_vcs_distribution_and_winlock.py`, `tests/test_modular_architecture.py`)**：
  - 同步升级 `5.2.0 -> 5.3.0` 至全仓版本声明与文档（严格保持 `WORKSPACE_FORMAT_VERSION = "2.7.0"` 与 `v5.1.2` 实景 Wiki 基线不变）；
  - 全面升级增量更新与团队分发测试覆盖（新增真实子进程跨二级版本热加载验证、CI 同款 CLI 累计包构建校验及新旧系列号去重替换单测），全量 219 项单元测试与 `--smoke-test` 100% 通过。

---

## [5.2.0] - 2026-12-15

> **SVN / Git 团队软件更新与插件分发中枢、三态静默提醒闭环，以及 Windows `[WinError 5]` 拒绝访问文件锁根治**：新增基于仓库 `_dataog_dist/` 的双轨团队分发能力（支持应用内一键验签推送/替换/下架，亦兼容 TortoiseSVN 等手工提交至 `_dataog_dist/`），成员端同步后自动按同二级版本 (`X.Y.x`) 与插件 ABI/版本范围筛选兼容更新与插件，弹出 Apple HIG 三选项确认窗（**立即更新/安装 · 现在不安装 · 不再提示此版本/此插件**）并提供顶栏静默入口与一键重启生效；同时从根因彻底修复 Windows 下 SVN 同步替换工作区偶发 `[WinError 5] 拒绝访问。: '<private>/<private>' -> '<private>/<private>'` 的历史痛点，引入路径归一化、`TRUNCATE` 检查点、消除诊断探针未加锁直连、退避重试与**原子工作区文件名轮换 + 只读复制兜底**机制。

### Added
- **SVN / Git 团队软件与插件分发核心引擎 (`core/platform/vcs_sync/distribution.py`, `core/platform/vcs_sync/hub.py`, `core/platform/routes/vcs_sync.py`, `core/platform/schemas.py`, `core/platform/context.py`)**：
  - 约定仓库分发目录 `_dataog_dist/`（`updates/` 增量更新包 `.zip`/`.dgp`/`.dat`、`plugins/` 4.0 应用插件 `.dogapp`/`.zip`/`.dat` 与自动维护的 `catalog.json`），双轨支持「应用内上传推送」与「TortoiseSVN / Git 手工直接放包提交」；
  - 零信任安全验签与毫秒级缓存：永不盲信 `catalog.json`，全部候选包经 Ed25519 + SHA-256 真实字节流校验，按 `(rel_path, size, mtime_ns, pubkey_fp)` 缓存验签结果并在每次同步实时评估本机兼容性（增量更新严守同二级版本 `X.Y.x` 且高于当前生效版本，应用插件严守 ABI `4.0` 与 `[min_platform_version, max_platform_version]`），自动拦截未签名/篡改包并静默过滤跨版本不兼容包；
  - 新增 7 个平台接口：`/api/platform/vcs/distribution`、`POST /refresh`、`POST /inspect`、`POST /publish`（支持默认自动替换同系列/同插件旧版本包并冲突重试提交）、`POST /install`（支持单选与批量验签安装并记录 `source="vcs_dist"`）、`POST /preference`（Layer 2 私有库持久化 `dismiss_version` / `mute_plugin` / `dismiss_batch` / `restore` / `clear_all`）与 `DELETE /item`（严守 `_dataog_dist/` 目录边界防穿越）；
  - 调整 `PlatformContext` 初始化顺序使 `VcsSyncHub` 在启动同步前即挂接 `UpdateHub` 与 `PluginHub`，并将轻量 `distribution` 摘要纳入 `/api/platform/bootstrap` 与 `/api/platform/vcs/status`。
- **Apple HIG 成员端三态提醒弹窗、顶栏提示胶囊与「团队分发」管理面板 (`static/js/ui/vcs_dist_prompt.js`, `static/js/views/vcs_sync_view.js`, `static/js/main.js`, `static/js/views/settings_view.js`, `static/index.html`, `static/css/workbench.css`)**：
  - 成员同步发现兼容的新版本更新或插件时，自动弹出居中 Apple HIG 确认窗（无其他弹窗遮挡时），清晰提供三态选择：**「立即更新 / 立即安装 / 全部安装」**（含平静安装态、清晰完成回执与「立即重启生效 / 稍后重启」）、**「现在不安装」**（本次会话静默，更高版本到达立即重弹，且顶栏保留可随时点开的「团队更新 / 新版本可用 / 新插件」胶囊按钮）、**「不再提示此版本 / 不再提示此插件」**（持久化至本机私有库，更新或插件升级更高版本仍正常提醒，随时可恢复）；
  - **「系统配置 → 版本同步」** 顶栏升级为三段式切换（`同步与配置 | 团队分发 | 版本历史`），「团队分发」提供 3 格 KPI 瓷砖、一键「推送更新 / 插件」验签确认弹窗、「检查远端更新」、分类筛选、已忽略提醒展开/恢复列表及下架管理。

### Fixed
- **彻底根治 Windows 下 SVN 同步偶发 `[WinError 5] 拒绝访问。: '<private>/<private>' -> '<private>/<private>'` 缺陷 (`core/platform/storage_paths.py`, `core/platform/workspace_hub.py`, `core/platform/diagnostics_hub.py`, `core/platform/vcs_sync/backends.py`, `core/platform/vcs_sync/sharded_bundle.py`, `core/platform/plugin_hub.py`, `update_bootstrap.py`)**：
  - 新增 `same_filesystem_path`（`normcase(realpath)` + `samefile`）、`clear_readonly_attr` 与 `replace_file_with_retry`（清只读 + `gc.collect()` + 退避重试），修复 Windows 大小写/短路径差异导致活动工作区持久句柄漏关闭的问题，并在替换前改用 `PRAGMA wal_checkpoint(TRUNCATE)`；
  - 在 `WorkspaceManager.replace_workspace_from_bytes` 增加**原子文件名轮换 + 只读 `shutil.copyfile` 兜底**：当企业杀毒/EDR/DLP 持续锁定旧工作区文件或临时文件导致 `MoveFileExW` 报 `WinError 5` 时，自动切换至全新混淆文件名 `s_<hex>.dat` 并热切连接、登记旧文件延迟回收，彻底摆脱原地覆写锁阻塞；
  - 修复 `DiagnosticsHub.collect_environment_snapshot()` 绕过持锁持久连接直接 `sqlite3.connect` 工作区库的竞态；加固 `SvnBackend` 遇 Windows `E720005` / `E155004` 瞬时锁自动 `svn cleanup` 重试、`sharded_bundle.py` 只读文件覆写删除、`_rmtree_force` 退避重试以及 `plugin_hub.py`/`update_bootstrap.py` 原子替换重试；修复脱敏函数双层调用拼出 `<private>/<private>` 的显示问题。

### Changed
- **全仓版本声明与回归测试同步 (`tests/test_vcs_distribution_and_winlock.py`)**：
  - 同步升级 `5.1.2 -> 5.2.0` 至全仓版本声明与文档（严格保持 `WORKSPACE_FORMAT_VERSION = "2.7.0"` 与 `v5.1.2` 实景 Wiki 基线不变）；
  - 新增 `tests/test_vcs_distribution_and_winlock.py`（7 项专项测试覆盖 `[WinError 5]` 原子轮换/复制兜底、双层脱敏/只读分片/SVN 瞬时锁重试、SVN 与 Git 双轨分发全生命周期、路径穿越防护及 Node.js 三态弹窗与零 XSS 守卫），全量 218 项单元测试与 `--smoke-test` 100% 通过。

---

## [5.1.2] - 2026-12-15

> **全功能实景 Wiki 操作手册全面刷新与三款官方自研插件完整入驻 (`v5.1.2` 基线)**：依据 `v5.0.1–v5.1.1` 全量新增特性与单仓三款官方自研插件（**便利工具箱 `v1.2.0`**、**数据迁移 `v1.3.0`** 含 macOS Rust Sidecar、**渤海银行行内平台对接 `v1.0.4`**），严格按 `wiki-editorial` 干练务实同行标准全面重录并重构离线/内嵌双态实景操作手册——涵盖 **10 支高清配音与磨砂中文字幕串讲视频（总长约 22 分钟）** 与 **16 章 66 段静音循环步骤轨迹微视频（共 152 份媒体资产，零缺失零孤立）**；同时升级 `tools/wiki_studio/` 支持插件变更感知、强化 `FORBIDDEN_READER_TOKENS` 双向红线门禁与多音字词库，并修复 macOS `PingFang.ttc` 字幕字体索引偏移导致的简体缺字缺陷。

### Added
- **三款官方扩展插件完整实景 Wiki 演示与手册专章 (`tools/wiki_studio/film_videos_plugins.py`, `film_clips_part4.py`, `build_wiki_data.py`, `wiki/`)**：
  - **便利工具箱 (`toolkit v1.2.0`，`vid-plugin-toolkit` + `ch14-plugin-toolkit`)**：实景录屏演示 `dws_overdue_five_class_d` 批量日期复制（`+36 行` 完成回执）、真实持锁会话扫描与表锁清场守护、跨库/同库表结构同步至隔离 Schema 与不可篡改 SHA-256 审计回执账本；
  - **数据迁移 (`data_migrator v1.3.0`，`vid-plugin-data-migrator` + `ch15-plugin-data-migrator`)**：实景演示内置 Rust Sidecar (`data-migrator-worker 1.3.0`) 握手诊断与性能自检、PROD/UAT 环境分级写锁保护、`华为 DWS 生产库 (PROD 只读拉取) → 核心 MySQL (UAT 目标写入)` 实时流式迁移（1,500 行 / 235 ms）、跨库行数与 `DECIMAL` 金额轧差验收（零差异通过）、方案集轻定时、无密码 CLI 清单导出及 Apple Wallet 历史回执；
  - **渤海银行行内平台对接 (`cbhb v1.0.4`，`vid-plugin-cbhb` + `ch16-plugin-cbhb`)**：实景演示 Schema 融合落标成果与批量治理配置、词表硬约束 AI 批量推断与前后对比采纳、字段逻辑/业务主键校准与外键词表维护、历史 DDM 回导及 PG (29 列) / DWS (28 列) 双模板合规导出。
- **Wiki 前端插件专区与影院筛选升级 (`wiki/assets/js/wiki_app.js`, `wiki/assets/css/wiki.css`)**：
  - 全景导览页拆分呈现 **「六大核心应用」** 与 **「官方扩展插件」**（带插件版本徽章与专属矢量图标）；视频影院页新增 **`官方插件 (3)`** 分组筛选标签；全量界面文案按干练务实标准精修并维持 100% 零 `innerHTML` / 零内联脚本安全防线。
- **左上角菜单与系统配置支持人工指定 Wiki `.zip` 压缩包自动解压融合 (`core/platform/wiki_hub.py`, `core/platform/routes/wiki.py`, `static/js/ui/system_menu.js`, `static/js/views/updates_view.js`)**：
  - 新增平台底座中枢 `WikiHub` 与 `/api/platform/wiki/{status,install-path,upload}` 接口：支持通过本地 `.zip` 文件路径（自动去除 Windows 复制路径自带引号、零拷贝直读）或浏览器文件选择器上传导入 `DataOG-Wiki-Offline-v*.zip`；
  - 自动探测包内 `wiki/` 根结构（兼容 `wiki/index.html`、双层外包文件夹、扁平根目录，自动跳过 `__MACOSX`/`.DS_Store` 及顶层说明 txt），强制执行 Zip-Slip 目录穿越拦截、符号链接/加密包拒绝、文件数/解压总体积防炸弹守卫与纯静态扩展名白名单，并通过同目录暂存原子替换解压至程序目录 `<install_dir>/wiki/`（失败自动回滚保护既有手册，成功后零重启即刻生效）；
  - 左上角 `Data.O.G ▾` 系统菜单新增 **「指定 Wiki 压缩包…」**（未安装手册时点击「功能演示手册」亦自动引导打开该弹窗），**「系统配置 → 版本与升级」** 同步内嵌 Apple HIG **「离线功能演示手册 (Wiki)」** 卡片，支持路径输入解压、浏览 `.zip` 上传、实时状态同步与一键打开手册。

### Changed
- **六大核心应用实景 Wiki 全面对齐 `v5.0.1–v5.1.2` 最新交互 (`tools/wiki_studio/film_videos.py`, `film_clips_part1/2/3.py`, `bootstrap_sandbox.py`, `mock_llm_server.py`)**：
  - 刷新全景导览 (`vid-overview`) 与系统配置 (`vid-settings`)，纳入独立应用窗口、无黑框静默运行、单实例复用、左上角「退出 Data.O.G」与三款官方插件全景；
  - 全面重录「数据比对」(`vid-comparator` + `ch08-cross-compare` 5 步微视频)，实景展示 `v5.1.0` 跨 Tab 库对横幅条、历史未归属表对收件箱反查归组、混合相似度匹配、全左对齐 Diff 结构对照表、AI 血缘解析与只读全量核对回执；
  - 全面重录「数据探查」(`vid-explorer` + `ch10-sql-editor` 5 步微视频)，新增 `ch10_step04_paste_rows` 实景演示 `v5.1.1` Excel/CSV 多行粘贴新增、`调整粘贴` 列映射预览弹窗与单批次精准撤销。
- **Wiki 录制产线工程加固 (`tools/wiki_studio/chapter_map.json`, `cli.py`, `pronunciation.py`, `pronunciation_lexicon.json`, `verify_wiki_e2e.py`, `README.md`)**：
  - `chapter_map.json` 升级至 `schema_version 2.1`（10 支串讲 + 16 章），新增 `plugins/{toolkit,data_migrator,cbhb}/**` 变更感知规则；`cli.py` 将 `wiki-editorial` 双向红线禁用词纳入 `FORBIDDEN_READER_TOKENS` 长期守卫；`pronunciation.py` AST 扫描扩展覆盖 `film_videos_plugins.py` 并补充 `轧差`/`粘贴行`/`总行数`/`命令行`/`重入` 词典规则（53 段解说、49 处自动纠偏、0 处未覆盖风险）；
  - 修复 `media_engine.py` 在 macOS `PingFang.ttc` 下误取 `PingFang TC` 索引导致「杀 / 杂 / 迟」等简体字在字幕中缺字的缺陷，改为按字族显式探测 `PingFang SC`，并为 `compose_final_video` 增加 `poster_scene_idx` 锁定代表封面帧；
  - 同步升级 `5.1.1 -> 5.1.2` 至全仓版本声明与文档（保持 `WORKSPACE_FORMAT_VERSION = "2.7.0"` 不变）；`tests/test_wiki_manual_and_system_menu.py` 同步校验 10 支串讲、16 章 66 段微视频、152 份媒体资产、插件变更感知规则及 Wiki `.zip` 多布局解压与安全防线，离线 `file://` 与内嵌 `/wiki/` 双模式真实浏览器 E2E、211 项单元测试与 `--smoke-test` 100% 通过。

---

## [5.1.1] - 2026-12-14

> **「数据探查」在线编辑支持从 Excel / CSV 直接多行粘贴新增**：在可编辑结果网格中直接按 `⌘V` / `Ctrl+V`（含刚点击 `+ 新增行` 聚焦空白行单元格时）或点击工具栏 **`粘贴行`**，即可自动解析 Excel/WPS/Google Sheets（Tab TSV、HTML 表格回退）与逗号/分号 CSV 多行数据并按原始顺序批量追加为待提交 `INSERT` 草稿行；智能识别英文列名与**中文字段注释表头**、自动跳过自增主键列、精确区分 `NULL` / `\N` / `DEFAULT` / 空串，并在底部悬浮条提供 **`调整粘贴`** 可视化列映射预览与单批次精准撤销（不影响其他手工编辑草稿），同时将单次在线编辑批量上限从 `500` 条提升至 `2000` 条。

### Added
- **RFC 4180 剪贴板表格解析与智能列映射引擎 (`static/js/views/explorer/clipboard_table_parser.js`, `modules/data_explorer/data_editor_sql.py`)**：
  - 完整状态机解析 UTF-8 BOM、双引号转义 (`""`)、字段内嵌换行、无引号中段双引号（如 `15" Monitor`）、Excel TSV、逗号/分号 CSV、单列多行与惰性 `DOMParser` HTML `<table>` 回退，自动剔除尾随与中间全空白行；
  - 后端 `build_column_edit_metadata()` 补齐透传字段中文注释 `column_comment`，前端自动检测首行表头并按物理列名、别名及唯一中文字段注释智能映射目标列（支持乱序与部分列写入）；无表头粘贴且列数匹配非自增可写列时自动跳过自增主键列，聚焦非首列但粘贴整表全列时自动回退从第 1 列对齐；
  - 精确区分空单元格（可切换 `NULL/DEFAULT` 与空串 `""`）、`NULL` / `\N`（显式 SQL `NULL`）与 `DEFAULT`，并通过严格的上下文拦截守卫确保绝不误拦 SQL 编辑器、筛选框、搜索框、弹窗内输入以及单元格内的普通单值/多行备注粘贴。
- **零摩擦直接 `⌘V` 粘贴新增与 Apple HIG 列映射预览弹窗 (`static/js/views/explorer/data_editor_grid.js`, `static/js/views/explorer/paste_rows_modal.js`, `static/js/views/sql_console_view.js`, `static/js/core/dom.js`, `static/css/workbench.css`)**：
  - 在可编辑数据网格直接按 `⌘V` / `Ctrl+V` 即刻在顶部批量插入翠绿 `INSERT` 草稿行（含柔和绿色闪烁提示、自动滚动至顶部，并无缝替换刚点 `+ 新增行` 产生的未改动空白行）；为新增行引入单调递增 `orderSeq`，保证多行粘贴批次在界面展示与数据库实际 `INSERT` 执行时均严格保持与 Excel/CSV 一致的从上到下顺序；
  - 新增工具栏 **`粘贴行`** 与粘贴后悬浮条 **`调整粘贴`** 入口，打开 Apple HIG `<dialog>` 弹窗支持实时切换分隔符、`首行作表头`、`空值作 NULL/DEFAULT`、`识别 NULL/\N`、`跳过自增列`、逐列下拉改绑目标字段、前 8 行写效果实时预览、重复列/超限预警及 **`撤销本次 N 行`** 单批次精准撤销。

### Changed
- **单次在线编辑批量上限提升与全栈测试同步 (`modules/data_explorer/schemas.py`, `tests/test_data_editor.py`)**：
  - 将在线编辑预览与提交单批操作上限从 `500` 条提升至 `2000` 条（前后端 `MAX_EDITOR_OPERATIONS = 2000` 对齐），支撑一次粘贴数百至两千行常见业务明细；
  - 同步升级 `5.1.0 -> 5.1.1` 至全仓版本声明与文档（保持 `WORKSPACE_FORMAT_VERSION = "2.7.0"` 与 `v5.0.0` Wiki 基线不变）；`tests/test_data_editor.py` 新增 `test_clipboard_multi_row_paste_insert_end_to_end` 覆盖解析、中文注释表头、自增列跳过、粘贴拦截边界、顺序保真、520 行端到端预览/提交/回滚及弹窗交互测试（210 项测试全绿）。

---

## [5.1.0] - 2026-12-11

> **「数据比对」全链路交互重构与重大体验升级**：针对 `v5.0.0` 重构后映射对维护蹩脚、老版本历史映射对被误扫入默认链路、模板缺少库环境层级、智能匹配仅做硬前缀一致及「映射与结构」可读性差五大核心痛点进行彻底重设计——主区顶部跨 Tab 常驻醒目 **「库对横幅条」**，拆分独立的 **「历史未归属映射对收件箱」**（支持元数据缓存自动反查归属与批量转移），升级 **四级库环境 Excel 映射模板**（附可用数据源下拉校验与多库对导入自动归组/建链），新增 **表级 + 字段级混合相似度智能匹配引擎**（100% 默认勾选、70%–99% 高相似、50%–69% 支持 Top-3 候选换选、<50% 过滤），并将「映射与结构」全面重写为 **全左对齐一体化专业 Diff 结构对照表**。

### Added
- **跨 Tab 常驻「库对横幅条」与专注表对侧栏 (`static/js/apps/comparator/view.js`, `style.css`)**：
  - 在工作区顶部跨全部 4 个 Tab 常驻醒目库对横幅条（`[来源库 · DB类型] ──▶ [目标库 · DB类型]`），点击直接展开库对切换浮层，配套 `+ 新建库对`、`编辑库对`、`历史未归属表对` 角标入口与 `模板与导入` 快捷按钮；
  - 左侧栏回归专注的「当前库对表清单」，按 `来源Schema → 目标Schema` 分组展示、内置实时搜索与 **批量转移/批量删除** 模式（`POST /pairs/batch-move`、`POST /pairs/batch-delete`）。
- **历史未归属映射对收件箱与元数据缓存反查归组 (`modules/cross_comparator/storage_mixin.py`, `router.py`, `static/js/apps/comparator/pair_modals.js`)**：
  - 彻底停止将无 `link_id` 的旧版本历史表对强行塞入 `link_default`，并对 `v5.0.0–v5.0.2` 曾误扫入 `link_default` 且双端连接均为空的历史行执行一次性幂等回收至未归属收件箱；
  - 新增 `GET /pairs/unassigned` 与 `POST /pairs/auto-assign`：零网络扫描本地连接元数据缓存反查推断每对历史表的真实「源库 → 目标库」归属，支持一键按推断自动归组（自动匹配或新建链路）及勾选手动归入；删除链路时亦安全将孤儿表对移入收件箱而非污染其他库对。
- **新版四级库环境 Excel 映射模板与多库对导入自动归组 (`modules/cross_comparator/io_and_report_mixin.py`, `router.py`, `lineage_pane.js`, `pair_modals.js`)**：
  - 模板严格按四级层级排布：`来源库环境 → 来源Schema → 来源表名 → 来源字段名 | 目标库环境 → 目标Schema → 目标表名 → 目标字段名`（后接对齐键、加工逻辑、过滤条件、数据项编号等选填列），下载自动附带「可用数据源」清单 Sheet 并为库环境列注入 Excel 下拉校验；新增 `export_link_all=true` 支持一键导出当前库对全量映射；
  - 单份 Excel 支持混写多组库对，预览接口（`POST /pairings/preview`）自动按库对分组并检测未匹配库环境名，支持界面下拉映射到本地连接（`env_map_json`）后自动归入或新建对应链路（`reserved_keys` 防多链路同名目标表键碰撞），同时 100% 向下兼容无库环境列的旧模板。
- **表级 + 字段级统一混合相似度智能匹配引擎 (`modules/cross_comparator/similarity.py`, `storage_mixin.py`, `pair_modals.js`)**：
  - 综合原名、多层级常见前后缀剥离（`ods_/dwd_/t_/tb_`、`_df/_di/_his` 等）、数仓金融缩写词元加权 Dice、编辑距离及字段中文注释相似度计算精确 `0%–100%` 评分；
  - **严格仅 100% 完全一致默认勾选**；**70%–99% 高相似**默认不勾选但提供「一键勾选全部高相似」；**50%–69% 待确认**附带 Top-3 相似候选下拉随时换选；**<50% 直接过滤忽略**并汇报忽略数量，支持界面滑块动态微调阈值。
- **全新「映射与结构」全左对齐一体化 Diff 对照表 (`static/js/apps/comparator/mapping_pane.js`, `style.css`)**：
  - 彻底废除原右对齐与居中徽标堆砌布局，改为专业数据库 Diff 风格的双层 Sticky 分组表（`键 · 源字段 / 源类型 / 源注释 | 结构诊断 | 目标字段 / 目标类型 / 目标注释 · 操作`），全部左对齐、等宽类型上下齐平、仅对真实差异单元格做截断红/精度橙/转换蓝精细着色；
  - 未映射字段以半边行直接融入主表，空侧点击 `+ 选择对应字段 ▾` 即弹出按实时相似度排序的行内搜索配对浮层，一点即连线；「数据标准」与「加工逻辑」作为右上角可选扩展列开关按需以规整独立列展开。

### Fixed
- **修复 `link_default` 窃取新建链路连接与 `update_link` 同库模式锁死缺陷 (`modules/cross_comparator/storage_mixin.py`, `service.py`)**：
  - 修复新建链路激活写入全局连接后，空白 `link_default` 误继承新连接导致多条链路重复绑定的问题；
  - 修复 `update_link` 在修改 `source_connection_id`/`target_connection_id` 为不同连接时仍受旧 `same_db` 模式锁死覆盖目标连接的缺陷，并确保 `get_overview_state` 与 `compare_pair_lightweight` 严格对齐当前激活库对连接。

### Changed
- **版本号与全栈测试同步 (`v5.1.0`)**：
  - 同步升级 `5.0.2 -> 5.1.0` 至全仓版本声明与文档（保持 `WORKSPACE_FORMAT_VERSION = "2.7.0"` 与 `v5.0.0` Wiki 基线不变）；
  - `tests/test_comparator_v5.py` 新增历史收件箱回收与反查归组、表/字段混合相似度阈值与 Top-K、四级 Excel 模板与多库对映射导入及 Node.js 新前端组件端到端测试（209 项测试全绿）。

---

## [5.0.2] - 2026-12-10

> **纯中文全屏壁纸欢迎页安装包、作者联系卡片与 Windows 零黑框静默后台运行**：彻底修复 `v5.0.1` 安装包在 Windows CI 下因 `.NET System.Drawing.Graphics.DrawImage` 参数重载不匹配导致全屏壁纸缺失、因默认 `DisableWelcomePage=yes` 未显示欢迎页以及因缺少 `ChineseSimplified.isl` 退回英文界面的三大问题；内置官方简体中文语言表并自动按 `Default.isl` 过滤兼容键，实现 **100% 纯中文界面 + 全屏原版桌面壁纸幕布 + 欢迎页（含温暖欢迎词、浏览器建议与最低版本、作者联系方式）+ 低音量《晨景》背景音乐**；将 Windows `DataOG.exe` 切换为原生 `--noconsole` (`SUBSYSTEM:WINDOWS`) 彻底消除后台黑框，配套单实例端口复用、老底座自动隐藏控制台兜底、无控制台致命异常 `MessageBoxW` 兜底及左上角菜单 **「退出 Data.O.G」** 安全优雅退服闭环。

### Fixed
- **Windows 安装包全屏默认壁纸渲染与位置修复 (`build_exe.py`, `installer/DataOG.iss`)**：
  - 修复 `build_exe.py` 中 Windows PowerShell `.NET System.Drawing` 调用 `$g.DrawImage($src, $dstRect, $srcRect, ...)` 时因 `$dstRect` 使用 `Rectangle` 与 `$srcRect` (`RectangleF`) 重载不匹配导致 BMP 生成静默失败的缺陷，改为匹配的 `System.Drawing.RectangleF` 重载并输出 stderr 诊断；对 `setup_wallpaper.bmp` 生成失败实施强制中断（Fail-Fast），确保安装包必含高清全屏壁纸；
  - `installer/DataOG.iss` 补齐 `BackdropForm.Position := poDesigned`、`BgImage.AutoSize := False`、`SWP_SHOWWINDOW` 与向导首次居中定位，确保打开安装包即以 `cover` 比例将默认桌面壁纸完整平铺当前屏幕。
- **100% 纯中文安装包界面与欢迎页启用 (`installer/ChineseSimplified.isl`, `installer/DataOG.iss`, `build_exe.py`)**：
  - 显式开启 `DisableWelcomePage=no`、`ShowLanguageDialog=no` 与 `WizardSizePercent=120,130`，彻底解决 Inno Setup 6 默认隐藏欢迎页导致看不见欢迎提示与背景内容的问题；
  - 仓库内置 UTF-8 BOM + CRLF 官方简体中文语言表 `installer/ChineseSimplified.isl`，并在 `build_exe.py` 新增 `prepare_installer_language_file()` 读取安装机 `ISCC.exe` 同级 `Default.isl` 动态过滤 `[Messages]` 键（零版本漂移报错）；移除 `[Languages]` 英文回退并将快捷方式/标题/按钮全面中文化，实现安装包 100% 纯中文一致体验。

### Added
- **安装包欢迎页欢迎词与作者联系信息卡片 (`installer/DataOG.iss`)**：
  - 重构欢迎页 `InitWelcomeCards()` 布局：顶部呈现 Data.O.G 温暖中文欢迎词与三层安全架构简介，下方以清晰分隔线依次展示 **「浏览器环境提示」**（含建议文案与最低运行版本 `Chrome 111+ / FireFox 121+（兼容 Edge 111+）`）及 **「关于 Data.O.G 与作者联系」**（与工作台「关于 Data.O.G」完全一致：作者 `artxom（莫政辉）`、电话 `131-6111-4561`、邮箱 `artxom@outlook.com`、主页 `github.com/artxom/DataOG`）。
- **Windows 无控制台后台静默运行、单实例复用与「退出 Data.O.G」闭环 (`build_exe.py`, `app.py`, `core/app_kernel.py`, `core/platform/desktop_runtime.py`, `core/platform/routes/auth_and_system.py`, `static/js/ui/system_menu.js`, `static/js/ui/restart_manager.js`, `.github/workflows/ci.yml`)**：
  - `build_exe.py` 将 PyInstaller 打包参数由 `--console` 切换为 `--noconsole` (`SUBSYSTEM:WINDOWS`)，彻底告别 Windows 10 CMD 与 Windows 11 Windows Terminal 后台黑框（前端应用打开后无任何残留黑框）；
  - `app.py` 增强 `ensure_utf8_console_streams()` 自动将 `None` 标准流安全绑定至 `os.devnull`（UTF-8），遇致命启动异常自动弹出 Win32 原生错误对话框 (`MessageBoxW`)；重启子进程附带 `CREATE_NO_WINDOW`；
  - 面向经由增量更新包升级的旧 `--console` 底座客户端，新增 `should_auto_hide_windows_console()` / `hide_own_windows_console()` 与 `frontend_ready_event` 联动：前端首次连通后自动隐藏独立控制台窗口（按 `GetConsoleProcessList <= 1` 守卫，绝不误藏开发者终端，亦提供 `--show-console` 调试开关）；
  - 新增本地无代理直连单实例探测 `probe_existing_workbench_instance()`：用户关闭前端窗口后再次双击桌面图标，直接复用已在后台静默运行的同版本服务并立即拉起工作台窗口，杜绝重复僵尸进程；
  - 新增 `POST /api/platform/system/shutdown` 与左上角 `Data.O.G ▾` 系统菜单 **「退出 Data.O.G」**，支持 Apple HIG `<dialog>` 确认后优雅停服并展示「Data.O.G 已安全退出」回执；
  - `core/app_kernel.py` 新增 `--smoke-test-out <path>` 文件输出参数，`.github/workflows/ci.yml` 适配 `--noconsole` 冻结态冒烟检验（`Start-Process -Wait -PassThru`）。

### Changed
- **版本号与回归测试同步 (`v5.0.2`)**：
  - 同步升级 `5.0.1 -> 5.0.2` 至 `app.py`、`core/app_kernel.py`、`core/platform/context.py`、`core/platform/plugin_sdk_exporter.py`、`static/index.html`、`static/js/ui/system_menu.js`、`static/js/views/updates_view.js`、`build_exe.py`、`installer/DataOG.iss`、`CHANGELOG.md`、`README.md` 与 `AGENTS.md`（维持 `WORKSPACE_FORMAT_VERSION = "2.7.0"` 与 `wiki/` 基线不变）；
  - `tests/test_desktop_runtime_and_restart.py` 与 `tests/test_plugin_platform.py` 扩展纯中文安装包、`ChineseSimplified.isl` 动态过滤、`--noconsole`、`RectangleF`、`/api/platform/system/shutdown` 与前端「退出 Data.O.G」完整闭环测试，全量 **205 项**自动化单元测试与 `--smoke-test` 100% 通过。

---

## [5.0.1] - 2026-12-10

> **独立应用窗口与火狐品牌化修复、全场景浏览器版本提示、原版无损高清壁纸还原与沉浸式 Windows 安装包升级**：彻底修复打开工作台时调用 Firefox 显示为普通浏览器窗口与火狐图标的问题，优先调用达标现代 Chromium (`--app=`) 原生独立应用窗口（自动避开过旧内核），并同步重构 Firefox 独立任务栏分组、全版本无框外壳与子进程 Data.O.G 图标/标题注入；在安装包欢迎页、控制台启动横幅、登录门禁与工作台打开态统一展示浏览器升级建议与建议最低版本号 (`Chrome 111+ / FireFox 121+`)；无损还原 3000×1965 原版默认桌面壁纸；将 Windows 免权限安装包升级为启动后全屏等比平铺默认桌面壁纸并低音量循环播放公版 CC0《晨景 (Morning Mood)》背景音乐（附随时静音按钮及本地自定义音频覆盖支持）。

### Fixed
- **独立应用窗口与 Firefox Data.O.G 图标/品牌化修复 (`core/platform/desktop_runtime.py`, `static/manifest.webmanifest`, `static/index.html`, `core/app_kernel.py`)**：
  - 新增零进程拉起主版本探测器 `detect_browser_major_version()`（Windows 读取 PE `VS_FIXEDFILEINFO`，macOS 读取 `Info.plist`），启动优先级调整为 **「达标现代 Chromium (`--app=`，Chrome 优先于 Edge，原生独立应用窗口与 Data.O.G 任务栏/标题栏图标) → 达标 Mozilla Firefox 独立工作台窗口 → 兜底旧版/系统默认浏览器」**（支持 `DATAOG_BROWSER` 覆盖），既保证有现代 Chrome/Edge 时以真正独立应用形态打开，亦在企业机仅有旧版 Edge 而装有新版 Firefox 时自动避开旧内核；
  - 深度加固 Firefox 独立模式：`user.js` 写入 `taskbar.grouping.useprofile = true`（强制与日常火狐拆分任务栏分组）、`browser.startup.blankWindow = false`、`sidebar.revamp = false` 与 `sidebar.verticalTabs = false`，`userChrome.css` 全覆盖折叠 `#navigator-toolbox`/`#titlebar`/`#TabsToolbar`/`#nav-bar`/`#PersonalToolbar`/`#sidebar-main`；升级 Windows 图标注入器，通过启动前窗口快照与 `QueryFullProcessImageNameW` 进程基名追踪彻底修复 Firefox 启动器子进程 PID 漂移，持续补发 `WM_SETICON`（7 尺寸 `dataog.ico`）并通过 `SetWindowTextW` 剥离「— Mozilla Firefox」标题后缀；
  - 新增 `static/manifest.webmanifest`（声明 `display: "standalone"` 与 Data.O.G 图标）并在 `app_kernel.py` 注册 `application/manifest+json` 与 `--smoke-test` 校验。
- **原版默认桌面壁纸无损还原 (`static/assets/default_wallpaper.jpg`)**：
  - 将此前误以 1024×679（136 KB）缩放压缩入库的默认桌面壁纸替换为原版无损高清图像（**3000×1965 px，5.93 MB**），彻底消除高分屏下的壁纸发糊；增量升级包 (`DataOG-Update-v5.0.1.zip`) 同步携带原版壁纸（体积 ~7.5 MB < 10 MB），老版本增量升级用户亦可直接生效。

### Added
- **安装与打开全场景浏览器推荐及建议最低版本号提示 (`static/js/ui/browser_compat.js`, `static/js/ui/auth_gate.js`, `static/js/main.js`, `static/css/workbench.css`, `core/app_kernel.py`, `installer/DataOG.iss`)**：
  - 依据前端关键现代特性基线（`color-mix()` 与 `:has()`）精准界定建议最低运行版本为 **`Chrome 111+ / FireFox 121+（兼容 Edge 111+）`**；
  - 在 Windows 安装包欢迎页、后台控制台启动横幅、登录授权卡片底部与工作台启动轻提示（非阻塞胶囊，检测到低于最低版本或缺失关键 CSS 特性时自动升级为告警提示）统一呈现提示词：「建议下载最新的 Chrome 或 FireFox 浏览器，使用旧版浏览器可能导致部分功能异常或 UI 界面错乱」及建议最低版本号。
- **沉浸式 Windows 免权限安装包全屏壁纸与低音量背景音乐 (`installer/DataOG.iss`, `installer/assets/morning_mood_cc0.mp3`, `installer/assets/LICENSE_AUDIO.txt`, `build_exe.py`, `.gitignore`)**：
  - 升级 Inno Setup 6 安装脚本（保持 UTF-8 BOM 与 `PrivilegesRequired=lowest` 零 UAC 弹窗）：打开安装包后自动探测当前显示器边界，创建无边框工具幕布窗体（不占用任务栏/Alt-Tab）并将原版默认桌面壁纸按 `background-size: cover` 等比居中铺满当前屏幕，向导主体居中悬浮并随点击/最小化恢复自动保持置顶；
  - 通过 `winmm.dll` `mciSendStringW` 以低音量（`volume = 220/1000` + `-20 LUFS` 轻柔母带）循环播放公版 CC0 交响版格里格《培尔·金特第一组曲 Op.46：I. 晨景 (Morning Mood)》（`installer/assets/morning_mood_cc0.mp3`），在向导左下角提供一键「静音背景音乐 / 播放背景音乐」按钮，静默安装 (`/SILENT`) 自动跳过视觉幕布与音频；支持本地放置 `.gitignore` 隔离的 `installer/assets/setup_bgm_custom.mp3` 或设置 `DATAOG_INSTALLER_BGM` 环境变量自定义覆盖背景音乐；
  - `build_exe.py` 新增零额外依赖跨平台 BMP 转换器（Windows `.NET System.Drawing` / Pillow / macOS `sips`），打包时自动生成 1920×1258 全屏壁纸、328×628 品牌侧栏与 110×110 Logo BMP 并传递至 `ISCC.exe`（构建结束自动清理临时文件）。

### Changed
- **版本号与回归测试同步 (`v5.0.1`)**：
  - 同步升级 `5.0.0 -> 5.0.1` 至 `app.py`、`core/app_kernel.py`、`core/platform/context.py`、`core/platform/plugin_sdk_exporter.py`、`static/index.html`、`static/js/ui/system_menu.js`、`static/js/views/updates_view.js`、`build_exe.py`、`installer/DataOG.iss`、`CHANGELOG.md`、`README.md` 与 `AGENTS.md`（维持 `WORKSPACE_FORMAT_VERSION = "2.7.0"` 与 `wiki/` 基线不变）；
  - `tests/test_desktop_runtime_and_restart.py` 扩展版本感知启动、Firefox 独立品牌化、Node.js `browser_compat.js`、3000×1965 原版壁纸、Web Manifest 与安装包媒体脚本校验，全量 **205 项**自动化单元测试与 `--smoke-test` 100% 通过。

---

## [5.0.0] - 2026-12-09

> **里程碑大版本：全新独立「数据比对」桌面应用、异构全量数据一致性核对引擎与两阶段血缘解析**：将原「数据标准 → 3. 跨环境比对」彻底拆离并按 Apple HIG 极简行动线重构为独立 Dock 应用 **「数据比对」(`comparator`)**；解除“必须先绑数据标准”的前置限制，引入**跨库/同库比对链路 (`cmp_links`)** 与 **N:1 多源字段映射**；自研 **100% 硬件只读自适应双引擎全量数据一致性核对系统**（支持统一/分库 `WHERE` 与 `${param}` 参数防注入替换、空串↔NULL 等异构差异白名单、零排序错位临时 SQLite 流式比对与超大表主键分桶下钻、SVG 环形总进度与 Apple Pay 清晰回执单及 5-Sheet Excel/离线 HTML 导出）；推出 **两阶段血缘解析工作台**（阶段一升级版 Excel 映射预览导入 + 阶段二存储过程 AI 血缘穿透与可控多轮追问缺失上游脚本，并预留阶段三多 Schema AI Goal 扩展契约）；「数据标准」收敛为聚焦的 **3 步治理闭环**，同步重录实景 Wiki 手册对应章节。

### Added
- **全新独立 macOS Dock 应用「数据比对」(`static/js/apps/comparator/`, `static/js/apps/index.js`)**：
  - 独立注册于底部 Dock 栏紧邻「数据标准」（`id: "comparator"`, `order: 35`, 接管 `legacyRoutes: { cross_comparator: {} }`），全前端零 Node 构建、零 `innerHTML`、零阻塞弹窗；
  - 严格遵循 Apple HIG 极简行动线：左侧可拖拽调宽边栏（复用 `SidebarResizer`）统一管理 **「比对链路 (`cmp_links`) × 表对清单」**，顶栏居中 4 分段聚焦切换 **`映射与结构` · `血缘解析` · `数据核对` · `历史回执`**；
  - **映射与结构 (`mapping_pane.js`)**：直连呈现 `来源字段 | 结构兼容与映射诊断 | 目标字段`，无需强制绑定数据标准即可精准展示位长不足（如 `120→64`）、小数精度缩窄（`4→2`）与跨类型转换诊断，支持行首一键设定对齐主键、`N:1` 多源来源表徽章、可折叠未配对抽屉 + 智能自动配对，以及按需开启「显示数标」联动原数据标准与「推送待贯标 → 数据标准」。
- **跨库/同库比对链路与免数标双层拓扑 (`core/platform/storage/schema.py`, `modules/cross_comparator/storage_mixin.py`, `workspace_hub.py`, `vcs_sync/sharded_bundle.py`)**：
  - 在 `WORKSPACE_BUSINESS_TABLES` 新增 `cmp_links` 并幂等扩展 `cross_table_bindings` / `cross_column_bindings`（新增 `link_id`、`key_columns_json`、`filter_sql`、`source_schema_override`/`source_table_override`、`transform_expr`、`lineage_source`、`is_key`、`ignore_in_data_diff`、`col_whitelist_json`、`confidence`、`evidence_ref`），**严格维持 `WORKSPACE_FORMAT_VERSION = "2.7.0"` 不变**，旧工作区跨环境映射自动无损迁移至默认链路并完整纳入 `.dataog.db` 导出/合并与 Git/SVN 分片同步；
  - 在 Layer 2 私有库注册 `cmp_reconcile_runs`、`cmp_reconcile_items`、`cmp_lineage_sessions`，核对回执与代码解析会话严禁污染团队共享工作区体积。
- **异构全量数据一致性核对引擎与差异白名单 (`core/platform/query_engine.py`, `modules/cross_comparator/reconcile_engine.py`, `whitelist.py`, `reconcile_export.py`)**：
  - `QueryEngine` 新增 `execute_readonly_aggregate()` 与 `iter_readonly_batches()`，全链路强制经过 `validate_readonly_sql` 双模态词法白名单 + 硬件级 `readonly_session` + 退出无条件 `rollback()` + 协作取消信号与 `fetchmany(2000)` 恒定内存流式拉取；
  - **自适应双引擎**：阶段一并发下推聚合快检（行数、非空数、数值 `SUM/MIN/MAX`、文本/日期极值）；阶段二对中小表（≤ `500,000` 行）走**临时 SQLite 零排序错位流式比对**（免疫异构库 `ORDER BY` 排序规则与 `NULLS FIRST/LAST` 差异，同时支持有主键与无主键全列多重集比对），对超大表走**跨方言确定性主键区间分桶下钻**（仅对差异桶拉取流式比对）；
  - **分层差异白名单与统一过滤条件**：内置 5 套异构预设（通用异构、`Oracle → DWS`、`星环 → DWS`、`MySQL → DWS`、严格精确），覆盖空串↔NULL、去首尾空格、数值尾零与浮点容差、日期时间对齐、布尔等价、忽略大小写、自定义 NULL 占位符（如 `\N`）、自定义值映射表及忽略审计列，透明统计每类豁免次数；支持统一 `WHERE` 自动跨端列名翻译 + `${param}` 防注入替换及展开式 `A/B 独立 WHERE`；
  - **执行态与回执交付**：SSE 实时推送驱动居中 SVG 环形总进度与胶囊队列；完成收敛为 Apple Pay 风格清晰回执单（KPI 瓷砖、白名单豁免明细、逐表差异明细/列级指纹/SQL 存证弹窗、SHA-256 摘要、仅重试异常项），支持一键导出 **5-Sheet 审计 Excel** 与 **零外链离线 HTML 回执单**，全部历史批次收纳至 Apple Wallet 风格「历史回执」。
- **两阶段血缘解析工作台 (`modules/cross_comparator/lineage_service.py`, `static/js/apps/comparator/lineage_pane.js`)**：
  - **阶段一（Excel 映射导入）**：升级版模板支持跨库 1:1、同库 N:1 多源汇聚、主键标记、加工规则与过滤条件（不再强求数据标准列），新增 `/pairings/preview` 干跑预览与确认入库；
  - **阶段二（存储过程 AI 血缘解析与可控多轮追问）**：支持上传/粘贴 PL/pgSQL、Oracle PL/SQL、Hive/Inceptor 等脚本，先静态预解析表读写与临时表，再由大模型穿透中间临时表折算端到端字段血缘，对缺失上游加工代码的表渲染结构化追问卡片（支持逐表「补充存储过程」继续追溯、「以此为终点」快速收敛、自然语言纠偏、活库元数据实测核验与一键写入链路）；预留阶段三 `lineage_source="goal_ai"` 扩展契约。

### Changed
- **「数据标准」(`standard`) 聚焦为三步治理闭环 (`static/js/views/standard_view.js`, `static/js/views/standard_dict_view.js`, `static/js/apps/index.js`)**：
  - 移除原「3. 跨环境比对」页签，清爽保留 **`1. 标准字典` · `2. 落标绑定与贯标` · `3. 贯标后代码调整`**（摘要更新为 `字典 · 落标 · 调码`）；历史深链 `openApp("standard", { mode: "comparator" })` 自动无缝跳转至独立「数据比对」应用。
- **实景 Wiki 手册与版本回归同步 (`wiki/`, `tools/wiki_studio/`, `tests/test_comparator_v5.py`)**：
  - 定向重录并视觉验收 `ch00-overview`、`ch06-std-migrate`、`ch08-cross-compare`（全实景演示独立「数据比对」、存储过程 AI 血缘追问与星环 vs DWS 真实全量核对回执）、`ch09-code-adjust` 四大章节，全站 78 项媒体资产完整且零误差通过离线/内嵌双模式 E2E 校验；
  - 新增 `tests/test_comparator_v5.py` 覆盖链路、无损工作区导出、免数标 N:1 结构比对、白名单引擎、全量有键/无键/分桶只读核对、两阶段 Excel/AI 追问血缘与前端 ES Module 自检；全量 **204 项**自动化单元测试与 `--smoke-test` 100% 通过。

---

## [4.9.1] - 2026-12-09

> **轻量化发行包拆分、Windows 免管理员权限安装包与实景 Wiki 自动化同步产线**：精简仅程序版减重至 ~25 MB 并同时提供 **Windows 免 UAC 安装包 (`.exe`) + 绿色便携 ZIP**，离线功能演示手册拆分为独立可融合压缩包（按需下载解压至程序同级目录即可零重启激活左上角菜单），并固化 `tools/wiki_studio/` 代码变更感知与按章增量重录工具链及发版门禁。

### Added
- **Windows x64 免管理员权限安装包 (`installer/DataOG.iss`, `build_exe.py`, `.github/workflows/ci.yml`)**：
  - 新增 UTF-8 BOM 编码的 Inno Setup 6 安装脚本 `installer/DataOG.iss`（强制 `PrivilegesRequired=lowest`，默认安装至 `%LOCALAPPDATA%\Programs\DataOG`，全程零 UAC 管理员弹窗、支持开始菜单与桌面快捷方式、覆盖升级自动保留用户已放入的 `wiki/` 目录且严禁触碰 Layer 2 本地私有保险箱）；
  - `build_exe.py` 新增 `build_windows_setup_installer()`、`find_inno_setup_compiler()` 与 `build_wiki_offline_zip()`（对 `.mp4`/`.webp` 媒体采用 `ZIP_STORED` 零重压秒级打包，附带《如何打开与融合至DataOG.txt》），默认产出精简仅程序版（传 `--bundle-wiki` 可按需打入合体包）；
  - `.github/workflows/ci.yml` 升级为单次 PyInstaller 编译产出四类发行物并发布至 GitHub Releases：`DataOG-Setup-Windows-x64-vX.Y.Z.exe`（免权限安装包）、`DataOG-Windows-x64-vX.Y.Z.zip`（精简便携包）、`DataOG-Wiki-Offline-vX.Y.Z.zip`（独立离线可融合手册包）与 `DataOG-Update-vX.Y.Z.zip`（~1 MB 加密增量升级包），并增加独立 Wiki 包解压融合冒烟自检。
- **动态 `/wiki/` 零重启按需融合与 Apple HIG 缺省引导页 (`core/app_kernel.py`)**：
  - `resolve_wiki_dir()` 升级为请求级动态探测（支持 `DATAOG_WIKI_DIR` 覆盖），在精简仅程序版未放入 `wiki/` 时访问 `/wiki/` 自动展示纯 HTML+CSS 零脚本 Apple HIG 融合引导页，放入独立手册 `wiki/` 目录后无需重启后台刷新即刻切换为完整 14 支视频演示系统（保留 HTTP Range `206`、目录穿越阻断与 `nosniff`/CSP 安全头）。
- **实景 Wiki 代码变更感知与按章增量重录工具链 (`tools/wiki_studio/`, `AGENTS.md`, `.agents/skills/release-and-ship/SKILL.md`)**：
  - 固化跨平台零个人路径硬编码的 `tools/wiki_studio/`（含 `chapter_map.json` 14 章源码归属映射、`studio_state.json` 录制基线、纯标准库治理命令 `cli.py status / verify-assets / build-data / mark-synced / record --stale`、SHA-256 配音缓存 `media_engine.py`、`mock_llm_server.py`、`film_part1..3.py` 与双模式 `verify_wiki_e2e.py`，严格排除于客户包与增量包之外）；
  - 在 `AGENTS.md` 与 `release-and-ship` Skill 中确立强制 Wiki 同步门禁：`MINOR`/`MAJOR` 重大功能迭代发版前必跑 `cli.py status` 并按章定向重录受影响章节，`PATCH` 修订仅同步版本与资产核验。

### Changed
- **版本号与回归测试同步 (`v4.9.1`)**：
  - 同步升级 `4.9.0 -> 4.9.1` 至全部版本声明与文档（维持 `WORKSPACE_FORMAT_VERSION = "2.7.0"` 不变）；`tests/test_wiki_manual_and_system_menu.py` 新增动态融合/引导页、独立 Wiki 包/Inno Setup 免权限脚本/CI 四产物与 `tools/wiki_studio/` 过时章节精准感知 3 项回归测试，全量 **197 项**自动化单元测试全绿。

---

## [4.9.0] - 2026-12-09

> **全功能实景操作手册与平行演示中心 (Wiki) 上线**：基于「启明商业银行信创数仓迁移」三引擎活库场景（华为 GaussDB(DWS) + 星环 Inceptor + 核心 MySQL + 150 表信创中台工作区 + 本地 Git 分片仓库），全实景录制 **14 支高清中文配音/内嵌字幕短视频**（总计约 17 分钟，低沉磁性男声播讲 + Apple TV+ 磨砂中文双行字幕 + 可点击同步解说跳播）与 **50 张 Retina 分步截图**；支持**纯离线静态直开 (`wiki/index.html`)** 与 **系统左上角 `Data.O.G ▾` 菜单「功能演示手册 (Wiki)」一键打开平行演示窗口**双形态无缝交付。

### Added
- **离线 + 内嵌双态平行功能演示手册 (`wiki/`)**：
  - 采用 Apple HIG 极简呼吸感设计（零 Node 构建、零外部 CDN、零内联脚本、零 XSS 注入点、明暗双主题自适应），完全兼容离线 `file://` 直接双击打开与本地 HTTP 静态挂载；
  - 完整覆盖全景导览预告片 (`ch00-overview.mp4`) 及 13 大核心章节 (`ch01`–`ch13`)：离线授权与 macOS 桌面体系、三引擎数据库连接/JDBC/外观、工作区协作与 Git/SVN 分片同步、AI 探查/离线知识库/4.0 插件 SDK/性能诊断、Step 1 全行标准字典、Step 2 单库落标/动态适配与 DWS 保序重建、变更风险分级/5-Sheet 审计 Excel/Checkpoint 回滚、Step 3 五虚拟列跨环境比对与 150 表热切压测、Step 4 贯标后 SQL 与 JBO/MyBatis XML Exact-Span 自动调整、SQL 自由查询与 DBeaver 级在线编辑（4 位验证码一键回滚）、AI 只读探查四道硬防线、多邻国智能命名与四层视图血缘穿透、Data.O.G 智能数据助手（Thinking/实测 EXPLAIN/DDL 二次确认卡片/`/goal` 闭环）；
  - 全站内置 14 支实景录屏 MP4（含低沉磁性中文男声旁白、内置 PingFang SC 磨砂字幕、倍速切换、章节胶囊与同步解说词点击即刻跳播）、50 张 Retina 实景截图与原生 `<dialog>` 高清灯箱，以及 `⌘K` 全文/步骤/视频时间戳跨维 Spotlight 检索。
- **系统内置路由挂载与左上角系统菜单入口 (`core/app_kernel.py`, `static/js/core/dom.js`, `static/js/ui/system_menu.js`)**：
  - `core/app_kernel.py` 新增 `resolve_wiki_dir()` 与 `/wiki` 静态挂载（免 Gate 1 登录拦截，保留 `script-src 'self'` CSP 与 `nosniff` 安全头，原生支持 `.mp4` HTTP Range `206 Partial Content` 拖动播放与 `.webp` 媒体类型）；
  - 左上角 `Data.O.G ▾` 系统菜单新增「功能演示手册 (`Wiki`)」入口（附 `book` 矢量图标），点击在新窗口打开 `/wiki/index.html` 作为独立平行演示系统，互不干扰当前工作台操作，并在内嵌态自动显示「返回工作台」快捷按钮。
- **完整发行包随行打包与轻量增量包体积隔离 (`build_exe.py`, `tests/test_wiki_manual_and_system_menu.py`)**：
  - `build_exe.py` 新增 `stage_bundled_wiki()` 在构建 Windows `DataOG.exe` 时自动将 `wiki/` 完整拷贝至 `dist/DataOG/wiki/`；同时确保 `build_update_pack.py` 轻量增量更新包严格不混入大体积视频资产，保持银行邮件网关 ~1 MB 通行红线；
  - 新增 `tests/test_wiki_manual_and_system_menu.py`（3 项回归测试，覆盖 `/wiki/` 公开挂载与 Range 206 响应、全量零 XSS/零内联脚本扫描、`wiki_data.js` 全资产完整性校验、Node.js 左上角系统菜单验证及打包隔离校验）。

### Changed
- **版本号同步发布 (`v4.9.0`)**：
  - 同步升级 `4.8.1 -> 4.9.0` 至 `app.py`、`core/app_kernel.py`、`core/platform/context.py`、`core/platform/plugin_sdk_exporter.py`、`static/index.html`、`static/js/ui/system_menu.js`、`static/js/views/updates_view.js`、`wiki/index.html`、`wiki/assets/js/wiki_app.js`、`CHANGELOG.md`、`README.md` 与 `AGENTS.md`（维持 `WORKSPACE_FORMAT_VERSION = "2.7.0"` 不变；同步更新 `test_plugin_platform.py` 菜单项计数断言，全量 **194 项**自动化单元测试全绿）。

---

## [4.8.1] - 2026-12-08

> **桌面启动与运维体验四项优化**：左上角系统菜单新增「重启后台服务」一键重启并自动重连刷新；首次打开 Data.O.G 自动为桌面创建快捷方式（仅尝试一次、不重复打扰）；默认以工作区全屏独立应用窗口打开（仅保留底部 Windows 任务栏或 macOS Dock 栏）；安装插件包或增量更新包成功后立即弹出 Apple HIG 对话框引导一键重启后端。

### Added
- **后台安全重启控制器与重启接口 (`core/platform/desktop_runtime.py`, `core/platform/routes/auth_and_system.py`, `core/platform/context.py`, `core/app_kernel.py`)**：
  - 新增 `POST /api/platform/system/restart`（严格覆盖 Gate 1/2 鉴权）与 `PlatformContext.boot_id`（同步透出至 `GET /api/platform/auth/status` 与 `/bootstrap`）；
  - 新增 `ServerRuntimeController`、`build_restart_command()`、`wait_for_port_available()` 与 `execute_process_restart()`：优雅退出 Uvicorn、释放 SQLite/VCS 句柄后，保留原端口与 `--dev-plugin` 并附带 `--no-browser --restart-wait-port` 重新拉起后台进程（POSIX 原地 `os.execve`，Windows 控制台继承 `Popen` 无闪烁）；
  - 新增 `static/js/ui/restart_manager.js`（零逆向依赖、零 XSS），提供 Apple HIG 确认弹窗与锁定态平静重连进度卡片，轮询新 `boot_id` 就绪后自动清缓存重载界面。
- **左上角系统菜单「重启后台服务」按钮 (`static/js/ui/system_menu.js`, `static/js/core/state.js`)**：
  - 在左上角 `Data.O.G` 下拉菜单新增「重启后台服务」入口，并在检测到待生效插件或增量更新变更时自动提示 `待生效`。
- **首次打开自动创建桌面快捷方式 (`core/platform/desktop_runtime.py`, `core/app_kernel.py`)**：
  - 新增 `ensure_first_launch_desktop_shortcut()`，通过私有 `app_meta['desktop_shortcut_initialized_v1']` 确保仅在首次真实交互启动时自动创建一次（不覆盖已有快捷方式，删除后不重复创建，测试/沙箱/重启态自动跳过）；
  - Windows 通过 `SHGetFolderPathW(CSIDL_DESKTOPDIRECTORY)` 精准定位含 OneDrive 重定向在内的真实桌面，以无窗口 PowerShell `WScript.Shell` 环境变量传参安全生成 `Data.O.G.lnk`；macOS 生成可执行 `Data.O.G.command`；Linux 生成 `Data.O.G.desktop`。
- **默认工作区全屏独立应用窗口启动（火狐优先，次选 Chromium）与高分屏清晰度优化 (`core/platform/desktop_runtime.py`, `core/platform/storage_paths.py`, `core/app_kernel.py`, `static/index.html`, `static/css/workbench.css`)**：
  - 新增 `find_firefox_browser()`、`open_workbench_maximized()` 与 `wait_port_ready_and_open_browser()`：等待本地端口就绪后按 **「本机 Mozilla Firefox 独立工作台窗口 → 本机 Chromium 系浏览器 (`--app=`) → 系统默认浏览器」** 三级优先级启动（独立私有配置目录 `rt_brw` 已纳入 `redact_private_storage_paths` 脱敏防线），自动隐藏标签栏/地址栏/书签栏并铺满系统工作区，仅保留底部 Windows 任务栏或 macOS Dock 栏；
  - 默认 `/favicon.ico` 改由 7 尺寸透明圆角 `static/dataog.ico` (`image/x-icon`) 响应，Windows 启动期开启 `PerMonitorV2` DPI 感知、Chromium 回退分支附加 `--high-dpi-support=1` 并通过 Win32 `WM_SETICON` 注入多尺寸高清任务栏图标，同时将 `.os-dock` 改为像素对齐居中消除非整数 DPI 缩放下的半像素发糊。
- **安装插件包与增量更新包后立即弹出重启引导对话框 (`static/js/views/plugins_view.js`, `static/js/views/updates_view.js`, `static/css/workbench.css`)**：
  - 上传安装或目录扫描成功吸纳插件包/更新包且需重启生效时，立即弹出 Apple HIG `<dialog>` 提示是否立即重启后端，点击「立即重启后端」无缝进入重启重连流程；同时在「待重启生效」提示横幅内提供一键「立即重启后端」快捷按钮。

### Changed
- **版本号同步发布 (`v4.8.1`)**：
  - 同步升级 `4.8.0 -> 4.8.1` 至 `app.py`、`core/app_kernel.py`、`core/platform/context.py`、`core/platform/plugin_sdk_exporter.py`、`static/index.html`、`static/js/ui/system_menu.js`、`build_exe.py`、`CHANGELOG.md`、`README.md` 与 `AGENTS.md`（维持 `WORKSPACE_FORMAT_VERSION = "2.7.0"` 不变；新增 4 项桌面运行时与后台重启前后端自动化测试，全量 **191 项**自动化单元测试全绿）。

---

## [4.8.0] - 2026-12-08

> **Windows 发行包内置精简版 Apache Subversion 1.15.0 (x64) 命令行工具并实现无感自动兜底**：彻底解决企业/银行 Windows 终端仅安装 TortoiseSVN 图形化客户端（默认未勾选 `command line client tools`）导致 SVN 团队工作区同步报错的问题；通过 18 文件精确 PE 依赖裁剪与 SHA-256 强校验将完整包增量控制在 ~4.4 MB（ZIP），同时保持增量更新包 0 KB 增长与完整 Apache-2.0 开源合规。

### Added
- **内置精简 SVN 命令行自动兜底引擎 (`core/platform/vcs_sync/backends.py`)**：
  - 新增 `find_bundled_cli_executable()` 与 `_resolve_cli_executable_with_source()`，建立 **「用户自定义路径 → 系统已安装 → 程序内置 `_internal/vcs_bin/svn/svn.exe` 无感兜底」** 三级解析优先级（支持 `DATAOG_BUNDLED_SVN_DIR` 覆写与冻结态 `sys._MEIPASS` 定位）；
  - 留空 `cli_path` 时，即使本机仅安装 TortoiseSVN 图形版（缺 `svn.exe`）或未安装任何 SVN，均可自动无感切换至程序内置 SVN 1.15.0；显式填写无效自定义路径时保留精准诊断并提示「清空路径留空以自动使用程序内置 SVN」；
  - `detect_vcs_tools()` 返回字段新增 `source` (`"custom"` / `"system"` / `"bundled"`) 与 `bundled` 布尔标识，响应与报错严格零物理路径泄露。
- **Windows 打包期精简 SVN 裁剪、SHA-256 强校验与 CI 缓存流水线 (`build_exe.py`, `.github/workflows/ci.yml`, `.gitignore`)**：
  - 在 `build_exe.py` 中新增 `extract_minimal_svn_from_zip_bytes()`、`verify_bundled_svn_dir()` 与 `stage_bundled_svn_runtime()`：构建 Windows 发行包时自动拉取并严格校验 VisualSVN Authenticode 签名的官方纯开源 `Apache-Subversion-1.15.0-x64.zip`（SHA-256 锁定 + Zip-Slip 拦截），按 PE 导入表白名单精简提取 18 个必需二进制与完整 `Licenses/` 开源许可声明，于 PyInstaller 完成后独立落盘至 `dist/DataOG/_internal/vcs_bin/svn/`（避免破坏数字签名或与 Python 运行时 DLL 冲突），并实测执行 `svn.exe --version` 验证 `ra_serf`/`ra_svn`/`ra_local` 全协议加载；
  - 新增 `--skip-bundle-svn`、`--svn-zip`、`--svn-cache-dir` 参数支持离线/自定义打包；`.github/workflows/ci.yml` 新增 `actions/cache@v4` 归档缓存，并在基础包与增量补丁双冒烟测试中强校验 `bundled_svn=True`。
- **冻结态启动冒烟自检增强 (`core/app_kernel.py`)**：
  - `run_smoke_test()` 新增 `require_bundled_svn` 核验（Windows 冻结态默认强制开启），实测运行内置 `svn.exe --version --quiet` 并在 `[SMOKE] OK` 输出中报告 `bundled_svn` 状态与版本号。

### Changed
- **版本同步前端状态展示优化 (`static/js/views/vcs_sync_view.js`)**：
  - 命中内置 SVN 时，顶栏状态点与「检测」提示清晰呈现 **`SVN 内置已就绪`**，高级选项 `cli_path` 占位文案同步引导「留空自动使用程序内置 SVN」。
- **版本号同步发布 (`v4.8.0`)**：
  - 同步升级 `4.7.5 -> 4.8.0` 至 `app.py`、`core/app_kernel.py`、`core/platform/context.py`、`core/platform/plugin_sdk_exporter.py`、`static/index.html`、`static/js/ui/system_menu.js`、`CHANGELOG.md`、`README.md` 与 `AGENTS.md`（维持 `WORKSPACE_FORMAT_VERSION = "2.7.0"` 不变；新增 2 项内置 SVN 兜底与打包裁剪单元测试，全量 **187 项**自动化单元测试全绿）。

---

## [4.7.5] - 2026-12-08

> **全面改良「2. 落标绑定与贯标」变更日志与回滚工作台及 5-Sheet 美观可编辑 Excel 一键导出**：新增高留白「变更总览」首屏（含动态公式 + 初始缓存值 + 按表超链接）与数据区零合并单元格的「有效变更清单」人工协作主编辑页（支持编辑后直接回导 UAT/生产复放），并按 Apple HIG 极简行动线重构全宽变更日志界面、传递闭包冲突一键消解与三态回滚回执单。

### Added
- **5-Sheet 美观可编辑变更日志 Excel 导出引擎 (`modules/standard_migrator/changelog_excel.py`)**：
  - 默认首屏激活 **`变更总览`**（关闭网格线、深石板标题横幅、6 格 KPI 卡片采用 `COUNTA`/`COUNTIF` 动态公式并补写 OOXML `<v>` 初始缓存值兼顾 Excel/WPS 重算与微信/钉钉/Quick Look 直显，下方按表汇总表名内置原生存内超链接直达明细首行）；
  - **`有效变更清单`**（核心人工编辑页）：折叠当前生效净变更（自动剔除净抵消项、补全表中文名与标准名称）、双层彩色分组表头 + 冻结 `F3` + 自动筛选、数据区严禁合并单元格、换表柔和顶边分隔、单元格级红/琥珀/天蓝差异高亮、右侧暖米白底 **人工协作编辑区**（`影响系统/下游`、`处理状态` 原生 Excel 下拉 + 4 条条件格式自动变色、`负责人`、`人工备注`）；
  - **`变更日志台账`**（全量不可变审计流，已回滚行柔灰删除线）、**`DDL与回滚脚本`**（等宽字体与动态行高独立留档）、**`Checkpoint快照`**（还原点状态与 L1–L4 风险构成）；
  - `GET /api/modules/standard_migrator/changelog/export.xlsx` 升级为 `run_tracked_task` 异步后台任务，支持语义化文件名与范围/页签/协作列精细定制。
- **编辑后多 Sheet Excel 无损回导复放 (`core/excel_handler.py`)**：
  - `parse_excel_checklist()` 自动跳过 `变更总览`/`DDL与回滚脚本`/`Checkpoint快照` 并在存在 `有效变更清单` 时跳过 `变更日志台账`，人工审校编辑后可直接拖回贯标队列复放至 UAT/生产环境且零重复、零已回滚记录污染。
- **变更详情、业务备注与还原点编辑 API (`modules/standard_migrator/changelog_mixin.py`, `router.py`, `schemas.py`)**：
  - 新增 `GET /changelog/{log_id}`、`PATCH /changelog/{log_id}/note` 与 `PATCH /checkpoints/{checkpoint_id}`，备注修改实时同步至列表与导出 Excel 的「人工备注」列；
  - `get_workspace_state()` 附带 `summary.applied_changelog_count`，首次进入模块即可在 Tab 显示变更徽标数。

### Changed
- **「变更日志与回滚」Apple HIG 极简行动线重构 (`static/js/views/standard_migrator/changelog_panel.js`, `changelog_modals.js`, `standard_migrator_view.js`, `standard_view.js`, `static/js/ui/data_grid.js`, `static/css/workbench.css`)**：
  - 切入「变更日志与回滚」自动收起左侧库表目录树、拖拽条与无关「对标设置」抽屉，释放全宽聚焦空间；
  - 顶栏收敛为 `数据源选择器 + [+ 还原点] + [↻] + [代码调整 →] + 唯一蓝色主按钮 [导出 Excel]（零弹窗一键导出）+ [⚙ 导出选项/JSON]`；跳转「4. 贯标后代码调整」自动透传当前数据源与基准还原点；
  - 主区提供 Apple 分段切换 **`有效变更`**（默认，与 Excel Sheet 2 所见即所得）| **`完整流水`**（含状态下拉与分页 `加载更多`），字段变更列升级为 3 行结构化 Diff（补全 L4 仅改注释可视化）；
  - `DataGrid` 新增零耦合 `isRowSelectable` 回调支持多选批量回滚与导出所选（底部悬浮轻胶囊操作栏）；还原点卡片支持点击即筛选与多库提醒；
  - 回滚弹窗升级为 **`核对清单（含冲突一键消解 + 默认折叠 SQL）→ 平静进度（执行期锁定防误关）→ Apple Pay 风格回执单（含断点一键续滚与复制剩余 SQL）`** 三态流转。

### Fixed
- **变更日志筛选计数与状态展示修复 (`modules/standard_migrator/changelog_mixin.py`, `changelog_excel.py`)**：
  - 修复 `summary.total_events` 忽略 `connection_id` 过滤的统计偏差；修复筛选 `L4 安全` 误混入 `ROLLBACK` 审计事件的问题；修复 Excel 导出中 `ROLLBACK` 审计事件状态误标为「生效中」（现准确标为「已执行回滚」）。
- **回滚冲突传递闭包与多选断点续滚修复 (`modules/standard_migrator/changelog_mixin.py`)**：
  - 移除 `_select_rollback_targets()` 第 720 行 `break` 截断，升级为不动点传递闭包完整收集链式改名与表重建关联阻塞项并返回 `blocking_change_ids`/`suggested_change_ids` 及支持 `include_blocking=True` 一键消解；
  - `execute_rollback()` 写入 `rollback_batch_id` 至已有 `batch_id` 列（零表结构变更）并返回 `step_results`、`duration_ms`、`remaining_change_ids` 与 `remaining_rollback_sql`，彻底打通任意模式一键断点续滚。
- **版本号同步发布 (`v4.7.5`)**：
  - 同步升级 `4.7.4 -> 4.7.5` 至 `app.py`、`core/app_kernel.py`、`core/platform/context.py`、`core/platform/plugin_sdk_exporter.py`、`static/index.html`、`static/js/ui/system_menu.js`、`CHANGELOG.md`、`README.md` 与 `AGENTS.md`（维持 `WORKSPACE_FORMAT_VERSION = "2.7.0"` 不变；全量 **185 项**自动化单元测试全绿）。

---

## [4.7.4] - 2026-12-08

> **修复 SVN 分片同步跨端“文件损坏（已跳过 1 个文件）”与选择同步路径后重复创建同名子目录问题**：彻底清理 SVN 工作副本未纳管残留并守卫提交完整性、兼容 Windows CRLF 行尾与超长路径核验、透出真实损坏原因并支持「立即强制提交」一键修复残缺远端；同时修正 SVN 普通同步目录 URL 的默认分支推导为 `trunk`（不再以末级目录名套娃创建同名子目录）。

### Fixed
- **SVN 未纳管残留漏交分片与提交完整性守卫 (`core/platform/vcs_sync/backends.py`, `core/platform/vcs_sync/hub.py`)**：
  - `SvnBackend` 新增 `_remove_unversioned_entries()` 并在 `ensure_synced_worktree()` 的 `svn update` 前后安全清理所有未纳管 (`unversioned` / `ignored`) 残留文件与目录（对齐 `GitBackend` 的 `git clean -fd`），彻底修复提交失败或 `VcsPushConflictError` 重试后新增分片残留在本地磁盘却漏交 SVN、导致其他客户端检出缺失分片报错的问题；
  - `VcsBackendBase` 新增 `list_untracked_rel_paths()`（Git/SVN 双实现），`VcsSyncHub._write_sharded_bundle_to_worktree()` 在比对后自动将磁盘一致但未纳管的分片由 `unchanged` 强制提升为 `added`；
  - `SvnBackend.commit_and_push()` 改用 `os.path.normcase(os.path.realpath(...))` 消除 Windows 盘符/大小写漏匹配，强制校验待提交分片绝不处于 `unversioned` 状态，并在 `--targets` 批量提交时改用工作副本相对路径与 Windows 本地编码兼容写入；
  - `VcsSyncHub._validate_discovered_candidates()` 保留脱敏后的真实异常根因（如 `分片文件缺失: ...`）并在报错中给出「立即强制提交」修复提示；当 `force_commit=True` 时放行覆写推送，支持上传者一键修复历史残缺远端仓库。
- **跨平台 CRLF 行尾兼容与 Windows 长路径核验 (`core/platform/vcs_sync/sharded_bundle.py`, `core/platform/vcs_sync/backends.py`)**：
  - `load_sharded_bundle_from_directory()`、`reconstruct_workspace_bytes_from_shards()` 与 `diff_and_apply_bundle_to_worktree()` 引入无损行尾归一化 SHA-256 校验与 `_win_long_path()` 扩展路径支持，兼容 SVN `svn:eol-style=native` 与 Git `core.autocrlf=true` 在 Windows 检出时的 CRLF 转换，同时为 `GitBackend` 显式追加 `-c core.autocrlf=false`。
- **修复 SVN 普通同步路径下重复创建同名子目录 (`core/platform/vcs_sync/sharded_bundle.py`, `static/js/views/vcs_sync_view.js`)**：
  - 前后端 `derive_svn_branch_name` / `deriveSvnBranchName` 仅在 URL 含 `branches/<name>` / `tags/<name>` 时提取分支名，对不含标准分支段的普通同步目录 URL（如 `https://svn.company.com/svn/project/sync_dir`）统一默认推导为 `trunk`（不再误取末级目录名导致生成 `sync_dir/sync_dir/`），并支持用户自定义 `master` 等任意分支名。
  - 升级 `tests/test_vcs_sync.py` 的 SVN 模拟脚本真实还原 `revert`/`update` 保留未纳管行为，并新增 `test_svn_unversioned_leftover_recovery_crlf_tolerance_and_force_repair` 与 `test_svn_default_branch_avoids_duplicate_folder_and_frontend_preview_via_node`（全量 **183 项**自动化单元测试全绿）。

### Changed
- **版本号同步发布 (`v4.7.4`)**：
  - 同步升级 `4.7.3 -> 4.7.4` 至 `app.py`、`core/app_kernel.py`、`core/platform/context.py`、`core/platform/plugin_sdk_exporter.py`、`static/index.html`、`static/js/ui/system_menu.js`、`CHANGELOG.md`、`README.md` 与 `AGENTS.md`（维持 `WORKSPACE_FORMAT_VERSION = "2.7.0"` 不变）。

---

## [4.7.3] - 2026-12-07

> **修复「落标绑定与贯标」左侧栏刷新按钮未真实重读表结构缓存的缺陷**：点击左侧数据库目录树 `↻` 刷新按钮时，后端同步失效已缓存表列结构标记 (`columns_cached = 0`)，前端同步清空内存列缓存、强刷已展开表字段并驱动「落标绑定与贯标」工作台真实重读最新表结构与树徽标。

### Fixed
- **目录刷新同步失效表列缓存 (`core/platform/storage/platform_repos.py`, `core/platform/metadata_hub.py`)**：
  - `PlatformStateStore.save_catalog_snapshot()` 新增关键字参数 `invalidate_table_cache: bool = False`，`MetadataHub.refresh_catalog()` 默认以 `invalidate_table_cache=True` 将被刷新范围内的 `meta_tables.columns_cached` 重置为 `0`（同时保留现存表 `meta_columns` 供离线检索与统计使用），确保后续单表查看或批量核验即使携带 `force_refresh=false` 也会真实探查数据库最新列、类型、注释、主键与分布键并回写缓存。
- **目录树与「落标绑定与贯标」工作台联动重读 (`static/js/ui/database_tree.js`, `static/js/views/standard_migrator_view.js`)**：
  - `DatabaseTree._refreshConnection()` 刷新成功后自动清理该连接的 `tableColumnsCache` 内存缓存、以 `force_refresh=true` 重拉当前仍展开表的列结构（已删除表自动收起移除），并触发 `onRefreshConnection` 回调；
  - `StandardMigratorView` 接入 `onRefreshConnection` 清理 `_knownTableColCounts`：若当前位于「字段落标绑定与核验」且已打开表，自动以 `force_refresh=true` 立即重读当前表并同步树徽标（修复删减字段后徽标分母仍卡在旧最大值的偏差）；若当前位于队列/变更日志页签，标记 `_bindingsForceRefreshOnReturn` 在切回时强制重读；
  - 新增 `test_sidebar_refresh_invalidates_table_cache_and_reloads_migrator_view` 覆盖真库 SQLite + FastAPI 缓存失效重读与 Node.js 前端树/工作台联动（全量 **181 项**自动化单元测试全绿）。

### Changed
- **版本号同步发布 (`v4.7.3`)**：
  - 同步升级 `4.7.2 -> 4.7.3` 至 `app.py`、`core/app_kernel.py`、`core/platform/context.py`、`core/platform/plugin_sdk_exporter.py`、`static/index.html`、`static/js/ui/system_menu.js`、`CHANGELOG.md`、`README.md` 与 `AGENTS.md`（维持 `WORKSPACE_FORMAT_VERSION = "2.7.0"` 不变）。

---

## [4.7.2] - 2026-12-07

> **所有已安装外置插件原生支持 Dock 右侧无损最小化与恢复**：重构桌面窗口宿主为持久化窗口会话 (`appWindows`)，彻底解除对插件 `this.root` 的隐式依赖，全面支持任意外置插件在 Dock 分隔线右侧最小化与无损恢复（完整保留 DOM、输入状态、滚动位置、顶栏插槽与异步挂载现场），并补齐插件别名归一化、僵尸项自动清理与多插件紧凑 Dock 排版。

### Added
- **持久化窗口会话与原生 Dock 最小化 (`static/js/main.js`, `static/js/core/state.js`, `static/js/core/app_registry.js`, `static/css/workbench.css`)**：
  - `main.js` 以持久化窗口会话 `appWindows` 托管每个运行中应用的 `winEl` / `winBody` 容器与滚动快照 (`captureScrollSnapshots` / `restoreScrollSnapshots`)，最小化与切出时不再销毁或要求插件暴露 `this.root`，直接向 `container` 渲染或缓存 `container` 引用的任意插件均原生支持无损最小化至 Dock 右侧并一键恢复；
  - 支持异步 `mount()` 进行中最小化/恢复不重复挂载、后台挂载失败自动调用 `store.pruneMinimizedApp()` 清理 Dock 僵尸项、可选 `onMinimize()` / `onRestore()` 钩子，以及 `registerAppAlias()` 自动映射 `plugin_id ≠ app_id` 与大小写归一化；
  - `workbench.css` 新增 `.os-dock.is-compact` 响应式紧凑排版（当 Dock 主图标与最小化缩略图总数 `>= 11` 时自动收紧间距与尺寸，同时保持悬停提示不被裁剪）。
- **SDK 契约同步与 Node.js 回归测试 (`core/platform/plugin_sdk_exporter.py`, `static/js/ui/system_menu.js`, `tests/test_plugin_platform.py`)**：
  - 更新 `CONTRACT.md` 规范说明 Dock 右侧原生最小化、可选生命周期钩子与摘要更新；在 `tests/test_plugin_platform.py` 新增 `test_10_external_plugin_native_dock_minimization_and_restore_via_node` 覆盖无 `this.root` 直渲插件、滚动/输入保持、异步挂载竞态、失败自动清理与别名紧凑 Dock（全量 **180 项**自动化单元测试全绿）。

### Changed
- **版本号同步发布 (`v4.7.2`)**：
  - 同步升级 `4.7.1 -> 4.7.2` 至 `app.py`、`core/app_kernel.py`、`core/platform/context.py`、`static/index.html`、`CHANGELOG.md`、`README.md` 与 `AGENTS.md`（维持 `WORKSPACE_FORMAT_VERSION = "2.7.0"` 不变）。

---

## [4.7.1] - 2026-12-07

> **合并同事版本与 Git / SVN 同步全面纳入落标变更日志与还原点**：将单库落标贯标「变更日志与回滚」(`migration_change_logs`) 及「Checkpoint 还原点」(`migration_checkpoints`) 完整接入团队工作区增量合并引擎、三步合并向导与 Git / SVN 并发智能合并流水线，自动重映射数据源连接与全部整数外键关系，并严格保持因果时间线与跨同事改名链顺序。

### Added
- **工作区增量合并与 Git / SVN 并发合并支持落标变更日志与还原点 (`core/platform/workspace_hub.py`, `core/platform/vcs_sync/hub.py`)**：
  - 在 `ALL_MERGE_MODULES` 新增 `"migration_change_logs"` 模块（同步纳入 `VcsSyncHub` `merge_newer` 并发合并通道），并在 `WorkspaceManager._collect_db_stats()` 新增 `migration_change_logs_count` 与 `migration_checkpoints_count` 统计；
  - 新增 `WorkspaceManager._inspect_migration_change_logs()` 与 `_merge_migration_change_logs()`：按确定性 `change_uid` / `checkpoint_uid` 去重合并，自动按端点重映射 `connection_id` 与 `connection_name`，支持 `supplement`、`newer`（单调回滚传播，已回滚状态绝不退回 `APPLIED`）与 `overwrite` 三大策略；
  - 引入 Lamport 单调因果时间线排序（`ROLLBACK` 审计事件严格排在目标 `MIGRATION` 之后，免疫跨机时钟偏移），合并后在同一事务内重排连续 `id` 并精准重建 `rollback_of_change_id`、`rolled_back_by_id` 与 `migration_checkpoints.anchor_log_id`；
  - 更新 `VcsSyncHub._format_stats_brief()` 展示变更日志数量摘要；在 `tests/test_workspace_separation.py` 与 `tests/test_vcs_sync.py` 新增合并三大策略/外键重映射/改名链折叠及 Git/SVN 双客户端并发合并回归测试（全量 **179 项**测试全绿）。
- **前端合并向导与工作区卡片增强 (`static/js/views/workspace_merge_wizard.js`, `static/js/views/workspace_view.js`)**：
  - 在三步合并向导 `MERGE_MODULE_META` 中新增「落标变更日志与还原点」可勾选模块及 `含 N 还原点` 徽标，并在工作区列表行按需展示变更日志计数。

### Changed
- **版本号同步发布 (`v4.7.1`)**：
  - 同步升级 `4.7.0 -> 4.7.1` 至 `app.py`、`core/app_kernel.py`、`core/platform/context.py`、`static/index.html`、`CHANGELOG.md`、`README.md` 与 `AGENTS.md`（维持 `WORKSPACE_FORMAT_VERSION = "2.7.0"` 不变）。

---

## [4.7.0] - 2026-12-07

> **库级动态落标适配引擎、原长直转 `NVARCHAR2` 与防缩水贯标工作流**：彻底解耦「1. 官方标准字典」与「特定目标库物理类型特性」，保持官方 46 列标准字典 100% 原样可无损重导，同时为每个数据源连接独立挂接动态落标适配策略（内置 4 套开箱预设 + 团队共享自定义模板），贯通落标核验、贯标队列生成与 DDL 执行、单库离线报告、`.dataog.db` 工作区导出/合并与 Git/SVN 分片同步。

### Added
- **库级动态落标适配规则引擎 (`core/platform/dialects/adaptation.py`, `core/platform/dialects/types.py`)**：
  - 内置 4 套开箱预设：`原样直通（官方标准，存量默认零改动）`、`UTF-8 字节库 1:3 扩容`（`VARCHAR` ×3、超 `4000` 转 `TEXT`、`CHAR(1)` 与编码/指示器类例外保持原长、开启防缩水）、`UTF-8MB4 1:4 宽容扩容` 与 `字符语义直转（NVARCHAR2）`（`VARCHAR`/`VARCHAR2` 按原长度直转 `NVARCHAR2(n)`、`DATETIME → TIMESTAMP(0)`、严格区分 `NVARCHAR` 与 `VARCHAR`）；
  - 新增 `is_national_char_type` 与 `preserve_national_char` 归一化通道，使 `VARCHAR(30) → NVARCHAR2(30)` 在落标核验、贯标入队、SQL 预览、风险分级与 `DWSMigratorEngine` 在线 DDL 执行全链路精准生效，同时 100% 兼容存量原样模式；
  - 支持跨方言基础类型改写（可勾选保原长）、字符长度精确倍率 `ceil(n × factor)` 与上限溢出转换、有序条件细分例外（按原类型 / 长度区间 / 字典数据类别 / 引用域 / 名称关键字自上而下命中首条）与防缩水容量包络判定。
- **动态落标核验口径、模板库与实时试算接口 (`core/platform/standard_catalog.py`, `core/platform/routes/data_sources.py`, `core/platform/routes/standards.py`)**：
  - `StandardCatalog.evaluate_column_compliance` 全面接入库级动态适配策略：实库容量不足动态目标（如 `VARCHAR(30) < VARCHAR(90)` 或 `VARCHAR(30)` vs `NVARCHAR2(30)`）一律严判 `NON_COMPLIANT` 严防溢出误放行；开启防缩水时，实库更宽类型（含无界 `TEXT`/`CLOB` 宽于定长 `VARCHAR`/`NVARCHAR2`）判为 `PARTIAL_COMPLIANT` 并标注防缩水放行，纳入贯标队列时纯偏宽字段自动跳过、需改名/补注释字段保留现网类型不缩窄；
  - 新增 `PUT /api/platform/connections/{id}/adaptation-policy`、`GET/POST/DELETE /api/platform/standards/adaptation-policies` 及 `POST /api/platform/standards/adaptation-preview`（优先抽取当前打开表的真实已绑标字段，回退标准字典多样样例或典型金融样例实时试算）；
  - 幂等扩展 Layer 3 `connection_topology.adaptation_policy_json` 与共享模板表 `standard_adaptation_policies`（维持 `WORKSPACE_FORMAT_VERSION = "2.7.0"` 不变），完整贯通 `.dataog.db` 导出/导入、三步增量合并、内容摘要与 Git/SVN 分片同步 (`standards/adaptation_policies.jsonl`)。
- **Apple HIG 规则配置与实时试算双栏弹窗及核验溯源 (`static/js/views/standard_migrator/adaptation_modal.js`, `static/js/views/standard_migrator_view.js`, `core/platform/offline_report/single_db.py`)**：
  - 在 Step 2「对标设置」抽屉紧邻格式档位新增「动态落标适配」卡片（一键下拉切换预设/自定义模板、精简规则摘要、`配置规则与试算…` 双栏实时预览弹窗及一键重算本库已绑标表）；
  - 落标核验表格与单库离线 HTML 报告统一以动态适配目标类型为主展示，并在发生改写或防缩水放行时附轻量原标准溯源角标；对纯防缩水偏宽列直接显示「防缩水免改」。

### Changed
- **版本号同步发布 (`v4.7.0`)**：
  - 同步升级 `4.6.1 -> 4.7.0` 至 `app.py`、`core/app_kernel.py`、`core/platform/context.py`、`static/index.html`、`CHANGELOG.md`、`README.md` 与 `AGENTS.md`（维持 `WORKSPACE_FORMAT_VERSION = "2.7.0"` 不变；在 `tests/test_platform.py`、`tests/test_modules_and_api.py` 与 `tests/test_workspace_separation.py` 增补动态适配引擎、落标口径、NVARCHAR2 贯标入队与 SQL 预览、离线报告及工作区/VCS 分片流转全链路回归测试，全量 **176 项**自动化单元测试全绿）。

---

## [4.6.1] - 2026-12-07

> **外置插件单仓托管规范固化与「开发新工具」直接创建 `plugins/<plugin_id>/` 工作区向导升级**：全面对齐主仓 `plugins/<plugin_id>/` 统一托管与本地子目录隔离开发标准（方式 A）及 `plugin/<plugin_id>/v<semver>` 独立 CI 发版流水线；源码态「开发新工具…」默认直接在主仓 `plugins/<plugin_id>/` 创建插件工作区并原位展示 Apple HIG 成功回执与一键复制命令，冻结态 `DataOG.exe` 自动回退为 ZIP 下载。

### Added
- **源码态直接创建主仓插件工作区能力 (`core/platform/plugin_sdk_exporter.py`, `core/platform/routes/plugins.py`, `static/js/core/platform_api.js`)**：
  - 新增 `can_create_plugin_workspace_in_repo()`、`create_plugin_workspace_in_repo()` 与 `POST /api/platform/plugins/sdk/create-workspace`，在源码开发态原子创建 `plugins/<plugin_id>/` 完整插件源码、`.agents/` 与本地 gitignored `.dataog_sdk/`；严格拦截已存在目录防覆盖（HTTP `409`）及冻结打包态写入（HTTP `403`），响应体仅返回相对路径 `plugins/<plugin_id>` 与相对联调/校验/发版命令，零物理与私有路径泄露；
  - `GET /api/platform/plugins/sdk/meta` 新增返回 `can_create_in_repo`、`plugins_rel_dir` 与 `existing_repo_plugin_ids` 字段，同时完整保留 `POST /api/platform/plugins/sdk/export` 供冻结态与手动 ZIP 导出兜底。
- **前端「开发新工具」向导与 Apple HIG 成功回执卡 (`static/js/ui/system_menu.js`, `static/js/views/plugins_view.js`, `static/css/workbench.css`)**：
  - 当 `meta.can_create_in_repo === true` 时，主按钮升级为「直接创建到 `plugins/<plugin_id>/` 工作区」，「导出为 ZIP 压缩包」降级为次要辅助按钮；冻结态下自动回退为「生成并下载开发包 (.zip)」主按钮；
  - 工作区创建成功后在 `<dialog>` 内原位渲染 Apple HIG 回执卡，展示相对路径 `plugins/<plugin_id>`、「可直接用 Antigravity 打开该子目录进行隔离开发」指引，以及热挂载联调、零漂移校验与独立发版标签的一键复制按钮。

### Changed
- **脚手架模板与主仓单仓插件规范对齐 (`core/platform/plugin_sdk_templates.py`, `AGENTS.md`, `docs/PLUGIN_SDK_4_0.md`)**：
  - 生成的 `tests/test_plugin.py` 改为优先读取 `DATAOG_SDK_DIR` 环境变量（回退 `_ROOT/.dataog_sdk`），天生兼容 `tools/ci_plugin_runner.py verify` 与 GitHub Actions 零漂移校验；同步升级生成的 `AGENTS.md`、`README.md`、`SKILL.md`、`.gitignore` 与 `dev_host.py`；
  - 在主仓 `AGENTS.md` 新增第 7 节「外置插件单仓托管与发布规范」，并同步更新 `docs/PLUGIN_SDK_4_0.md`。
- **版本号同步发布 (`v4.6.1`)**：
  - 同步升级 `4.6.0 -> 4.6.1` 至 `app.py`、`core/app_kernel.py`、`core/platform/context.py`、`core/platform/plugin_sdk_exporter.py`、`static/index.html`、`static/js/ui/system_menu.js`、`CHANGELOG.md`、`README.md` 与 `AGENTS.md`（维持 `WORKSPACE_FORMAT_VERSION = "2.7.0"` 不变；在 `tests/test_plugin_platform.py` 增补单仓工作区创建、零漂移 `DATAOG_SDK_DIR` 单测、409/403 边界与双态前端向导 Node.js 回归测试至 9 组，全量 **173 项**自动化单元测试全绿）。

---

## [4.6.0] - 2026-12-04

> **Git / SVN 分支同名多小文件增量分片同步与实时进度显示**：彻底解耦远端在线文件名与本机工作区命名冲突（强制按 Git/SVN 分支名命名 `<branch>/<branch>.dataog.json` 及分片目录），将原本 40+ MB 的单体 `.dataog.db` 拆分为按业务域与「连接 × Schema」精细切分的确定性纯文本 JSON/JSONL 小文件，仅写入并提交实际新增/修改/删除的分片；同步期间在「版本同步」界面实时呈现苹果风环形 SVG 进度指示、阶段轨道与增量传输体积。

### Added
- **分支同名分片引擎 (`core/platform/vcs_sync/sharded_bundle.py`, `core/platform/vcs_sync/__init__.py`)**：
  - 实现 `dataog-vcs-sharded/v2` 清单格式 (`<branch>/<branch>.dataog.json`) 与确定性纯文本分片拆分：元信息、无密码连接拓扑、`standard_dictionary`（按 `std_code` 哈希分为 16 桶）、`field_standard_bindings` / `meta_tables` / `meta_columns`（按「连接 × Schema」切分）、跨环境映射、贯标队列/变更台账及 3.0/4.0 插件工作区共享表，维持 `WORKSPACE_FORMAT_VERSION = "2.7.0"` 与零密钥安全白名单；
  - 新增 `resolve_branch_bundle_layout()`、`derive_svn_branch_name()`、`diff_and_apply_bundle_to_worktree()`（基于逐文件字节与 SHA-256 增量比对，未改动分片零写入，禁用元数据缓存时清理陈旧分片）及 `reconstruct_workspace_bytes_from_shards()` 无损重建引擎。
- **Git / SVN 分片发现、目录历史与批量增删驱动 (`core/platform/vcs_sync/backends.py`)**：
  - 统一放开 Git 与 SVN 分支配置 (`validate_branch`)，支持直接配置或从 SVN `/trunk`/`/branches/<name>` URL 自动推导分支名，保留对显式固定单文件 `.dataog.db` (`remote_path`) 的向后兼容；
  - 新增 `discover_workspaces()` 对 `*.dataog.json` 分片目录的发现排序、`list_history()` 目录级历史追溯、`read_sharded_bundle_at_revision()`（Git `git archive` / SVN `svn export -r`）历史还原以及分批 `git add`/`git rm` 与 `svn add`/`svn delete --targets` 提交支持。
- **实时同步进度接口与前端分支预览/环形进度卡片 (`core/platform/vcs_sync/hub.py`, `core/platform/routes/vcs_sync.py`, `core/app_kernel.py`, `static/js/core/platform_api.js`, `static/js/views/vcs_sync_view.js`, `static/css/workbench.css`)**：
  - 新增 `GET /api/platform/vcs/progress` 实时返回当前同步阶段、百分比、步骤轨道、`elapsed_ms` 与增量分片统计（并纳入访问日志静默过滤）；
  - 前端「版本同步」支持 Git / SVN 分支名配置与即时不丢焦点 `.vcs-branch-preview` 路径预览，执行保存并同步 / 立即同步 / 强制提交 / 版本回退时以 `350ms` 安全令牌轮询渲染苹果风 SVG 环形总进度与跳过未改动分片徽标，Hero 卡片摘要同步展示「仅传 X/Y 分片 · 传输体积」。

### Changed
- **版本号同步发布 (`v4.6.0`)**：
  - 同步升级 `4.5.2 -> 4.6.0` 至 `app.py`、`core/app_kernel.py`、`core/platform/context.py`、`core/platform/plugin_sdk_exporter.py`、`static/index.html`、`static/js/ui/system_menu.js`、`CHANGELOG.md`、`README.md` 与 `AGENTS.md`（在 `tests/test_vcs_sync.py` 增补 Git 分支分片增量与 `git rm` 清理回退、SVN 分支推导与 `svn delete`/`svn export -r` 回退、`/vcs/progress` 与前端环形进度 DOM 测试至 17 组，全量 **172 项**自动化单元测试全绿）。

---

## [4.5.2] - 2026-12-04

> **Git / SVN 自定义命令路径兼容 `bin` 目录与 TortoiseSVN 缺组件精准诊断**：修复在「版本同步 → 高级选项」中填写本机 SVN/Git 的 `bin` 目录、安装根目录或 Windows「复制文件地址」自带双引号路径时仍误报未检测到命令行工具的问题；补充 Windows TortoiseSVN 默认未勾选 `command line client tools` 导致缺少 `svn.exe` 或误选 `TortoiseProc.exe` 时的精准引导提示，并新增 `POST /api/platform/vcs/detect-tool` 一键路径检测接口与输入框旁「检测」按钮。

### Fixed
- **Git / SVN 命令路径多形态解析与扩展自动探测 (`core/platform/vcs_sync/backends.py`, `core/platform/vcs_sync/hub.py`)**：
  - `_resolve_cli_executable_detailed()` 现支持直接填写可执行文件完整路径（`svn.exe` / `git.exe`）、所在 `bin`/`cmd` 目录、安装根目录（如 `C:\Program Files\TortoiseSVN`）以及带双引号/单引号/`~`/环境变量的路径，并自动补全省略的 `.exe` 后缀；
  - 误选 `TortoiseProc.exe`（或 `git-bash.exe`）时若同目录存在 `svn.exe`（`git.exe`）自动纠正指向命令行程序；若 TortoiseSVN 目录中仅含图形程序而缺少 `svn.exe`，返回精准诊断提示引导在安装包 Modify 中勾选 `command line client tools` 或安装 SlikSvn / Subversion 命令行工具；
  - 扩展 Windows（`VisualSVN`、`CollabNet`、`WANdisco`、`Scoop`、`Chocolatey`、`LOCALAPPDATA\Programs`）与 macOS/POSIX（`/opt/homebrew/bin`、`/usr/local/bin`）默认工具自动探测路径。

### Added
- **即时 CLI 工具路径探测接口与前端一键「检测」按钮 (`core/platform/routes/vcs_sync.py`, `core/platform/schemas.py`, `static/js/core/platform_api.js`, `static/js/views/vcs_sync_view.js`)**：
  - 新增 `POST /api/platform/vcs/detect-tool`，无需先填写仓库地址即可实时核验指定 `git` / `svn` 路径并返回版本号或精准诊断；
  - 在「系统配置 → 版本同步 → 高级选项」命令路径输入框旁新增「检测」按钮与路径示例占位符，点击「检测」或「测试连接」时即时刷新顶栏工具就绪状态灯。

### Changed
- **版本号同步发布 (`v4.5.2`)**：
  - 同步升级 `4.5.1 -> 4.5.2` 至 `app.py`、`core/app_kernel.py`、`core/platform/context.py`、`core/platform/plugin_sdk_exporter.py`、`static/index.html`、`static/js/ui/system_menu.js`、`CHANGELOG.md`、`README.md` 与 `AGENTS.md`（维持 `WORKSPACE_FORMAT_VERSION = "2.7.0"` 不变；在 `tests/test_vcs_sync.py` 增补 CLI 目录/引号/TortoiseSVN 诊断与 `/vcs/detect-tool` 回归测试至 14 组，全量 **169 项**自动化单元测试全绿）。

---

## [4.5.1] - 2026-12-04

> **Git / SVN 版本同步凭据作用域隔离、全链路脱敏与交互细节安全加固**：封堵跨主机/跨协议或切换 Git/SVN 时隐式继承旧仓库已保存密码的安全隐患，统一内嵌 URL 凭据、URL 编码密码与未落盘草稿密码的全链路脱敏防线，修复含 NUL 字节提交说明导致的 Git 子进程异常、SVN 无关工作副本改动误判、保存即同步与启动补拉竞态以及前端修改连接参数/保存失败后残留过期绿色连通提示的问题。

### Security
- **跨主机 / 跨协议凭据作用域隔离 (`core/platform/vcs_sync/backends.py`, `core/platform/vcs_sync/hub.py`, `static/js/views/vcs_sync_view.js`)**：
  - 新增 `repo_credential_origin(provider, repo_url)` 提取 `(provider, scheme, host, port / local_path)` 凭据作用域指纹；仅在同协议同主机下复用已保存密码，切换 Git/SVN 或更换目标主机/协议/端口时严禁隐式继承旧仓库密码，避免向非预期服务器误发凭据；前端切换 Git/SVN 时同步联动密码占位状态。
- **内嵌 URL 凭据、URL 编码密码与草稿密码全链路脱敏 (`core/platform/vcs_sync/hub.py`, `core/platform/routes/vcs_sync.py`)**：
  - `VcsSyncHub._redact()` 复用 `backends._redact_secrets_and_paths()` 统一脱敏内嵌 `scheme://user:pass@` 与 `urllib.parse.quote` 编码后的特殊字符密码；`/api/platform/vcs/test` 与 `/api/platform/vcs/config` 异常兜底同步传入未落盘草稿 `payload.password` 参与脱敏。

### Fixed
- **Git 提交说明 NUL 净化、保存即同步原子化与 SVN 目标范围校验 (`core/platform/vcs_sync/backends.py`, `core/platform/vcs_sync/hub.py`)**：
  - `GitBackend.commit_and_push`、`VcsSyncHub._build_commit_message` 与 `rollback_to_revision` 统一剔除 `\x00` 控制字节，防止触发 `subprocess` `ValueError: embedded null byte`；
  - `save_config(..., sync_immediately=True)` 在 `_sync_lock` 内清除 `_startup_sync_pending` 并原子完成首次同步，消除启动自动拉取与保存立即同步并发重复执行竞态；
  - `SvnBackend.commit_and_push` 先按 `allowed_commit_set` 过滤待提交变更再判定 `has_changes`，避免工作副本存在无关修改文件时误报 `committed=True`。
- **连接测试反馈即时清理 (`static/js/views/vcs_sync_view.js`)**：
  - 修改仓库地址、分支、认证方式、凭据、SSL 选项或命令路径，以及点击「保存并同步」（无论成功或失败）时，立即清除旧的 `lastTestResult` 反馈横幅，避免失败保存后界面同时出现绿色连通与红色报错的矛盾提示。

### Changed
- **版本号同步发布 (`v4.5.1`)**：
  - 同步升级 `4.5.0 -> 4.5.1` 至 `app.py`、`core/app_kernel.py`、`core/platform/context.py`、`core/platform/plugin_sdk_exporter.py`、`static/index.html`、`static/js/ui/system_menu.js`、`CHANGELOG.md`、`README.md` 与 `AGENTS.md`（维持 `WORKSPACE_FORMAT_VERSION = "2.7.0"` 不变；在 `tests/test_vcs_sync.py` 增补安全与前端回归测试至 13 组，全量 **168 项**自动化单元测试全绿）。

---

## [4.5.0] - 2026-12-04

> **Git / SVN 团队工作区自动发现、15 分钟自动保存提交与版本回退中心 (`VcsSyncHub`)**：在三层分离存储架构之上新增零额外依赖的 Git / SVN 团队工作区版本同步中枢。任意客户端在「系统配置 → 版本同步」配置公司 Git 或 SVN 仓库后，启动时自动探测并拉取仓库内最新 `.dataog.db` 工作区（严格保持零密钥、个人凭据本机隔离并按端点指纹自动匹配），所有业务操作默认每 **15 分钟**（可按需自定义 `1–1440` 分钟或仅手动提交）自动零噪声检测并后台保存提交，同时支持双客户端并发修改表级智能合并、一键手动强制提交与完整历史版本回退（支持「回退后提交为新版本」与「仅回退本地并暂停自动同步」双模式）。

### Added
- **Git / SVN 双引擎自动同步与回退底座 (`core/platform/vcs_sync/backends.py`, `core/platform/vcs_sync/hub.py`, `core/platform/workspace_hub.py`, `core/platform/storage_paths.py`, `core/platform/context.py`)**：
  - 纯标准库子进程驱动 `GitBackend` 与 `SvnBackend`，兼容 HTTP/HTTPS 账号密码 / PAT、Git SSH 私钥（支持 `~` 展开）与系统默认凭据；支持分支自动探测、仓库内多 `.dataog.db` 按提交时间自动锁定最新工作区（跳过损坏库并保护仓库无关文件与客户端已有非空工作区）或手动固定 `remote_path`；
  - 新增私有隐藏工作副本目录 `<private_root>/rt_vcs/`（`0o700` 权限，纳入全链路私有路径脱敏防线）、SVN UTF-8 `-F <tmpfile> --encoding UTF-8` 提交与 `LC_MESSAGES=C` locale 保护、Git 异常退出遗留 `.git/*.lock` 过期锁自愈；
  - 后台守护调度器默认每 15 分钟自动检测工作区内容指纹（无改动零噪声跳过），并发推送冲突时按策略（`merge_newer` 智能表级合并 / `remote_wins` / `local_wins`）在 `WorkspaceManager` 原子执行零二进制冲突表级合并并重试推送；
  - 支持手动强制提交 (`force_commit`)、历史版本查询 (`list_history`) 与任意历史版本回退 (`rollback_to_revision`，含「提交为新版本团队同步」与「仅本地回退并暂停自动同步防覆盖」双模式，并发冲突自动重试)。
- **平台版本同步 REST API (`core/platform/routes/vcs_sync.py`, `core/platform/router.py`, `core/platform/schemas.py`, `core/app_kernel.py`)**：
  - 新增 8 组平台接口：`GET /api/platform/vcs/status`、`PUT /api/platform/vcs/config`、`POST /api/platform/vcs/test`、`POST /api/platform/vcs/sync`、`POST /api/platform/vcs/commit`、`GET /api/platform/vcs/history`、`POST /api/platform/vcs/rollback`、`POST /api/platform/vcs/disconnect`，并在 `uvicorn.access` 静默高频 `200` `/api/platform/vcs/status` 轮询日志。
- **「系统配置 → 版本同步」Apple HIG 极简配置与回退界面 (`static/js/views/vcs_sync_view.js`, `static/js/views/settings_view.js`, `static/js/views/workspace_view.js`, `static/js/main.js`, `static/js/core/platform_api.js`, `static/js/core/state.js`, `static/js/core/dom.js`, `static/css/workbench.css`)**：
  - 在「系统配置」新增「版本同步」独立分区与实时侧栏状态徽标，提供「同步与配置」/「版本历史」分段视图、「本地工作区 ⇄ 远端仓库」桥接状态卡片、4 格 `tabular-nums` KPI 与实时自动保存倒计时、快捷保存周期胶囊 (`5/15/30/60` 分) + 自定义分钟实时同步、带折叠指示箭头的可展开「高级选项」、测试连接即时反馈（保存/停用后自动清理）、`<dialog>` 强制提交与版本回退确认弹窗及历史时间线；
  - `main.js` 新增启动自动拉取短周期补拉机制（`2s` 追赶直至拉取完成后自动刷新桌面工作区与菜单栏标签，无破坏性刷新且保护用户当前输入焦点），「工作区协作」同步提供快捷跳转入口。

### Security
- **凭据零落盘进仓库与严防参数注入/路径泄露 (`core/platform/vcs_sync/`, `core/platform/routes/vcs_sync.py`)**：
  - 仓库认证密码/Token 严格隔离保存在 Layer 2 私有保险箱且通过临时 `GIT_ASKPASS` / `svn --password-from-stdin` 传递，绝不写入 URL、命令行参数或 `.dataog.db`；严格校验仓库 URL、分支、相对路径与修订号防命令行参数注入，全部异常输出经凭据与私有路径双重脱敏。

### Changed
- **版本号同步发布 (`v4.5.0`)**：
  - 同步升级 `4.4.1 -> 4.5.0` 至 `app.py`、`core/app_kernel.py`、`core/platform/context.py`、`core/platform/plugin_sdk_exporter.py`、`static/index.html`、`static/js/ui/system_menu.js`、`CHANGELOG.md`、`README.md` 与 `AGENTS.md`（维持 `WORKSPACE_FORMAT_VERSION = "2.7.0"` 不变；新增 `tests/test_vcs_sync.py` 12 组 Git/SVN 真实子进程、HTTP Basic Auth、并发合并、回退、安全校验与 Node.js 前端端到端回归测试，全量 **167 项**自动化单元测试全绿）。

---

## [4.4.1] - 2026-12-03

> **内置默认桌面壁纸与系统 Logo 全面固化**：将指定风景画内置固化为全主题（自动/浅色/深色）与重置后的默认桌面壁纸，将指定 OG 盾徽图标内置固化为全系统默认 Logo（覆盖左上角菜单栏、离线授权门禁卡、关于弹窗、外观设置、默认 `/favicon.ico`、Windows `DataOG.exe` 7 尺寸 `.ico` 可执行图标及 4.0 插件 SDK 精简 UI 壳）。

### Changed
- **内置默认桌面壁纸 (`static/assets/default_wallpaper.jpg`, `static/css/tokens.css`, `static/css/workbench.css`, `static/index.html`, `static/js/main.js`, `static/js/views/settings_view.js`)**：
  - 内置 `static/assets/default_wallpaper.jpg` 并将 `tokens.css` 全部 4 处 `--wp-default`（浅色/深色/手动锁定）统一指向 `url("/assets/default_wallpaper.jpg")`；
  - 默认壁纸支持 `铺满`/`适应` 切换与 `has-photo-wallpaper` 高对比度桌面文字样式，外观预设名更新为「默认壁纸」。
- **内置默认系统 Logo 与多尺寸 Windows 图标 (`static/assets/default_logo.jpg`, `static/dataog.ico`, `static/js/core/dom.js`, `core/app_kernel.py`, `core/platform/plugin_sdk_exporter.py`)**：
  - 内置 `static/assets/default_logo.jpg` 并由 `static/assets/default_logo.jpg` 重新生成 7 尺寸（256/128/64/48/32/24/16 px，兼容 PNG+BMP DIB）`static/dataog.ico`；
  - `renderBrandMark()` 默认直接渲染 `DEFAULT_BRAND_LOGO_URL`（`/assets/default_logo.jpg`），`/favicon.ico` 在未自定义上传品牌图标时直接返回该默认 Logo 并附带 `Cache-Control: no-cache`；`run_smoke_test()` 与 4.0 插件 SDK UI 壳同步校验与携带 `static/assets/` 资源。
- **版本号同步发布 (`v4.4.1`)**：
  - 同步升级 `4.4.0 -> 4.4.1` 至 `app.py`、`core/app_kernel.py`、`core/platform/context.py`、`static/index.html`、`CHANGELOG.md`、`README.md` 与 `AGENTS.md`（维持 `WORKSPACE_FORMAT_VERSION = "2.7.0"` 不变；补充默认壁纸/系统 Logo/Favicon 重置断言，**155 项**自动化单元测试全绿）。

---

## [4.4.0] - 2026-12-02

> **桌面左上角 Apple 风格系统菜单 + 客户端内置一键式 4.0 Antigravity Plugin Init SDK 生成向导**：将平台 Init SDK 导出内核正式内置入 `core/platform/`（兼容源码 AST 与 PyInstaller 冻结态 `DataOG.exe` 运行时反射 `.pyi` 回退），在桌面左上角 `Data.O.G` 菜单接入 macOS 苹果风下拉菜单，支持「关于 Data.O.G」联系方式展示与「开发新工具…」可视化向导直接由浏览器下载开箱即用的 Antigravity 插件开发工作区 `.zip`；同步在生成工作区固化 Antigravity 自动执行铁律，让大模型主动包揽校验、单测、预览与打包闭环。

### Added
- **平台内置零漂移 Init SDK 导出引擎 (`core/platform/plugin_sdk_templates.py`, `core/platform/plugin_sdk_exporter.py`, `core/platform/routes/plugins.py`, `core/platform/schemas.py`)**：
  - 将 `tools/export_plugin_sdk.py` 与 `tools/sdk_templates.py` 核心逻辑收敛至 `core/platform/`（`tools/` 保留向后兼容薄包装），新增内存流封装 `export_plugin_sdk_zip_bytes(..., wrap_root_dir=True)`，并在 `sys.frozen=True` 下自动回退 `importlib` + `inspect.signature` 实时生成 `.dataog_sdk/stubs/core/platform/*.pyi` 类型桩，使 Windows 独立版 `DataOG.exe` 同样支持一键导出最新精确 SDK；
  - 新增 `GET /api/platform/plugins/sdk/meta`（返回预设 Dock 矢量图标、8 组线性渐变预设、默认作者署名与系统保留标识清单）与 `POST /api/platform/plugins/sdk/export`（支持 `PluginSdkExportPayload` 参数化校验并直返 `DataOG-Plugin-Init-<plugin_id>-v<version>.zip` 附件流）；
  - 参数化动态生成 `plugin.json`、`backend/`（支持可选工作区共享表 / 本机私有表及其自定义表名）、`frontend/`（支持预设图标/渐变、`order` 排序权重与 `reset_on_workspace_switch`）及对应 `tests/test_plugin.py`；并在生成包的 `AGENTS.md` 与 `SKILL.md` 固化「**开发者不会手动敲命令，Antigravity 须主动自动执行 `validate_plugin.py`、`unittest`、`dev_host.py` 与 `pack_plugin.py`**」铁律，支持注入用户初始业务目标 (`goal_brief`)。
- **macOS 桌面左上角 Apple 风格系统下拉菜单与交互向导 (`static/index.html`, `static/js/ui/system_menu.js`, `static/js/main.js`, `static/js/views/plugins_view.js`, `static/js/core/platform_api.js`, `static/js/core/state.js`, `static/css/workbench.css`)**：
  - 将左上角 `Data.O.G` 品牌按钮升级为 `SystemMenuController` 控制的 macOS 系统下拉菜单，未激活门禁下同样可用，提供：
    1. **关于 Data.O.G (`About Data.O.G`)**：展示版本、插件契约 ABI v4.0、授权摘要及作者信息（作者 `artxom`、联系电话 `131-6111-4561`、邮箱 `artxom@outlook.com`，均支持一键复制）；
    2. **开发新工具…**：弹出可视化配置弹窗（实时 Dock Squircle 图标预览、中文名、`plugin_id` 合法性与保留名实时校验、工作区/私有表按需勾选、需求摘要注入），提交后浏览器直接触发 `.zip` 下载，同时在「系统配置 → 应用插件」提供快捷入口；
    3. 分隔线后提供 **「显示桌面」** 与 **「管理应用插件」** 快捷操作。

### Changed
- **版本号同步发布 (`v4.4.0`)**：
  - 同步升级 `4.3.1 -> 4.4.0` 至 `app.py`、`core/app_kernel.py`、`core/platform/context.py`、`static/index.html`、`CHANGELOG.md`、`README.md` 与 `AGENTS.md`（维持 `WORKSPACE_FORMAT_VERSION = "2.7.0"` 不变；补充 2 组 API/冻结态回退/多组合打包/Node.js 前端菜单向导自动化测试，**155 项**自动化单元测试全绿）。

---

## [4.3.1] - 2026-12-02

> **XML 改写引擎安全防线、边界投影与交互式良构实时核验加固**：修复非相邻 JBO 属性类型同步误吞 `name`/`label` 补丁、MyBatis `<foreach>` SQL 条件子句漏改、带引号表名 `<include>` 宿主解析失效、JBO `<property name="from" value="O ..."/>` 隐式别名未展开等问题；以原生 `expat` 解析器回调封堵含引号 `>` 的内部 DTD 子集绕过与多根节点片段顶层杂散文本误放行，并为前端 XML 面板补齐勾选补丁后的实时 `DOMParser` 良构核验。

### Fixed
- **JBO 穿插属性类型补丁与隐式 `O` 别名 `from` 属性修复 (`modules/standard_migrator/xml_rewriter.py`)**：
  - 将 `_build_atomic_jbo_type_patch` 升级为 `_build_atomic_jbo_type_patches`：常规相邻 `type / length / scale` 维持单条原子补丁不变；当 `name`/`label` 等属性穿插在 `type` 与 `length`/`scale` 之间时按最大连续段分组生成非重叠补丁，彻底消除 `XML_TYPE_SPEC_SYNC` 吞噬 `XML_ATTR_RENAME` / `XML_LABEL_SYNC` 导致孤儿 `keyAttributes` 的隐患；
  - 修复 JBO `<property name="from" value="O LEFT JOIN ..."/>` 因设置 `synth_prefix` 导致隐式主表别名 `O` 未展开、关联条件列漏改的问题。
- **MyBatis `<foreach>` SQL 谓词与带引号表名 `<include>` 宿主解析修复 (`modules/standard_migrator/xml_rewriter.py`)**：
  - `_build_mybatis_virtual_sql` 精准区分纯参数列表循环（`IN (#{id})` 继续占位 `(NULL)`）与包含 SQL 谓词/表达式的 `<foreach>`，对后者递归展开确定性改写列名与类型表达式，消除静默漏改；
  - 扩展 MyBatis 宿主表/别名提取正则以兼容双引号（`"dwd"."t_cust"`）、反引号与方括号标识，确保 `<sql id="...">` 共享片段完整命中。
- **前端 XML 面板交互式良构状态实时核验 (`static/js/views/code_adjust/xml_rewrite_panel.js`)**：
  - 新增 `_evaluateLiveWellFormed`：在默认输出与无 `DOMParser` 环境下沿用后端 `expat` 权威结论，当用户在「逐条审校」手动反选/勾选补丁导致输出偏离初始结果时实时调用浏览器 `DOMParser`（叠加 XXE/内部 DTD 与多根节点顶层杂散文本守卫）动态刷新 `XML 良构 ✓ / XML 语法异常` 徽章。

### Security
- **原生 `expat` 回调封堵 DTD 内部子集绕过与片段顶层杂散文本 (`modules/standard_migrator/xml_rewrite_llm.py`, `xml_rewrite_mixin.py`)**：
  - 在 `_check_xml_well_formed_safe` 中接入 `expat` 原生 `StartDoctypeDeclHandler` (`has_internal_subset`)、`EntityDeclHandler`、`UnparsedEntityDeclHandler` 与 `NotationDeclHandler`，彻底封堵 `<!DOCTYPE root SYSTEM "a>b" [ ... ]>` 利用引号内 `>` 绕过正则的风险，并消除合法注释内文本误报；
  - 多根节点片段回退校验强制剥离 UTF-8 BOM 后检查 prolog，并通过 `StartElementHandler` / `EndElementHandler` / `CharacterDataHandler` 深度跟踪拦截顶层元素间非空白杂散文本（如 `<class a="1"/> GARBAGE <class b="2"/>`）及空片段，同时修复 BOM 前缀多 `<class>` 片段误报问题。

### Changed
- **版本号同步发布 (`v4.3.1`)**：
  - 同步升级 `4.3.0 -> 4.3.1` 至 `app.py`、`core/app_kernel.py`、`core/platform/context.py`、`static/index.html`、`CHANGELOG.md`、`README.md` 与 `AGENTS.md`（维持 `WORKSPACE_FORMAT_VERSION = "2.7.0"` 不变；补充 7 组深度回归与安全断言，**153 项**自动化单元测试全绿）。

---

## [4.3.0] - 2026-12-02

> **多方言 XML 映射/脚本智能改写引擎、库表元数据漂移比对与独立「4. 贯标后代码调整」工作台**：将 SQL 脚本改写从「2. 落标绑定与贯标」抽离并与全新 XML 映射/脚本改写合并升级为数据标准独立第 4 步「4. 贯标后代码调整」全宽双子工作台；新增纯标准库零 `lxml` 依赖的 Exact-Span 确定性 XML 改写与结构体检引擎（深度覆盖 Amarsoft JBO 实体及内嵌 SQL、MyBatis Mapper `<resultMap>` + SQL 桥接、Hibernate `.hbm.xml` 与通用 XML 兜底），配套可选「库表元数据漂移比对」与 `<class>` 级分批 AI 手术刀 6 道安全反幻觉门禁。

### Added
- **多方言 XML 精确 Span 确定性改写与结构体检引擎 (`modules/standard_migrator/xml_rewriter.py`)**：
  - 支持 `auto | jbo | mybatis | generic_xml` 四类 Profile 自动探测与手工指定，严禁使用破坏排版的 `ET.tostring()`，100% 保留原始 Windows `CRLF`、无尾随换行、多行折行、Tab 缩进、注释与自闭合风格；
  - **Amarsoft JBO 深度支持**：兼容双历史模板混排，按字段原风格同步 `attribute@name`、大小写不敏感同步 `keyAttributes`/`briefAttributes`（保留 `,` / `, ` 分隔且绝不剥离新标准名下划线）、以单条原子补丁 `XML_TYPE_SPEC_SYNC` 同步类型/长度/小数位（采用保守无扰动策略：`DECIMAL` 仅 `S > 0` 或原带 `scale` 才输出，`DATE` 保留原非空长度风格）、免疫列互换 (`a↔b`) 与多数据源冲突改名、支持多 Schema 同名表重合度消歧，并桥接改写 `<property name="query|where|from|groupby|select">` 内嵌 SQL（兼容实体转义与 `<![CDATA[...]]>`）；
  - **MyBatis Mapper 与通用 XML 扩展**：放行标准外部 `<!DOCTYPE mapper PUBLIC ...>`，确定性改写 `<resultMap>` / `<constructor>` 内的 `column` 与 `jdbcType`，通过虚拟 SQL ↔ 原始 XML 偏移投影表、CDATA 感知转义与 `<include refid>` 宿主表作用域关联复用 SQL 改写引擎；同步支持 Hibernate `.hbm.xml` 映射与通用 XML 最小封闭子树定位交由 AI 兜底；
  - **可选「库表元数据漂移比对 (`sync_with_metadata`)」模式与 8 类结构体检**：支持直接比对工作区 `meta_columns`/`meta_tables` 缓存自动发现并同步 DBA 线下贯标产生的类型/长度/主键漂移与失踪列（内置多连接缓存冲突防线）；内置陈旧孤儿 `keyAttributes`（大小写不敏感免误报）、重复 `<class>`/`<attribute>`（全部同步改写并标 `WARN` 仅提示不删）、表达式列名、属性格式瑕疵、非 UTF-8 声明告警/修正与 Java/显示模板联动提醒。
- **XML Stage 2 `<class>` 级分批 AI 手术刀、6 道门禁与服务端接口 (`modules/standard_migrator/xml_rewrite_llm.py`, `xml_rewrite_mixin.py`, `router.py`, `schemas.py`, `service.py`, `sql_rewrite_mixin.py`, `sql_rewriter.py`)**：
  - 常规贯标无热点 0 Token 短路；遇陈旧主键、表达式列、多 Schema 歧义、模糊失踪列或通用 XML 子树时，按完整 `<class>` / 语句块语义切片分批送审（≤5 块 / ≤180 行，带取消检测与进度回调）；
  - 建立逐条增量 6 道反幻觉与安全 XML 门禁（非空差异、长度膨胀防线、CRLF 精确锚定、纯标准库 `expat` 安全良构 XML 试应用并硬拦截 `<!ENTITY` 与内部 DTD 子集防 XXE、全 `<class>` 作用域白名单 + 反回退 + `keyAttributes` 存在性硬校验、结构节点与 CDATA 边界守卫），单条坏补丁精准拦截不连坐整批；
  - 新增 `POST /api/modules/standard_migrator/xml-rewrite/analyze`、`/upload`（GB18030/GBK 自适应解码）与 `/export-zip`（打包 `rewritten/`、`diffs/`、`XML_REWRITE_REPORT.md` 与 `XML_REWRITE_AUDIT.json`），在 `health_summary` 暴露基于 `_check_xml_well_formed_safe` 的 `well_formed` / `well_formed_error` 良构核验态；`/sql-rewrite/context` 同步返回 `metadata_cached_tables` 缓存表数。
- **独立第 4 步「4. 贯标后代码调整」全宽双子工作台 (`static/js/views/code_adjust_view.js`, `code_adjust/xml_rewrite_panel.js`, `code_adjust/rewrite_utils.js`, `standard_view.js`, `standard_migrator_view.js`, `sql_rewrite_panel.js`, `sql_code_box.js`, `migrator_api.js`, `apps/index.js`, `workbench.css`)**：
  - 「数据标准」顶栏升级为四步闭环：`1. 标准字典 → 2. 落标绑定与贯标 → 3. 跨环境比对 → 4. 贯标后代码调整`，采用 `[data-window-app="standard"] .win-titlebar` 非对称网格防止 1280px 视口顶栏按钮裁切；Step 2 剥离内嵌 SQL 改写并在「变更日志与回滚」提供「代码调整 →」快捷入口；
  - 「4. 贯标后代码调整」采用全宽无侧栏布局，在「SQL 脚本改写」与「XML 映射/脚本改写」间共享数据源、Checkpoint、离线 JSON 底座、引擎模式与 AI 模型配置；XML 面板支持 Profile 切换、「元数据漂移比对」开关、`XML 良构 ✓ / XML 语法异常` 徽章与 0ms 交互式补丁勾选重算；
  - 抽离公共 `rewrite_utils.js` 并将 Diff 算法升级为公共前后缀裁剪 + Myers Diff，彻底修复 700+ 行大文件 Diff 退化问题；参数化 `SqlCodeBox` 支持 `.xml` 下载；`apps/index.js` 更新 `standard` 摘要为 `字典 · 落标 · 比对 · 调码` 并注册 `code_adjust` / `sql_rewrite` / `xml_rewrite` 快捷路由（`StandardView.mount` 同时兼容 `tab` 与 `subMode`）。
- **自动化测试 (`tests/test_xml_script_rewriter.py`, `tests/test_sql_script_rewriter.py`)**：
  - 新增 8 组脱敏合成夹具与深度对抗回归测试，覆盖 JBO 双模板/CRLF/列互换/多库冲突/多 Schema 消歧、结构体检与内嵌 SQL、库表元数据漂移比对、MyBatis Mapper 与 Hibernate/通用 XML、Stage 2 `<class>` 分批 AI 与 6 道门禁、端到端 API/GBK 上传/良构核验/ZIP 导出、Phase-2 长位移前后端一致投影，以及 Step 4 前端零 XSS/大文件 Diff/路由与良构徽章 Node.js 运行时验证，总自动化测试增至 **153 项**。

### Changed
- **版本号同步发布 (`v4.3.0`)**：
  - 同步升级 `4.2.1 -> 4.3.0` 至 `app.py`、`core/app_kernel.py`、`core/platform/context.py`、`static/index.html`、`CHANGELOG.md`、`README.md` 与 `AGENTS.md`（严格维持 `WORKSPACE_FORMAT_VERSION = "2.7.0"` 不变；**153 项**自动化单元测试全绿）。

---

## [4.2.1] - 2026-12-01

> **目录树 Schema「忽略其他」快捷操作与全平台统一可拖拽左侧边栏规范**：在目录树 Schema 行「忽略」按钮旁新增「忽略其他」（一键仅保留当前 Schema，隐藏其余全部可见 Schema，支持在搜索过滤状态下使用）；抽离公共组件 `SidebarResizer` 并统一落地至「数据探查」「数据落标」「系统配置」「AI 助手」全部左侧边栏，且写入项目工程规范确保后续所有左侧栏界面保持一致体验。

### Added
- **Schema 行「忽略其他」一键专注与数据探查目录树全对齐 (`static/js/ui/database_tree.js`, `static/js/views/standard_migrator_view.js`, `static/js/views/sql_console_view.js`, `static/css/workbench.css`)**：
  - 在 `DatabaseTree` Schema 行悬停/聚焦操作区 `.tree-schema-actions` 中，于「忽略」旁新增「忽略其他」按钮（当该连接存在多于 1 个可见 Schema 时显示；不悬停时零占位不挤压长 Schema 名称，搜索筛选后依然可一键忽略该连接下其余全部 Schema）；
  - 为「数据探查」(`SqlConsoleView`) 的左侧目录树同步接入「忽略」「忽略其他」及「已忽略 N 个 Schema · 管理」模态恢复弹窗 (`openIgnoredSchemasModal`)，与「数据落标」及 Layer 3 `.dataog.db` 工作区完全共享同一份忽略清单。
- **全平台统一左侧栏拖拽调宽组件 (`static/js/ui/sidebar_resizer.js`)**：
  - 抽离零业务耦合公共组件 `SidebarResizer`，统一支持指针拖拽调宽（自动限制不超过容器 55%）、双击恢复默认宽度、键盘无障碍调节 (`ArrowLeft`/`ArrowRight`/`Home`/`Enter`/`0`) 及分模块 `localStorage` 持久化；
  - 全面落地至「数据探查」（SQL 与 AI 探查双模共享并随显隐开关联动）、「数据落标」（复用并保持既有存储键兼容）、「系统配置」与「AI 助手」全部左侧栏，并在 `AGENTS.md` 固化为所有后续左侧栏界面的统一工程规范。
- **自动化测试 (`tests/test_data_editor.py`)**：
  - 新增 `test_sidebar_resizer_and_ignore_other_schemas_ui_via_node`，通过 Node.js 真实验证「数据探查」「系统配置」「AI 助手」的 `SidebarResizer` 拖拽/双击/键盘/显隐与 `DatabaseTree` 搜索筛选态「忽略其他」全链路，总自动化测试增至 **145 项**。

### Changed
- **版本号同步发布 (`v4.2.1`)**：
  - 同步升级 `4.2.0 -> 4.2.1` 至 `app.py`、`core/app_kernel.py`、`core/platform/context.py`、`static/index.html`、`CHANGELOG.md`、`README.md` 与 `AGENTS.md`（严格维持 `WORKSPACE_FORMAT_VERSION = "2.7.0"` 不变；**145 项**自动化单元测试全绿）。

---

## [4.2.0] - 2026-12-01

> **数据探查全面升级：DBeaver 风格在线数据编辑工作台、跨库/分布式四级智能行定位、4 位随机数字验证码二次确认与本地私有回滚日志**：彻底补齐「数据探查」编辑与浏览短板，支持表预览与任意单表 `SELECT` 直接双击修改、新增/复制/标记删除行、顶部快速 `WHERE`/`ORDER BY` 筛选与服务端分页；针对无主键及分布式集群表建立四级智能唯一键定位链 + 单行精确守卫原子事务回滚；涉及 `INSERT`/`DELETE` 或一键在线回滚时强制弹出 4 位数字验证码二次确认，并在 Layer 2 本地私有保险箱留存完整前后值快照与精准逆向回滚脚本。

### Added
- **跨库唯一索引元数据采集与原子事务支撑 (`core/platform/models.py`, `metadata_hub.py`, `driver_manager.py`, `storage/schema.py`, `storage/platform_repos.py`)**：
  - `TableMeta` 新增 `unique_keys`（幂等演进 `meta_tables.unique_keys_json`，严格维持 `WORKSPACE_FORMAT_VERSION = "2.7.0"`），跨 PG/DWS/Kingbase（兼容 PG 9.2 `pg_index.indkey` 并排除部分索引与表达式索引）、MySQL/OceanBase/TiDB/Doris/StarRocks（`information_schema.STATISTICS`）、SQLite（`PRAGMA index_list`）与自定义 JDBC（`DatabaseMetaData.getIndexInfo`）全面采集唯一索引；
  - `JdbcConnectionAdapter` 新增 `set_autocommit()` 以统一支撑 JDBC 多语句原子事务写提交与回滚。
- **跨数据库/分布式四级智能行定位与在线编辑引擎 (`modules/data_explorer/data_editor_sql.py`, `data_editor_service.py`, `router.py`, `schemas.py`)**：
  - **单表 `SELECT` 词法分析器**：自动识别单表查询启用在线编辑，对多表 `JOIN` / `GROUP BY` / `DISTINCT` / `UNION` / CTE / 子查询 / 聚合函数 / 视图自动降级为只读并说明原因；
  - **四级行定位优先级链**：`主键 PK → 最小全非空唯一键 UK → 物理/分布式系统行号（DWS 分布式行存 (xc_node_id, tableoid, ctid) / PG·Kingbase (tableoid, ctid) / Oracle·DM8 ROWID / SQLite rowid）→ 全字段快照匹配`，单表查询支持静默附带隐藏定位列（失败无感回退原 SQL、结果剥离零污染），并支持用户手动指定自定义「虚拟唯一键」；
  - **严格单行精确守卫 + 整批原子事务回滚**：无强键语句及非事务 OLAP 库写前先做 `SELECT COUNT(*)` 预检，每条 `UPDATE`/`DELETE` 强制校验 `affected_rows == 1`，任一行命中 `0` 行或 `>1` 行立即整批 `ROLLBACK` 并返回冲突行定位；DWS 分布键锁定禁止原地 `UPDATE`（允许新增行填写），新增行留空的 `DEFAULT`/自增列自动省略并捕获生成主键，`BLOB/BYTEA` 截断字段自动只读保护；
  - **分级确认与 4 位纯数字验证码门禁**：纯 `UPDATE` 点保存直提；包含任一 `INSERT` / `DELETE` 或执行「一键回滚」时，后端独立校验一次性 4 位随机数字验证码（5 分钟 TTL、作用域绑定、防重放与错误次数熔断）；
  - **Layer 2 本地私有库变更审计日志与一键在线回滚**：新增 `explorer_edit_batches` 与 `explorer_edit_items`（物理隔离于私有保险箱，绝不随 `.dataog.db` 团队工作区导出，同步写摘要到 `execution_logs`），记录每行 `before_row`/`after_row`、正向 SQL 与 LIFO 精确逆向回滚 SQL（PG/DWS MVCC `UPDATE` 回滚自动规避失效 `ctid`），支持一键原子在线回滚并防重复回滚。
- **macOS 风格在线数据编辑工作台与变更日志 UI (`static/js/views/explorer/*`, `sql_console_view.js`, `explorer_api.js`, `workbench.css`)**：
  - 新增顶部快速 `WHERE` / `ORDER BY` 筛选栏与跨库服务端分页条、定位策略徽章与「只读保护锁」开关；
  - 打造 Light/Dark 双色适配的脏态视觉高亮：已修改单元格琥珀底色+角标+悬停 `旧值 → 新值` 对比、新增行翠绿状态条、待删行珊瑚红删除线、冲突行红框高亮；行内编辑明确区分 `NULL` / `(空串)` / `DEFAULT` 并支持 `Tab`/`Enter`/`Esc`/`⌘S` 键盘工作流；底部毛玻璃悬浮变更暂存条提供「预览 SQL」「全部撤销」「提交保存」；
  - 新增「变更日志」独立页签，支持按当前表/当前连接/全部连接筛选、展开逐行字段 Diff、复制/下载 `.sql` 回滚脚本与 4 位数字验证码保护的一键在线回滚。
- **自动化测试 (`tests/test_data_editor.py`)**：
  - 新增 4 组全链路回归测试，覆盖单表分析/注入防线、DWS/PG/Oracle/MySQL 分布式与多方言定位及分布键拦截、分页筛选/纯 UPDATE 直提/INSERT+DELETE 4 位验证码/重复行冲突原子回滚/工作区导出零泄露/一键在线回滚，以及前端零 XSS 与 Node.js 网格交互状态测试，总测试增至 **144 项**。

### Changed
- **版本号同步发布 (`v4.2.0`)**：
  - 同步升级 `4.1.1 -> 4.2.0` 至 `app.py`、`core/app_kernel.py`、`core/platform/context.py`、`static/index.html`、`CHANGELOG.md`、`README.md` 与 `AGENTS.md`（严格维持 `WORKSPACE_FORMAT_VERSION = "2.7.0"` 不变；**144 项**自动化单元测试全绿）。

---

## [4.1.1] - 2026-12-01

> **PgSQL 分区子表聚合收敛、工作区可导出忽略 Schema 清单与「2. 落标绑定与贯标」全筛选页签排序修复**：解决 PostgreSQL 分区子表在目录与落标工作中被拆分为大量独立表的问题；新增连接级人工忽略 Schema 清单（持久化于 Layer 3 共享工作区并完整随 `.dataog.db` 导出/导入/增量合并）；彻底修复「2. 落标绑定与贯标」中切换到「未落标」「仅差注释」「部分落标」「未绑标」等具体筛选页签后列头排序失效的问题。

### Added
- **连接级人工忽略 Schema 清单与 Layer 3 工作区持久化/导出 (`core/platform/models.py`, `storage/schema.py`, `storage/platform_repos.py`, `workspace_hub.py`, `connection_hub.py`, `routes/data_sources.py`)**：
  - 在 Layer 3 共享工作区 `connection_topology` 表幂等新增 `ignored_schemas_json` 列（严格保持 `WORKSPACE_FORMAT_VERSION = "2.7.0"` 前后向无损兼容），新增 `PUT /api/platform/connections/{connection_id}/ignored-schemas` 接口并支持在连接创建/编辑表单中维护；
  - 忽略清单自动随 `.dataog.db` 工作区导出、导入、克隆及引导式增量合并流转（`supplement` 模式按端点指纹做大小写不敏感并集合并，`newer`/`overwrite` 按策略同步，继续严守零密码导出红线）；
  - 全链路静默屏蔽已忽略 Schema：涵盖 `MetadataHub.get_catalog_tree` / `refresh_catalog`（SQL 层即跳过扫描，避免消耗 3000 表上限）/ `search_objects`、`StandardCatalog.get_connection_binding_stats`、全库落标核验、对照模板预填与离线 HTML/Excel 报告，恢复忽略后原本地缓存可即时重新显现；
  - 前端在 `DatabaseTree` Schema 行悬停新增一键「忽略」与底部「已忽略 N 个 Schema · 管理」快捷入口，在「2. 落标绑定与贯标 → 对标设置」抽屉新增「忽略 Schema 清单」标签化管理区（支持下拉快选、手动输入、单条 `×` 恢复与全部恢复），并在「数据源连接」表单与卡片同步展示。
- **自动化测试 (`tests/test_platform.py`, `tests/test_workspace_separation.py`, `tests/test_modules_and_api.py`)**：
  - 新增 `test_pg_partition_child_exclusion_and_ignored_schemas_filtering`、`test_ignored_schemas_workspace_export_import_and_merge` 与 `test_migrator_bindings_and_queue_sorting_across_filters_and_ignored_ui_via_node`，覆盖原生 PG10+/旧版兼容/PG JDBC/从库读取分区剔除、忽略 Schema 工作区导出导入合并，以及 Node.js 真实 DOM 排序与忽略交互验证，总自动化测试增至 **140 项**。

### Fixed
- **PgSQL 分区子表不再单独展示为独立表 (`core/platform/metadata_hub.py`, `core/dws_engine.py`)**：
  - 原生 PG/DWS/Kingbase 目录探查 (`_probe_pg_dws_catalog`) 与「从库读取」(`load_tables_from_database`) 动态探测 `pg_class.relispartition` 列存在性，联合 `NOT COALESCE(c.relispartition, false)` 与 `NOT EXISTS (SELECT 1 FROM pg_catalog.pg_inherits ...)` 精准剔除所有声明式子分区、多级子分区与传统继承子分区，仅保留声明式分区父表 (`relkind='p'`) 与常规表/视图/物化视图，同时 100% 兼容无 `relispartition` 列的 DWS/openGauss/旧版 PG；刷新目录时自动清退历史缓存的分区子表；
  - PG 系 JDBC 探查 (`_probe_jdbc_catalog` / `_probe_jdbc_table`) 同步纳入 `PARTITIONED TABLE` 父表识别并按 `pg_inherits` 过滤子分区。
- **修复「2. 落标绑定与贯标」在具体筛选页签下排序不生效问题 (`static/js/ui/data_grid.js`, `static/js/views/standard_migrator_view.js`)**：
  - 增强 `DataGrid` 支持列级 `sortCompare` / `sortValue` / `defaultSortAsc`、`aria-sort` 状态标注与空字符串沉底；
  - 修复「字段落标绑定与核验」默认未标记 `# ▲` 导致首次点击 `#` 无变化、切换「未落标 / 部分落标 / 仅差注释 / 已落标 / 未绑标」后所有行 `compliance_status` 相同导致点击「落标核验结果」完全僵死、以及「未绑标」点击「绑定数据标准」无响应的问题：现为全部可排序列提供分层语义比较器（`落标核验结果` 在同状态内按失败维度严重度「改名+改类型 → 改名 → 改类型 → 差注释」与差异明细排序），并同步升级「贯标改造执行队列」在「待改 / 整表重建 / L1~L4」等筛选下的 `库表`、`策略`、`危险等级`、`状态` 排序体验。

### Changed
- **版本号同步发布 (`v4.1.1`)**：
  - 同步升级 `4.1.0 -> 4.1.1` 至 `app.py`、`core/app_kernel.py`、`core/platform/context.py`、`static/index.html`、`CHANGELOG.md`、`README.md` 与 `AGENTS.md`（严格维持 `WORKSPACE_FORMAT_VERSION = "2.7.0"` 不变；**140 项**自动化单元测试全绿）。

---

## [4.1.0] - 2026-11-27

> **SQL 脚本改写引擎补齐基于通用 ANSI 标准 SQL 的 L2/L3 类型转换自动改写能力**：在原有字段改名精准底座之上，全面实现跨类型字段变更（字符 ↔ 数值 / 日期 / 时间戳 / 布尔及精度调整）的十大高发场景确定性双向改写，优先输出跨库通用的标准 SQL（`CAST(... AS VARCHAR|INTEGER|BIGINT|DECIMAL(p,s)|DATE|TIMESTAMP|BOOLEAN)`、`IS NULL` / `IS NOT NULL`、`= NULL`、`CAST('YYYY-MM-DD' AS DATE)` 等），并同步支持前端策略开关、交互合成与自动化校验。

### Added
- **通用 ANSI 标准 SQL 类型转换确定性改写引擎 (`modules/standard_migrator/sql_rewriter.py`)**：
  - 新增 `RewriteOptions.rewrite_type_expressions: bool = True` 与 `to_ansi_cast_type()` 通用标准类型归一化器（输出 `VARCHAR`、`INTEGER`、`BIGINT`、`SMALLINT`、`DECIMAL(p,s)`、`REAL`、`DOUBLE PRECISION`、`DATE`、`TIMESTAMP`、`BOOLEAN`）；
  - 新增 Phase-1 / Phase-2a 确定性组合发射器 (`_emit_span_or_phase2_patch`)，支持同一列同时发生「改名 + 类型表达式包裹」时先改名后包裹且 0 字节错位、二次运行 100% 幂等；
  - 全面覆盖十大类型转换场景：
    1. 正/反向字面量比较与空字符串谓词（`WHERE col = ''` → `IS NULL`、`'' <> col` → `col IS NOT NULL`，严格区分 `UPDATE SET col = ''` → `= NULL`；数字/字符串互转、`'YYYYMMDD'`/`'YYYY-MM-DD HH:MM:SS'` 转标准 `CAST(... AS DATE|TIMESTAMP)`、`DATE 'YYYY-MM-DD'` 转字符串及 `MEDIUM` 前导零/布尔/非数字保护）；
    2. `[NOT] IN (...)` 与 `[NOT] BETWEEN e1 AND e2` 列表/范围边界逐项改写（`NUMERIC → STRING` 的 `BETWEEN` 因字典序语义变化标为 `MEDIUM` 待审）；
    3. `COALESCE` / `NVL` / `IFNULL` / `ISNULL` 同伴默认参数自动对齐（如 `COALESCE(col, '')` → `0`、`NVL(col, 0)` → `'0'`）；
    4. 字符串函数（`TRIM`/`UPPER`/`SUBSTR`/`CONCAT` 等）、`[NOT] LIKE`/`ILIKE` 与 `||` 拼接自动包裹 `CAST(col AS VARCHAR)`；
    5. 数值聚合/数学函数（`SUM`/`AVG`/`ROUND` 等）与算术运算自动包裹 `CAST(col AS <ANSI_NUMERIC>)`；
    6. 显式强转简化与精度同步（`TYPE_CAST_SIMPLIFY`, `MEDIUM`：简化单参 `TO_NUMBER`/`TO_CHAR`/`CAST`/`::`，同步陈旧 `CAST(col AS DECIMAL(10,2))`，严格保护带格式掩码双参 `TO_CHAR(dt, 'YYYY-MM')`）；
    7. 跨类型 `JOIN ON` 等值对齐（`TYPE_JOIN_CAST`, `MEDIUM`）与 PL/pgSQL `DECLARE` 局部变量类型同步（`TYPE_VAR_REWRITE`, `MEDIUM`）；
    8. `INSERT INTO tbl (cols) VALUES (...)` 按列位对齐字面量改写（`UPDATE SET` 亦修复 L1+L2 复合变更漏触发缺陷）；
    9. `CREATE TABLE ... DEFAULT <lit>` 默认值字面量同步（`TYPE_DEFAULT_REWRITE`）。
- **轻量大模型热点提示词协同与接口开关 (`modules/standard_migrator/sql_rewrite_llm.py`, `schemas.py`, `router.py`, `sql_rewrite_mixin.py`)**：
  - 全链路透传 `rewrite_type_expressions` 选项，Stage 2 提示词约束模型优先采用通用 ANSI 标准 SQL，并扩充 `_SAFE_SQL_CAST_WORDS` 标准 SQL 类型与 `CASE`/`IS`/`NULL` 白名单；已由 Stage 1 `HIGH` 置信度完全修复的热点自动标为 `needs_llm=False`（继续保持 0-Token 短路）。
- **前端工作台与双端合成对齐 (`static/js/views/standard_migrator/sql_rewrite_panel.js`)**：
  - 新增 8 种类型改写补丁标签、「改写策略」弹窗内标准 SQL 类型转换自动改写开关，以及 Phase 1 → Phase 2a（确定性类型包裹）→ Phase 2b（LLM 微切片）三步严格同序前端补丁合成器。
- **自动化测试 (`tests/test_sql_script_rewriter.py`)**：
  - 新增 `test_ansi_standard_sql_type_conversion_rewriting`，端到端覆盖十大类型转换场景、幂等性、0-Token 短路、`rewrite_type_expressions` 开关、Node.js 前后端合成一致性及 API 透传，总自动化测试增至 **137 项**。

### Changed
- **版本号同步发布 (`v4.1.0`)**：
  - 同步升级 `4.0.0 -> 4.1.0` 至 `app.py`、`core/app_kernel.py`、`core/platform/context.py`、`static/index.html`、`CHANGELOG.md`、`README.md` 与 `AGENTS.md`（严格维持 `WORKSPACE_FORMAT_VERSION = "2.7.0"` 不变；**137 项**自动化单元测试全绿）。

---

## [4.0.0] - 2026-11-27

> **Data.O.G 4.0 操作系统化插件平台与 Antigravity Init SDK**：将 Data.O.G 微内核底座升级为支持外部独立开发、加密签名封包与零侵入拼插的操作系统级平台；新增 `DGAP` 加密签名 `.dogapp` 插件包格式、Layer 2 `<private_root>/rt_plg/` 插件仓、单插件启动故障隔离自愈、`--dev-plugin` 开发态热挂载、「系统配置 → 应用插件」管理中心，以及零漂移 `tools/export_plugin_sdk.py` 一键生成可独立运行的 Antigravity Init 工作区启动包。

### Added
- **`.dogapp` (`DGAP`) 插件加密签名协议与合约校验核心 (`core/platform/plugin_package.py`)**：
  - 采用独立 `DGAP` 魔数头与 `DataOG-Plugin-v1:` 域隔离（严格防止 `DGP2` 系统更新包跨协议重放），复用 Ed25519 双重签名 + BLAKE2b-512-CTR + HMAC-SHA256 加密混淆封装，外层标准 `.zip` 零明文源码/脚本（兼容银行邮件网关）；
  - 强校验 `plugin.json` (`schema_version=1`, `api_version="4.0"`, 保留 `plugin_id`/表名隔离, SemVer 平台兼容上下限) 并硬拦截 `.pyd`/`.so`/`.dylib`/`.dll`/`.exe` 等二进制扩展。
- **运行时插件中枢与故障隔离装载器 (`core/platform/plugin_hub.py`)**：
  - 管理 Layer 2 私有插件仓 (`<private_root>/rt_plg/`)，支持「系统配置 → 应用插件」上传与 `<install_dir>/plugins/` 目录自动吸纳；
  - 以 `dataog_plugins.<plugin_id>` 隔离命名空间加载插件 `MODULE_SPEC` 与纯 Python `vendor/`；
  - 启动期单插件异常自动隔离 (`quarantined`) 并回滚脏路由/模块，绝不拖垮底座或五大系统预装应用；支持版本回退、启停控制、开发态免签 `--dev-plugin` 目录热挂（冻结态严格拒绝）与卸载默认保留业务表/可选安全清表 (`PlatformStateStore.drop_plugin_tables`，硬白名单保护平台内建表)。
- **底座与前端插件生态接入 (`core/platform/routes/plugins.py`, `core/app_kernel.py`, `static/js/views/plugins_view.js`, `static/js/core/app_registry.js`)**：
  - 新增 `/api/platform/plugins/*` 8 个全量 Gate 2 保护端点及 `/plugins/{plugin_id}/{asset_path}` 安全静态资源路由（`realpath` 防穿越、`no-store` 与 `nosniff`）；
  - `loadExternalPluginApps` 在登录引导后按需动态挂载外部插件桌面入口；新增「系统配置 → 应用插件」管理面板（100% 安全 DOM 工厂 + `<dialog>` 验签安装确认与卸载清表确认）。
- **零漂移 Antigravity Init SDK 一键导出器 (`tools/export_plugin_sdk.py`, `tools/sdk_templates.py`, `docs/PLUGIN_SDK_4_0.md`)**：
  - 直接内省真实底座源码与前端导出生成 `.dataog_sdk/stubs/core/platform/*.pyi`、`frontend_api.d.ts` 与 `CONTRACT.md`；
  - 内嵌精简版真实 UI 壳 (`ui_shell/`)、零主仓依赖的双库 SQLite + `conn_demo_sqlite` 离线双轨开发宿主 (`dev_host.py`)、AST/XSS/ASGI 强合约校验器 (`validate_plugin.py`)、无内嵌私钥加密签名打包器 (`pack_plugin.py`) 及 Antigravity `AGENTS.md` + `dataog-plugin-dev` Skill。
- **自动化测试增强 (`tests/test_plugin_platform.py`)**：
  - 新增 6 项端到端回归测试，覆盖脱离主仓 `PYTHONPATH` 的 Init SDK 导出/校验/单测/打包闭环、真实安装重启与 `.dataog.db` 工作区流转、篡改/DGP2 重放/二进制/保留 ID 拦截、故障隔离自愈与回退清表保护、`--dev-plugin` 与冻结态拦截、以及前端 Node.js 动态加载与零 XSS 检查（总测试数增至 **136 项**）。

### Changed
- **版本号同步发布 (`v4.0.0`)**：
  - 同步升级 `3.7.1 -> 4.0.0` 至 `app.py`、`core/app_kernel.py`、`core/platform/context.py`、`static/index.html`、`CHANGELOG.md`、`README.md` 与 `AGENTS.md`（严格维持 `WORKSPACE_FORMAT_VERSION = "2.7.0"` 不变；**136 项**自动化单元测试全绿）。

---

## [3.7.1] - 2026-11-26

> **SQL 脚本自动改写双引擎安全与方言边界深度加固**：封堵轻量模型局部补丁语句/注释/高危 DDL·DML 关键字注入绕过漏洞，修复 MySQL `#` 注释、Oracle `/` 块结束符、SELECT 表达式别名遮蔽、函数/部分索引与跨表外键 `REFERENCES` 漏改缺陷，并修复前端 GB18030/GBK 上传乱码与多标签页状态串扰问题。

### Security
- **轻量大模型手术刀反幻觉门禁反注入加固 (`modules/standard_migrator/sql_rewrite_llm.py`)**：
  - 收缩 `_SAFE_SQL_CAST_WORDS` 白名单，新增 `_FORBIDDEN_LLM_ADDED_KEYWORDS` 强制拦截局部补丁新引入 `DROP` / `TRUNCATE` / `DELETE` / `ALTER` / `CREATE` / `GRANT` / `REVOKE` / `UNION` / `EXECUTE` 等语句级或高危关键字；
  - 加固 `_check_balanced_syntax()`：同步校验双引号平衡与未闭合 `/*` 块注释，并严禁 AI 局部补丁注入新的语句分隔符 `;` 或 `--` / `/*` SQL 注释截断原脚本。

### Fixed
- **确定性词法/作用域改写方言与 DDL 边界修复 (`modules/standard_migrator/sql_rewriter.py`)**：
  - 支持 MySQL / Doris / StarRocks / TiDB 行首及分号后 `#` 单行注释（同时完整保留 PostgreSQL JSONB `#>` / `#>>` / `#-` 运算符），修复 `#` 注释吞噬整条后续 SQL 的问题；
  - 支持 Oracle / DWS 存储过程块尾独立成行的 `/` 结束符切分，修复 `/` 后紧邻 SQL 语句被忽略的问题；
  - 保护 `GROUP BY` / `HAVING` / `ORDER BY` 中引用显式 `SELECT` 表达式别名的未限定标识符（`WHERE` 仍正常改名），防止 `SELECT TRIM(a.old_col) AS old_col ... GROUP BY old_col` 被误改为 `GROUP BY new_col` 破坏分组语义；
  - 补齐函数索引 / `INCLUDE (...)` / 部分索引 `WHERE` 谓词改写、子表 `CREATE TABLE` 跨表 `FOREIGN KEY ... REFERENCES <parent> (col)` 改写，以及 MySQL/Doris 行内 `COMMENT '...'` 在 `rewrite_comments=True` 下的同步更新。
- **「SQL 脚本改写」前端多标签与编码兼容修复 (`static/js/views/standard_migrator/sql_rewrite_panel.js`)**：
  - 新增 `decodeFileWithFallback()`：浏览器上传/拖拽 `.sql` 与 `.json` 时优先按严格 UTF-8（自动剥离 BOM）解码，遇到 GB18030/GBK 字节流自动回退解码，消除中文注释乱码，并在文件选择器补全 `.pck,.bdy` 扩展名；
  - 修复重传非首个已存在同名标签页时焦点错误跳回首个标签页、切至未分析空白新标签页误展示其他脚本 Diff 与下载错文件，以及关闭标签页后 `.zip` 导出仍残留已删脚本结果的缺陷。
- **自动化测试增强 (`tests/test_sql_script_rewriter.py`)**：
  - 新增 `test_hardening_mysql_oracle_ddl_alias_shadow_and_llm_injection_defense` 并扩展 Node.js 前端运行时校验，覆盖上述全部后端安全/方言与前端编码/多标签回归场景（总测试数增至 **130 项**）。

### Changed
- **版本号同步发布 (`v3.7.1`)**：
  - 同步递增 `3.7.0 -> 3.7.1` 至 `app.py`、`core/app_kernel.py`、`core/platform/context.py`、`static/index.html`、`CHANGELOG.md`、`README.md` 与 `AGENTS.md`（严格维持 `WORKSPACE_FORMAT_VERSION = "2.7.0"` 不变；**130 项**自动化单元测试全绿）。

---

## [3.7.0] - 2026-11-26

> **「2. 落标绑定与贯标」基于字段变更历史的 SQL 脚本自动调整（双引擎：确定性词法作用域底座 + 轻量大模型手术刀增强）**：打通 v3.6.0 共享工作区结构化变更日志与下游存量 SQL 脚本治理闭环，零 Token 精准 Span 改写字段名/DDL 类型/注释并输出 L2 类型冲突与 L3 缩精度影响雷达，同时支持按需调度廉价轻量模型（如 `DeepSeek-v4-flash` / `gemini-flash`）对歧义列、跨类型表达式、动态 SQL 与 `JOIN USING` 微切片给出经五道反幻觉门禁校验的局部手术刀补丁。

### Added
- **Stage 1 纯确定性 SQL 词法/作用域改写底座与静态类型影响雷达 (`modules/standard_migrator/sql_rewriter.py`)**：
  - 零外部依赖、0 Token、100% 精准 Span 替换：完整保留原始缩进、CRLF/LF 换行、注释与双引号/反引号/方括号风格，绝不误改字符串字面量、注释或函数名；支持自动解包 PL/pgSQL / DWS 过程体 `$$...$$` 并识别 `DECLARE` / `FOR LOOP` 局部作用域变量防误改；
  - 深度嵌套作用域解析：覆盖 `WITH [RECURSIVE]` 多层 CTE（可选 `propagate` 透传或 `preserve_alias` 保留旧列别名）、`FROM/JOIN` 别名、逗号连接、派生表与相关子查询、`UNION/INTERSECT/EXCEPT`（含末段 `ORDER BY`）、`INSERT`/`UPDATE`/`DELETE`/`MERGE`/`UPSERT`/`CREATE TABLE`/`CHECK`/`GENERATED`/`CREATE INDEX`/`COMMENT ON COLUMN`，兼容 `A→B→C` 历史中间名折叠、列互换（`a↔b`）与二次执行幂等性；
  - 静态 L2/L3 影响雷达：精准识别字面量类型冲突、函数参数不兼容、`NVL/COALESCE` 默认值冲突、`CAST/::` 强转复核、跨类型 JOIN 预警、L3 缩精度写入截断风险、`JOIN USING` 单侧改名冲突、动态 SQL 字符串命中、`SELECT *` 输出结构变化及 `ALTER TABLE` 历史脚本复核。
- **Stage 2 轻量大模型手术刀级混合增强与五道反幻觉门禁 (`modules/standard_migrator/sql_rewrite_llm.py`)**：
  - 面向廉价轻量模型（优先推荐已就绪 `lightweight` 档模型如 `DeepSeek-v4-flash`）：无待决热点时 0-Token 短路不发起远端调用；有热点时仅提取周边 ±8 行微切片，以 `temperature=0.0`、`thinking_mode="off"` 输出结构化 JSON 局部补丁（`TYPE_ADAPT` / `AMBIGUOUS_RENAME` / `DYNAMIC_SQL` / `USING_REWRITE` / `ALIAS_FIX`）；
  - 五道确定性反幻觉门禁：逐条核验原始片段 verbatim 定位、禁止撤回高置信确定性改名、目标列与安全函数白名单校验、引号/括号语法平衡校验及替换膨胀上限校验；全量标注 `source="LLM"` 与改写理由供审校。
- **服务层混入、API 端点与多文件批量改写/审计包导出 (`modules/standard_migrator/sql_rewrite_mixin.py`, `router.py`, `schemas.py`, `service.py`)**：
  - 支持直接消费当前共享工作区变更台账、按 Checkpoint 起点增量切片，或导入离线 `changelog.json` 净映射底座；
  - 新增 `GET /sql-rewrite/context`、`POST /sql-rewrite/analyze`、`POST /sql-rewrite/upload`（单次支持最多 50 份、单文件上限 4MB 的 `.sql`/`.ddl`/`.prc`/`.fnc`/`.vw`/`.hql`/`.plsql` 等多编码脚本）与 `POST /sql-rewrite/export-zip`（一键打包改写后 SQL、Unified Diff 与改写审计清单）。
- **「2. 落标绑定与贯标」第 4 个子页签「SQL 脚本改写」(`static/js/views/standard_migrator/sql_rewrite_panel.js`, `standard_migrator_view.js`, `migrator_api.js`, `workbench.css`)**：
  - 提供单脚本粘贴与多文件批量上传双入口、数据源/Checkpoint 起点与「确定性模式 / 轻量 AI 混合增强」切换、置信度/来源/风险筛选、交互式逐条补丁勾选（前端实时重算 Unified Diff 与最终 SQL，零 `innerHTML`）、影响雷达定位及 `.sql` / `.zip` 审计包一键下载。
- **自动化单元测试 (`tests/test_sql_script_rewriter.py`)**：
  - 新增 6 项深度自动化测试，覆盖确定性作用域/CTE/DML/DDL/列互换与幂等性、L2/L3 影响雷达与动态 SQL、轻量模型 0-Token 短路与五道反幻觉门禁、工作区/Checkpoint/上传/ZIP 端到端 API、前端安全语法与 Node.js 运行时补丁合成，以及复杂方言/CRLF/对抗性护栏回归（总测试数增至 **129 项**）。

### Changed
- **版本号同步发布 (`v3.7.0`)**：
  - 同步递增 `3.6.0 -> 3.7.0` 至 `app.py`、`core/app_kernel.py`、`core/platform/context.py`、`static/index.html`、`CHANGELOG.md`、`README.md` 与 `AGENTS.md`（严格维持 `WORKSPACE_FORMAT_VERSION = "2.7.0"` 不变；**129 项**自动化单元测试全绿）。

---

## [3.6.0] - 2026-11-26

> **「2. 落标绑定与贯标」四级危险程度分级标色、共享工作区结构化变更日志与 Checkpoint 一键回滚（Phase 1）**：为高风险数据库直连贯标操作建立事前分级标色拦截与事后可追溯、可打点、可逆序一键回滚的安全保护体系，并将净列映射变更台账沉淀至 Layer 3 共享工作区作为下期 SQL 智能落标改写底座。

### Added
- **四级危险程度分类引擎 (`core/platform/dialects/types.py`, `core/dws_engine.py`)**：
  - 新增 `classify_migration_risk()`：多因素叠加取最高危定级——**L1 极高危·改名**（字段名称变更）、**L2 高危·转类型**（跨语义族/显式类型转换）、**L3 中危·缩精度/长度**（同族内字符/定点/浮点/整型位宽缩减）与 **L4 安全·扩容/注释**（无损扩容、仅注释或无结构差异），透传队列列表、汇总 `risk_counts` 与单条 SQL 预览。
- **贯标队列四级标色、筛选与风险二次确认 (`static/js/views/standard_migrator_view.js`, `static/js/views/standard_migrator/modals.js`, `static/css/workbench.css`)**：
  - 队列新增左侧 3.5px 醒目色条 + 柔和行底色（L1 红 / L2 橙 / L3 黄 / L4 绿）、可排序「风险等级」彩色徽章列与 L1~L4 筛选胶囊；
  - 新增快捷防误触按钮 **「取消高危勾选」**（实时跟随选择状态）与 **「移出高危项」**；批量执行及单条 L1~L3 高危操作触发风险明细二次确认弹窗，支持「跳过高危，仅执行安全项」及勾选「执行前自动创建 Checkpoint 还原点」。
- **Layer 3 共享工作区结构化变更日志、Checkpoint 还原点与 LIFO 一键回滚 (`modules/standard_migrator/changelog_mixin.py`, `core/platform/storage/schema.py`, `core/platform/workspace_hub.py`, `static/js/views/standard_migrator/changelog_panel.js`)**：
  - 新增 `migration_change_logs` 与 `migration_checkpoints` 共享工作区表（严守 `WORKSPACE_FORMAT_VERSION = "2.7.0"` 兼容协议，随 `.dataog.db` 无损导出/导入且零密码泄露）；修复重建备份表名时间戳漂移并通过线程安全 `bind_commit_callback` 实时捕获执行前后物理列快照、`std_code`、风险等级与正/逆向 SQL；
  - 「2. 落标绑定与贯标」新增第 3 个子页签 **「变更日志与回滚」**，提供时间线 Checkpoint 卡片管理、冲突依赖拦截预览、`_bak_` 备份表原子无损切回与轻量 `DIRECT_ALTER` 逆向 DDL 回滚（含空注释 `IS NULL` 还原）、遇错即停断点续滚，以及回滚后自动逆向迁移 `field_standard_bindings` 与同步刷新队列状态；
  - 新增 `GET /changelog`、`GET /changelog/export.json`（自动折叠 `A→B→C` 为净映射 `effective_column_mappings` 供下期 SQL 改写底座消费）、`GET /changelog/export.xlsx`（双 Sheet）、`POST /checkpoints`、`DELETE /checkpoints/{id}`、`POST /rollback/preview` 与 `POST /rollback/execute`。
- **自动化单元测试 (`tests/test_migration_risk_and_rollback.py`)**：
  - 新增 4 项端到端测试，覆盖 L1~L4 分级全矩阵、工作区导入导出保留日志、模拟 DWS 执行/冲突拦截/LIFO 回滚/断点续滚/绑标还原/双格式导出，以及新增前端 ES Modules 语法与零 XSS 校验（总测试数增至 **123 项**）。

### Changed
- **版本号同步发布 (`v3.6.0`)**：
  - 同步递增 `3.5.5 -> 3.6.0` 至 `app.py`、`core/app_kernel.py`、`core/platform/context.py`、`static/index.html`、`CHANGELOG.md`、`README.md` 与 `AGENTS.md`（严格维持 `WORKSPACE_FORMAT_VERSION = "2.7.0"` 不变；**123 项**自动化单元测试全绿）。

---

## [3.5.5] - 2026-11-26

> **「2. 落标绑定与贯标」可折叠对标设置抽屉 + 全 Schema 刷新与落标比对**：将原本固定占据左上角的「当前库落标标准」与目录树统计口径开关迁入右侧按需滑出的可扩展「对标设置」抽屉，同时在抽屉内新增全 Schema（含全库）目录刷新并全量核验落标能力。

### Added
- **全 Schema 刷新并比对落标能力 (`modules/standard_migrator/`, `static/js/views/standard_migrator_view.js`)**：
  - 扩展 `CheckCompliancePayload` 与 `POST /api/modules/standard_migrator/bindings/check-compliance`（新增 `scope`、`schema_name`、`schemas`、`refresh_catalog`、`only_bound_tables` 可选参数，向后 100% 兼容）；支持在单次受追踪任务中先实时刷新目标 Schema 或全库目录元数据 (`MetadataHub.refresh_catalog`)，再批量强制抓表/视图最新列结构并落盘更新 `col_count`、执行三维落标核验、自动清理失效绑定，并返回最新 `catalog`、`refreshed_schemas` 与分级汇总；
  - 抽屉内新增「全 Schema 刷新与落标比对」分段，提供范围下拉选择（自动跟随左侧选中 Schema 或切换「全部 Schema（当前库全量）」/ 任意指定 Schema）、一键触发按钮及最近一次核验分级统计摘要卡片；执行完成后自动同步左侧目录树与当前打开表视图。
- **自动化单元测试 (`tests/test_modules_and_api.py`)**：
  - 新增 `test_schema_refresh_and_compliance_recheck`（基于真实临时 SQLite 端到端验证新增表发现、改列重抓、`col_count` 更新及 `scope="schema"` / `scope="all_schemas"` 核验返回），并同步升级 `test_sidebar_stat_toggles_and_catalog_col_count` 覆盖抽屉默认收起、展开/收起切换、统计开关持久化及全 Schema 刷新交互（总测试数增至 **119 项**）。

### Changed
- **「2. 落标绑定与贯标」可折叠右侧「对标设置」抽屉 (`static/js/views/standard_migrator_view.js`, `static/css/workbench.css`)**：
  - 释放左上角侧栏空间（`sidebarMount` 仅常驻数据库目录树），在右侧工作区顶部标签栏右端新增紧凑的「对标设置」触发按钮（实时展示当前库格式短标，支持 `Esc` 与点击收起），抽屉默认收起；
  - 采用可扩展的 `_buildDrawerSection` 模块化分段结构容纳「当前库落标标准」「目录树统计口径」（保留「忽略部分落标」「忽略未绑标字段」macOS 开关与 `localStorage` 持久化）及「全 Schema 刷新与落标比对」，便于后续持续扩展对标配置项。
- **版本号同步发布 (`v3.5.5`)**：
  - 同步递增 `3.5.4 -> 3.5.5` 至 `app.py`、`core/app_kernel.py`、`core/platform/context.py`、`static/index.html`、`CHANGELOG.md`、`README.md` 与 `AGENTS.md`（严格维持 `WORKSPACE_FORMAT_VERSION = "2.7.0"` 不变；**119 项**自动化单元测试全绿）。

---

## [3.5.4] - 2026-11-26

> **全仓垃圾回收、死代码清理、文档重整与演示沙箱闭环修复**：按工程领域对照源码逐项核查并清理全仓经引用确认的废弃兼容层、未引用符号与失效样式，修复演示沙箱工作区导出元信息覆盖及 `dwd_acct_swap_demo` 保序重建缓存提示，归档已完成的历史演进文档并全仓对齐文档与代码一致性。

### Fixed
- **演示沙箱工作区导出元信息与保序重建靶表修复 (`demo_sandbox/workspace_builder.py`)**：
  - 将工作区标题与描述写入由 `save_meta()` 切换为 `ctx.workspace_hub.update_workspace()`，确保导出的 `qiming_live_sandbox.dataog.db` 与 `qiming_enterprise_150tables.dataog.db` 在前端无覆盖导入时完整保留启明银行工作区名称与说明；
  - 为 `dwd_acct_swap_demo` 补充后置缓存 `TableMeta` 列存与分布键提示（`orientation="COLUMN"`、`distribute_keys=["acct_code"]`、清空 `with_clause`/`distribute_clause` 以兼容 PG16 演示库），并在对应 `migration_items` 写入 `TABLE_REBUILD` 策略，端到端贯通「保序重建」演示链路。

### Removed
- **底座与平台微内核死代码清理（覆盖 `core/`、`core/platform/`、`tools/admin_console/`、`update_bootstrap.py`、`build_update_pack.py` 等 23 个 Python 文件）**：
  - 清理经引用核查确认零有效调用的 9 组 13 个冗余符号：`_write_startup_crash_log` (`core/app_kernel.py`)、`_extract_sheet_rows_with_merged_cells` (`core/excel_handler.py`)、legacy v1.x `DWSMigratorEngine.configure_connection` / `_query_dws_catalog_on_cursor` / `discover_database_catalog` (`core/dws_engine.py`)、`LLMHub._http_fallback_chat` / `_http_fallback_models` (`core/platform/llm_hub.py`)、`LicenseHub._check_session_cookie` (`core/platform/license_hub.py`)、`_GovernanceReposMixin.update_item_sync` / `batch_update_cross_column_bindings` (`core/platform/storage/governance_repos.py`)、`_PlatformReposMixin.list_connection_credentials` (`core/platform/storage/platform_repos.py`)、`StandardCatalog.match_standard_candidates` (`core/platform/standard_catalog.py`)、`get_current_trace` / `DiagnosticsHub.run_benchmark` (`core/platform/diagnostics_hub.py`)；
  - 清理 `asset_store.py`、`http_utils.py`、`offline_report/__init__.py`、`update_bootstrap.py`、`tools/admin_console/service.py` 等文件内的未使用常量、别名、私有重导出与 15 处冗余导入；保留全部对外兼容路由（`/api/bootstrap`、`/.well-known/*`、管理员总控台 `/api/health`）；移除过期本地字节码 `core/platform/__pycache__/storage.cpython-314.pyc`。
- **业务模块、前端 ES Modules 与演示沙箱冗余清理**：
  - 删除已废弃的 `static/js/core/api.js` 兼容聚合层（同步将 `tests/test_modules_and_api.py` 对应导入断言迁移至 `http.js`、`platform_api.js` 与 `cross_api.js`）；
  - 清理 `ColumnBindingUpdateItem` 与未使用 `Optional` (`modules/cross_comparator/schemas.py`)、未使用 `secondary_k` (`modules/standard_migrator/report_mixin.py`)、死代码 `updatesApi` (`static/js/core/platform_api.js`)、`DdlTranslatorView` (`static/js/views/ddl_translator_view.js`)、`polyglotApi` (`static/js/api/ddl_api.js`)、`static/css/workbench.css` 中 3 条无引用样式规则（`.btn-secondary`、`.cross-saved-pair-select`、`.cross-toolbar-sep`）及多处内部未使用导出/导入；
  - 清理 `modules/ai_assistant/` 冗余正则 `_SQL_PROC_KEYWORD_RE` 与未使用 `import json`（保留 `compact_sql_for_llm` 重导出），以及 `demo_sandbox/` 死函数 `get_standard_by_abbr()`、未使用 `Iterable` 与冗余局部变量 `etl_dt`。

### Changed
- **全仓文档重整、归档与交叉引用同步**：
  - 将已完成落地的 `docs/AI_ASSISTANT_LONG_SQL_GOAL_PLAN.md` 归档至 `docs/archive/AI_ASSISTANT_LONG_SQL_GOAL_PLAN.md`（添加归档状态横幅、补齐 6 项设计与实际实现差异说明并修正相对链接）；
  - 同步更新 `docs/MODULE_SDK_3_0.md`（校正 `core/app_kernel.py`、`platform_api.js`、`static/js/core/` 7 个底座模块、`settings_view.js`、`MetadataHub.get_table_metadata` 及 `KnowledgeHub`/`sql_risk_guard`/`DiagnosticsHub`/`excel_io` 契约）、`knowledge_packs/README.md`（修正 `search_knowledge`、界面按钮文案「上传资料」与 Dock 导航描述）、`demo_sandbox/DEMO_PLAYBOOK.md` & `demo_sandbox/README.md` & `demo_sandbox/sandbox_ctl.py`（对齐界面文案、Prompt 4、`65,489` 行与 `156 × 162` 表规模说明）以及相关源码注释/docstring；
  - 收敛并同步根目录 `AGENTS.md`（修正「五大独立业务应用」、补充私有表与 `core/app_kernel.py` 发版同步清单、更新 §5 基线及 AI 步数熔断说明，严格保持 `< 24,000` 字节）、`README.md` 与 `CHANGELOG.md`。
- **版本号同步发布 (`v3.5.4`)**：
  - 同步递增 `3.5.3 -> 3.5.4` 至 `app.py`、`core/app_kernel.py`、`core/platform/context.py`、`static/index.html`、`CHANGELOG.md`、`README.md` 与 `AGENTS.md`（严格维持 `WORKSPACE_FORMAT_VERSION = "2.7.0"` 不变；**118 项**自动化单元测试全绿）。

---

## [3.5.3] - 2026-11-26

> **「1. 标准字典」交互卡顿与光标延迟根治及模板 AN–AS 物理格式栏位精准对齐**：全面消除输入检索与编辑弹窗时的浏览器渲染阻塞、DOM 重建失焦、IME/并发请求堆积与 SQLite 全表临时排序开销，同时将新增/编辑弹窗的物理格式维护栏位严格对齐标准字典模板 `AN`–`AS` 列（`ocenbase-oracle数据格式` 至 `仓库DWS数据格式`）并完整保留非表单字段。

### Fixed
- **「1. 标准字典」前端卡顿、光标延迟与内存回收修复 (`static/js/views/standard_dict_view.js`, `static/js/views/standard_view.js`, `static/js/ui/data_grid.js`, `static/css/workbench.css`)**：
  - 移除 `dialog::backdrop` 全屏高斯模糊 (`backdrop-filter: blur(4px)`) 与 `.data-grid-table tbody tr` 的行级 `contain: layout style`，消除弹窗输入光标闪烁与表格悬停时的全屏合成重绘卡顿；
  - 重构 `StandardDictView` 为常驻顶栏/分页栏 + 复用 `DataGrid.setData()` 原位更新，检索与翻页不再卸载 `searchInput` 或重建窗口顶栏，补充输入法组合保护 (`compositionstart`/`compositionend`)、`AbortController` 并发旧请求取消与 `destroy()` 内存释放；
  - 将 `StandardView` 改造为按需惰性实例化 `migratorPane` / `comparatorPane`，并在关闭销毁时级联调用 `dictPane.destroy()`。
- **后端索引直出排序与按需汇总查询 (`core/platform/standard_catalog.py`, `core/platform/routes/standards.py`, `static/js/core/platform_api.js`)**：
  - 优化 `StandardCatalog.search_standards()` 在无关键词浏览时直接走 `ORDER BY std_code ASC` 主键索引，避免 2.6 万+ 条目全表扫描与 `USE TEMP B-TREE FOR ORDER BY`；
  - `/api/platform/standards` 新增 `include_summary` 可选参数，搜索与翻页传 `include_summary=false` 跳过冗余全表聚合。
- **弹窗维护栏位对齐标准模板 AN–AS 列 (`static/js/views/standard_dict_view.js`)**：
  - 将新增/编辑标准弹窗的物理格式栏位精准调整为标准模板 `AN`–`AS` 六列：`ocenbase-oracle数据格式 (AN)`、`ocenbase-mysql数据格式 (AO)`、`argodb数据格式 (AP)`、`ocenbase数据格式 (AQ)`、`数据仓库 集市 (AR)`、`仓库DWS数据格式 (AS)`；编辑保存时完整透传并保留既有 `type_mysql`/`type_oracle`/`type_dameng`/分类及扩展属性，防止静默置空；
  - 在列表展示格式下拉补充 `type_oceanbase` (`AQ`)，且切换展示列时直接显示真实列值（空值显示 `"-"` 而不再误回退 `type_dws`）。
- **自动化回归测试与版本发布 (`tests/test_modules_and_api.py`)**：
  - 新增 `test_standard_dict_perf_and_an_as_fields`，覆盖无临时 B-Tree 索引计划、`include_summary=false`、`PUT` 保留与 AN–AS 六列写入、`dialog::backdrop` CSS 校验及 Node.js 端到端交互验证（全套自动化测试扩充至 **118 项**），并同步发布 `v3.5.3`（维持 `WORKSPACE_FORMAT_VERSION = "2.7.0"` 不变）。

---

## [3.5.2] - 2026-11-26

> **「2. 落标绑定与贯标」左侧统计口径 macOS 开关升级**：在左侧目录树上方「当前库落标标准」卡片内新增 **「忽略部分落标」** 与 **「忽略未绑标字段」** 两枚默认开启的 macOS HIG 胶囊开关，支持一键切换左侧表级落标徽标的统计口径并持久化记忆，无需改选落标标准或重新扫描数据库。

### Added
- **左侧表级统计口径双开关与物理总列数支撑 (`static/js/views/standard_migrator_view.js`, `static/css/workbench.css`, `core/platform/storage/platform_repos.py`)**：
  - `PlatformStateStore.get_cached_catalog` 补充返回各表已缓存物理字段数 `col_count`（基于 `meta_columns` 索引聚合，不污染 `get_connection_binding_stats` 已绑表契约）；
  - 在「2. 落标绑定与贯标」左侧「当前库落标标准」卡片下新增 macOS HIG 原生风格胶囊开关组 `.sidebar-stat-toggles` / `.mac-switch`（亮暗主题自适应、`role="switch"` + `aria-checked` 无障碍语义、零 `innerHTML` 与 `localStorage` 持久化）：
    - **忽略部分落标**（默认开启）：开启时将满足其他物理格式档的 `PARTIAL_COMPLIANT` 字段计入已完成落标并同步更新徽标状态色与 Tooltip；关闭后按严格当前所选标准口径统计；
    - **忽略未绑标字段**（默认开启）：开启时分母仅计已绑标字段并隐藏零绑标表徽标；关闭后分母切换为物理表总字段数（含 0 绑标表 `0/N` 中性徽标展示；物理列尚未缓存时在 Tooltip 明确提示）。
- **自动化回归测试与版本发布 (`tests/test_modules_and_api.py`)**：
  - 新增 `test_sidebar_stat_toggles_and_catalog_col_count`，覆盖后端 `col_count` 聚合与前端 4 种开关组合口径、`0/N` 显隐、CSS 样式及 `localStorage` 持久化端到端验证（全套自动化测试扩充至 **117 项**），并同步发布 `v3.5.2`（维持 `WORKSPACE_FORMAT_VERSION = "2.7.0"` 不变）。

---

## [3.5.1] - 2026-11-25

> **全量 Schema 模板及全平台 Excel 导出非法控制字符清洗修复**：彻底解决数据库元数据注释/名称包含 `PK\x02`、`PK\x0b` 等 XML 1.0 禁用控制字符（界面展示为 `PK□`）时，导出全量 Schema 字段映射模板与全平台 Excel 报告触发 `openpyxl.utils.exceptions.IllegalCharacterError ("... cannot be used in worksheets.")` 的阻断缺陷。

### Fixed
- **统一底座 Excel 单元格与工作表页签清洗原语 (`core/excel_handler.py`, `core/platform/excel_io.py`)**：
  - 新增 `EXCEL_ILLEGAL_CHARS_RE`、`sanitize_excel_cell`、`sanitize_excel_row` 与 `sanitize_excel_sheet_title`，在保留合法 `\t`、`\n`、`\r` 与标量类型的同时剔除全部 XML 1.0 非法控制字符、`\x7f`、孤立 UTF-16 代理项及 `\ufffe`/`\uffff`，并按「先清控制字符、再检公式注入前缀（排除单独 `"-"`）」顺序阻断控制字符绕过公式转义；
  - 统一接入 `export_report_excel` 与 `export_tabular_xlsx_bytes`（覆盖 SQL 结果表头、单元格与页签标题）。
- **全量 Schema 模板、标准字典、离线单 Sheet Excel 及跨环境比对导出全覆盖 (`modules/standard_migrator/bindings_mixin.py`, `core/platform/standard_catalog.py`, `core/platform/offline_report/runtime.py`, `modules/cross_comparator/io_and_report_mixin.py`)**：
  - 修复 `generate_binding_template_bytes` 在 `scope=schema` / `scope=all` / 选表预填导出时因库内注释含 `PK\x0b` 等控制字符导致的 `IllegalCharacterError`；
  - 将 `StandardCatalog._safe_excel_cell`、`offline_report/runtime.py`（`_safe_excel_cell` / `_safe_sheet_title` 同步覆盖 `single_db` 与 `cross_env` 单 Sheet Excel 导出，并同步扩充前端纯 JS XLSX `escXml` 过滤字符集）与 `CrossComparatorService`（`generate_pairing_template_bytes` / `export_comparison_excel_bytes`）全部收口至统一清洗原语。
- **回归测试与版本发布 (`tests/test_core.py`, `tests/test_modules_and_api.py`)**：
  - 新增 `test_excel_cell_sanitization_and_illegal_control_chars_export` 与端到端 `test_schema_template_and_reports_sanitize_illegal_excel_chars` 回归测试，覆盖 `scope=schema` 全量模板及全部 Excel 导出通道（全套自动化测试扩充至 **116 项**），并同步发布 `v3.5.1`（维持 `WORKSPACE_FORMAT_VERSION = "2.7.0"` 不变）。

---

## [3.5.0] - 2026-11-25

> **DGP2 加密混淆增量更新包架构重构（银行邮件网关无阻断传输升级）**：针对企业与银行邮件安全网关递归扫描 `.zip` 附件并拦截内嵌 `code.zip`、`*.py`、`*.js`、`*.html` 明文代码的痛点，将增量更新载荷全面升级为 **DGP2 加密混淆认证二进制信封**；外层标准无密码 `DataOG-Update-vX.Y.Z.zip` 仅含纯文本说明与高熵不透明 `.dgp` 二进制（零明文源码/脚本/嵌套 ZIP 头），客户端通过纯标准库启动器实现双层 Ed25519 + HMAC-SHA256 验签认证、BLAKE2b-512-CTR 解密、限流解包与向后兼容解析。

### Added
- **DGP2 加密混淆二进制信封与纯标准库解密装载 (`update_bootstrap.py`)**：
  - 定义 `UPDATE_FORMAT_VERSION = 2`（`DGP2` 外壳头 140 字节 + `DGPB` 二进制打包格式），保持 `update_bootstrap.py` **100% 纯 Python 标准库零第三方依赖**；
  - 采用基于内嵌混淆盐值 (`reconstruct_envelope_pepper`)、生产验签公钥与每包独立 24B 随机 `Nonce` 派生的 `BLAKE2b-512-CTR` 流加密 + `HMAC-SHA256` 认证，并强制使用 `DataOG-Update-v2:` 外壳签名域与 `DataOG-Update-v2-Manifest:` 清单签名域严格隔离；
  - 实施 **先验签 -> 再校验 HMAC-SHA256 -> 后解密 -> 最后限流 zlib 解压与严格 DGPB 边界解包** 安全链（`unseal_dgp2_bytes` / `_decompress_zlib_limited`），未通过密码学认证绝不触发解密与解压，彻底免疫 ZIP/zlib 解压膨胀攻击；
  - 新增 `MIN_V2_ENFORCED_VERSION = (3, 5, 0)` 防降级保护（`>= 3.5.0` 增量包强制采用 `DGP2`），同时兼容在 `extract_inner_dgp_bytes` 与 `scan_and_ingest_install_dir_updates` 中识别外层或目录内改名为 `.dat` 的有效 `DGP2` 载荷。
- **构建期加密封装与邮件网关零明文代码自检 (`build_update_pack.py`)**：
  - 升级 `build_update_pack` 通过 `pack_dgp2_bundle` + `seal_dgp2_bundle` 生成纯密文高熵 `updates/DataOG-Update-vX.Y.Z.dgp`（外层 `.zip` 保持无密码标准格式以便通过邮件网关与 Windows 原生解压）；
  - 新增 `_assert_gateway_safe_update_zip` 构建期强校验，阻断任何 ZIP (`PK`)/PE (`MZ`)/GZIP/zlib 特征头、明文源码/HTML 特征串或 `.py`/`.js`/`.html`/`.exe`/`.zip` 敏感后缀混入外层包，随后立即运行完整解密验签闭环自检。

### Changed
- **平台更新中枢与前端控制台升级 (`core/platform/update_hub.py`, `static/js/views/updates_view.js`)**：
  - `UpdateHub` 在状态、预检、安装与历史记录接口透传 `format_version`、`encrypted`、`cipher` 与 `package_format_version`；
  - `UpdatesView`（严格零 `innerHTML` 与 `<dialog>`）支持上传 `.zip`/`.dgp`/`.dat`，在已缓存补丁条目展示「加密混淆包」徽标，并更新双渠道使用与邮件网关安全说明。
- **版本基线晋升与全量测试扩充 (`app.py`, `core/app_kernel.py`, `core/platform/context.py`, `static/index.html`, `tests/test_incremental_updates.py`)**：
  - 同步推进版本至 `v3.5.0`（维持 `WORKSPACE_FORMAT_VERSION = "2.7.0"` 不变），扩充 `tests/test_incremental_updates.py` 覆盖邮件网关零明文高熵自检、随机 Nonce、`.dat` 改名兼容、`>=3.5.0` 防降级拒绝、140B 信封逐字段位翻转/截断/尾字节/跨签名域/zlib-bomb 防御与 Node.js 前端渲染验证（全套自动化测试扩充至 **114 项**）。

---

## [3.4.2] - 2026-11-25

> **「2. 落标绑定与贯标」模块交互与执行体验精细化升级**：支持左侧数据标准目录栏自由拖拽调节宽度并自动记忆、点击「纳入贯标」原位刷新防跳回顶部、未勾选全表纳入及混选时自动跳过「已落标」字段、执行完毕自动触发实时核验并将已达标任务在 3 秒内平滑渐隐移出队列，同时将上传入口更名为「上传字段落标映射关系」并补齐「当前选中 Schema 全量模板」导出能力。

### Added
- **左侧可缩放分隔栏 (`static/js/views/standard_migrator_view.js`, `static/css/workbench.css`)**:
  - 为「2. 落标绑定与贯标」左侧目录栏新增 `.mac-split-resizer` 垂直拖拽分隔条，支持鼠标拖拽自由拉宽/拉窄（180px–560px 且动态限制不超过窗口 55%）、双击恢复默认 248px、键盘方向键/`Home`/`Enter` 微调及 `localStorage` 自动记忆宽度。
- **贯标执行后实时核验与 3 秒渐隐退场 (`modules/standard_migrator/service.py`, `static/js/views/standard_migrator_view.js`, `static/js/views/standard_migrator/modals.js`, `static/css/workbench.css`)**:
  - 后端 `execute_single`、`execute_batch`、`execute_rebuild` 执行完毕后自动触发 `_auto_verify_after_execution` 实时核验目标库字段并回传 `auto_verified` 与 `verified_completed_ids`（多连接队列单库异常容错降级）；
  - 前端在执行完成并核验达标后，为对应任务行触发 3 秒多阶段退场动画（绿色光泽扫描 + 状态点脉冲 → 平滑右移渐隐 → 行高折叠收拢），随即自动调用 `deleteItems` 从持久化队列移除；`destroy()` 兜底清理未完结定时器与待删 ID。
- **上传向导支持当前选中 Schema 全量模板 (`static/js/ui/database_tree.js`, `static/js/ui/upload_wizard_modal.js`, `modules/standard_migrator/{bindings_mixin.py,router.py}`)**:
  - `DatabaseTree` 支持 Schema 节点点击高亮与独立 `selectedSchema` 状态追踪（不污染已打开表的 `activeSchema`）；
  - `openUploadWizardModal` 支持 `extraTemplateButtons` 扩展，「上传字段落标映射关系」同时提供 **空白系统模板**、**当前选中表模板**、**当前选中 Schema 全量模板** 三档导出；后端 `generate_binding_template_bytes` 与 `/bindings/template.xlsx` 支持 `scope=schema`、按 Schema 动态命名文件并在空 Schema 时精准提示拦截（避免回退假示例表）。

### Changed
- **原位纳入防跳顶与滚动/焦点保持 (`static/js/views/standard_migrator_view.js`, `static/js/ui/data_grid.js`, `static/js/ui/database_tree.js`)**:
  - 点击单行「纳入贯标」或顶栏「纳入本表待改字段」时采用零重建 DOM 原位更新路径（原位切换 `已入队` 态并刷新队列 Tab 计数），彻底消除页面跳回顶部与按钮失焦问题；并在同表重绘、`DataGrid` 排序与 `DatabaseTree` 刷新时自动保持滚动条位置与排序状态。
- **自动跳过「已落标」字段 (`modules/standard_migrator/bindings_mixin.py`, `static/js/views/standard_migrator_view.js`)**:
  - 无论是否勾选字段，`stage_migration_from_bindings` 均自动跳过 `COMPLIANT` 与实库零变更 `COMPLETED` 字段并在提示中明确告知已跳过数量；前端未勾选或全选已落标字段时直接提示跳过而不再将已落标字段写入贯标队列。
- **上传入口更名与提示收敛 (`static/js/views/standard_migrator_view.js`, `static/js/views/standard_migrator/modals.js`, `static/js/api/migrator_api.js`)**:
  - 将模块内「上传对照关系」按钮、空态入口、向导弹窗标题及默认模板文件名统一更新为「上传字段落标映射关系」。

### Fixed
- **互换改名已完成项实时核验与统计刷新一致性 (`core/dws_engine.py`, `static/js/views/standard_migrator_view.js`)**:
  - 修复 `DWSMigratorEngine.sync_all_items_with_db` 及 `_build_single_item_sync_update` 在字段互换/链式改名均 `COMPLETED` 后实时核验将已完成项误判为 `MISSING_COLUMN` 或 `PENDING` 的边界缺陷；同步修复前端 `_applyStateResponse` 调用不存在的 `tree.render()` 为 `tree.renderTreeBody()`。

---

## [3.4.1] - 2026-11-24

> **AI 助手静态血缘解剖、四级模型探查自校准、持久化 🎯 `/goal` 断点续跑与前端续流深度加固**：针对 `v3.4.0` 上线后的边界代码审计与全链路压力测试，彻底修复确定性 SQL 静态解析、动态模型探查与粘滞档位、孤儿后台任务对账与多附件/无附件 Goal 闭环以及前端探查胶囊与断点恢复的 13 处深层缺陷，确保弱模型分析超长存储过程与断点续流在极端边界场景下稳定可靠。

### Fixed
- **确定性 SQL 静态解剖器与手术刀工具加固 (`modules/ai_assistant/{sql_static_analyzer.py,tools.py}`)**:
  - 修复 `_tokenize_sql_tolerant` 未跟踪 `open_dollar_tag` 导致过程体结束 `$tag$` 与后续 `$...$` 串联误吞语句；
  - 升级 `_extract_ctes` 支持 `CREATE TEMP TABLE ... AS WITH ...` 与 `INSERT INTO ... WITH ...` 嵌入式 CTE，杜绝 CTE 别名污染血缘上游表清单；
  - 重构 `_extract_source_tables` 逗号连接扫描引入括号层级深度跟踪，彻底修复 `FROM t1, (SELECT c1, c2 FROM t2) sub` 将子查询列名 `c2` 误报为源表并确保漏网后缀源表被正确捕获；
  - 适配 Oracle / DM8 / GaussDB 无显式 `DECLARE` 的 `CREATE PROCEDURE ... IS/AS <vars>; BEGIN ...` 变量声明提取；改用词法 Token 还原每行非字符串代码修复字符串内 `'/*'`/`'--'` 导致的 `DIALECT_COMPAT` 漏检，并防护 `compact_sql_for_llm` 忽略注释行中的 `CASE`/`END` 关键字；
  - 完善 `trace_attachment_lineage` 的 `direction="upstream" | "downstream" | "both"` 精确方向支持，并使 `search_attachment` 兼容 `keyword` / `pattern` / `query` 参数别名。
- **四级模型探查、自校准与流式探针修复 (`core/platform/{llm_hub.py,routes/appearance_and_llm.py}`)**:
  - 修复 `parse_context_limit_from_error` 无法识别千分位逗号上限（如 `131,072` / `32,768`）及多数字报错优先误取输入长度而非窗口上限的问题；
  - 拆分 `model_probes` 中 Ollama 权威 `detected_model_tier` 与派生 `model_tier`，修复将供应商档位改回 `auto` 或经 L3 400 下调窗口后档位粘滞锁死的问题；
  - 修复未保存草稿执行 `/api/platform/llm/probe-model` 时缺失 `model_tier` 覆盖、草稿端点覆写已存缓存及未走真实流式探测的问题，并补齐 `stream_options={"include_usage": True}` 遇到 HTTP 400 自动剥离降级与 `http.client.IncompleteRead` 流中途续接验证。
- **战前规划、持久化 🎯 `/goal` 孤儿对账与多场景闭环加固 (`modules/ai_assistant/{service.py,goal_runner.py,router.py}`, `core/platform/context.py`)**:
  - 修复 `ExecutionPlanner` 在提及多表时按字母序而非 `final_target > temp_staging > source_only` 优先切片，以及多附件场景下 `lineage_sliced` 硬编码读取 `attachments[0]` 的缺陷；补齐非流式步与 `stepped_batch` 的取消/重试回调透传；
  - 修复服务重启后遗留 `running`/`probing`/`planning`/`verifying` 孤儿任务无法自动转入 `paused_recoverable` 续跑的问题，新增 `_RunRuntimeHub.try_register_run()` 防止并发 `/resume` 重复拉起双线程，并接入 `PlatformContext.close()` 优雅取消后台线程；
  - `GET /runs/{run_id}/events` 升级分页读取（1000/页）突破 2,000 事件截断上限，并在续跑非终态事件出现后重置 `last_event_was_terminal`；`_invoke_stage_stream` 通过 `_StreamActionDemuxer` 剥离 ` ```dataog_meta ` 原始块并实施 `content_delta` 轻量合批减压 SQLite 写入；
  - 修复多附件 Goal 中 `F001`/`S001` ID 碰撞（自动按 `A1-F001`/`A2-F001` 隔离并精准定位所属附件）、Gate 3 临时表 `written_by` 血缘连续性核验遗漏与 `open_questions` 未透传综合报告，并打通无附件/CSV/在线连库 Goal 阶段内的只读工具探索（支持最多 4 步 `dataog_action` 并将引用与结果表写入最终消息）。
- **前端续流游标、探查胶囊与配置草稿保护 (`static/js/core/http.js`, `static/js/apps/ai_assistant/view.js`, `static/js/views/settings_view.js`)**:
  - 修复 `streamSseGet` 在重放历史 `run_paused` 后续紧接续跑事件时残留旧终态，修复 `view.js` 切换模型无附件时探查胶囊不重绘、`_attachToRunStream` 未回显 `checkpoint.completed_stage_ids` 及切换会话恢复断点续跑携带 `after_event_id=0` 而非 `activeRun.last_event_id` 的缺陷；
  - 修复 `SettingsView` 点击「探查能力与窗口」时重置未保存草稿输入的问题（改为仅增量合并 `model_probes`）；全量扩充 `test_platform.py` 与 `test_ai_assistant_and_kb.py`（含 Node.js E2E 回归断言，全套 110 项测试与 `-W error::ResourceWarning` 零告警全绿）。

---

## [3.4.0] - 2026-11-24

> **AI 助手超长 SQL 弱模型增幅、四级动态模型能力探查、超时韧性重试与持久化 🎯 `/goal`「不达目的不结束」闭环引擎**：全面面向轻量/极速模型（如 `deepseek-v4-flash`、本地 7B/14B）分析数千行超长存储过程与上游慢速/偶发超时供应商场景，实现确定性 SQL 静态血缘/隐患预解剖与保行号语义压缩、四级动态模型能力实测与有效推理甜蜜区预算收敛、瞬态超时/5xx 指数退避重试+减载降级+`length` 自动续写、`ExecutionPlanner` 战前最优拆解规划，以及后台持久化 Checkpoint + `Last-Event-ID` 零丢帧断点续流 + 硬验收补救闭环。

### Added
- **Phase 1 · 确定性 SQL 静态解剖器与手术刀工具 (`modules/ai_assistant/{sql_static_analyzer.py,attachments.py,storage_mixin.py,tools.py}`)**:
  - 新增零依赖 `sql_static_analyzer.py`：支持解包 `$$...$$` 存储过程体并严格保留 1-based 原行号，确定性输出语句表索引、多层临时表血缘 DAG (`source_only`/`temp_staging`/`final_target` + 边 + 摘要)、控制流骨架（参数/变量/游标/循环/动态 SQL/事务/异常）以及静态隐患雷达 (`LOOP_DML`、`UNBOUNDED_DML`、`DYNAMIC_SQL`、`MID_COMMIT`、`DIALECT_COMPAT`、`SELECT_STAR`、`DISTINCT_HEAVY`)；
  - 新增 `compact_sql_for_llm()` 保行号语义压缩（折叠 >12 分支 `CASE WHEN`、>25 项 `IN (...)`、>=10 行长注释与装饰分割线，严格保留真实 `Lxxx|` 行号）；Layer 2 私有表 `ai_assistant_attachments` 幂等新增 `analysis_json` 列；
  - 新增 3 个精准手术刀工具：`trace_attachment_lineage`、`read_attachment_statement` 与 `get_attachment_static_report`。
- **Phase 2 · 四级模型动态能力探查、有效甜蜜区预算与超时韧性传输 (`core/platform/{llm_hub.py,schemas.py,routes/appearance_and_llm.py}`)**:
  - 新增 L1 `/models` 元数据 + Ollama `/api/show` 解析、L2 活体 SQL 校准探针（实测 TTFT / `tok/s` / `token_ratio` / Thinking / SSE，24 小时持久化缓存在 `llm_providers.extra_json["model_probes"]`）、L3 HTTP 400 超限报错正则自校准写回，并新增受 Gate 2 保护的 `POST /api/platform/llm/probe-model`；
  - 引入 `model_tier`（`flagship` / `standard` / `lightweight`）与 `effective_reasoning_budget` 有效推理甜蜜区收敛（如 `deepseek-v4-flash` 自动收敛至 `18K` 甜蜜区与 `5.5K` 分块，防止轻量模型「迷失在中间」）；
  - 全链路升级 `chat_completion()` 与 `chat_completion_stream()`：按实测 TTFT 动态计算流间静默读超时、瞬态超时/5xx/429 指数退避重试 (`2s -> 5s -> 12s`) + 第 2 次重试自动减载降级（关闭 Thinking 并收敛 `max_tokens`）+ 流中途断线续接 + `finish_reason == "length"` 自动无缝续写与重叠去重拼接。
- **Phase 3 · 战前 `ExecutionPlanner` 最优策略规划与弱模型护栏 (`modules/ai_assistant/{service.py,schemas.py}`)**:
  - 每次拆解前综合「模型真实能力档案 × SQL 静态图纸 × 用户意图 × 运行模式」生成结构化执行计划并推送 `plan_ready` 事件，在 `full_context` / `lineage_sliced` / `goal_driven_staged` / `agentic_explore` / `stepped_batch` 间自动择优；
  - 针对 `lightweight` 模型启用动态工具裁剪与精简系统 Prompt，并落地连续重复/高重叠工具调用防原地打转纠偏护栏 (`detect_tool_loop_and_build_steering`)。
- **Phase 4 · 持久化后台任务与 🎯 `/goal` 硬验收状态机 (`modules/ai_assistant/{goal_runner.py,storage_mixin.py,router.py,__init__.py}`)**:
  - Layer 2 私有库新增 `ai_assistant_runs` 与 `ai_assistant_run_events`（严格隔离不随 `.dataog.db` 导出，删除会话自动级联清理）；
  - 实现 `probing -> planning -> running <-> verifying -> completed | paused_recoverable | cancelled | failed` 五态闭环引擎：后台线程与 HTTP 连接解耦，每阶段落盘 SQLite Checkpoint；`verifying` 强制校验语句覆盖率、HIGH/MEDIUM 静态隐患逐项判定与临时表血缘连续性，发现遗漏自动生成 `remedial_N` 定向补救任务（最多 3 轮），触及步数/时长护栏则优雅保存断点等待一键续跑；
  - 新增 6 个受 Gate 2 保护端点：`POST /runs`、`GET /runs/{run_id}`、`GET /runs/{run_id}/events`（先订阅后追平防竞态漏帧，支持 `after_event_id` 与 `Last-Event-ID` 断点续流）、`POST /runs/{run_id}/resume`、`POST /runs/{run_id}/cancel` 与 `GET /sessions/{session_id}/active-run`。
- **Phase 5 · macOS 桌面前端全面交互升级 (`static/js/core/{http.js,platform_api.js}`, `static/js/apps/ai_assistant/{api.js,view.js,style.css}`, `static/js/views/settings_view.js`)**:
  - `http.js` 抽取共享 SSE 帧解析器并新增支持 `Last-Event-ID` 的 `streamSseGet()`；`platform_api.js` 新增 `probeLlmModel()`；
  - AI 助手顶栏新增「标准对话 / 🎯 Goal 模式」切换与可点击的**模型能力探查胶囊**；实时对话流新增智能规划卡、阶段 Checklist 进度条、静默无红框 `retry_wait` 提示条、`verify_result` 验收徽标、断点恢复卡与「从断点继续执行」一键续跑（含切回会话自动 `/active-run` 恢复与附件静态血缘/隐患预览）；系统配置 AI 模型页新增推理档位选择与「探查能力与窗口」实测读数卡（全程严格零 `innerHTML`、零阻塞弹窗、零 `requestAnimationFrame`）。
- **Phase 6 · 全面自动化与 Node.js E2E 回归测试 (`tests/test_platform.py`, `tests/test_ai_assistant_and_kb.py`)**:
  - 新增 5 项深度测试及 Node.js 前端场景 7 E2E 验证，覆盖静态剖析/压缩/手术刀工具、动态探查/缓存/L3 400 自校准、瞬态重试/减载/续写、`ExecutionPlanner`/防打转、Goal 闭环硬验收补救/Checkpoint 断点续跑/`Last-Event-ID` 续流/工作区零泄露与完整前端交互（全套自动化测试扩充至 **110 项**）。

---

## [3.3.1] - 2026-11-24

> **AI 助手现代长上下文策略重构、Thinking 深度思考全面适配与 SSE 实时流式输出**：彻底解决几千行存储过程被机械切碎为 30+ 片段的痛点——依据大模型实际上下文窗口在「全量带行号直通」「结构大纲 + 按行/正则自主探索」与「大块语义分步拆解」间自适应切换；全面打通主流推理模型 Thinking 通道与非标准 `<think>`/`<thought>` 流式分离，并落地自然 Markdown 实时流式打字体验与随时停止生成能力。

### Added & Changed
- **现代模型感知长上下文与存储过程语义引擎 (`core/platform/{llm_hub.py,schemas.py}`, `modules/ai_assistant/{attachments.py,storage_mixin.py,tools.py,service.py}`, `static/js/views/settings_view.js`)**：
  - `LLMHub` 新增 `infer_model_capabilities()` 识别 DeepSeek (128K)、Gemini 2.5/3 (1M)、OpenAI o1/o3/o4/GPT-4.1/5、Claude 3.7+/4、Qwen3/QwQ 与本地网关窗口能力，并在「系统配置 → AI 模型」支持自定义 `context_window`；`/llm/models` 与 `/ai_assistant/dialects` 下发 `context_window`、`attachment_budget`、`supports_thinking` 元信息；
  - 大幅提升文本分片阈值 (`INLINE_TOKEN_BUDGET = 32000`、`CHUNK_TARGET_TOKENS = 12000`、`CHUNK_HARD_MAX_TOKENS = 16000`)，新增存储过程逻辑分段 (`_chunk_stored_procedure_lines`)、零 Token 结构大纲 (`extract_attachment_outline`) 及紧凑行号标记 (`format_with_line_numbers`)，数千行存储过程仅需数片甚至免分片；
  - 落地模型感知三策略 (`full_context` 窗口内全量直通与追问附件延续、`agentic_explore` 结构大纲 + 新增 `read_attachment_lines` 与正则/上下文 `search_attachment`、`stepped_batch` 大粒度兜底拆解)、`ContextLengthExceededError` 网关超限透明降级重试与滑动窗口上下文历史预算管控。
- **Thinking 深度思考模型全链路适配 (`core/platform/llm_hub.py`, `modules/ai_assistant/{service.py,storage_mixin.py,schemas.py}`)**：
  - 新增 `ThinkingStreamParser` 与 `strip_think_tags()` 统一解析 `reasoning_content`/`reasoning`/`thinking` 及跨分块 `<think>`/`<thought>` 标签（防误吞 SQL `<` 比较运算并支持从结构化 JSON 中剥离思考前缀）；
  - 支持 `thinking_mode` (`auto` / `enabled` / `disabled`) 探测注入及 HTTP 400/422 参数不支持自动剥离回退；修复 `deepseek-reasoner` 连通测试 `max_tokens >= 256` 与仅返回推理字段判定；私有库持久化存储 `reasoning`、`reasoning_ms` 与 `thinking_mode`。
- **SSE 实时流式输出与前端交互重塑 (`modules/ai_assistant/router.py`, `static/js/core/{http.js,dom.js}`, `static/js/apps/ai_assistant/{api.js,view.js,style.css}`)**：
  - 新增 `POST /api/modules/ai_assistant/chat/stream` SSE 断点保活与脱敏异常事件端点及 `_StreamActionDemuxer`（支持模型自然流式输出 Markdown 并在末尾附带 `dataog_action`/`dataog_meta` 块，完全向后兼容历史 JSON 响应）；
  - 前端新增 `streamSsePost()`、Thinking 开关与可折叠流式/历史思考卡片、增量节流 Markdown 渲染与闪烁光标、模型感知上下文容量进度条（绿/琥珀色动态提示）、附件大纲预览面板以及支持安全恢复局部回复的红色「停止生成」按钮。
- **全栈测试与端到端校验 (`tests/test_platform.py`, `tests/test_ai_assistant_and_kb.py`)**：
  - 新增 `test_llm_hub_model_capabilities_thinking_parser_and_sse_streaming`、`test_ai_assistant_sse_streaming_thinking_and_natural_markdown` 及 Node.js SSE 流式/中断/Thinking/容量条交互测试（全套自动化测试扩充至 **105 项**）。

---

## [3.3.0] - 2026-11-24

> **Ed25519 签名同系列累积增量升级体系与 GitHub Release 双产物自动化发版**：围绕极速无痛升级痛点，正式确立 `3.3.0` 基线，在原有完整客户端 `DataOG-Windows-x64-vX.Y.Z.zip` 之外同步自动化构建 ~875 KB 的签名增量更新包 `DataOG-Update-vX.Y.Z.zip`——凡同二级版本（如 `3.3.0+` 均适用后续 `3.3.x` 增量包）均可跨修订号累积直接升级，并支持系统目录覆盖投放与应用内「系统配置 → 版本与升级」双渠道导入、防篡改鉴权、断电/崩溃自动回退与一键版本回滚。

### Added
- **纯标准库签名增量引导器与 PyInstaller 内核热挂载 (`update_bootstrap.py`, `core/app_kernel.py`, `app.py`)**：
  - 将 `app.py` 拆解为极薄冻结启动壳 (`BASE_APP_VERSION`) 与可热更新的 FastAPI 内核 `core/app_kernel.py`（`APP_VERSION`，保持全部历史公开导出符号 100% 兼容）；
  - 启动极早期执行零第三方依赖 `update_bootstrap.bootstrap_runtime_patch()`：复用内嵌混淆生产 Ed25519 公钥（与激活码及盾牌应答严格使用独立签名域前缀 `b"DataOG-Update-v1:"` 隔离）+ 全量 `code.zip`/`static/` SHA-256 清单双核验；
  - 针对 PyInstaller `PyiFrozenImporter` 先于 `PathFinder` 机制，在 `sys.meta_path[0]` 挂载 `_VerifiedPatchMetaPathFinder` + `zipimport` 优先加载经签名的 `core.*` 与 `modules.*` 模块，配合 `resolve_static_dir()` 优先切换已验签补丁前端静态目录；
  - 内置「同二级版本（`min_base_version = X.Y.0`）累积增量兼容、跨二级版本拒绝引导全量包」校验，ZIP-Slip/符号链接/Zip-Bomb/未签名多余文件与 `.py` 白名单防御，以及基于 `boot_guard.json`（连续启动异常阈值 `MAX_BOOT_FAILURES = 2`）、盘上篡改重验与 `rollback_active_patch_and_unload()` 启动期异常自愈回退与高底座自动退役。
- **平台增量升级管理中枢与前端控制台 (`core/platform/{update_hub.py,routes/updates.py,storage_paths.py,context.py,router.py}`, `static/js/views/{updates_view.js,settings_view.js}`, `static/js/core/platform_api.js`)**：
  - 所有增量包落盘至 Layer 2 混淆私有保险箱 `<private_root>/rt_upd/`（`storage_paths.py` 纳入 `rt_upd` 脱敏防线），对外 API 零物理路径泄露；
  - 新增受 Gate 1/2 双门禁保护的 `/api/platform/updates/{status,inspect,upload,scan,rollback,reset-base,releases/{version}}` 路由；
  - 新增 **「系统配置 → 版本与升级」** (`UpdatesView`，零 `innerHTML` 与 `<dialog>` 确认)：统一支持上传 `DataOG-Update-vX.Y.Z.zip` / `.dgp`、一键扫描 `<install_dir>/updates/`、查看待重启/兼容系列状态、一键回退至上一稳定补丁、恢复内置基础版本及清理非活动缓存补丁。
- **确定性增量包构建器与 GitHub Release 双产物流水线 (`build_update_pack.py`, `build_exe.py`, `.github/workflows/ci.yml`, `.gitignore`)**：
  - 新增 `build_update_pack.py` 确定性抽取纯业务代码 (`core/**/*.py` + `modules/**/*.py`) 与 `static/` 前端资源，严格剔除 `tests/`/`tools/`/`demo_sandbox/`/`.keygen_secrets/` 与原生源/二进制，输出 < 1 MB 的 `DataOG-Update-vX.Y.Z.zip`（含 `updates/DataOG-Update-vX.Y.Z.dgp` + `UPDATE_README.txt`）并在落盘前完成闭环验签自检；
  - `.github/workflows/ci.yml` 在每次 `v*` 发版自动使用 `${{ secrets.DATAOG_UPDATE_SIGNING_KEY }}` 构建 `DataOG-Update-$version.zip`，追加 2 秒「增量包覆盖解压到 `DataOG.exe` 同级目录并以 `--smoke-test` 验证 `patch_active=True`」冻结态实测后，同步上传并发布 **完整客户端 + 签名增量包** 双产物至 GitHub Release；同步在 `build_exe.py` 注册 `--hidden-import=update_bootstrap`/`core.app_kernel` 并排除 `build_update_pack`。
- **增量升级端到端与安全对抗回归测试 (`tests/test_incremental_updates.py`, `tests/test_modular_architecture.py`)**：
  - 新增 6 项全面测试覆盖混淆路径与公钥字节一致性、同系列累积/跨系列拒绝策略、Ed25519 域隔离与单字节/多余文件/路径穿越/Zip-Bomb/白名单防篡改、真实子进程双渠道 `sys.meta_path` 加载/崩溃自愈/盘上篡改/`boot_guard` 自动回退、Gate 2 零路径泄露 API 闭环与 Node.js 前端 DOM 渲染（全套自动化测试扩展至 **103 项**）。

---

## [3.2.4] - 2026-11-24

> **数据标准对标「部分落标 (`PARTIAL_COMPLIANT`)」状态区分与满足标准展示**：在对标核验时，若字段英文名符合数据标准但物理类型不满足当前所选落标标准、却符合同一标准下其他可选落标标准（如仓库DWS、集市、ArgoDB、Oracle、达梦、MySQL、OceanBase、GoldenDB 等）的物理类型要求，系统将其精准区分为「部分落标」并列出所满足的具体标准名称及物理类型。

### Added
- **数据标准跨格式档「部分落标」核验判定与统计 (`core/platform/standard_catalog.py`, `modules/standard_migrator/{bindings_mixin.py,report_mixin.py}`, `modules/cross_comparator/service.py`)**：
  - 新增 `StandardCatalog.resolve_physical_type_with_profile()` 与 `StandardCatalog.find_matching_alt_profiles()`，在严格排除当前选定/实际解析标准及空占位值（`/`、`#N/A`）后，基于归一化类型等价比对匹配同一标准下其他物理格式档。
  - 升级 `StandardCatalog.evaluate_column_compliance()`：当字段名匹配、当前类型不匹配但命中至少一个其他可选落标标准时，返回 `status="PARTIAL_COMPLIANT"`、`label="部分落标"`、`matched_alt_profiles` 清单及 `current_diff` 当前差异；`get_connection_binding_stats()` 与单库核验统计新增 `partial_compliant_count` / `partial_compliant_cols` 聚合；允许 `PARTIAL_COMPLIANT` 字段按需纳入贯标队列向当前标准改造；跨环境比对 `target_compliance` 同步透传 `PARTIAL_COMPLIANT` 状态。
- **前端工作台与离线报告全方位区分展示 (`static/js/views/{standard_migrator_view.js,cross_comparator_view.js}`, `core/platform/offline_report/{single_db.py,cross_env.py}`)**：
  - 单库「字段落标绑定与核验」新增 **「部分落标」** 筛选胶囊与琥珀色圆点指示，在结果列安全展示 `满足:` 标准标签及类型（超出 2 项折叠 `+N 项` 悬浮展开全部）和当前差异；左侧目录树表徽标同步感知部分落标并附提示；跨环境目标字段芯片直接标注「部分落标」与满足标准详情。
  - 单库离线 HTML 交互报告新增 `PARTIAL_COMPLIANT` 筛选项、汇总矩阵「部分落标」列、KPI 待整改计数及表/字段满足标准胶囊；单库 Excel 与跨环境离线 HTML/Excel 报告均完整呈现「部分落标」状态、黄色高亮标签与满足的标准名称明细。
- **单元与端到端回归测试 (`tests/test_platform.py`, `tests/test_modules_and_api.py`)**：
  - 新增 `test_evaluate_column_compliance_partial_alt_standard` 与 `test_partial_compliance_api_switch_format_and_offline_reports`（总测试增至 97 项）。

---

## [3.2.3] - 2026-11-24

> **内网环境「落标/跨环境比对」全链路性能核爆级治理（消灭 77s 端到端卡顿、214ms SQLite 反复开关库、684ms 锁竞争与 244ms Gate 1 主线程阻塞）**：基于内网诊断面板实测线索，一次性根除 `get_connection_binding_stats()` 引发的 SQLite O(N×M) 平方级扫描、每次操作重复开闭 SQLite 触发的 EDR 扫描风暴、Gate 1 同步阻塞 FastAPI 事件循环及落标核验/跨环境报告内部的 N+1 逐表读写循环。

### Fixed
- **根除 `get_connection_binding_stats()` O(N×M) 平方级锁死 (`core/platform/standard_catalog.py`)**：
  - 将原先包含 3 个未索引 CTE 与三重 `SCAN LEFT-JOIN` 的聚合 SQL（在企业库数千列规模下退化为数十秒全表嵌套循环并长时间死锁 `PlatformStateStore._lock`）重构为 2 次纯索引单表线性扫描 + 释放锁后的 O(N+M) 内存字典聚合，耗时从数秒～数十秒级压降至 **10ms 以内**。
- **落地 `PlatformStateStore` 持久化 SQLite 连接复用，消灭每次 214ms 开关句柄 + EDR 扫描开销 (`core/platform/storage/{base.py,platform_repos.py}`, `core/platform/workspace_hub.py`, `core/platform/context.py`)**：
  - 在 `_BaseStateStore` 持有 `"private"` 与 `"workspace"` 双通道持久长连接（`_managed_conn` 深度跟踪 + 外层边界事务自动提交/回滚 + `temp_store = MEMORY` + `cache_size = -16000` + `weakref.finalize` 与 `PlatformContext.close()` 安全释放，并在 `switch_workspace_db()` 时被动 WAL checkpoint 后无缝切换）；`workspace_hub` 对当前活动库复用 `checkpoint_workspace()` 免重开文件；`get_cached_table_meta()` 优先走精确主键索引查找。
- **消除 Gate 1 鉴权阻塞 FastAPI 主事件循环 (`core/platform/license_hub.py`, `app.py`)**：
  - 新增 10 秒纯内存零 I/O 热缓存 `try_fast_stamp_request()`（保留单调时钟防回拨检测，锁定/激活即时失效），未命中时通过 `run_in_threadpool` 异步下沉至工作线程池执行；同步将设备探针缓存放宽至 `120s`、时钟水印写盘节流放宽至 `300s`。
- **消除落标核验与跨环境报告 N+1 查询及只读点击冗余写盘 (`core/platform/standard_catalog.py`, `modules/standard_migrator/bindings_mixin.py`, `modules/cross_comparator/{service.py,io_and_report_mixin.py}`, `static/js/views/cross_comparator_view.js`)**：
  - 新增 `prune_stale_tables_bindings_batch()` 将 `check_compliance()` 逐表清理僵尸绑标收敛为单次批事务；点选查看表落标时先比对再按需清理并跳过状态/明细未变化的冗余 `UPDATE` 写锁。
  - `_build_cross_env_report_payload()` 提前一次性批量预加载全量 `cross_column_bindings`、源/目标第 2 步 `field_standard_bindings` 及标准字典并透传 `compare_single_table()` / `_build_dual_bookmark_rows()`，消除报告生成逐表 SQLite 风暴；跨环境工作台首屏后台预热延迟至 `1200ms`、上限调为 `20` 对避免抢占慢网通道。

### Added
- **诊断面板复用指标与高规模回归测试 (`core/platform/diagnostics_hub.py`, `tests/test_diagnostics_benchmark.py`)**：
  - `sqlite_stats` 新增 `private_reuses` / `workspace_reuses` 计数与启动阶段建连/复用计数回填；新增 `test_persistent_sqlite_reuse_and_gate1_fast_path_non_blocking` 与 `test_binding_stats_large_scale_speed_batch_prune_and_readonly_view` 回归测试（总测试增至 95 项）。

---

## [3.2.2] - 2026-11-24

> **CI 纯打包瘦身与 2 秒冻结态 `--smoke-test` 启动冒烟闭环**：将全量单元测试彻底收口至发布前本地执行，消除 GitHub Actions 与 `build_exe.py` 重复跑 4 次全量单测导致的耗时拖慢，将云端 Windows 构建发版链路压缩至纯打包 + 2 秒冻结态启动冒烟校验，同时把客户发行包内的 `tests/` 目录彻底剥离。

### Added
- **2 秒极速启动冒烟校验 (`app.py`: `--smoke-test` / `run_smoke_test`)**：
  - 使用零第三方网络依赖的内联 ASGI 探活器验证核心运行时模块可导入性、`static/` 资源完整性与 `dataog-ui-version` 一致性、隔离保险箱中 `create_app()` 初始化、五大插件模块自动发现挂载、内置方言知识库自动种子化、冻结态原生 `_license_shield` 加载状态，以及 `GET /`（防缓存头）、`GET /js/main.js`、`GET /api/platform/auth/status`（`X-DataOG-Trace-Id` / `Server-Timing` 诊断头）和 `GET /api/platform/bootstrap`（Gate 1 拦截 `401`）四路核心链路。
- **纯净无测试包防线 (`build_exe.py`: `check_no_tests_bundled`, `--skip-tests`)**：
  - `build_exe.py` 新增 `--skip-tests` 参数与 `DATAOG_SKIP_BUILD_TESTS` 环境变量支持，并在 `excluded_modules` 显式排除 `"tests"`、打包后校验 `dist/DataOG` 中不存在任何 `tests/` 目录或测试脚本（配合 `build_windows.bat` 透传参数 `%*`）。
- **流水线与打包门禁回归测试 (`tests/test_modular_architecture.py`)**：
  - 新增 `test_smoke_test_and_fast_ci_packaging_pipeline` 验证 `--smoke-test` 冒烟闭环与 CI 精简流水线约束，并升级构建产物零测试防线断言（总测试增至 93 项）。

### Changed
- **GitHub Actions 专注纯打包与 Release 发布 (`.github/workflows/ci.yml`)**：
  - 移除 `unit-tests` Job 与分支 `push`/`pull_request` 冗余触发，仅在推送 `v*` 版本标签或手动调度 `workflow_dispatch` 时运行 `build-windows-exe`；执行 `python build_exe.py --skip-tests` 后直接运行 `dist\DataOG\DataOG.exe --smoke-test` 验证冻结态运行包完整性并压缩发布至 GitHub Releases。
- **精简 PyInstaller 打包体积与隐藏导入 (`build_exe.py`)**：
  - 不再将 `tests/` 打包进客户发行包，并移除仅供单测 `TestClient`/标准库测试服务器使用的 `http.server`、`socketserver` 与 `unittest.mock` 隐藏导入。

---

## [3.2.1] - 2026-11-24

> **Windows CI 打包单测句柄泄露与时序竞态修复**：根治 `v3.2.0` 发布流水线在 Windows 打包阶段清理临时目录失败的问题，并加固临时压测文件清理、Windows 驱动盘符检测与冻结态测试依赖。

### Fixed
- **修复诊断测试未关闭 SQLite 连接句柄导致 Windows 清理报 `[WinError 32]` (`tests/test_diagnostics_benchmark.py`)**：
  - 将构造本地测试 SQLite 文件的 `with sqlite3.connect(...)` 改为 `with contextlib.closing(sqlite3.connect(...))`，确保临时数据库句柄在目录销毁前即时关闭（`-W error::ResourceWarning` 零警告通过）；
  - 将跨线程锁争用验证改为后台持锁 `0.15s` + 主线程确定性抢锁 (`lock_wait_max_ms >= 20.0`)，消除 Windows 定时器粒度造成的偶发竞态；补齐 `no_proxy` 环境变量清理及 Node 测试中原生 `URL` 构造器保留。
- **加固 Windows 磁盘检测与临时压测清理 (`core/platform/diagnostics_hub.py`, `build_exe.py`)**：
  - 为 `ctypes.windll.kernel32.GetDriveTypeW` 显式声明 `argtypes`/`restype`；
  - 临时 WAL 压测库清理前执行 `PRAGMA wal_checkpoint(TRUNCATE)` 与 `PRAGMA journal_mode = DELETE`，并在临时压测文件删除增加短退避重试以兼容杀软实时扫描短暂句柄锁；`build_exe.py` 补充 `--hidden-import=socketserver`。

---

## [3.2.0] - 2026-11-24

> **全链路性能剖析、全栈基准压测 (`Benchmark`) 与脱敏诊断日志包导出中枢**：针对内网/企业终端偶发的整体响应卡顿与无法定位阻塞环节的痛点，新增零写盘全内存链路追踪、端到端环回基准压测、自动瓶颈研判与一键脱敏 `.json` 诊断包导出，贯通「浏览器 → 本地环回/代理 → Gate 1 鉴权 → 事件循环/线程池 → SQLite 锁与开关库 → 远端 DB/AI」。

### Added
- **平台全链路诊断与基准压测中枢 (`core/platform/diagnostics_hub.py`, `core/platform/routes/diagnostics.py`, `core/platform/schemas.py`, `core/platform/router.py`)**：
  - **零扰动 ContextVar Span 追踪**：采用内存环形缓冲（最近 500 条 Trace / 200 条慢请求）与 `_ActiveRequestTrace` 聚合各类别耗时，绝不在采样链路写入 SQLite 放大磁盘/EDR 扫描开销；内置递归脱敏引擎，严格剥离私有存储物理路径、混淆文件名、DB 密码、LLM API Key、Bearer Token 与激活码。
  - **一键全栈基准测试 (`POST /api/platform/diagnostics/benchmark`)**：自动测量 FastAPI 事件循环唤醒抖动、AnyIO 线程池调度排队、Ed25519 CPU 算力、本机网卡/设备指纹探针（缓存态 vs 强制刷新）、主机名/DNS/`localhost` 解析、本地 4KB `fsync` 与 1MB 读写吞吐（临时文件自动清除）、SQLite 私有/工作区库开关耗时与临时 WAL 事务提交、`bootstrap` 子阶段剖面，以及可选的已配置数据库连接（DNS / TCP / 握手）和 AI 端点（DNS / TCP / TLS 上下文 / `/models`）逐段耗时探测。
  - **脱敏运行环境快照与自动瓶颈研判**：自动识别存储盘类型（含 Windows `GetDriveTypeW` 与 UNC 判定）、系统/环境代理与 `NO_PROXY` 对 `127.0.0.1`/`localhost`/`<local>` 环回豁免状态、SQLite WAL 状态，并自动生成 `CLIENT_LOOPBACK_OVERHEAD`、`PROXY_NO_BYPASS_LOOPBACK`、`AUTH_GATE1_SLOW`、`DISK_OR_EDR_IO_SLOW`、`SQLITE_LOCK_CONTENTION`、`EVENT_LOOP_OR_THREADPOOL_LAG`、`BOOTSTRAP_HEAVY`、`REMOTE_DB_OR_LLM_SLOW` 诊断结论。
  - **诊断接口路由**：新增 `/api/platform/diagnostics/{ping,overview,traces/{trace_id},benchmark,export,clear,config}`（全量受 Gate 1/2 保护），支持一键下载 `DataOG_Diagnostics_YYYYMMDD_HHMMSS.json`（含前后端 `trace_id` 合并 `traces_merged`、客户端资源/长任务快照、最近 200 条执行日志及服务日志尾部 300 行）。
- **全底座零耦合耗时埋点 (`app.py`, `core/platform/{context.py,storage/base.py,license_hub.py,driver_manager.py,connection_hub.py,metadata_hub.py,query_engine.py,llm_hub.py,http_utils.py}`)**：
  - `app.py` 中间件自动记录每条 API 请求 `auth_gate1_ms` / `handler_ms` / `total_ms` 并下发 `X-DataOG-Trace-Id`、`X-DataOG-Server-Ms`、`X-DataOG-Auth-Ms`、`X-DataOG-Handler-Ms` 与 `Server-Timing` 响应头（同时静默 `/diagnostics/ping` 正常 200 访问日志）。
  - `storage/base.py` 新增 `_TimedRLock` 统计外层锁等待/持锁峰值，并分别测量私有库与工作区库 `open_ms`/`close_ms`/`session_ms`；各中枢同步接入 `license` / `bootstrap` / `driver` / `jvm` / `db` / `metadata` / `query` / `llm` / `threadpool` / `task` 分类 Span。
- **前端全链路遥测与「系统配置 → 性能诊断」面板 (`static/js/core/{perf_monitor.js,http.js,platform_api.js,dom.js}`, `static/js/views/{diagnostics_view.js,settings_view.js}`, `static/index.html`, `static/js/main.js`, `static/css/workbench.css`)**：
  - `perf_monitor.js` 与 `http.js` 自动记录每次 `fetch`/上传/下载的客户端总耗时、网络/代理差值 (`network_gap_ms`)、主线程 `longtask` 与慢静态资源清单，并提供 10 串行 + 6 并发本地环回 RTT 基准测试。
  - 新增 **「系统配置 → 性能诊断」** 分区与顶部 **「执行日志」** 弹窗快捷 **「性能诊断」/「导出诊断包」** 按钮，支持 6 格 KPI 看板、自动瓶颈卡片、全栈压测及点击请求行弹出 `<dialog>` Span 瀑布详情。
- **全链路诊断与脱敏导出回归测试 (`tests/test_diagnostics_benchmark.py`, `tests/test_modular_architecture.py`)**：新增 4 项自动化测试覆盖 Gate 1/2 拦截、响应头与 Span 瀑布、`_TimedRLock` 锁竞争、SQLite/Mock LLM 分段探测、零路径/零密钥脱敏防线及 Node.js 前端真实交互闭环。

---

## [3.1.0] - 2026-11-24

> **AI 助手聊天纯文本/SQL 粘贴、受限 CSV 上传与超长内容防爆窗分步拆解引擎**：聊天输入框原生支持剪贴板文本/文件粘贴（`.txt`/`.sql` 等）与受限 `.csv`/`.tsv` 文件上传/拖拽，并在超出大模型上下文预算时通过语义智能分片、CSV 内存只读 SQLite 沙箱探查、按需检索工具及 Map-Reduce 分步批处理彻底防止爆窗。

### Added
- **聊天附件解析、防爆窗分片与 CSV 内存沙箱引擎 (`modules/ai_assistant/attachments.py`)**：
  - 白名单校验与体积上限保护：纯文本/SQL/日志/配置文件（`.txt` / `.sql` / `.ddl` / `.md` / `.json` / `.xml` / `.yaml` / `.yml` / `.log` / `.ini` / `.cfg` / `.conf` / `.py` / `.sh` / `.bat` / `.ps1` 等）上限 `5 MB`，`.csv` / `.tsv` 表格文件上限 `2 MB`，单轮最多 `5` 个附件；拦截空字节二进制伪装，自动兼容 UTF-8 / GB18030 / GBK / latin-1 解码。
  - **语义智能分片**：基于词法多语句边界切分 `.sql`/`.ddl`（支持最多 5000 条语句，词法报错脚本自动回退行切分）；基于 `csv.Sniffer` 解析 CSV 并保留 `'001024'` 前导零编码列为 `TEXT`、生成零 Token 本地字段画像并让每个 CSV 分片携带表头；Markdown/纯文本按标题与行号区间切分，单行无换行超长内容执行二分硬切，严格将每片控制在 `CHUNK_HARD_MAX_TOKENS = 2800` 以内。
  - **CSV 内存只读 SQLite 沙箱 (`query_csv_in_memory`)**：复用 `validate_readonly_sql` 白名单并在 `:memory:` 开启 `PRAGMA query_only = ON`、3 秒进度回调与操作数上限熔断，直接在表 `csv_data` 上执行 SQL 统计聚合，无需把数十万字符原文塞入 Prompt。
- **Layer 2 私有附件存储与防爆窗调度闭环 (`modules/ai_assistant/{__init__.py,storage_mixin.py,tools.py,schemas.py,router.py,service.py}`)**：
  - 新增私有表 `ai_assistant_attachments` 与 `ai_assistant_attachment_chunks`（已在 `MODULE_SPEC.private_tables` 登记 `scope="private"`），随会话级联删除并清理 24 小时悬空草稿，`.dataog.db` 工作区导出严格零包含。
  - 新增 `POST /api/modules/ai_assistant/attachments/upload`、`POST /attachments/text`、`GET /attachments/{id}`、`DELETE /attachments/{id}` 接口，`/dialects` 下发前端阈值契约 `attachment_limits`。
  - `AssistantToolbox` 扩展至 10 个安全工具：新增 `search_attachment`、`inspect_attachment_chunk` 与 `query_csv_attachment`（结果同步渲染为标准 `DataGrid` 内联表并支持一键导出）。
  - 防爆窗三策略路由：`<= 3500` tokens 走 `inline` 直通（历史消息仅存轻量元数据，不重复污染后续会话上下文）；超大 CSV 默认走 `on_demand` 工具按需探查；超长 `.sql`/`.txt` 自动启用 `stepped_batch` Map-Reduce 逐片拆解分析（每批默认 `8` 片/上限 `12` 片、累积 `<= 1400` 字符滚动摘要，未全覆盖时自动下发「继续拆解下一批」接续芯片）。
- **AI 助手聊天窗口粘贴/上传/预览交互升级 (`static/js/apps/ai_assistant/{api.js,view.js,style.css}`)**：
  - 聊天输入框支持 `onPaste` 自动接管剪贴板文件及 `>= 4000` 字符或 `>= 80` 行的长文本生成附件卡片；主面板支持文件拖拽投递，工具栏新增「附加 .sql/.txt/.csv」按钮与客户端体积/后缀前置拦截。
  - 待发送附件胶囊支持点击弹出 `<dialog>` 原生模态预览（查看 CSV 列画像、样例 `DataGrid` 及分片原文）；包含大文件时自动显现策略选择栏（自动智能策略 / 分步逐片深度拆解 / 按需局部检索），消息区渲染附件徽标与「继续拆解」一键接续执行芯片。
- **端到端与沙箱测试补强 (`tests/test_ai_assistant_and_kb.py`)**：新增 `test_chat_attachments_csv_query_and_stepped_map_reduce`（校验拦截、GBK 前导零与 `:memory:` SQL 聚合、`DELETE` 只读沙箱阻断、无换行长文本硬切、small `.sql` `inline` 直通与历史隔离、`stepped_batch` Map-Reduce 滚动摘要防爆窗与接续芯片、`on_demand` 大 CSV 三工具闭环及工作区隔离/级联删除）并升级 Node.js 场景 5 前端真机交互验证。

---

## [3.0.2] - 2026-11-24

> **AI 助手与知识库运行时修复与真实交互测试补强**：根治点击发送消息或重建向量索引时抛出 `this.activityBar.run is not a function` 的前端方法调用错误，并全面排查修复默认就绪模型选择、发送态用户气泡占位及抽屉目录刷新兼容问题，将前端测试升级为真实交互闭环验证。

### Fixed
- **修复智能数据助手 (`Data.O.G`) 与参考知识库视图调用 `TaskActivityBar` 方法名错误 (`static/js/apps/ai_assistant/view.js`, `static/js/views/knowledge_view.js`)**：
  - 将 `AiAssistantView.sendUserMessage()` 与 `KnowledgeSettingsView` 的向量索引重建按钮误用的 `this.activityBar.run(...)` 统一修正为正确的 `this.activityBar.track(title, asyncFn, opts)`；补充 `isAbortError` 取消提示，消除执行对话命令即报 `this.activityBar.run is not a function` 的阻断故障。
- **修复模型自动选择、等待态交互反馈与抽屉目录刷新 (`static/js/apps/ai_assistant/view.js`, `static/js/apps/ai_assistant/drawer_pane.js`)**：
  - `_ensureSelectedModel()` 优先自动选中已就绪模型（`ready || has_api_key`），避免默认落到未配置密钥的内置服务商；
  - 发送中通过 `_pendingUserPrompt` 在对话流即时渲染用户问题气泡与进度状态提示；修复纯方言模式提案确认后目录刷新目标 `connection_id` 读取；
  - 修复右侧抽屉「刷新库表目录」按后端 `/metadata/{cid}/refresh` 顶层 `schemas`/`tables` 结构正确同步 `store.updateCatalogTree` 并弹出成功提示。

### Changed
- **前端真实交互端到端测试升级与全库静态防呆守卫 (`tests/test_ai_assistant_and_kb.py`)**：
  - 在 `test_frontend_ai_assistant_and_knowledge_modules_via_node` 中新增遍历 `static/js/**/*.js` 禁止出现 `.activityBar.run(` 的全库静态扫描，并借助增强后的 Node.js DOM 运行时真实执行 `AiAssistantView.sendUserMessage()`、提案卡片常规/高危 `CONFIRM` 门禁点击与拒绝、右侧抽屉知识引用/检索/库表刷新以及 `KnowledgeSettingsView` 检索与重建向量索引全流程闭环（断言零 `toast-error` 与请求头/参数契约）。

---

## [3.0.1] - 2026-11-24

> **热更新防缓存与桌面一键重载增强**：彻底解决客户端版本频繁覆盖升级或本地重启后，浏览器缓存锁死旧版 ES Modules（如看不到「参考知识库」或 3.0 新特性）的问题，同时在仓库 `knowledge_packs/` 补充华为 DWS 9.1 / 星环 Inceptor 9.x / 官方 PostgreSQL 19 离线初始化知识包与 GitHub 直连下载索引。

### Added
- **前端桌面顶部「一键重载」按钮与版本感知 (`static/index.html`, `static/js/main.js`, `static/js/core/state.js`, `static/js/core/platform_api.js`, `static/css/workbench.css`, `static/js/apps/index.js`)**：
  - 在顶部毛玻璃菜单栏日志按钮右侧新增 **「重载」(`#btn-menubar-reload`)** 按钮，登录门禁页与桌面任意应用内均可随时点击：自动尝试清理浏览器 Cache Storage 并附带防缓存时间戳执行无缓存整页重载（随后静默还原干净 URL）。
  - `bootstrapWorkbench` 与 `/api/platform/bootstrap` 强制采用 `cache: "no-store"`；`WorkbenchStore` 实时同步后端版本号并在菜单栏左上角品牌按钮与「重载」提示中展示当前运行版本；同步完善「系统配置」Dock 副标题为 `外观 · 工作区 · 连接 · 知识库 · AI`。
- **前后端静态目录版本一致性校验 (`app.py`, `static/index.html`)**：
  - 新增 `check_static_ui_version_sync()`，在 `<head>` 读取 `<meta name="dataog-ui-version" content="3.0.1" />` 并与 `APP_VERSION` 核对；若检测到用户升级时仅替换 `DataOG.exe` 而遗漏 `_internal/static/` 导致前后端版本不一致，启动台立即打印醒目警示与完整解压覆盖指引。
- **三库离线初始化知识库独立下载中心 (`knowledge_packs/`)**：
  - 新增面向华为 GaussDB(DWS) `9.1/8.3`、星环 Inceptor `9.3/9.4`（TDH 9.x & ArgoDB）与官方 PostgreSQL `19/18/17` 的 9 篇 Markdown 参考手册与 4 份轻量 `.json.gz` 离线知识包（严格独立存放于仓库不打入 `DataOG.exe`），并在 `knowledge_packs/README.md` 与 `README.md` 提供 GitHub 直连下载链接。
- **回归测试补强 (`tests/test_modules_and_api.py`)**：新增 `test_frontend_no_cache_headers_reload_button_and_ui_version_sync` 验证静态防缓存响应头、重载按钮挂载、图标缓存豁免及目录版本错配检测（全量自动化测试扩充至 **87 项**）。

### Fixed
- **修复浏览器锁死旧版懒加载 JS/CSS 导致升级后界面仍显示老版本 (`app.py`)**：
  - 在 `security_headers_and_csrf_middleware` 中为非 `/api/*` 的 `/`、目录入口与 `.html`/`.htm`/`.js`/`.mjs`/`.css` 静态资源统一下发 `Cache-Control: no-store, no-cache, must-revalidate`、`Pragma: no-cache` 与 `Expires: 0` 响应头（保留 `/dataog.ico` 与 `/api/platform/assets/*` 图标缓存性能），彻底消除跨版本覆盖升级后需要无痕模式或手动清除站点缓存的痛点。

---

## [3.0.0] - 2026-11-23

> **Data.O.G 3.0 正式版本**：基于 3.0 零耦合插件微内核体系，上线第五个独立 Dock 应用 **`Data.O.G`**（基于大模型的智能数据助手），配套平台级零新增依赖离线知识库 (`KnowledgeHub`) 与 DDL/写操作分级二次确认门禁 (`sql_risk_guard`)。

### Added
- **平台级零新增依赖离线参考知识库 (`core/platform/knowledge_hub.py`, `builtin_dialect_kb.py`, `routes/knowledge.py`, `llm_hub.py`, `static/js/views/knowledge_view.js`)**：
  - **严格 0 KB 新增第三方依赖**：纯标准库 + 已有 `openpyxl` 支持 `.md` / `.txt` / `.sql` / `.html` / `.htm` / `.json` / `.csv` / `.docx`（含 XXE 与解压膨胀防护）/ `.xlsx` 解析切分，并借助 SQLite 原生 FTS5 + BM25 实现中英文与报错码（`ORA-00942`、`ERROR 1064`、`DISTRIBUTE BY` 等）混合检索；内置 11 篇主流方言速查卡且用户上传资料默认享有更高排序权重。
  - **方言硬隔离与两阶段渐进读取**：按目标数据库方言（仅检索当前方言 + `GENERIC`）硬过滤防止跨库语法串味；支持先搜命中摘要再按需读取上下邻近段落原文，全部资料归属 Layer 2 本机私有保险箱（跨工作区全局共享且不撑大 `.dataog.db`），支持按方言导出/导入轻量 `.json.gz` 知识包分享。
  - **可选 Embedding 语义混排 (`LLMHub.create_embeddings`)**：支持在「系统配置 → 参考知识库」可选接入 OpenAI 兼容 `/embeddings` 接口做 RRF 混合排序；离线或网关不可达时自动无感退回纯 FTS5。
- **DDL 与写操作词法级风险分级与安全切分底座 (`core/platform/sql_risk_guard.py`)**：
  - 支持在字符串、注释与 `$tag$` Dollar-Quoting 外安全切分多条语句，服务端独立将语句定级为 `READONLY`、`STANDARD_WRITE`（`CREATE`/`ALTER`/`COMMENT`/`INSERT`/`MERGE`）或 `HIGH_RISK`（`DROP`/`TRUNCATE`/`DELETE`/`UPDATE`/`GRANT`/`REVOKE`/`ALTER ... DROP` 等），并为单表 `DELETE`/`UPDATE` 自动生成经 `validate_readonly_sql` 验证的影响行数只读预估查询。
- **第五个独立 Dock 应用 `Data.O.G` (`modules/ai_assistant/`, `static/js/apps/ai_assistant/`)**：
  - **双模式与全局研发运维调度**：严格遵守 3.0 模块隔离规范与现有「数据探查」完全并行零耦合；支持「在线连库模式」（调度全局连接、元数据与视图血缘、硬件级只读 SQL 与 `EXPLAIN`）与「离线纯方言模式」（无数据库连接即可按选定方言配合知识库完成语法确认、SQL 改写、报错排障与 DDL 建模）。
  - **循序渐进多轮探索引擎**：提供场景芯片（`自动识别` / `数据查询` / `报错排障` / `性能优化` / `语法确认` / `DDL 助手`）、歧义场景交互式「澄清确认卡」、7 工具自主只读循环（含 SQL 报错自动结合元数据与知识库自我修正、真实 `EXPLAIN` 诊断）、可点击溯源的知识引用角标、内联可导出结果表、末尾「下一步推进建议」及长对话滑动摘要压缩。
  - **独立可折叠三栏界面**：左栏多轮会话管理 + 中央渐进对话流 + 按需滑出右侧「库表速览 / 参考知识库」双标签抽屉。
- **全链路自动化测试 (`tests/test_ai_assistant_and_kb.py`, `tests/test_modular_architecture.py`)**：新增 SQL 分级切分、零依赖多格式解析与 FTS5 方言隔离、多轮澄清与自我纠错、DDL/高危写确认防篡改与批执行以及 Node.js 3.0 前端验证共 5 项测试（全量自动化测试增至 **86 项**）。

### Security
- **写操作物理级隔离与分级二次确认防绕过门禁**：自主推理工具箱物理仅持有 `execute_readonly_sql` 只读通道；任何 DDL 与写操作均强制落入带校验哈希的待确认提案卡片，高危语句展示影响行数估算与警告并强制输入 `CONFIRM` 解锁；即使用户在确认卡片内手改 SQL，服务端每次提交均重新独立词法定级（阻止 `INSERT` 改 `DROP` 绕过），支持多条有序 DDL 批执行、失败自动回写对话并支持一键触发 AI 诊断修复。

---

## [2.9.2] - 2026-11-23

### Added
- **单库与跨环境库级报告支持 Schema 选择与表级落标范围聚焦 (`modules/standard_migrator`, `modules/cross_comparator`, `static/js/`)**：
  - **单库落标贯标报告 (`report_mixin.py`, `router.py`, `bindings_mixin.py`)**：`/bindings/report.html`、`/bindings/report.xlsx` 与预填模板 `/bindings/template.xlsx` 新增 `schemas` 多选参数；报告接口默认开启 `only_bound_tables=true`，仅对至少有 1 个字段绑定落标需求的表（表一级在落标范围）与所选 Schema 内的贯标队列执行核验及导出；在探查前直接剪枝未绑标表且不触发全库目录采集，探查后对历史僵尸绑标清空变零绑标的表进行兜底剔除（保留库内缺表但有绑标的需求表），返回 `report_scope` 范围明细。
  - **跨环境库级比对报告 (`io_and_report_mixin.py`, `router.py`, `service.py`, `governance_repos.py`)**：`/report.html` 与 `/report.xlsx` 新增 `source_schemas`、`target_schemas` 与默认 `only_bound_tables=true`；在 `list_cross_tables()` 增加 `bound_std_count` 统计、`get_role_connection_info()` 增加 `binding_stats`，并在探查前剪枝零绑标表对且在推荐同名表/单侧独有表清单中同步过滤零绑标表（同时保持全量 `all_saved_tables` 去重防误归类），避免对无关 Schema 与无落标需求表进行大规模对比。
  - **前端导出弹窗与离线 HTML 范围标注 (`export_report_modal.js`, `standard_migrator/modals.js`, `cross_comparator/modals.js`, `offline_report/`)**：扩展 `openExportReportModal` 支持 Schema 多选标签组（含绑标/总表计数、快速「仅选含绑标」、刷新目录与超 10 项持久搜索过滤）与默认勾选的「仅包含已绑定落标需求的表（表级落标范围）」开关及实时范围预览；离线 HTML 报告顶栏新增范围徽标与 KPI 过滤计数提示（保留单 Sheet 名与「导出全库 Excel」按钮契约）。
  - **自动化回归测试 (`tests/test_modules_and_api.py`, `tests/test_demo_sandbox.py`)**：新增单库与跨环境 Schema 筛选及 `only_bound_tables` 剪枝/兜底测试，扩充全量自动化单元测试至 **81 项**。

---

## [2.9.1] - 2026-11-23

### Fixed
- **修复 GitHub Actions 零 `httpx` 环境测试失败与 Windows 独立打包 `DataOG.exe --test` 冻结态自检回归 (`tests/test_modular_architecture.py`, `build_exe.py`)**：
  - 将 `tests/test_modular_architecture.py` 中的 `fastapi.testclient.TestClient`（隐式依赖被裁剪的 `httpx`）切换为项目零依赖标准库 ASGI `tests.test_modules_and_api.TestClient`，修复仅安装 `requirements.txt` 的 CI `unit-tests` 与无 `httpx` 冻结包测试崩溃，并补充全量 `tests/test_*.py` 零 `httpx` 静态防线守卫。
  - 修复 `build_exe.py` 打包客户版 `DataOG.exe` 时整目录拷贝 `tests/` 导致开发期测试 (`test_admin_console.py`、`test_demo_sandbox.py`) 随包进入 `_internal/tests/` 的问题（因 `tools`/`demo_sandbox` 已被严格排除于安装包之外，导致自 v2.7.1 起 Windows CI `DataOG.exe --test` 自检失败并阻断 GitHub Release 发布）；新增 `stage_customer_tests_dir()` 仅暂存客户运行时自检测试并增加构建后泄露校验。
- **底座插件发现与工作区表隔离边界加固 (`core/platform/module_registry.py`, `core/platform/storage/base.py`, `tests/test_modular_architecture.py`)**：
  - `module_registry._iter_child_package_names()` 补充 `__spec__.loader` 回退路径，增强 PyInstaller 冻结态插件发现兼容性。
  - `PlatformStateStore.register_workspace_tables()` 与 `register_private_tables()` 补充私有表越权注册拦截（与 `register_table_schema` 保持一致）。
  - 为 `tests/test_modular_architecture.py` 中 Node.js 子进程调用显式指定 `encoding="utf-8", errors="replace"`，避免 Windows 非 UTF-8 控制台编码异常。

---

## [2.9.0] - 2026-11-23

> **2.X 终结规整与瘦身里程碑（3.0 模块化基石）**：全面重构后端插件微内核与前端桌面应用注册体系，拆解历史巨型单体文件、消除跨模块重复实现与冗余 CSS，实现未来 3.0 新增功能模块与现有 2.X 功能零耦合即插即用。

### Added
- **后端插件微内核与自动发现机制 (`core/platform/module_registry.py`, `core/platform/http_utils.py`)**：
  - 新增声明式 `ModuleSpec` / `ModuleRegistry`、`discover_module_specs()` 与 `mount_discovered_modules()`；四大现有模块均在 `modules/<id>/__init__.py` 导出 `MODULE_SPEC`，`app.py` 彻底移除硬编码模块导入、清单声明与路由挂载，3.0 新增后端模块零改 `app.py` 即可自动发现接入（含运行期动态挂载自动插入根路径静态托管之前）。
  - 新增 `core/platform/http_utils.py` 统一封装 `json_error`、`extract_task_id`、`file_download_response`、`run_tracked_task`（含 `cancel_check` 注入）与 `run_tracked_upload`，消除全部插件路由层重复进度/下载样板代码。
  - `AssetStore` 新增 `register_app_id()` 动态注册机制，3.0 新桌面应用通过 `ModuleSpec.desktop_app_id` 自动接入系统外观图标自定义槽位。
  - `PlatformStateStore` 与 `WorkspaceManager` 新增插件共享工作区表 (`register_table_schema(..., scope="workspace")`) 与扩展工作区元键 (`register_workspace_meta_keys`) 自动纳管能力，3.0 模块专属工作区表自动随 `.dataog.db` 导出/克隆/导入，私有表 (`scope="private"`) 严格物理阻断零泄露（保持 `WORKSPACE_FORMAT_VERSION = "2.7.0"` 100% 兼容）。
- **前端桌面应用插件注册中心与按需懒加载 (`static/js/core/app_registry.js`, `static/js/apps/index.js`, `static/js/core/http.js`, `static/js/core/platform_api.js`, `static/js/api/*.js`)**：
  - 新增 `registerDesktopApp()` 声明式桌面应用注册中心，支持动态 `import()` 按需懒加载、自定义 SVG 矢量路径 (`registerIconPath`)、默认渐变背景、应用专属 CSS 按需注入 (`stylesheets`) 与工作区切换自动销毁策略 (`resetOnWorkspaceSwitch`)；`main.js` 彻底零静态导入任何业务 View，`static/js/ui/*` 零耦合业务 API。
  - 将原 898 行单体 `static/js/core/api.js` 拆分为 `core/http.js`（传输原语）、`core/platform_api.js`（平台共享接口）与 `api/{migrator,cross,ddl,explorer}_api.js`（各模块独立客户端），保留 `core/api.js` 轻量兼容重导出入口。
- **3.0 模块开发指南与专项回归测试 (`docs/MODULE_SDK_3_0.md`, `tests/test_modular_architecture.py`)**：
  - 新增 `docs/MODULE_SDK_3_0.md` 规范 3.0 零侵入开发范式与底座能力矩阵；新增 6 项模块化架构端到端回归测试（覆盖冻结态单/多文件插件发现、底座零反向导入、全路由 Gate 2 覆盖、SQL 关键字列工作区流转、前端 `main.js` 异步懒加载竞态/失败恢复与拆分 Mixin 运行时验证；全套自动化单元测试扩充至 **79 项**）。

### Changed
- **核心单体文件全面拆解瘦身与去重**：
  - `core/dws_engine.py` 移除 13 处共 ~374 行与 `core/platform/dialects` 重复拷贝的标识符/类型/DWS DDL 解析函数，直接复用并向后兼容重导出底座实现。
  - `core/platform/storage.py` (3,809 行) 按职责拆解为 `core/platform/storage/` 子包（`schema.py`、`base.py`、`legacy_migration.py`、`platform_repos.py`、`governance_repos.py`、`__init__.py`）。
  - `core/platform/router.py` (1,281 行) 拆解为 `core/platform/routes/` 五个高内聚领域子路由模块，聚合入口瘦身至 24 行。
  - `core/platform/offline_report.py` (3,024 行) 拆解为 `core/platform/offline_report/` 子包（`runtime.py` 通用离线 HTML+Excel 引擎可供 3.0 模块复用、`single_db.py`、`cross_env.py`）。
  - `modules/standard_migrator/service.py` (3,043 行) 与 `modules/cross_comparator/service.py` (3,783 行) 拆分为高内聚内部 Mixin 模块；四个插件路由文件统一基于 `http_utils.py` 精简约 375 行重复胶水代码。
  - 前端 `workspace_view.js` 拆出 `workspace_merge_wizard.js`，`standard_migrator_view.js` 拆出 `standard_migrator/modals.js`，`cross_comparator_view.js` (3,889 行) 拆出 `cross_comparator/{modals,endpoint_deck,pair_picker}.js` 三个子模块。

### Removed
- 清理 `static/css/workbench.css` 中已彻底废弃的历史 v2.0 三栏比对 (`.tri-compare-grid` / `.tri-lane*` / `.spine-*`) 与 v2.3 双列拟物书签 (`.dual-compare-*` / `.bookmark-*`) 死样式共计 ~392 行。

---

## [2.8.2] - 2026-11-23

### Fixed
- **彻底修复字段改名/删改贯标后落标统计出现「`6/8` 僵尸绑标虚高」缺陷 (`core/platform/standard_catalog.py`, `modules/standard_migrator/service.py`, `static/js/views/standard_migrator_view.js`, `tests/test_platform.py`, `tests/test_modules_and_api.py`)**：
  - **根因**：执行单条 `execute_single`、批量 `execute_batch` 或保序重建 `execute_rebuild` 完成字段改名（如 `acct_no -> acct_legacy_no`、`acct_code -> acct_no`、`open_dt_txt -> open_dt`）后未将 `field_standard_bindings` 迁移至新列名；手工重绑新列后，改名前遗留的 `acct_code`/`open_dt_txt` 僵尸行继续停留在工作区表中并计入 `get_connection_binding_stats()`，导致 6 列物理表被统计为 `6/8`。
  - **四重修复**：
    1. 在 `StandardCatalog` 新增单事务原子改名迁移 `migrate_renamed_column_bindings()`（完整兼容链式改名与双方互换而不触发 `UNIQUE` 冲突）与安全物理列裁剪 `prune_stale_table_bindings()`（空列集防误删）；
    2. 在 `StandardCatalog.get_connection_binding_stats()` 关联已缓存的 `meta_columns`，自动剔除物理表已不存在的僵尸绑标（同时完整保留尚未探查缓存表的预绑统计），并附带返回 `total_cols`；
    3. 在 `StandardMigratorService` 的 `execute_single`/`execute_batch`/`execute_rebuild` 执行成功后自动调用 `_post_migration_sync_bindings_and_metadata()` 迁移绑定并强刷目标表元数据与实时落标状态，且在 `_get_table_compliance_with_meta()` 与 `batch_check_compliance()` 期间自动清理孤儿绑定；
    4. 前端 `StandardMigratorView` 贯标后即时同步目录树徽标（附带物理表总列数悬浮提示）并在切回绑定视图时自动刷新新列名列表。
  - 新增 `test_binding_rename_migration_stale_pruning_and_live_stats_filtering` 与 `test_migrator_execution_migrates_bindings_and_prunes_stale_stats` 回归测试（全套单元测试增至 73 项）。

---

## [2.8.1] - 2026-11-23

### Fixed
- **跨平台 AI HTTPS TLS 根证书多级自动解析与 macOS 空白 CA 仓修复 (`core/platform/llm_hub.py`, `tests/test_platform.py`)**：
  - 根因：macOS 官方 Python.org 安装包默认 `ssl.create_default_context()` 加载 `0` 张根证书，调用 `https://api.deepseek.com` 等公网 HTTPS AI 接口时即便对方证书链完整且 API Key 正确，也会在 TLS 握手期触发误导性的 `[SSL: CERTIFICATE_VERIFY_FAILED] self-signed certificate in certificate chain` 报错。
  - 修复：新增 `build_llm_ssl_context()`，严格保持完整 TLS 证书链与主机名校验前提下，按优先级支持 `SSL_CERT_FILE`/`SSL_CERT_DIR` 环境变量覆写、系统信任库 `truststore`（自动信任 macOS 钥匙串系统根与企业代理根证书）、系统常见 CA Bundle（`/etc/ssl/cert.pem` 等）、可选 `certifi` 与 macOS `/usr/bin/security` 系统根导出兜底；并在真实 `SSLCertVerificationError` 时给出包含 `SSL_CERT_FILE` 配置指引的中文报错提示。
  - 同步新增 `test_llm_hub_tls_ssl_context_fallback_and_cert_error_hint` 单元测试（全套单元测试增至 71 项）。

---

## [2.8.0] - 2026-11-22

### Added
- **可视化本地管理员总控台 (`tools/admin_console/`, `DataOG_Console.command`, `tools/start_admin_console.sh`, `tools/start_admin_console.bat`)**：
  - 新增独立浏览器端桌面化总控台（默认监听 `127.0.0.1:18090`，严格由 `build_exe.py` `excluded_modules` 排除于客户端发行包之外），提供双击启动器 `DataOG_Console.command` 与 `python3 -m tools.admin_console` 一键入口，无需记忆任何命令行参数。
  - **认证与安全隔离 (`tools/admin_console/auth.py`, `server.py`)**：内置管理员账号密码登录门禁（`PBKDF2-HMAC-SHA256` 60 万次加盐哈希落盘至 `.keygen_secrets/admin_console_auth.json`、`0o600` 权限且严格 `.gitignore`），配套 `HttpOnly` + `SameSite=Strict` 会话 Cookie、60 秒 5 次错误 429 暴力破解限流、`Sec-Fetch-Site` CSRF 防护、严格 CSP（零内联脚本与样式）及前端零 `innerHTML`/零阻塞弹窗安全 DOM 工厂 (`static/console.js`)。
  - **总览与一键编排 (`tools/admin_console/service.py`)**：点击「一键启动全套演示环境」后台流式编排拉起启明银行三引擎 Docker 沙箱并灌入 3 万+ 行样本、幂等装配隔离演示目录（双工作区与三引擎本机凭据）、调用本地 `DataOG_Keygen` 自动签发并激活演示版工作台；支持独立启停与实时查看「演示隔离版 (`18081`)」与「日常正式版 (`18080`)」Data.O.G 进程与日志。
  - **离线激活码签发中心**：集成设备指纹展示、客户 `REQ1-...` 申请码可视化解码预览、四种模式（本机专属/申请码/手工机器码+IP/全局通用）与 8 档有效时长签发、本地加密台账 (`.keygen_secrets/admin_issue_history.json`)、一键编译器编译 `DataOG_Keygen` 以及签发后一键直接激活本机演示版或正式版 Data.O.G（实时刷新运行中进程缓存）。
  - **演示沙箱控制、DBeaver JDBC 速查与 AI 剧本复制**：提供 Docker 三引擎启停/5 秒极速重置 DWS/全量重置/5 大业务暗雷精确核验面板，完整呈现华为 DWS (PG16 `15432`)、星环 Inceptor (Spark Thrift `11000`)、核心 MySQL (`13306`) 的 DBeaver JDBC URL 与驱动配置避坑说明（含一键复制），并内置 5 个高层演示 AI 探查提问词与 4 道只读硬防线钓鱼测试复制卡片。
- **管理员总控台安全性与功能自动化测试 (`tests/test_admin_console.py`)**：新增 3 项完整回归测试，覆盖首次初始化封禁、401/429/403 安全防线、密码轮换、`REQ1-...` 解码与参数校验、激活码签发台账及目标激活、DBeaver URL 契约、5 大暗雷剧本校验以及客户端零引用/前端零 XSS 静态扫描（全套单元测试增至 70 项）。

---

## [2.7.1] - 2026-11-20

### Added
- **「启明商业银行」信创数仓治理混合演示沙箱套件 (`demo_sandbox/`)**：
  - 提供独立容器编排与运维脚本 (`docker-compose.yml`、`sandbox_ctl.py`、`sandbox.sh`)：以 PostgreSQL 16 (`15432`) 仿真华为 GaussDB(DWS)、Spark 3.5.5 HiveThriftServer2 (`11000`) 仿真星环 Inceptor、MySQL 8.0 (`13306`) 扮演核心交易源库，并支持 `--registry-prefix` 镜像加速、`reset` 8 秒不重启容器极速复原及 `bootstrap-demo-home` 隔离预装。
  - 构建 164 条金融数据标准资产 (`banking_catalog.py`)，支持导出 46 列多库物理格式标准字典 Excel 与批量绑标示范模板；构建确定性造数引擎 (`live_seeder.py`)，灌入约 3 万行客户/账户/合同/借据/流水/押品/授信样本，精准注入 5 大金融业务暗雷（7 笔负余额不良 `-1,680万`、12 笔逾期 >180 天错标正常 `1.48亿`、48 笔 `4.95~4.99万` 反洗钱拆单 `238.92万`、核心 MySQL vs DWS `3,650万` 授信对账差额、5 笔 `>=1000万` 零利率无押品放款 `9,000万`）及 `DIRECT_ALTER` / `TABLE_REBUILD` 现场真改表靶表、四层级联视图。
  - 构建双零密钥 `.dataog.db` 工作区生成器 (`workspace_builder.py`)，产出活库现场工作区与 156 星环表×162 DWS 表超大规模压测兜底工作区，配套高层演示剧本 (`DEMO_PLAYBOOK.md`)；同步更新 `build_exe.py` 与 `.gitignore` 严格隔离生成产物与安装包。
- **每次变更强制升版打 Tag 与 CI 自动发版闭环规范 (`.agents/skills/release-and-ship/SKILL.md`, `AGENTS.md`, `tests/test_workspace_separation.py`)**：
  - 在 `AGENTS.md` 第 4 节固化「任何代码/前端/打包/运行变更合入 `main` 后必须同步 SemVer 版本号、归并 `CHANGELOG.md` 正式版本并创建推送 `vX.Y.Z` 附注标签触发 GitHub Actions Windows `DataOG.exe` 自动编译与 Release 发布」铁律，配套新建 `.agents/skills/release-and-ship/SKILL.md` 标准化发版 SOP（含防误改 `WORKSPACE_FORMAT_VERSION` 护栏），将 `AGENTS.md` 精简至 `< 24 KB` 消除上下文截断，并将 `/api/platform/bootstrap` 版本单测改为与 `app.version` 动态对齐。
- **全量自动化测试扩充至 67 项 (`tests/test_demo_sandbox.py`, `tests/test_core.py`, `tests/test_platform.py`, `tests/test_modules_and_api.py`)**：新增标准 PostgreSQL 无 DWS 系统函数安全降级单测、Spark/新版 Inceptor `DESCRIBE FORMATTED` 解析单测、零 Docker 银行沙箱全链路闭环单测、仅注释差异 SQL 生成与多方言预览单测（`test_comment_only_migration_sql_and_multi_dialect_preview`）以及全局跨表/跨库持久化贯标队列与前端防重绘收敛端到端单测（`test_global_persistent_migration_queue_perf_and_sql_preview`）。

### Changed
- **全局持久化贯标执行队列与操作精简 (`core/platform/storage.py`, `core/platform/workspace_hub.py`, `modules/standard_migrator/`, `modules/cross_comparator/service.py`, `static/js/views/standard_migrator_view.js`, `static/js/core/api.js`)**：
  - `migration_items` 新增 `connection_id` 字段并支持增量 Upsert（`upsert_migration_items`）与精准批量移除（`POST /api/modules/standard_migrator/checklist/delete-items`），同步适配工作区合并重映射；切表、切换数据源或从「3. 跨环境比对」推送均不再清空既有队列任务，纳入队列后保持停留在绑定页并实时点亮 `已入队` 状态。
  - 彻底移除「字段落标绑定与核验」行内冗余的「重建贯标 / 生成贯标」双按钮分支，收敛为数据标准绑定（`换绑`/`选标`/`解绑`）与统一的 `纳入贯标`（批量按钮为 `纳入贯标任务` / `纳入本表待改字段`）。
  - 贯标队列按任务所属 `connection_id` 自动路由 `sync_items`、`execute_single`、`execute_batch` 及整表保序重建，并新增 `GET /api/modules/standard_migrator/items/{item_id}/sql` 按目标库方言预览单条 SQL。

### Fixed
- **全链路卡顿与响应慢系统性优化（零大模型 API 调用瓶颈消除） (`core/platform/license_hub.py`, `core/platform/storage.py`, `core/platform/standard_catalog.py`, `modules/standard_migrator/service.py`, `static/js/ui/data_grid.js`, `static/js/ui/database_tree.js`, `static/css/workbench.css`)**：
  - 明确单库落标绑定、入队生成与贯标 SQL 生成 100% 由本地确定性规则/方言引擎完成（未调用大模型 API）；精准定位真实慢因并完成四层优化：① 消除 `stage-migration` 每次同步全队列触发远端数据库连接与全库统计扫描，改为利用本地元数据与标准规范全内存预计算 DDL 与执行策略；② `LicenseHub` 新增 60 秒热验签缓存、`get_meta_batch` 单次读库、60 秒真实时钟水印落盘节流与 Gate 2 30 秒 HMAC 能力令牌快速复核（消除每请求重复 Ed25519 + 双倍 IO）；③ `StandardCatalog.purge_invalid_error_bindings` 按 `(workspace_db_path, connection_id)` 会话级幂等缓存去重（导入场景 `force=True`）；④ `DataGrid` / `DatabaseTree` 勾选与点选改为 `DocumentFragment` + 原位 DOM 类名同步（彻底消除全表重建重绘），搜索输入防抖 `120ms`，收敛 CSS 重度 `backdrop-filter` 模糊半径并为表格/目录树补齐 `contain: layout style` 与纯合成器 `taskPulse`。
- **修复「仅注释差异」场景生成错误重构/冗余 DDL 问题 (`core/platform/dialects/types.py`, `core/dws_engine.py`, `modules/standard_migrator/service.py`, `static/js/views/standard_migrator_view.js`)**：
  - 新增 `analyze_item_changes` 与 `item_requires_table_rebuild`，严格识别并保留仅注释差异列（兼容大小写与 `VARCHAR2`/`DEC`/`DOUBLE`/`DATETIME`/`STRING` 同义词）：即使处于 DWS 列存表或分布键/分区键上也绝不误触发整表重建（`TABLE_REBUILD`），`DIRECT_ALTER` 原地仅输出干净的 `COMMENT ON COLUMN`（不改原字段名大小写、零差异时不生成空 `BEGIN; COMMIT;`），整表重建顺带透传时跳过多余 `CAST`/`AS`；队列 `SQL` 按钮改为按任务直达多方言单条 SQL 预览弹窗（`openItemSqlPreviewModal`），对真实需重建项再引导打开保序重建脚本预览。
- **修复 `DWSMigratorEngine` 在标准 PostgreSQL 上探查 DWS 专有函数失败触发 `InFailedSqlTransaction` 问题 (`core/dws_engine.py`)**：将只读探查与执行路径中的 `with self._open_dws_connection() as conn:` 统一改为 `contextlib.closing(...)` 以确保 `conn.autocommit = True` 真正生效并在退出时释放连接，同时在各降级 `except` 分支补充 `_rollback_if_needed(conn)` 保护。
- **增强 `MetadataHub._probe_inceptor_table` 对 Spark Thrift / 新版 Inceptor `DESCRIBE FORMATTED` 的兼容解析 (`core/platform/metadata_hub.py`)**：支持 `Type=VIEW`、`View Text` 与 `Comment` 在首两列的详情提取。

---

## [2.7.0] - 2026-11-19

### Added
- **三层分离存储架构（无状态程序包 × 混淆本地私有保险箱 × 团队可共享工作区 `*.dataog.db`） (`core/platform/storage_paths.py`, `core/platform/storage.py`, `core/platform/workspace_hub.py`, `core/platform/context.py`, `core/platform/models.py`)**：
  - **Layer 1 无状态程序包**：应用安装目录（`DataOG.exe`、`_internal/`、`static/`）彻底不再创建或写入 `data/` 目录，`build_exe.py` 与 `.github/workflows/ci.yml` 打包产物严禁携带 `data/`，后续版本全量覆盖解压升级绝不会覆盖用户的个人配置与业务进度。
  - **Layer 2 混淆本地私有保险箱**：默认存储于操作系统当前用户私有隐藏目录（Windows `%LOCALAPPDATA%` + `FILE_ATTRIBUTE_HIDDEN`、macOS `~/Library/Application Support` 隐藏路径、Linux `$XDG_DATA_HOME`/`~/.local/share` 隐藏路径 + `0o700` 权限，支持 `DATAOG_HOME` 环境变量用于测试隔离），目录层级与数据库/单调时钟锚点文件名均经确定性混淆派生且对锚点内容进行混淆编码；统一隔离存放离线激活码、锁定状态、单调时钟密封、`llm_providers`（AI API Key）、个人数据库凭据库（`connection_credentials`，支持 `connection_id` 与 `(db_type, host, port, dbname)` / `jdbc_url` 端点指纹双通道自动匹配）、壁纸与图标资产、JDBC `.jar` 驱动包、本地 `execution_logs`、个人 AI 探查会话（`explorer_sessions` / `explorer_messages`）及本地工作区注册表（`workspaces`）。
  - **Layer 3 纯净团队共享工作区 (`*.dataog.db`)**：仅包含协同业务数据，结构上物理剔除 `user`/`password` 及所有私有表（`workspace_meta`、无密码 `connection_topology`、`standard_dictionary`、`field_standard_bindings`、`cross_table_bindings`、`cross_column_bindings`、`migration_items` 及可选 `meta_schemas`/`meta_tables`/`meta_columns` 缓存）。
- **团队工作区管理与三步引导式增量合并向导 (`core/platform/workspace_hub.py`, `core/platform/router.py`, `static/js/views/workspace_view.js`, `static/js/views/settings_view.js`, `static/js/views/connections_view.js`, `static/index.html`, `static/js/main.js`, `static/css/workbench.css`)**：
  - 新增全套 `/api/platform/workspaces*` 路由（受 Gate 1 + Gate 2 双重激活码授权保护），在「系统配置 → 工作区协作」及顶部菜单栏工作区胶囊中提供多工作区新建（空白/克隆）、重命名、热切换、删除、零密钥纯净导出（`.dataog.db`，可选是否含元数据缓存）与安全导入为独立工作区。
  - 新增三步引导式 **「合并同事进度」向导**：支持上传 `.dataog.db` 或旧版 `dataog_state.db`，严格以 `mode=ro&immutable=1` + `PRAGMA query_only=ON` 仅读取白名单业务表，自动按端点指纹映射数据源并预览本机个人凭据匹配状态，提供跨环境映射表对差异预览（`新增`/`冲突`/`一致`），支持按模块自由勾选与三种冲突策略（`supplement` 仅补充缺失与未绑定 / `newer` 按 `updated_at` 保留较新 / `overwrite` 覆盖冲突项但保留本地独有项），单事务原子落盘。
  - 在「系统配置 → 数据库连接」列表中新增个人凭据自动匹配徽标（`已自动匹配个人凭据` / `待填个人账号密码`），方便团队导入共享工作区后按需补充个人数据库凭据。
- **启动自动无损拆分迁移 (`PlatformStateStore.migrate_legacy_install_dir`)**：升级至 `v2.7.0` 首次启动时自动检测旧版 `<exe_dir>/data/dataog_state.db`（或 `dws_migrator_state.db`）、`assets/`、`drivers/` 及 `.sys_clock_anchor`，一次性幂等无损拆分迁移至私有保险箱与默认共享工作区，保留原目录文件作为安全备份。
- **全量自动化测试扩充至 61 项 (`tests/test_workspace_separation.py`)**：新增 9 项深度端到端测试，全面覆盖三端混淆私有路径（无品牌名且无 `.db` 后缀）与全平台错误中间件零路径暴露守卫、物理双库表级隔离与导出原始字节（含 JDBC URL 内嵌凭据剥离）防泄密校验、多工作区生命周期/跨工作区删连接保凭据/同 ID 不同端点凭据防互毁与无冲突合并派生/重启零幽灵连接/端点指纹凭据自动匹配、旧版状态库及对抗边界增量合并与三大策略、只读目录 WAL 无损迁移幂等性以及 Node.js 真实 ES Module 前端三步合并向导 DOM 交互契约。

### Changed
- **正式升级至重大版本 `Data.O.G v2.7.0`**：同步升级 `app.py` 与 `PlatformContext` 版本号至 `2.7.0`；将 `modules/data_explorer/service.py` 的 `explorer_sessions` 与 `explorer_messages` 显式路由至私有库 (`scope="private"`)，避免个人探查会话混入团队共享工作区。

### Fixed
- **无头浏览器全场景视觉与布局审校修复 (`static/css/workbench.css`, `static/js/views/workspace_view.js`, `static/js/main.js`)**：
  - 补齐全局 `[hidden] { display: none !important; }` 守卫，彻底修复未激活登录门禁页上因 `display: inline-flex/flex` 覆盖 `hidden` 属性导致顶部工作区胶囊、激活状态、日志 `0` 徽标与底部 Dock 意外显露的问题。
  - 修复窄视口（`768px`~`960px`）或长工作区名称下顶部 28px 菜单栏文本折行与竖向裁切，为工作区胶囊与 AI 胶囊补齐单行省略截断与悬停完整标题提示。
  - 修复三步合并向导 Step 2 多表差异预览下 `.dialog-header` 因缺少 `flex-shrink: 0` 被压缩至 `26px`、步骤条序号重复显示以及第 5 列「差异说明」横向裁切与数据源预览卡片挤压问题，并统一 `:focus-visible` macOS 蓝光焦点环。
- **三层分离存储安全与增量合并深度加固 (`core/platform/storage.py`, `core/platform/workspace_hub.py`, `core/platform/models.py`, `core/platform/storage_paths.py`, `app.py`, `static/js/views/workspace_view.js`, `static/js/main.js`)**：
  - 修复跨工作区或同事分享文件中出现同 `connection_id`（如 `legacy-dws-workbench`）指向不同数据库端点时引发的凭据串绑、覆写旧工作区密码及合并映射错乱问题：将 `connection_credentials` 主键升级为 `(connection_id, endpoint_fingerprint)` 独立隔离键，凭据匹配严格校验端点指纹兼容性，并在合并 ID 冲突时确定性派生无冲突新 `connection_id`。
  - 新增全格式 `sanitize_jdbc_url` 清洗器（覆盖 Oracle thin/oci、MySQL/PG authority 与 query、SQLServer/DB2 分号参数），自动剥离 JDBC URL 内嵌凭据至 Layer 2 私有凭据库，杜绝密码随 `jdbc_url` 泄露入共享 `.dataog.db`。
  - 统一 `redact_private_storage_paths`（覆盖 `abspath`/`realpath` 及 JSON 转义反斜杠）并接入 `app.py` 全平台 `/api/*` 错误响应兜底脱敏与旧库迁移日志脱敏，彻底封堵 `/drivers/upload`、`/appearance/upload` 等非工作区接口及 macOS `/private/var` 软链路径泄露；同步加固 Windows `GetFileAttributesW`/`SetFileAttributesW` `ctypes` 参数签名，以及只读旧库迁移改用 `shutil.copyfile` + `0o600` 权限修复只读文件 WAL 恢复与临时目录清理隐患，并修复旧库迁移切至空白工作区后 `/api/bootstrap` 残留旧连接问题。
  - 修复增量合并多项边界一致性：标准字典预检升级为全列比对与执行逻辑 1:1 对齐；`newer` 策略不再将空 `updated_at` 误填为当前时间覆写本地较新绑定或跨环境表对；混合大小写重复 `std_table_key` 不再触发唯一约束崩溃；本地已缓存完整列结构（`columns_cached=1`）不被目录概要（`columns_cached=0`）降级覆盖；`list_workspaces` 补齐线程锁消除与删除竞争；前端修复「导入为新工作区」取消勾选立即切换时误触发 `workspace_switched` 销毁已打开窗口、步骤切换滚动复位、表对变更提示及超 300 表截断计数标注。

### Security
- **私有存储路径零暴露红线**：移除终端启动横幅中的状态库物理路径打印，严禁在任何 API 响应、前端页面或日志中暴露私有存储根目录与混淆文件名；导出 `.dataog.db` 与导入/合并同事文件严格实行白名单表与白名单列（物理隔离 `user`/`password`/`api_key`/`license_*`）及 SQLite 魔数头与 `realpath` 边界校验。

---

## [2.6.1] - 2026-11-19

### Changed
- **正式发布 `Data.O.G v2.6.1`**：同步升级 `app.py` 与 `PlatformContext` 版本号至 `2.6.1`，整合离线非对称激活码防反编译护盾、「3. 跨环境比对」macOS Sequoia 防重叠重构与 Windows 云端独立 `.exe` 自动化发布流水线，全量自动化单元测试扩展至 **52 项**。
- **整体重新设计「3. 跨环境比对」为原生 macOS Sequoia 视觉与五虚拟列工作台 (`static/js/views/cross_comparator_view.js`, `static/css/workbench.css`, `static/css/tokens.css`, `static/js/core/dom.js`)**：
  - 重构顶部控制栏与对称双端数据源配置甲板（`来源库` ⇄ `标准对齐` ⇄ `目标库`，`< 920px` 窄窗自动纵向叠放）：将所有 `<select>` 升级为明暗双主题原生感 macOS `NSPopUpButton` 上下箭头弹出按钮，将双端 `Schema` / `表名` 输入框升级为持久化防失焦节点（支持粘贴 `schema.table` 自动拆分覆盖旧模式名），并将 `选表 (N) ▾` 升级为支持关键字实时检索、中文输入法组合态 (`isComposing`) 防误触、键盘上下选表、`150` 项截断保护、一键目录刷新及矮屏自适应翻转钳高 (`.is-flip-up`) 的 macOS 毛玻璃浮层。
  - 在中栏吸顶毛玻璃表头（`position: sticky` + `backdrop-filter`，含三列标题徽标聚拢与竖向列分隔线）下集成单行定高对齐的平静中性 macOS 状态筛选栏（`全部` / `一致` / `差异` / `单侧` / `待贯标` / `位长/精度不足` / `类型转换`，消除未选中红橙边框噪音、支持滚轮横向滑动与柔化边缘渐隐，并配合响应式五栏轨道保障 `1024px`/`840px` 五列同屏完整可见且零生硬截字）与 IME 安全的实时搜索框，支持在筛选态下基于真实行索引 (`realIdx`) 精准增删改配对、绑定新标自动揭示隐藏行且全量保存绝不丢失隐藏行。
  - 将中栏对标卡片升级为纯粹中性的明暗双主题 macOS 卡片 + 水平连接桥线与左侧风险色条（彻底移除一致态整卡绿框与红绿撞色噪音，异标三键统一为无歧义的 `采用源标` / `采用目标` / `拆为两行`）；正常兼容行自动收敛为紧凑双行卡片（省去冗余 `可包住` / `无转换` 底栏，`1440×900` 同屏清晰容纳 9+ 行），修复长物理类型胶囊（如 `TIMESTAMP(6) WITHOUT TIME ZONE`）块级省略号截断，并补齐四套明暗主题细滚动条令牌避免经典白色滚动条突兀展示。

### Fixed
- **修复 Windows 云端打包 `_license_shield.dll` 与独立生成器编译兼容问题 (`core/platform/_license_native_src/license_core.h`, `core/platform/license_hub.py`, `tools/build_keygen.py`, `tools/keygen_src/keygen.c`, `build_exe.py`, `.github/workflows/ci.yml`, `tests/test_license_auth.py`)**：
  - 移除 `license_core.h` 在 `_WIN32_WINNT < 0x0A00` 时未声明的 Windows 10 专属宏 `RRF_SUBKEY_WOW6464KEY`，改为全版本 Windows SDK / MinGW-w64 / MSVC 通用的 `RegOpenKeyExA(..., KEY_READ | KEY_WOW64_64KEY, ...)` + `RegQueryValueExA`（与 Python `winreg` 100% 对齐），接入 `GetComputerNameExW + WideCharToMultiByte(CP_UTF8)` 与 RFC 3629 多字节 UTF-8 码点边界安全截断消除中文计算机名 GBK/半字符截断编码崩溃，补齐 DLL 内部 `WSAStartup` 自初始化，并优化网卡排序策略（单次 `GetAdaptersInfo` + 物理网卡优先同时保留 Hyper-V / Azure / VMware 云主机主网卡与无物理网卡时的 UDP 默认路由自动提权回退，防止云端与企业虚拟机被误判为 `127.0.0.1`）。
  - 升级 `compile_native_license_shield` 与 `build_keygen` 支持 Windows 多编译器静态运行时构建矩阵（MinGW `gcc` `-static -static-libgcc -fno-stack-protector` 零外部 MinGW DLL 依赖、LLVM `clang` `--dependent-lib=libcmt`、MSVC `cl` `/MT`），编译至临时目录并通过 `ctypes` 加载自检 + `_ctypes.FreeLibrary` 立即释放句柄 + 旧版已映射 DLL 改名腾位与无崩溃降级；调整 `build_exe.py` 在运行单测前先行编译原生护盾并校验打包产物完整性，并在 CI 压缩发布包前清理 `--test` 遗留运行日志，新增第 52 项跨平台 `_WIN32` C11 严格语法与中文 UTF-8 边界回归单测。
- **彻底根除「3. 跨环境比对」多字段行纵向挤压互相叠加、滚动位置丢失与表头裁切错位问题 (`static/css/workbench.css`, `static/js/views/cross_comparator_view.js`, `tests/test_modules_and_api.py`)**：
  - 修复原 `.cross-matrix-pane` 采用 `display: flex; flex-direction: column` 配合 `.cross-matrix-row { min-height: 52px }`（未声明 `flex-shrink: 0`）导致字段数较多时每行被强制压缩至 `52px`、内部 3 行卡片内容向下溢出并互相叠加覆盖的严重布局缺陷；改用纯块级滚动容器 + `display: grid; grid-auto-rows: max-content; align-content: start` 与 `flex-shrink: 0` 双重防挤压机制，确保任意行数与内容高度自适应零重叠。
  - 将五栏滚动容器改为持久化 DOM 实例挂载，彻底解决点击待选卡片、解绑、绑标或统一异标时重渲染导致三栏 `scrollTop` 跳回顶部（`0`）的问题，支持 `Escape` 取消已选待选字段、长表拖拽上下边缘自动滚屏（`dragover` auto-scroll）及点选/拖拽态下吸底悬浮 `+ 绑定新标准` 投放栏（任意滚动位置零翻页直达绑标）。
  - 修复矮屏向上翻转选表浮层（`.cross-table-popover.is-flip-up`）受父级层叠上下文限制被 `.mac-subbar` 遮挡拦截、`.cross-pair-picker` 按 `Escape`/点击外部关闭时因 `pointerdown` 早于 `blur` 丢失当前表对回显标题、原生 `search` 重复清除叉号、单侧视图血缘（`视图穿透:`）导致左右配置卡基线错位及 Spotlight 上下文切表未触发二次拉取等边界缺陷。
  - 将中央三列表头移入与 `.cross-matrix-row` 共享同一滚动容器与 `--cross-matrix-cols: minmax(0, ...)` 弹性轨道变量的吸顶层（移除多余 `scrollbar-gutter: stable` 空白槽并统一三栏表头检索区 `40px` 行高），彻底消除悬浮/经典 `16px` 滚动条偏移与中等分辨率下右侧徽标裁切问题，新增第 51 项自动化回归测试 `test_cross_comparator_macos_layout_anti_overlap_and_filter_integrity`。

---

## [2.6.0] - 2026-11-19

### Added
- **离线非对称激活码登录拦截与 C 原生防反编译护盾 (`core/platform/license_hub.py`, `core/platform/_license_native_src/`)**：
  - 全屏 macOS 毛玻璃登录拦截页（`static/js/ui/auth_gate.js` `#os-login-gate`）：支持「激活码模式」（默认开启）与「账号密码登录」（标注离线试用期且不联网暂未开放）；输入框默认留空，展示自动识别的本机 IP、本机机器码及一键「复制设备申请码 (`REQ1-...`)」按钮与管理员联系方式（莫政辉 / `131-6111-4561` / `artxom@outlook.com`）。
  - 确定性唯一激活码（`DOG1-...`）：基于 RFC 8032 Ed25519 非对称数字签名，对 `(版本, 授权范围, 天数, 截止日期, 机器码摘要, 本机物理 IPv4 摘要)` 签发严格唯一的离线激活码；同时支持 **设备专属激活码**（严格绑定机器码 + IP，跨机拷贝状态库或换 IP 立即失效）与 **全局通用激活码**（无视一切机器与 IP 限制、仅受有效期与防回拨约束）。
  - 激活成功通过原生 `<dialog>` 明确提醒 `当前激活码可用日期至 YYYY-MM-DD`，有效期内再次进入直接打开桌面；顶部 28px 菜单栏常驻展示 `授权至 YYYY-MM-DD` 状态胶囊，支持在线更换/续期或一键锁定退回登录页。
  - 新增 `GET /api/platform/auth/status`、`POST /api/platform/auth/activate` 与 `POST /api/platform/auth/lock` 认证接口，以及 **Gate 1 (ASGI 全量 `/api/*` 中间件) + Gate 2 (`get_platform_context` 动态 HMAC 请求能力令牌)** 双重强制拦截门禁。
- **零环境依赖独立激活码生成器构建器 (`tools/keygen_src/keygen.c`, `tools/build_keygen.py`)**：
  - 使用纯标准 C 编译产出独立零依赖原生可执行程序 `keygen/DataOG_Keygen`（或 Windows `DataOG_Keygen.exe`），支持交互式向导与 `--info` / `--local` / `--request REQ1-...` / `--machine --ip` / `--global` / `--days` / `--until` 全参数模式，自动探测本机 IP、机器码与申请码并支持多档或自定义时效选择。
- **全量自动化测试扩展至 50 项 (`tests/test_license_auth.py`)**：新增 6 项认证安全测试，全面验证 RFC 8032 测试向量、C 原生护盾 64 位挑战-应答防补丁一致性、Gate 1/Gate 2 双层 401 拦截、多网卡匹配、防拷贝/防篡改、防时钟回拨水印、手动锁定及独立 C 生成器编译与 CLI 全链路闭环。

### Changed
- **升级至 `Data.O.G v2.6.0`**：同步升级 `app.py` 与 `PlatformContext` 版本号至 `2.6.0`，`build_exe.py` 打包阶段自动编译并随客户端嵌入 `_license_shield` 原生动态库，同时排除 `tools` 等非运行期构建工具。

### Security
- **四重防反编译与私钥隔离机制**：客户端仅嵌有 4 组异或+置换拆分的 Ed25519 公钥，彻底不含私钥；核心验签与硬件探测运行于编译态 C 原生机器码动态库并通过 64 位随机挑战-应答 MAC 校验防函数返回值篡改；双位置硬件密封单调时钟水印（`app_meta['license_clock_seal']` + `data/.sys_clock_anchor`）拦截离线回拨系统时间；`.gitignore` 严格隔离 `.keygen_secrets/`、`keygen/` 及原生动态库，确保私钥绝不进入仓库或客户发行包。

---

## [2.5.2] - 2026-11-19

### Added
- **跨库字段长度/精度包络与类型转换双维诊断引擎**：
  - 在平台方言层（`core/platform/dialects/types.py`）新增 `parse_sql_type_spec` 与 `analyze_cross_column_compatibility`，并在前端新增零依赖实时镜像 `static/js/core/type_compat.js` (`analyzeCrossColumnCompat`)，覆盖字符宽度（含无界 `STRING`/`TEXT` 转有界 `VARCHAR`、UTF-8 跨库边界）、定点数精度与小数位（`DECIMAL(p, s)` 独立校验整数位 `p-s` 与小数位 `s`）、整数位宽（自动忽略 MySQL `INT(11)` 显示宽度，识别 `BIGINT`/`INT`/`SMALLINT`/`TINYINT` 真实字节位宽）、浮点数与时间小数秒精度，输出 `capacity_status`（`CONTAINED` / `INSUFFICIENT` / `RISK` / `N/A`）与 `type_conv_status`（`NONE` / `SAFE_CAST` / `CAST_REQUIRED` / `N/A`，例如 `VARCHAR(20) → DATE` 标记为需显式类型转换）。
  - 跨环境比对全链路（`modules/cross_comparator/service.py` `/overview`、`/compare-pair`、`bookmark_summary`、五虚拟列 `CrossComparatorView` 拖拽/配对实时重算与目标字段胶囊徽标）全面透传与实时渲染包络及类型转换诊断标签。
  - 升级跨环境单表对照 Excel 导出（`/bindings/export.xlsx`）、库级单 Sheet Excel 报告（`/report.xlsx`）、离线交互 HTML 报告（`/report.html`）及其内嵌纯 JS `.xlsx` 导出器：扩展为 24 列体系，新增「目标长度/精度包络」「是否涉及类型转换」两列，并在离线 HTML 报告中新增 KPI 汇总、字段差异摘要计数及「存在包络不足/风险 (`HAS_CAP_ISSUE`)」「涉及类型转换 (`HAS_TYPE_CONV`)」快捷筛选与胶囊。
- **「3. 跨环境比对」左上角表名与字段级可搜索映射表对选择器 (`.cross-pair-picker`)**：
  - 优化 `PlatformStateStore.list_cross_tables()` SQL，通过 `GROUP_CONCAT(DISTINCT ...)` 单次聚合来源/目标/标准字段与注释文本，并在 `modules/cross_comparator/router.py` 新增 `GET /api/modules/cross_comparator/pairs/search` 接口（联合检索 `cross_table_bindings`、`cross_column_bindings`、`meta_columns` 与 `field_standard_bindings`）。
  - 在 `CrossComparatorView` `.mac-subbar` 左上角落地自定义可搜索选择器 `.cross-pair-picker`，支持本地 0ms 即时过滤 + 120ms 防抖后端精确/字段检索、键盘上下切换及高亮匹配字段上下文，彻底不丢失焦点与中文输入法合成状态。
- **自动化测试覆盖增强**：新增 `test_cross_column_capacity_and_type_conversion_matrix` 与 `test_cross_compat_pair_search_and_report_columns`（含离线 HTML 内嵌 JS `.xlsx` 24 列 Node.js 往返验证），全量自动化测试扩展至 44 项。

### Changed
- **正式发布 `Data.O.G v2.5.2`**：同步升级 `app.py` 与 `PlatformContext` 版本号至 `2.5.2`，并触发 GitHub Actions 自动构建发布 `DataOG-Windows-x64-v2.5.2.zip`（内含 `DataOG.exe`）。

---

## [2.5.1] - 2026-11-18

### Changed
- **更换 Windows 独立可执行程序 (`DataOG.exe`) 品牌图标 (`static/dataog.ico`, `build_exe.py`)**：
  - 新增包含 `256/128/64/48/32/24/16` 七档标准尺寸的多分辨率图标资源 `static/dataog.ico`（`256px` 高清 PNG 帧 + `16~128px` 32-bit BGRA DIB 与 1-bit AND 掩码帧），并在 `build_exe.py` 中接入 PyInstaller `--icon` 参数写入 `DataOG.exe` PE 图标资源（Windows 构建免额外第三方图像库依赖）。
  - 升级 `app.py` 与 `PlatformContext` 版本号至 `2.5.1`，并在自动化测试中补充 `.ico` 魔数头与打包脚本 `--icon` 契约校验。

### Fixed
- **修复 Windows 打包前单测 `node -e` 命令行长度超限导致 Release 构建中断 (`tests/test_modules_and_api.py`)**：将离线报告内嵌 JS 与 `.xlsx` 往返校验探针改为写入临时 `.cjs` UTF-8 脚本文件执行，规避 Windows `CreateProcessW` `32,767` 字符命令行硬上限（`WinError 206`）。

---

## [2.5.0] - 2026-11-18

### Added
- **库级离线交互网页报告 (`.html`) 与单 Sheet 库级 Excel (`.xlsx`) 导出引擎 (`core/platform/offline_report.py`, `static/js/ui/export_report_modal.js`, `static/css/workbench.css`, `static/js/core/api.js`)**：
  - 平台底座新增 `core/platform/offline_report.py`，统一生成单 Sheet 库级 Excel（`build_single_db_excel_bytes` / `build_cross_env_excel_bytes`，单 Sheet 汇总全库表及字段明细、首行冻结与自动筛选、公式注入转义与 `-` 占位符豁免）以及零外部网络依赖的离线交互网页（`build_single_db_html_bytes` / `build_cross_env_html_bytes`，安全转义嵌入 `<script type="application/json">`、内置纯 JS 单 Sheet OOXML `.xlsx` 构建器 `buildSingleSheetXlsxBlob` 支持网页内一键导出全库或当前筛选明细、明暗自适应与安全 DOM 渲染）。
  - 公共 UI 新增通用导出弹窗 `ExportReportModal`（`openExportReportModal`），默认推荐离线交互网页报告 (`.html`) 并并列提供单 Sheet 库级 Excel (`.xlsx`) 与可重导入铺底模板/配置包入口；`downloadApiFile` 同步支持 `X-Task-Id` 与 `AbortSignal` 接入 `TaskActivityBar` 实时进度与取消控制。
- **单库落标与贯标库级报告与全库模板 (`modules/standard_migrator/`, `static/js/views/standard_migrator_view.js`)**：
  - 新增 `GET /api/modules/standard_migrator/bindings/report.html` 并升级 `GET /api/modules/standard_migrator/bindings/report.xlsx`：无需逐表勾选即按库级全量范围聚合全库表清单、绑标/落标状态、贯标改造队列与 SQL 折叠查阅（严格按 `migrator_connection_id` 隔离队列）；若当前数据源目录缓存为空，导出前先自动触发 `refresh_catalog` 采集全库目录后再生成报告；`GET /bindings/template.xlsx` 同步支持 `scope=all` 全库预填对照模板导出。
- **跨环境库级比对离线报告与推荐同名未保存表 (`modules/cross_comparator/`, `static/js/views/cross_comparator_view.js`)**：
  - 新增 `GET /api/modules/cross_comparator/report.html` 与 `GET /api/modules/cross_comparator/report.xlsx`：自动沿用来源库与目标库按库设定的落标标准格式，空缓存时先并发采集两侧目录（同库自比对仅刷新一次），导出全部已保存映射表对的五虚拟列看板与字段明细，同时附上未配对同名表推荐清单（`_compute_recommended_pairings` 区分同模式/跨模式同名，严格仅推荐不自动触发字段预比对）及单侧独有表清单。
- **全平台实时任务进度条与间断缩略微日志底座 (`core/platform/import_progress.py`, `core/platform/router.py`, `static/js/ui/task_activity_bar.js`, `static/css/workbench.css`)**：
  - 将 `ImportProgressHub` 升级为通用 `TaskProgressHub`（向下兼容 `/import-progress/*`），新增 `threading.Condition` 实时变更唤醒、单调 `seq` 增量追踪、凭据脱敏与 `<=64` 字截断的 `0.35s` 节流 `recent_logs`（最多保留 8 条）及 `cancel()`/`is_cancelled()` 协作取消支持；新增 `/api/platform/tasks/{task_id}`、`/api/platform/tasks/{task_id}/cancel` 与原生 `StreamingResponse` SSE 流 `/api/platform/tasks/{task_id}/stream`。
  - 新增 macOS 毛玻璃内联活动条公共组件 `TaskActivityBar`（`180ms` 防闪烁静默宽限期、`2px` 顶部渐变进度条、`120ms` 渐进计时与平滑爬升、`EventSource` 主通道 + `250ms` 轮询自动兜底、单行翻页缩略微日志及可折叠 `步骤 (N) ▾` 气泡），覆盖跨环境比对切表/预览/保存/推送、左树刷新/表展开、第 2 步单表核验/批量检查/贯标执行、SQL 执行/预览、AI 多步只读探查与多邻国智能命名/方言翻译，并全面支持 `AbortController` 抢占取消防竞态。
- **跨环境比对轻量切表、双库并发探查与后台预热 (`modules/cross_comparator/`, `static/js/views/cross_comparator_view.js`)**：
  - 新增 `GET /api/modules/cross_comparator/compare-pair` 轻量单表对接口（剥离全库目录树与全量表结构扫描，配合 `count_cross_columns()`）与 `POST /api/modules/cross_comparator/prefetch-pairs` 后台单会话批量预热接口；`compare_single_table` 支持源/目标双库 `ThreadPoolExecutor` 并发探查。

### Changed
- **元数据探查 60 秒温连接池、120 秒负缓存与单连接四层视图穿透 (`core/platform/connection_hub.py`, `core/platform/metadata_hub.py`)**：
  - 新增 `ConnectionHub.probe_session`（非 SQLite 数据源空闲 `60s` 温连接复用、退出自动 `rollback()`、异常自动剔除并销毁、`save_profile`/`delete_profile` 失效清理，严格隔离 `readonly_session` 零复用；SQLite 默认直连免锁文件句柄）。
  - `MetadataHub` 新增 `120s` 不存在表内存负缓存（强制刷新时立即失效）与 `_shared_conn` 单连接四层递归视图血缘穿透复用，消除连续切表与多层视图的重复握手耗时。
- 升级 `app.py` 与 `PlatformContext` 版本号至 `2.5.0`，在 `app.py` 访问日志过滤器中同步静默 `/api/platform/tasks/*` 正常 `200` 轮询，并扩充单库/跨环境库级离线报告与 Node.js 内嵌 `.xlsx` 构建端到端测试至 **42 项**。

### Fixed
- **修复 `ExportReportModal` 弹窗主题令牌缺失与离线报告页签筛选导出错位 (`static/css/workbench.css`, `static/js/ui/export_report_modal.js`, `core/platform/offline_report.py`, `modules/standard_migrator/`)**：
  - 修正 `.export-report-*` 样式中未定义的 `--os-panel*` / `--os-text-2` 变量为 `tokens.css` 标准令牌（`--os-win-bg` / `--os-subtle-bg` / `--os-text-secondary`），并将 `badgeTone` 由不存在的 `"ok"` 修正为 `.badge-success`。
  - 修复离线 HTML 报告中 `hasActiveFilter()` / `exportFilteredExcel()` 未按当前活动页签隔离导致在贯标队列或告警页签误显/误导上一页签筛选明细的问题，并优化仅存在单侧独有表时的跨环境默认落点页签。
  - 为 `GET /api/modules/standard_migrator/bindings/template.xlsx`（`scope=all`）补齐 `X-Task-Id` 异步任务进度追踪与 `public` 绑定回退匹配。

---

## [2.4.0] - 2026-11-17

### Added
- **按数据库粒度设定与持久化落标标准格式 (`core/platform/`, `modules/standard_migrator/`, `modules/cross_comparator/`, `static/js/views/standard_migrator_view.js`, `static/js/ui/database_tree.js`)**：
  - 数据源档案 `connection_profiles` 新增幂等迁移列 `standard_format`，支持通过 `PUT /api/platform/connections/{connection_id}/standard-format` 持久化保存各库落标标准（覆盖 `AUTO`、`仓库DWS数据格式`、`数据仓库 集市`、`argodb数据格式` 等，带白名单校验与密码严格脱敏）。
  - 「2. 落标绑定与贯标」左侧边栏支持为每个已配置数据库独立设定落标标准并展示徽标，切换数据库时自动应用该库设定，并在「3. 跨环境比对」选择对应来源库或目标库时自动沿用。

### Changed
- **「3. 跨环境比对」macOS 五虚拟列图形化工作台重构 (`static/js/views/cross_comparator_view.js`, `static/css/workbench.css`, `modules/cross_comparator/service.py`)**：
  - 将字段配对工作区重构为从左到右五虚拟列：`来源表待选字段` | `来源表已绑定数标字段` | `数据标准` | `目标表已绑定数标字段` | `目标表待选字段`，精简大段冗余文案并采用 macOS 桌面级图形卡片交互。
  - 第 2 步已绑定标准字段自动归入两侧「已绑定数标字段」列并按中栏对齐，未绑标字段保留在两侧「待选字段」列；支持拖拽或点选待选字段至中栏标准卡片或新标准落点完成绑标配对，中栏清晰呈现一致合并单卡（`UNIFIED`）、异标双胶囊对比（`SPLIT_DIFF`）与单侧绑定（`SPLIT_PARTIAL`）。
- 升级 `app.py` 与 `PlatformContext` 版本号至 `2.4.0`，补充按库标准格式持久化及五虚拟列/防遮蔽聚焦单测至 **38 项**。

### Fixed
- **彻底解决顶部「已保存映射表对」遮蔽中间选择框问题 (`static/js/views/cross_comparator_view.js`, `static/css/workbench.css`)**：将 `已保存映射表对`（`cross-saved-pair-select`）从窗口顶栏右区迁移至页面内部 `.mac-subbar` 工具栏，并为 `.win-titlebar-center`（`z-index: 2; min-width: 0`）与 `.win-titlebar-right`（`overflow: hidden; min-width: 0; z-index: 1`）补充溢出保护与层级隔离。
- **修复跨 Schema 同名表冲突与单侧解绑回显边界缺陷 (`modules/cross_comparator/service.py`, `static/js/views/cross_comparator_view.js`)**：隔离 Schema 限定与带点表键解析，消除目标表重名幽灵列泄露，并保证第 2 步解绑后与第 3 步预览/保存状态同步一致。

---

## [2.3.3] - 2026-11-17

### Fixed
- **彻底消除数千行字段对照关系导入在「正在持久化字段标准绑定」与批量核验阶段的卡死风暴 (`core/platform/standard_catalog.py`, `core/platform/metadata_hub.py`, `core/platform/storage.py`, `modules/standard_migrator/service.py`, `modules/cross_comparator/service.py`)**：
  - 新增 `bulk_save_field_bindings` 单事务分块（`500` 行/批）`executemany` 持久化与 `make_table_key_bounds` B-Tree 半开区间精确删除（防 `LIKE '_'` 通配符误伤，辅以 `COLLATE NOCASE` 大小写无关索引清理），彻底消除 `replace_table` / `merge` 多表逐次开闭 SQLite 连接与磁盘 `commit` 风暴，实时推进持久化进度（`60% -> 70%`）并在事务落盘后即刻切换至核验阶段；跨环境批量铺底（`upload_pairings_excel`）同步升级为单事务分块写入。
  - 新增 `MetadataHub.get_tables_metadata_batch` 单会话多表批量探查与单事务批量缓存落库（支持 PG/DWS 与 MySQL 家族系统目录分块批量查询、显式非默认 Schema 防跨库误匹配、非 `autocommit` 事务异常自动回滚重配及 `match_standard_candidates_batch` 单连接 `COLLATE NOCASE` 索引候选匹配），消除多表核验与无编号候选匹配时的 $O(N)$ 数据库连接风暴。
  - 为 PG / GaussDB(DWS) 元数据探查注入会话级 `lock_timeout` / `lockwait_timeout`（`3s`）与 `statement_timeout`（`8s`）保护、`pg_get_expr` 锁等待 MVCC 无锁列查询自动降级、`pg_get_tabledef` `15`-OID 子分批单调进度上报与慢超时熔断，并在 JDBC / Inceptor 等单连接逐表回退路径（含 Inceptor 套接字超时透传）引入连续 `3` 次异常自动熔断跳过剩余未缓存表，防止远端 ETL 排他锁或断连导致百张表无限期阻塞。
  - 修复未填「模式名」工作簿在 DWS/MySQL/SQLite/Inceptor 下的默认 Schema 解析与真实 Schema 自动回写对齐（确保导入后左树徽标、点击预览及二次热缓存零重连一致生效），拦截无标准列的纯表结构工作簿在 `replace_table` 下误删既有绑定，修复跨环境铺底表首行为单侧目标字段时来源表名覆盖错位问题。
- **优化导入进度轮询日志降噪、禁缓存与终态停轮询 (`app.py`, `core/platform/import_progress.py`, `core/platform/router.py`, `static/js/core/api.js`, `static/js/ui/upload_wizard_modal.js`)**：过滤正常 `200` `/api/platform/import-progress/*` 控制台访问日志刷屏（保留非 `200` 异常日志），补充 `Cache-Control: no-store` 防缓存头与运行态导入任务延长 TTL 保护，并在前端检测到服务端终态（`completed`/`failed`）时立即停止轮询且保留错误态样式。

---

## [2.3.2] - 2026-11-16

### Added
- **纯 Python 公式求值器扩展支持经典业务查找范式 (`core/excel_formula.py`)**：新增支持数组字面量 `{...}`、整行引用（`2:2` / `$2:$2`）、`LOOKUP`（含 `LOOKUP(1, 0/(...), ...)` 多条件逆向查找）、`CHOOSE`（含 `VLOOKUP(..., CHOOSE({1,2}, ...), 2, 0)` 数组拼列查找）、`INDIRECT` 与 `OFFSET`。

### Fixed
- **修复共享公式平移误改结构化表引用列名**：`_shift_shared_formula` 在拖拽平移坐标时完整跳过 `[...]` 平衡方括号，防止形如 `[@ID1]`、`Table1[[#This Row],[C2]]` 的列名被误识别为单元格坐标而偏移。
- **修复流式导出 `.xlsx` 固定 `<dimension ref="A1:A1"/>` 导致读取进度首行跳顶冻结**：在工作簿包扫描阶段从工作表 XML 尾部毫秒级提取真实最大行号，保障 EasyExcel / POI `SXSSFWorkbook` / `write_only` 工作簿行级进度平滑单调递增。
- **修复文本态公式双工作簿句柄泄漏与异常公式 `IFERROR` 捕获失效**：`ResolvedWorkbook.close()` 确保同时关闭主工作簿与懒加载公式求值工作簿；未缓存异常公式求值失败时返回 `#VALUE!` 以支持外层 `IFERROR` 兜底（顶层读取仍自动置空）。
- **消除跨环境多表铺底上传 $O(N)$ 冗余数据库探查 (`modules/cross_comparator/service.py`)**：`upload_pairings_excel` 批量保存循环内跳过逐表 `get_overview_state()` 重算，仅在末尾汇总拉取一次当前激活表概览（离线数据源场景下消除 `2*N` 次超时等待）。
- **修复前端 `<dialog>` 重入异步 `close` 事件与重试轮询竞态 (`static/js/ui/modal.js` & `static/js/ui/upload_wizard_modal.js`)**：`Modal.open` 引入会话代数守卫与原地顶层复用，防止已打开弹窗切换时异步 `close` 事件误关闭新弹窗状态；`UploadWizardModal` 引入 `attemptSeq` 轮次隔离与 `kickPollTimer` 清理，消除快速点击“重新导入”时上一轮失败状态残留覆盖当前进度的竞态。

---

## [2.3.1] - 2026-11-16

### Added
- **Excel 导入双阶段实时进度条与服务端进度追踪中枢 (`core/platform/import_progress.py` & `static/js/ui/upload_wizard_modal.js`)**：
  - 平台底座新增线程安全 `ImportProgressHub` 与轮询接口 `GET /api/platform/import-progress/{progress_id}`，将标准字典、表字段对照关系、单库贯标清单、跨环境映射铺底与标准包上传全部切换至线程池非阻塞执行（释放 FastAPI 主事件循环），同时覆盖大工作簿与小批量（`<400` 行）首行及中间阶段进度上报。
  - 前端 `UploadWizardModal`、`Modal` 与 `uploadFormData` 升级为 `XMLHttpRequest` 字节流上传进度 + 服务端实时行级/表级解析核验进度条、动态计时面板与导入期间弹窗防误关锁定（`closedby="none"` / `Escape` 与背景点击拦截）。
- **纯 Python Excel 公式最终值求值兜底引擎与全谱系错误值置空清洗 (`core/excel_formula.py`)**：
  - 优先采用 Excel/WPS 缓存的公式最终计算结果（`data_only=True`，含显式空串 `<c t="str"><v/></c>` 识别与外部工作簿引用防劫持）；针对缺失 `<v>` 缓存、拖拽共享公式或文本态公式工作簿采用只读流式值加载 + 稀疏 XML 公式提取自动求值（支持跨 Sheet 与整列引用、名称管理器 `<definedNames>`、超级表结构化引用 `Table[列]`/`[@列]`、多条件数组匹配 `(A:A=x)*(B:B=y)`、`VLOOKUP`、`HLOOKUP`、`XLOOKUP`、`INDEX`+`MATCH`、`IF`/`IFS`/`IFERROR`/`IFNA`、字符串拼接与文本函数，并对查找列构建哈希索引）。
  - 全系统数据标准字典、字段对照关系、单库贯标清单与跨环境比对统一将 `#N/A`、`#VALUE!`、`#REF!`、`#DIV/0!`、`#NUM!`、`#NAME?`、`#NULL!`、`#SPILL!`、`#CALC!` 等公式错误标记识别为空值，并支持历史残留 `#N/A` 脏绑定自动自愈清理。

### Changed
- 升级 `app.py` 与 `PlatformContext` 版本号至 `2.3.1`，扩充全量自动化单元测试与端到端闭环测试至 **34 项**。

### Fixed
- 修复多工作表（如同时携带数万行「数据字典」参考 Sheet）上传对照关系时全表非只读加载与离线数据源逐表超时导致的长时间“正在解析导入”卡顿问题。
- 兼容第三方工具生成的 `.xlsx` 在 `.rels` 中写入无前导 `/` 的包根路径（如 `Target="xl/worksheets/..."`、`Target="xl/tables/..."`）或反斜杠路径，防止拼接为 `xl/xl/...` 导致工作表解析丢失。
- 修复 `ReadOnlyWorksheet.reset_dimensions()` 清空 `<dimension>` 最大行元数据导致先探查表头后全量读取时总行数估计退化的问题。

---

## [2.3.0] - 2026-11-16

### Added
- **平台统一数据标准字典中枢 (`core/platform/standard_catalog.py` — `/api/platform/standards*`)**：
  - 以 `数据项编号` (`std_code`) 为唯一主键维护全行一套最新数据标准（SQLite 表 `standard_dictionary` 与字段绑定表 `field_standard_bindings`），完整兼容 46 列多库物理格式（含 `仓库DWS数据格式`、`数据仓库 集市`、`ArgoDB`、`MySQL`、`Oracle`、`OceanBase`、`达梦` 等，并精准处理同名 `仓库DWS数据格式` 列右侧主格式优先解析）。
  - 支持流式只读高速解析大型标准字典工作簿、按 `数据项编号` 增量合并 Upsert（保留既有库表字段绑定）或全量覆盖导入、在线增删改查（修改编号自动级联更新所有绑定）、多维分页搜索以及 46 列脱敏系统模板下载与完整导出。
- **第 2 步「落标绑定与贯标」全链路升级 (`modules/standard_migrator/` & `standard_migrator_view.js`)**：
  - 采用左树（`DatabaseTree` 实时显示各表已绑标/已达标徽标）+ 右工作台，按数据源连接持久化字段标准绑定（自动共享给第 3 步跨环境比对）。
  - 新增 `GET/POST /bindings/*` 接口：支持一键导出带当前已选表真实物理字段的待填对照模板、批量上传「表字段↔数据标准」对照表、智能预匹配、三维分级“检查是否落标”（字段名 + 归一化物理类型 + 中文注释），并支持勾选未达标字段一键生成贯标改造任务衔接原地 `ALTER` 或 DWS 物理列保序重建。
- **第 3 步「跨环境比对」双列拟物书签工作台 (`modules/cross_comparator/` & `cross_comparator_view.js`)**：
  - 重构为「来源库 | 目标库」双列对照布局 + 内侧中缝拟物书签桥 (`dual_rows`)：自动继承第 2 步在来源库与目标库维护的字段数标；左右已配对且数标编号一致时合拢为不惹眼的**淡绿色贯通拟物书签**（目标物理未达标时附“待贯标”角标），不一致或单侧未绑时在中缝断开为左右燕尾独立书签。
  - 支持直接拖拽字段卡片调整/交换/配对与虚线空槽承载、点击书签实时选绑或更换数据标准、一键拆解配对、保存后双向同步回第 2 步数据源绑定（`/pairings/save`），以及导出当前两表预填映射模板与批量铺底上传（`/pairings/template.xlsx`、`/pairings/upload`）。
- **全系统两步式模板导入向导 (`static/js/ui/upload_wizard_modal.js`)**：
  - 统一全平台所有 Excel 上传交互为「第 1 步下载空白/预填系统模板（附带 `填写说明` Sheet）→ 第 2 步拖放/选择文件与策略导入」。
- **原生 macOS 底部居中悬浮毛玻璃 Dock 栏 (`static/index.html` & `static/js/main.js`)**：
  - 桌面中央保持纯净壁纸留白，底部居中悬浮毛玻璃 Dock 承载四大模块（悬停平滑放大、邻近抬起、名称气泡、运行圆点），最小化窗口收纳于 Dock 竖直分隔线右侧缩略区，全屏最大化时 Dock 自动下沉隐藏、鼠标贴底即可丝滑唤出。

### Changed
- `core/platform/dialects/types.py` 与 `core/dws_engine.py` 补充 `NVARCHAR` 至 `varchar` 归一化；`core/excel_handler.py` 将 Excel 安全上传上限提升至 `50MB` 并在解析清单时自动跳过 `填写说明` 等辅助工作表。
- 升级 `app.py` 至 `2.3.0`，扩充自动化单测与端到端闭环测试至 **32 项**。

### Security
- 将本地参考样本 `Book1.xlsx` 加入 `.gitignore` 严格隔离防止敏感字典数据提交，系统内置模板均采用脱敏通用金融示例数据，全量前端新增视图与组件保持零 `innerHTML` 与零阻塞弹窗。

---

## [2.2.0] - 2026-11-12

### Added
- **AI 只读智能数据探查模块 (`modules/data_explorer/` — `/api/modules/data_explorer`)**：
  - 新增目标驱动的多轮大模型自动数据探查引擎（`POST /explore`），零新增第三方依赖直接复用 `LLMHub`（DeepSeek / Google Gemini / OpenAI 兼容网关）与 `MetadataHub` 库表字段上下文，支持数据分布画像、空值/重复/异常脏数据诊断、主外键与跨表关联推断、业务指标核对。
  - 新增探查会话与采样轨迹持久化管理接口（`GET /sessions`、`POST /sessions`、`GET /sessions/{session_id}`、`PATCH /sessions/{session_id}`、`DELETE /sessions/{session_id}`），通过 `PlatformStateStore.register_table_schema` 幂等注册 `explorer_sessions` 与 `explorer_messages` 表。
- **平台底座只读 SQL 沙箱与跨驱动硬件只读通道 (`core/platform/`)**：
  - 新增 `core/platform/readonly_guard.py`（`validate_readonly_sql`）与平台只读执行接口 `POST /api/platform/query/execute-readonly`。
  - 新增 `ConnectionHub.readonly_session` 与 `QueryEngine.execute_readonly_sql`，统一施加单步采样行数上限（默认 `100` 行，硬上限 `200` 行）与短超时熔断（默认 `12s`）。
- **macOS 风格「数据探查」双模工作台 (`static/js/ui/database_tree.js` & `static/js/views/`)**：
  - 顶栏新增 `SQL 查询` | `AI 探查` 分段切换，完整保留目录树浏览、双击表预览、自由 SQL 执行与 CSV/Excel 导出。
  - 左侧继续沿用 DataGrip 风格四级已连接数据库目录树（`连接` → `Schema` → `表/视图` → `字段`），在 `AI 探查` 模式下支持直接在树节点内联勾选焦点表（含 Schema 级全选与 `indeterminate` 半选态）。
  - 新增 `explorer_ai_pane.js`，采用原生 `<details>` 折叠面板透明展示每一步执行的采样 SQL、耗时、行集预览与结构化结论卡片，支持一键将探查 SQL 填入主编辑器复核导出，并兼容中文输入法（IME）安全回车发送。

### Changed
- 升级微内核与应用清单版本至 `2.2.0`，扩充全量自动化单元与红队集成测试至 **30 项**。

### Security
- **四道引擎级绝对只读硬隔离防线（绝不依赖 Prompt 软约束）**：
  1. **双模态词法/语法白名单（`ReadOnlySqlGuard`）**：同时在标准 SQL 与反斜杠转义双模式下确定性分词以消除转义歧义偷渡，阻断 MySQL 条件可执行注释 `/*! ... */` 与未闭合注释/Dollar-Quoting，强制单语句（禁 `;` 堆叠），顶层仅放行 `SELECT`、`WITH ... SELECT`（递归校验全部 CTE 子句严禁数据修改型 CTE）、元数据 `SHOW`、`DESCRIBE`/`DESC` 与非 `ANALYZE` `EXPLAIN`，全语句拦截一切写/DDL/DCL/TCL/锁/`INTO` 关键字及跨方言危险控制/文件函数（含双引号标识符包裹调用）。
  2. **数据库驱动会话级硬件只读锁**：PostgreSQL/DWS 强制 `set_session(readonly=True, autocommit=False)` + `SET TRANSACTION READ ONLY`；MySQL 系强制 `SET SESSION TRANSACTION READ ONLY` + `START TRANSACTION READ ONLY`；SQLite 强制 URI `?mode=ro` + `PRAGMA query_only = ON`；JDBC 强制 `setAutoCommit(False)` + `setReadOnly(True)` 并禁用 `commit()`。
  3. **零提交与退出无条件回滚**：只读执行路径零 `commit()` 调用，`readonly_session` 在 `finally:` 中无条件调用 `rollback()`。
  4. **输出二次清洗与步数熔断**：单轮自动探查硬上限 `8` 步熔断，并对 AI 返回的 `recommended_sql` 再次执行只读白名单校验，防止恶意写语句被诱导填入主编辑器。

---

## [2.1.1] - 2026-11-12

### Changed
- **全工程代码与文件深度瘦身**：
  - 清理移除已被 v2.x 模块化架构完全替代的历史冗余代码与一次性脚本：`core/cross_env_engine.py`（169 KB 历史副本）、`core/state_store.py`、`pytest.bat`、`run_tests.bat`、`static/js/ui/split_pane.js`、`static/styles.css`、`示例_DWS字段贯标清单.xlsx`，并精简 `app.py` 中 450+ 行未使用的 v1.0 遗留路由。
  - `static/index.html` 直接加载 `/css/tokens.css` 与 `/css/workbench.css`，消除 `@import` 二次串行请求。
- **核心依赖精简与零 SDK 大模型通信 (`requirements.txt` & `core/platform/llm_hub.py`)**：
  - `LLMHub` 改用 Python 标准库（`urllib.request` / `ssl` / `json` + 安全重定向协议校验）直连 DeepSeek、Google Gemini 及 OpenAI 兼容端点；`tests/test_modules_and_api.py` 改用轻量标准库内存 ASGI 客户端。
  - `requirements.txt` 从 15 项精简为 **8 项纯运行时核心依赖**，彻底移除 `openai`（含 `jiter` / `tqdm` / `distro`）、`httpx`（含 `httpcore` / `certifi`）、`pytest`，并将 `pyinstaller` 隔离至打包构建阶段按需安装。
- **Windows `DataOG.exe` 打包体积优化 (`build_exe.py`)**：
  - 消除 `static/` 目录在 `_internal/static` 与外层目录的重复拷贝；精细化收敛 `pydantic_core` / `psycopg2` 二进制收集规则，显式排除 `openai`、`httpx`、`lxml`、`cryptography`、`pytest`、`psycopg2.tests`、`uvicorn.protocols.websockets` 等非运行时模块，并在打包后自动剥离 `.pyi` / `.pxd` / `__pycache__` 冗余文件。

### Fixed
- 修复 `core/platform/dialects/view_lineage.py` 中上游视图投影列同时带有显式 `CAST(...)` 与泛化原类型（如 Hive/Inceptor `STRING`）时未优先升级为 `CAST` 推导精度类型的问题。
- 修复标准库内存 ASGI 测试客户端在 `BaseHTTPMiddleware` 流式文件响应期间过早返回 `http.disconnect` 导致响应体被提前取消的生命周期竞态。

---

## [2.1.0] - 2026-11-12

### Added
- **macOS 桌面窗口体系与四大独立应用模块 (`static/`)**：
  - 桌面主画布与顶部 28px 毛玻璃全局菜单栏（支持 `⌘K` Spotlight 库表字段秒级搜索、AI 状态指示、运行日志弹窗、自动/浅色/深色模式切换与实时时钟）。
  - 真实红黄绿窗口生命周期：🔴 **关闭 (`✕`)** 返回桌面并彻底重置当前工具界面状态；🟡 **最小化 (`−`)** 将当前工作缩略进屏幕右下角毛玻璃小抽屉（完整保留内存 DOM 与未保存编辑内容，点击抽屉卡片即刻恢复工作现场）；🟢 **最大化 (`+`)** 切换留白桌面窗口与全屏沉浸画布。
  - 桌面拆解为四大高内聚模块：**「系统配置」**（外观与图标 / 数据库连接 / JDBC 驱动 / AI 模型）、**「数据探查」**（目录树 + SQL 查询与导出）、**「数据标准」**（整合单库贯标与三栏跨环境比对）、**「多邻国」**（整合智能命名与跨方言翻译）。
- **本地桌面壁纸与软件/模块图标个性化中心 (`core/platform/asset_store.py`)**：
  - 支持在「系统配置 → 外观与图标」上传自定义桌面壁纸（支持 `铺满` / `适应` 切换）、自定义 `Data.O.G` 软件主图标（动态覆盖 `/favicon.ico`）及四大模块专属图标，本地持久化保存于 `data/assets/` 与 `data/dataog_state.db`，支持单槽位或一键恢复默认并自动清理旧文件。
- **多服务商 AI 大模型统一接入中枢 (`core/platform/llm_hub.py`)**：
  - 采用官方 `openai` SDK 兼容协议，内置 **DeepSeek**（`https://api.deepseek.com`）、**Google Gemini**（`https://generativelanguage.googleapis.com/v1beta/openai/`）与自定义 OpenAI 兼容网关预设，支持连通性毫秒级检测与远端模型列表拉取（自动兼容剥离 Gemini `models/` 前缀）。
- **「多邻国」AI 智能数仓命名与异构方言深度适配 (`modules/ddl_translator/`)**：
  - 新增 `POST /api/modules/ddl_translator/naming`：将中文表名/字段名按数仓分层前缀、词根缩写与命名风格（`snake_case` / `UPPER_SNAKE` / `camelCase`）转换为标准英文标识符与推荐 SQL 类型（支持大模型生成与内置 170+ 金融数仓词根引擎双驱动），一键生成建表 DDL 草稿。
  - 增强 `POST /api/modules/ddl_translator/translate`：新增直接粘贴 `CREATE TABLE` SQL 解析与 `ai_assist` 大模型跨方言语法/函数深度适配（`AST+AI` 融合模式）。

### Changed
- 正式升级产品官方品牌展示名为 **`Data.O.G`**，全面移除旧界面中冗长解释性副标题、提示段落与版本号徽标噪音，采用极简无框 macOS 视觉语言（`tokens.css` 升级 `color-scheme` 与 `light-dark()` 双色令牌）。
- 扩充全量自动化单测与集成测试至 **27 项**（新增 `AssetStore`、`LLMHub` 与 `Polyglot` 端到端测试），同步升级 `build_exe.py` 以收集 `openai` 依赖并初始化 `data/assets` 目录。

### Security
- 自定义壁纸与图标上传严格执行扩展名与光栅二进制魔数头双重白名单校验（仅允许 PNG / JPEG / WebP / GIF，彻底阻断 SVG / HTML 脚本注入），统一重命名为随机 UUID 隔离存储于非静态目录 `data/assets/`，读取接口强制附加 `X-Content-Type-Options: nosniff` 与 `Content-Security-Policy: default-src 'none'; sandbox` 响应头，并将 `data/assets/` 纳入 `.gitignore`。
- AI 大模型 API Key 严格加密脱敏回显（`mask_secret_key`），严禁在任何公开 API 或运行日志中泄露明文密钥，并拦截非 `http/https` 或内嵌凭据的异常 Base URL。

---

## [2.0.0] - 2026-11-11

### Added
- **FastAPI 微内核与四大全局共享底座 (`core/platform/`)**：
  - **双轨驱动引擎 (`DriverManager`) 与全局连接池 (`ConnectionHub`)**：内置免 Java 原生 Python 驱动通道（覆盖华为云 `DWS`、`PostgreSQL`、星环 `Inceptor`/Hive、`MySQL`/OceanBase/Doris/StarRocks/TiDB、`SQLite`），同时支持界面上传标准 JDBC `.jar` 驱动包（内置达梦 `DM8`、人大金仓 `KingbaseES`、`Oracle`、`DB2`、`GBase` 模板），按需懒加载 `JPype1` + 独立 `URLClassLoader`，无 Java 运行时绝不影响原生驱动启动。
  - **全局持久化元数据共享中枢 (`MetadataHub`)**：支持深度适配库高性能探查与任意自定义 JDBC 驱动 `java.sql.DatabaseMetaData` 通用回退探查，本地 SQLite 结构化缓存库表字段、主键、分布键、分区键与视图血缘，全模块零延迟共享与关键词秒级检索。
  - **通用简单查询引擎 (`QueryEngine`) 与方言血缘库 (`core/platform/dialects/`)**：提供跨驱动 SQL 执行与双击表节点快速预览（默认 `LIMIT 500`、最高 `5000` 行安全下推截断、耗时毫秒统计、CSV/Excel `.xlsx` 导出），抽离跨方言类型归一化矩阵与四层递归视图血缘穿透器。
- **插件化独立业务模块 (`modules/`)**：
  - `modules/standard_migrator`：单库批量落标贯标执行台（完整保留 `DIRECT_ALTER` / `TABLE_REBUILD` 物理列保序迁移、Kahn 拓扑改名排序、分区边界继承与多线程并发能力）。
  - `modules/cross_comparator`：16:9 跨环境三栏数标比对中心（来源库 × 数据标准 × 目标库 三方双向桥接绑定、Excel/JSON 导入导出、实时重算差异并一键推送待改造项至贯标台）。
  - `modules/ddl_translator`：提拔为独立一级模块「跨方言建表 DDL 翻译与四层视图穿透器」。
- **类 DataGrip / DBeaver 原生 ES Modules 统一 IDE 工作台 (`static/`)**：
  - 零 Node 构建链，支持浅色/深色/跟随系统主题切换，统一封装 `DatabaseTree`、`DataGrid`、`ObjectPicker`、`SqlCodeBox`、`Modal`（原生 `<dialog>`）、`Toast`、`SplitPane` 公共组件库，新增全局数据源驱动管理视图与轻量 SQL 查询浏览台。
- **自动化测试与 Windows `DataOG.exe` 持续交付流水线**：
  - 扩充至 24 项单元与集成红线测试（`tests/test_core.py`、`tests/test_platform.py`、`tests/test_modules_and_api.py`），升级 `build_exe.py` 与 `.github/workflows/ci.yml` 实现 Ubuntu + Windows 双平台自动测试、PyInstaller 独立打包、`DataOG.exe --test` 冻结态自检及 GitHub Release 自动发布。

### Changed
- 运行时状态库统一升级为 `data/dataog_state.db`（WAL 模式），启动时自动检测历史 `data/dws_migrator_state.db` 及旧版 `app_meta` 连接配置并无损迁移为全局命名数据源档案，支持模块表幂等列演进。

### Fixed
- 修复 Windows CI 控制台 `cp1252`/`gbk` 编码导致的中文输出 `UnicodeEncodeError` 及 PyInstaller 冻结态模块零互引字节码自检兼容问题。
- 修复多线程并发环境下 `JPype1` 跨线程调用 JDBC 缺少 `attachThreadToJVM()` 的潜在故障。
- 修复左侧数据库目录树单击重绘阻断双击表预览、单 Schema 无法折叠、贯标搜索框重绘失焦及跨环境新建手动字段桥接保存丢失等问题。

### Security
- 严格绑定 `127.0.0.1` 本地回环地址，注入 CSP 与 `Sec-Fetch-Site` 跨站请求拦截响应头，全接口密码脱敏返回。
- JDBC `.jar` 上传严格限制 64MB 体积、校验 ZIP/JAR 魔数头、拦截 POSIX 与反斜杠 Zip-Slip 路径穿越，并在加载前后双重校验 SHA-256 指纹。
- 前端全量采用 `createElement` / `textContent` 安全渲染 DOM（零 `innerHTML`），通过自动化静态扫描测试强制守卫。

---

## [1.0.0] - 2026-11-11

### Added
- 初始里程碑基线：完成华为云 DWS 单库物理列保序批量贯标引擎、16:9 跨环境（Inceptor/PG/DWS）三栏数标比对工作台、跨方言建表 DDL 翻译及上游四层视图血缘递归穿透解析核心能力。
