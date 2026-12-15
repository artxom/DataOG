# Data.O.G Wiki 按需录制与 CHANGELOG 感知工作台 (`tools/wiki_studio/`)

本目录固化了 Data.O.G 全功能操作手册 (`wiki/`) 的**按需录制、CHANGELOG 变更分析、应用串讲视频 + 步骤轨迹微视频母带与双模式浏览器验收流水线**（严格排除于客户发行包与增量更新包之外）。

## 1. 架构概览（v5.1.2 基线）

- **10 支场景串讲视频 (`wiki/media/videos/vid-*.mp4`)**：
  1. `vid-overview`：全景导览——国发银行数据治理全流程与三款官方插件体系（约 3.5 分钟）
  2. `vid-settings`：系统配置——离线授权、独立窗口运维、数据源连接、团队同步与运维工具
  3. `vid-standard`：数据标准——标准字典维护、落标改造、变更回滚与 SQL/XML 改写
  4. `vid-comparator`：数据比对——库对横幅、未归属收件箱、混合相似度、全左对齐 Diff、血缘解析与全量核对
  5. `vid-explorer`：数据探查——SQL 查询、行内受控编辑、Excel/CSV 多行粘贴新增与 AI 只读探查
  6. `vid-polyglot`：多邻国——智能命名与跨方言建表/视图转换
  7. `vid-ai-assistant`：Data.O.G 智能助手——执行计划调优、DDL 审批提案与长脚本审计
  8. `vid-plugin-toolkit`：官方插件·便利工具箱 (`v1.2.0`)——批量日期复制、表锁清场、结构同步与 SHA-256 审计账本
  9. `vid-plugin-data-migrator`：官方插件·数据迁移 (`v1.3.0`)——Rust Sidecar 引擎、环境写锁、异构同步、`.dogarc` 归档与跨库轧差验收
  10. `vid-plugin-cbhb`：官方插件·渤海银行行内平台对接 (`v1.0.4`)——Schema 融合落标、词表硬约束 AI 推断与 PG/DWS 双模板导出
- **16 个操作页 × 66 段静音循环操作轨迹微视频 (`wiki/media/clips/chXX_*.mp4`)**：
  含核心应用 `ch01`–`ch13` 与三款官方插件 `ch14`–`ch16`，每个操作步骤配有一段静音循环微视频，演示鼠标操作轨迹、交互反馈与界面状态变化，支持循环播放、暂停/重播与全屏查看。

## 2. 解说词与手册文案硬性规范（干练务实标准）

> 完整细则与三态对照示范见仓库 Skill：`.agents/skills/wiki-editorial/SKILL.md`（改动任何解说词、字幕或手册正文前**必须先通读**）。

1. **受众与语境**：
   - 默认读者为**数仓开发、DBA、ETL 工程师、数据治理与项目交付人员**，采用**资深同行做 2–3 分钟演示交接**的平视口吻：**干练、务实、克制、直奔重点**。
2. **双向红线（既不堆辞藻，也绝不叫卖）**：
   - **常规工程术语直接用**：自然使用 `Schema`、`DDL`、`ALTER`、`EXPLAIN`、物理列序、字段长度与精度、主键/分布键、血缘解析、Diff、只读会话、事务回滚、自然语言查询、`Git/SVN`，不为了“接地气”强行改写成土话。
   - **严禁堆砌空泛辞藻 / PPT 官腔**：禁用“赋能、底座中枢、全链路闭环、数智一体化平台、桌面美学、多维矩阵、保序原子化引擎、智能体协同范式”等无操作信息量的大词。
   - **严禁叫卖腔、土味俗语、降智比喻与职场讨好腔**：
     - 禁用叫卖/夸大词：`秒通`、`秒搜`、`一键活`、`干活`、`搞定`、`飞快`、`省下大半天`、`一眼清清楚楚`、`顺手好用`、`越用越聪明`、`重头戏`；
     - 禁用土味/廉价词：`大白话`、`揪出`、`抓漏网之鱼`、`拍脑袋`、`胡编/瞎编`、`摸清强弱`、`升坏了`、`不串味`、`麻烦事`、`跨库搬家`、`抽丝剥茧`、`绕来绕去`、`高危雷区`、`偷偷执行`、`交卷`、`看花眼`、`手滑`、`心里有底`；
     - 禁用降智生活比喻：`当成一台桌面电脑`、`全行的统一尺子`、`像时光机一样`、`像改 Excel 一样`、`像翻电子账单一样`、`随叫随到的资深数仓同事`；
     - 禁用职场讨好话术：`向领导证明`、`给领导评审/汇报`、`放心交差`（统一改为“输出核对报告 / 提交变更评审 / 留存审计记录”）。
3. **句式、节奏与音画同步**：
   - 按「**实际工程场景 → 界面操作 → 确定结果或安全机制**」行文，用具体行数、规则与防护机制替代空洞自夸。
   - 视频单句控制在 **15–30 字**，单段口播 **2–3 句（约 12–22 秒）**，严格做到画面点到哪里、解说讲到哪里。
   - 脚本与字幕保留规范英文及术语写法，朗读发音统一交由 `media_engine.py` 的 `_clean_tts_text()` 处理。
