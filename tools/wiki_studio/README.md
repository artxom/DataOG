# Data.O.G Wiki 按需录制与 CHANGELOG 感知工作台 (`tools/wiki_studio/`)

本目录固化了 Data.O.G 全功能操作手册 (`wiki/`) 的**按需录制、CHANGELOG 变更分析、应用串讲视频 + 步骤轨迹微视频母带与双模式浏览器验收流水线**（严格排除于客户发行包与增量更新包之外）。

## 1. 架构概览（v5.0.0 基线）

- **7 支场景串讲视频 (`wiki/media/videos/vid-*.mp4`)**：
  1. `vid-overview`：全景导览——国发银行一天的数据治理全流程（3–4 分钟）
  2. `vid-settings`：系统配置——激活、连库、工作区同步与平台工具
  3. `vid-standard`：数据标准——管字典、做贯标、查回滚与改代码
  4. `vid-comparator`：数据比对——结构对照、血缘梳理与全量对数
  5. `vid-explorer`：数据探查——查表写 SQL、直接改数与 AI 只读查数
  6. `vid-polyglot`：多邻国——中文起表名与跨库建表/视图转换
  7. `vid-ai-assistant`：Data.O.G 智能助手——深度问数、方案把关与复杂任务
- **13 个操作页 × 静音循环操作轨迹微视频 (`wiki/media/clips/chXX_*.mp4`)**：
  每个操作步骤均配有一段 5–10 秒高清循环微视频，完整演示鼠标移动轨迹、点击波纹、填写内容与界面变化，支持自动循环播放、点击暂停/重播与灯箱全屏细看。

## 2. 触发机制：仅在明确要求更新 Wiki 时按 CHANGELOG 增量重录

日常发版（`PATCH` / `MINOR` / `MAJOR`）**不自动重录、也不改动 `wiki/`**。仅当你明确提出「需要录制/更新 Wiki」时执行：

```bash
# 1. 自动读取 CHANGELOG.md 自上次录制基线以来的新增条目 + git diff，列出建议重录的视频与章节
python3 tools/wiki_studio/cli.py status

# 2. 零依赖核验 wiki/ 全量视频、步骤微视频、封面零缺失、零孤立、零 XSS、零敏感词
python3 tools/wiki_studio/cli.py verify-assets

# 3. 仅刷新通俗文案并重新生成 wiki/assets/js/wiki_data.js（不重录媒体）
python3 tools/wiki_studio/cli.py build-data --version 5.0.0
```

## 3. 录制环境准备与定向重录

1. **启动国发银行三引擎演示沙箱 + 隔离录制服务 + Mock LLM**：
   ```bash
   python3 demo_sandbox/sandbox_ctl.py up
   python3 tools/wiki_studio/bootstrap_sandbox.py
   # 终端 1：启动隔离 Data.O.G（指向临时沙箱目录，不污染本机 ~/.dataog）
   DATAOG_HOME=/tmp/dataog_wiki_studio_work/wiki_dataog_home DATAOG_SKIP_SHORTCUT=1 \
     python3 app.py --port 18088 --no-browser --no-shortcut
   # 终端 2：启动本地 Mock LLM
   python3 tools/wiki_studio/mock_llm_server.py
   ```
2. **按需定向重录（或全量重录）**：
   ```bash
   # 只重录 status 检出的受影响串讲视频与章节微视频
   /tmp/dataog_wiki_venv/bin/python tools/wiki_studio/cli.py record --stale

   # 或手工指定
   /tmp/dataog_wiki_venv/bin/python tools/wiki_studio/cli.py record --videos vid-comparator --chapters ch08

   # 全量重建（7 支串讲 + 13 章微视频）
   /tmp/dataog_wiki_venv/bin/python tools/wiki_studio/cli.py record --all --version 5.0.0
   ```
3. **双模式（离线 `file://` + 内嵌 `/wiki/`）真实浏览器验收**：
   ```bash
   /tmp/dataog_wiki_venv/bin/python tools/wiki_studio/verify_wiki_e2e.py both
   ```
