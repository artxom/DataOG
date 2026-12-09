# Data.O.G Wiki 实景录制与持续同步工作台 (`tools/wiki_studio/`)

本目录固化了 Data.O.G 全功能操作手册 (`wiki/`) 的**代码变更感知、按章增量重录、磁性男声配音母带与双模式浏览器验收流水线**（严格排除于客户发行包与增量更新包之外）。

## 1. 常用命令（零依赖治理命令）

```bash
# 1. 自动扫描 git diff，精确识别哪些章节对应的功能代码有改动（无需安装 Playwright）
python3 tools/wiki_studio/cli.py status

# 2. 发版门禁模式（MINOR / MAJOR 迭代前必跑：有未同步章节返回退出码 2）
python3 tools/wiki_studio/cli.py status --fail-on-stale

# 3. 零依赖核验 wiki/ 全量 14 支视频、50 张截图零缺失、零孤立、零 XSS
python3 tools/wiki_studio/cli.py verify-assets

# 4. 仅同步文案/版本号重新生成 wiki/assets/js/wiki_data.js（不重录视频）
python3 tools/wiki_studio/cli.py build-data --version 4.9.1

# 5. PATCH 纯修复版本确认无可见交互变化后刷新同步基线
python3 tools/wiki_studio/cli.py mark-synced --all --note "PATCH 打包/缺陷修复，无界面交互变更"
```

## 2. 按章增量重录（仅重录受影响的 1–2 章，单章约 70 秒）

当 `MINOR` / `MAJOR` 迭代新增了功能或调整了界面流程时：

1. **准备独立录制虚拟环境**（与主运行环境完全隔离）：
   ```bash
   python3 -m venv /tmp/dataog_wiki_venv
   /tmp/dataog_wiki_venv/bin/pip install playwright edge-tts pillow
   /tmp/dataog_wiki_venv/bin/playwright install ffmpeg
   # 需本机已安装 ffmpeg（如 macOS: brew install ffmpeg）及 Edge/Chrome
   ```
2. **启动三引擎演示沙箱 + 隔离录制服务 + Mock LLM**：
   ```bash
   python3 demo_sandbox/sandbox_ctl.py up
   python3 tools/wiki_studio/bootstrap_sandbox.py
   # 终端 1：启动隔离 Data.O.G（指向临时沙箱目录，绝不污染本机 ~/.dataog）
   DATAOG_HOME=/tmp/dataog_wiki_studio_work/wiki_dataog_home DATAOG_SKIP_SHORTCUT=1 \
     python3 app.py --port 18088 --no-browser --no-shortcut
   # 终端 2：启动本地 Mock LLM（驱动 AI 探查与智能助手真实工具调用闭环）
   python3 tools/wiki_studio/mock_llm_server.py
   ```
3. **只重录过时章节（或指定章节）并自动重建 `wiki_data.js`**：
   ```bash
   # 自动重录 status 识别出的受影响章节（自动按文本 SHA-256 复用未改动句的配音缓存）
   /tmp/dataog_wiki_venv/bin/python tools/wiki_studio/cli.py record --stale

   # 或手工指定章节前缀
   /tmp/dataog_wiki_venv/bin/python tools/wiki_studio/cli.py record --chapters ch06,ch09
   ```
4. **双模式（离线 `file://` + 内嵌 `/wiki/`）真实浏览器验收**：
   ```bash
   /tmp/dataog_wiki_venv/bin/python tools/wiki_studio/verify_wiki_e2e.py both
   ```

## 3. 新增全新功能章节指南

1. 在 `tools/wiki_studio/film_part3.py`（或新建 `film_part4.py`）新增 `film_ch14_<slug>()`；
2. 在 `tools/wiki_studio/chapter_map.json` 注册新章节及其监控源码路径模式；
3. 在 `tools/wiki_studio/build_wiki_data.py` 添加章节步骤说明；
4. 执行 `cli.py record --chapters ch14` 即可生成新视频、封面、截图并自动并入 Wiki 目录与 `⌘K` 检索。
