# Data.O.G 4.0 操作系统化插件平台与单仓开发发布指南

> **Data.O.G 4.0** 采用「操作系统底座 + 独立可拼插应用生态」架构：所有自研/官方外置插件源码统一托管于主仓 `plugins/<plugin_id>/`，开发时以子目录物理隔离打开（零主仓上下文干扰），CI 与发版通过 `tools/ci_plugin_runner.py` 和独立命名空间标签 `plugin/<plugin_id>/v<semver>` 自动化完成签名打包与 Release 发布。

---

## 1. 创建新插件工作区（两种渠道）

### 方式一（推荐）：在源码态 Data.O.G 界面一键创建到 `plugins/<plugin_id>/`
1. 启动本地源码态 Data.O.G（`python3 app.py`），点击左上角 **`Data.O.G → 开发新工具…`**（或「系统配置 → 应用插件 → 开发新工具…」）。
2. 填写中文名、英文 `plugin_id`、图标与存储表配置，点击主按钮 **「直接创建到 `plugins/<plugin_id>/` 工作区」**（调用 `POST /api/platform/plugins/sdk/create-workspace`）。
3. 创建成功后弹窗将原位展示工作区相对路径 `plugins/<plugin_id>` 与一键复制的热挂载联调、零漂移校验及独立发版标签命令。

> **冻结态安全边界**：打包后的 `DataOG.exe` 客户端中 `GET /api/platform/plugins/sdk/meta` 返回 `can_create_in_repo: false`，严禁向安装目录写源码；界面会自动回退为「生成并下载开发包 (.zip)」供外部解压开发。

### 方式二：CLI 导出（适合自定义目录或离线分发）
```bash
python3 tools/export_plugin_sdk.py \
  --out plugins/my_new_app \
  --plugin-id my_new_app \
  --name "我的新应用"
```

生成的工作区内部自带：
- `.dataog_sdk/stubs/core/platform/*.pyi` & `frontend_api.d.ts` & `CONTRACT.md`：从主仓真实源码/运行期自动内省生成的精确接口契约（永不漂移）。
- `.dataog_sdk/dev_host.py` + `.dataog_sdk/ui_shell/`：零主仓依赖离线双轨开发宿主（内置双库 SQLite WAL、`conn_demo_sqlite` 真只读示例库、Mock 大模型/标准与真实 macOS 桌面外壳）。
- `.dataog_sdk/validate_plugin.py` & `.dataog_sdk/pack_plugin.py`：离线强合约校验器与 `DGAP` + Ed25519 双重签名打包器（零内嵌私钥）。
- `AGENTS.md` + `.agents/skills/dataog-plugin-dev/SKILL.md` + `tests/test_plugin.py`（优先读取 `DATAOG_SDK_DIR` 环境变量以原生兼容主仓 CI）。

---

## 2. 单仓托管规范与本地隔离开发（方式 A / B）

- **目录与命名**：源码统一位于 `plugins/<plugin_id>/`，目录名与 `plugin.json` 中的 `plugin_id` 严格一致。`core/platform/plugin_hub.py` 仅扫描 `plugins/` 顶层 `.dogapp`/`.zip`/`.dat` 文件包，与源码子目录天然隔离。
- **`.gitignore` 强制防线**：根 `.gitignore` 已忽略 `plugins/*/.dataog_sdk/`、`plugins/*/.dataog_dev_data/`、`plugins/*/dist/`、`plugins/*/*.xlsx` 与 `plugins/*.{dogapp,zip,dat}`，**严禁将 `.dataog_sdk/` 或真实客户样本文件提交入库**。

### 方式 A：直接以子目录打开（推荐，最轻量）
1. 当主仓底座升级后，随时在主仓根目录派生最新本地 `.dataog_sdk/`：
   ```bash
   python3 tools/ci_plugin_runner.py sync-sdk <plugin_id>
   ```
2. 直接用 **Antigravity** 打开 `DataOG/plugins/<plugin_id>/` 作为独立工作区（零主仓上下文干扰，Git 自动提交至主仓）。

### 方式 B：物理独立目录隔离（支持并行独立分支）
```bash
python3 tools/ci_plugin_runner.py setup-worktree <plugin_id> --dest ../DataOG-plugin-<plugin_id>
```

---

## 3. 离线自测、真实底座联调与统一 CI 校验

