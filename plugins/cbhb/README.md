# 渤海银行行内平台对接 (`cbhb`)

基于 **Data.O.G 4.0 Plugin SDK (ABI `v4.0`)** 构建的官方外置可拼插应用插件，按 Schema 融合底座「2. 落标绑定与贯标」与「3. 跨环境对比」成果，支持批量治理属性配置、AI 批量推断前后对比预览采纳、历史模板回导及渤海银行 PG（29列）/ DWS（28列）双模板 Excel 精确导出。

## 本地隔离开发（零主仓上下文）

本插件托管在 `DataOG/plugins/cbhb/`，`.dataog_sdk/` 不提交到 Git，由主仓实时派生以保证零 ABI 漂移。

### 方式 A：直接以子目录打开（最轻量）
1. 在主仓刷新本地 `.dataog_sdk/`：
   ```bash
   python3 tools/ci_plugin_runner.py sync-sdk cbhb
   ```
2. 用 **Antigravity** 直接打开 `DataOG/plugins/cbhb/` 作为独立工作区即可（仅加载本插件上下文，Git 自动提交至主仓）。

### 方式 B：物理独立目录隔离（支持并行独立分支）
```bash
python3 tools/ci_plugin_runner.py setup-worktree cbhb --dest ../DataOG-plugin-cbhb
```
该命令通过 `git worktree` + `sparse-checkout` 创建一个仅含本插件的物理独立目录并自动注入 `.dataog_sdk/`。

## 校验、联调与独立发版

```bash
# 1. 主仓统一零漂移校验（语法 + 强合约 + 单元测试 + 打包预检）
python3 tools/ci_plugin_runner.py verify cbhb

# 2. 热挂载到本机真实 Data.O.G 联调真实库与 AI 模型
python3 app.py --dev-plugin plugins/cbhb

# 3. 触发 GitHub Actions 独立插件签名打包与 Release 发布
git tag plugin/cbhb/v1.0.0
git push origin plugin/cbhb/v1.0.0
```