4. **汉语多音字发音纠偏与双轨 TTS 通道**：
   - 依托 `pronunciation_lexicon.json` 与 `pronunciation.py` 实现**字幕与口播物理分离**：
     - 字幕轨始终剥离注音标记、保留 100% 干净原文；
     - **默认免费通道 (`DATAOG_TTS_PROVIDER=edge`)**：因 Edge 免费接口拒收 SSML `<phoneme>`，口播轨按词典单遍最长匹配替换为经听检验证的单音同音字（如 `缺行→缺航`、`行内编辑→航内编辑`、`去重→去崇`、`校验→叫验`、`回调→回掉`、`查数→查述`、`重载→崇宰`），同时保护 `执行/运行/数据/查数据/调整` 不被误改；
     - **原生 SSML 专业通道 (`DATAOG_TTS_PROVIDER=azure`)**：配置环境变量 `AZURE_SPEECH_KEY` 与 `AZURE_SPEECH_REGION` 后零额外依赖切换至微软官方 Azure Speech REST API，同一词典自动编译为原生 `<phoneme alphabet="sapi" ph="...">` 音素标记；
     - **偶发歧义内联注音**：可在脚本中写 `{原词|pinyin}`（如 `资深{同行|tong2 hang2}`）或 `{原词=口播词}`，字幕自动剥离、口播按通道编译。
5. **审稿与发音审计先行门禁**：
   - 严禁未经自检直接跑 `cli.py record`；录制前先运行 `python3 tools/wiki_studio/cli.py audit-pronunciation --strict` 排查未覆盖高危多音字（可附加 `--sample-audio <dir>` 快速试听），涉及重录多支视频或调整整体解说基调时，**必须先将拟录解说词交由用户审阅确认，通过后再合成配音与录屏**。
   - 上述典型叫卖/土味禁用词已全部纳入 `cli.py` 的 `FORBIDDEN_READER_TOKENS`，由 `verify-assets` 与单元测试长期守卫。
   - 字幕渲染引擎 (`media_engine.py`) 在 macOS 下按字族显式探测 `PingFang SC`（简体中文），杜绝 TTC 索引偏移导致的简体缺字。

## 3. 触发机制：仅在明确要求更新 Wiki 时按 CHANGELOG 增量重录

日常发版（`PATCH` / `MINOR` / `MAJOR`）**不自动重录、也不改动 `wiki/`**。仅当你明确提出「需要录制/更新 Wiki」时执行：

```bash
# 1. 自动读取 CHANGELOG.md 自上次录制基线以来的新增条目 + git diff，列出建议重录的视频与章节
python3 tools/wiki_studio/cli.py status

# 2. 零依赖扫描解说词中的多音字纠偏命中与未覆盖高危词（--strict 用作录前门禁）
python3 tools/wiki_studio/cli.py audit-pronunciation --strict

# （可选）仅为命中多音字的段落合成短 MP3 快速试听发音
/tmp/dataog_wiki_venv/bin/python tools/wiki_studio/cli.py audit-pronunciation --sample-audio /tmp/wiki_pron_samples

# 3. 零依赖核验 wiki/ 全量视频、步骤微视频、封面零缺失、零孤立、零 XSS、零敏感词
python3 tools/wiki_studio/cli.py verify-assets

# 4. 仅刷新手册文案并重新生成 wiki/assets/js/wiki_data.js（不重录媒体）
python3 tools/wiki_studio/cli.py build-data --version 5.1.2
```

## 4. 录制环境准备与定向重录

1. **启动国发银行三引擎演示沙箱 + 隔离录制服务（挂载三款官方插件）+ Mock LLM**：
   ```bash
   python3 demo_sandbox/sandbox_ctl.py up
   python3 tools/wiki_studio/bootstrap_sandbox.py
   # 终端 1：启动隔离 Data.O.G（指向临时沙箱目录，不污染本机 ~/.dataog）
   WIKI_HOME=$(python3 -c 'from tools.wiki_studio.paths import get_work_root; print(get_work_root("wiki_dataog_home"))')
   DATAOG_HOME="$WIKI_HOME" DATAOG_SKIP_SHORTCUT=1 \
     python3 app.py --port 18088 --no-browser --no-shortcut \
       --dev-plugin plugins/toolkit \
       --dev-plugin plugins/data_migrator \
       --dev-plugin plugins/cbhb
   # 终端 2：启动本地 Mock LLM
   python3 tools/wiki_studio/mock_llm_server.py
   ```
2. **审稿确认后执行定向重录（或全量重录）**：
   ```bash
   # 只重录 status 检出的受影响串讲视频与章节微视频
   /tmp/dataog_wiki_venv/bin/python tools/wiki_studio/cli.py record --stale

   # 或手工指定
   /tmp/dataog_wiki_venv/bin/python tools/wiki_studio/cli.py record --videos vid-comparator,vid-plugin-toolkit --chapters ch08,ch14

   # 全量重建（10 支串讲 + 16 章 66 段微视频）
   /tmp/dataog_wiki_venv/bin/python tools/wiki_studio/cli.py record --all --version 5.1.2
   ```
3. **双模式（离线 `file://` + 内嵌 `/wiki/`）真实浏览器验收**：
   ```bash
   /tmp/dataog_wiki_venv/bin/python tools/wiki_studio/verify_wiki_e2e.py both
   ```