```bash
# 1. 插件目录内离线校验、单测与沙箱预览
python3 .dataog_sdk/validate_plugin.py
python3 -m unittest discover -s tests -p "test_*.py" -v
python3 .dataog_sdk/dev_host.py --port 18090 --no-browser

# 2. 主仓统一零漂移全量校验（语法 + 强合约 + DATAOG_SDK_DIR 单测 + 打包预检）
python3 tools/ci_plugin_runner.py verify <plugin_id>

# 3. 热挂载到本机真实 Data.O.G 联调真实数据库 / AI 大模型（仅源码态生效，冻结态自动忽略）
python3 app.py --dev-plugin plugins/<plugin_id>
```

---

## 4. 独立插件 Release 发版与客户端安装生命周期

1. **命名空间标签触发独立发版**（由 `.github/workflows/plugins-release.yml` 接管，与主程序 `v*` 标签彻底隔离，自动复用主仓 `DATAOG_UPDATE_SIGNING_KEY` 完成 Ed25519 加密签名打包并发布独立插件 Release）：
   ```bash
   git tag -a plugin/<plugin_id>/v1.0.0 -m "Release plugin <plugin_id> v1.0.0"
   git push origin plugin/<plugin_id>/v1.0.0
   ```
2. **客户端安装渠道（二选一）**：
   - **界面安装**：打开 `Data.O.G → 系统配置 → 应用插件` 上传 `.zip` / `.dogapp`，验签预览后确认安装，重启生效；
   - **目录吸纳**：将 `.dogapp` 或外层 `.zip` 放入客户端同级 `plugins/` 顶层目录，启动时自动验签吸纳。
3. **故障隔离与安全卸载**：
   - 任意外置插件启动报错自动隔离 (`quarantined`) 并记录日志，绝不拖垮底座与内置 5 大核心应用；
   - 卸载默认保留插件在工作区与私有库中创建的业务表，可在确认框主动勾选清理（系统内建表受硬白名单保护，绝不可删）。

---

## 5. 全局运行态活动守护 (`ActivityHub`) 与版本自动同步防打断契约

Data.O.G 底座内建 **6 层插件无关运行态活动守护 (`ctx.activity_hub`)**，与桌面「活动监视器」及版本自动同步深度联动：

1. **零改动自动保护（已封装插件同样开箱即享）**：
   - 使用 `core.platform.http_utils.run_tracked_task` / `run_tracked_upload`（即使未显式传 `task_id` 也会自动生成追踪标识）；
   - 任意写操作 HTTP 请求 (`POST`/`PUT`/`PATCH`/`DELETE`)、长耗时 GET 请求 (`>= 0.5s`) 与 `StreamingResponse` / SSE 长连接；
   - 经由 `ctx.connection_hub` / `ctx.llm_hub` / `ctx.metadata_hub` 发起的数据库、大模型或元数据会话；
   - 插件拉起的独立子进程（如 Rust Sidecar、`cargo` 等工作子进程）或后台 `dataog_plugins.<plugin_id>` 线程。
   上述任意一层处于运行态期间，平台将**自动安全延后后台版本自动同步**并在任务结束与静默冷却窗后自动补跑，彻底杜绝运行中工作区热替换打断任务。

2. **可选显式租约与心跳 API（推荐用于异步作业 / Sidecar 编排）**：
   - **后端 (`ctx.activity_hub`)**：
     - `with ctx.activity_hub.track(source=plugin_id, title="数据迁移", stage="分片写入", cancel_fn=stop_cb) as lease_id:`
     - 或手动管理：`lease_id = ctx.activity_hub.acquire_lease(source=plugin_id, title=..., ttl_sec=60.0, cancel_fn=...)`、`ctx.activity_hub.heartbeat(lease_id, stage=..., percent=...)`、`ctx.activity_hub.release_lease(lease_id)`；
     - 自定义运行态调度器也可通过 `ctx.activity_hub.register_provider(name, list_fn, cancel_fn=...)` 将异步作业直接接入「活动监视器」并支持一键终止。
   - **前端 (`/js/core/activity_hub.js` & REST `/api/platform/activity/*`)**：
     - 前端多步向导或轮询任务可调用 `activityHub.beginLease({ source, title, stage, blocking: true })` / `updateLease` / `endLease`，底座自动维护心跳并在活动监视器与菜单栏胶囊中实时呈现。
