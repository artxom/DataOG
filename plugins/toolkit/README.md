# 便利工具箱 (`toolkit` v1.4.1)

基于 **Data.O.G 4.0 Plugin SDK (ABI `v4.0`)** 构建的官方外置可拼插应用插件，面向 PostgreSQL / 华为 GaussDB(DWS) / 星环 Inceptor(ORC ACID & ArgoDB) 等数仓运维场景，内置 **批量日期数据复制 (`copy_date` v1.4.0)**、**表锁清场与会话守护 (`dws_session_guard` v1.1.0)**、**表结构提取与跨库同步 (`ddl_extract_restore` v1.4.1)**、工作区 DDL 快照仓与参数模板、轻量 AI 辅助与 **不可变 SHA-256 审计回执账本**。

## 本地隔离开发（零主仓上下文）

本插件托管在 `DataOG/plugins/toolkit/`，`.dataog_sdk/` 不提交到 Git，由主仓实时派生以保证零 ABI 漂移。

### 方式 A：直接以子目录打开（最轻量）
1. 在主仓刷新本地 `.dataog_sdk/`：
   ```bash
   python3 tools/ci_plugin_runner.py sync-sdk toolkit
   ```
2. 用 **Antigravity** 直接打开 `DataOG/plugins/toolkit/` 作为独立工作区即可（仅加载本插件上下文，Git 自动提交至主仓）。

### 方式 B：物理独立目录隔离（支持并行独立分支）
```bash
python3 tools/ci_plugin_runner.py setup-worktree toolkit --dest ../DataOG-plugin-toolkit
```
该命令通过 `git worktree` + `sparse-checkout` 创建一个仅含本插件的物理独立目录并自动注入 `.dataog_sdk/`。

## 校验、联调与独立发版

```bash
# 1. 主仓统一零漂移校验（语法 + 强合约 + 单元测试 + 打包预检）
python3 tools/ci_plugin_runner.py verify toolkit

# 2. 热挂载到本机真实 Data.O.G 联调真实库与 AI 模型
python3 app.py --dev-plugin plugins/toolkit

# 3. 触发 GitHub Actions 独立插件签名打包与 Release 发布
git tag plugin/toolkit/v1.0.0
git push origin plugin/toolkit/v1.0.0
```
