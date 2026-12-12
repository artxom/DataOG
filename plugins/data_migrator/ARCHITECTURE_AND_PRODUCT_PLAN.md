# Data.O.G「数据迁移」插件 (`data_migrator`) — 新版产品与架构规划书

> **文档定位**：本文档基于对前代独立 Rust 迁移工具复盘（[PROJECT_REQUIREMENTS_AND_DESIGN_LEGACY.md](PROJECT_REQUIREMENTS_AND_DESIGN_LEGACY.md)）与 Data.O.G 4.0 插件架构契约（ABI `v4.0` / Base `v5.1.0`）的深度重构，作为新版「数据迁移」插件的**正式架构蓝图与分阶段建设纲领**。

---

## 一、重构复盘与核心决策总览

### 1.1 前代独立 Rust 项目的三大根因诊断
1. **重复背负桌面与内网生存包袱**：从零处理 Windows 免权限安装、无独显桌面云兼容、中文渲染、凭据加密和元数据浏览消耗了大量精力，且仍难以做出精致体验。
2. **数据读写方案未按数据库协议分层**：用通用查询/逐行绑定或盲目哈希取模分片（触发源库 N 倍全表扫描），既未发挥原生批量通道（`COPY` / `Stream Load` / `LOAD DATA` / `executeBatch`），也未解耦读写并发与内存背压，未能榨干本地多核 CPU 与网卡吞吐。
3. **界面缺少秩序与行动线**：把几十个工程参数、映射表、执行监控与日志铺在同一复杂视图中，违背直觉操作心智，视觉压迫感强。

### 1.2 新版架构已对齐的核心决策矩阵

| 维度 | 最终确认方案 | 核心收益 |
| :--- | :--- | :--- |
| **产品定位与粒度** | **双模式统一工作台**：单表/多表高性能作业 + 可复用「迁移方案集」（支持全量与按日期增量），兼顾应急倒数与日常采集交换 | 既能应急秒拉亿级大表，又能替代笨重的采集交换平台 |
| **目标数据库矩阵** | **全覆盖六大数据库家族**：① 华为 DWS / PG / openGauss ② 达梦 DM8 / Oracle / IBM DB2 ③ MySQL / OceanBase / TiDB / GBase ④ 星环 Inceptor / ArgoDB / Hive ⑤ Doris / StarRocks ⑥ SQLite | 统一 `Reader / Writer / Capability` 协议适配器接口，消除特判耦合 |
| **系统形态与分层** | **Data.O.G 纯 Python `.dogapp` 控制面 + 内置纯 Python 协议批量引擎 + 独立 Rust Sidecar 高速执行器** | 100% 遵守 `.dogapp` 零二进制红线；无 Sidecar 开箱即用；挂入 Rust Sidecar 突破 GIL 跑满本机硬件 |
| **Rust / 内置分工** | **Rust Sidecar** 主攻 PG/DWS/openGauss、MySQL/OB/TiDB、Doris/StarRocks、SQLite 与本地高速归档；**内置引擎**承接 DM8/Oracle/DB2/Inceptor/自定义 JDBC 及兜底 | 规避专有库在 Rust 中缺乏纯原生驱动的工程泥潭，各展所长 |
| **写入与增量语义** | **五种标准策略**：`APPEND`（追加）、`TRUNCATE_INSERT`（清表重灌）、`DELETE_INSERT`（按日期/条件幂等先删后写，支持 `${biz_date}`）、`DROP_RECREATE`（删表重建）、`STAGE_UPSERT`（临时表高速灌入 + 服务端单句 `MERGE`） | 绝不走逐行 `UPDATE`，全量与增量皆走集合级高速通道 |
| **本地归档与摆渡** | **纯极速摆渡格式（`.dogarc`）**：分片 RFC-4180 CSV + `zstd`（Rust 并发压解）/ `gzip`（通用互通）/ `none`（无压缩极速）+ `manifest.json`（含原子写校验）；不做 Parquet | Rust 编译体积精简，归档文件接近零解析成本直灌 `COPY` / `Stream Load` |
| **合规转换与脱敏** | 复用 Data.O.G `dialects` 跨方言类型引擎（4 级诊断 + 金额禁降浮点）+ 6 类内置流式脱敏算子 + 源端下推常量/表达式派生列 | 无脱敏时自动走零解析直通快车道；派生列下推源库零额外传输开销 |
| **安全护栏与闭环** | 插件独立托管连接环境分级（PROD/UAT/DEV）与默认只读锁 + 迁移前置体检建表 + 执行中关联会话秒级强停与主备延迟护栏 + 迁移后一键行数/金额轧差 + 不可篡改 SHA-256 审计账本 | 不与 Data.O.G 内置比对或独立会话大盘重复造轮子，紧扣安全搬运闭环 |
| **调度与自动化** | **双轨自动化**：支持导出无明文密码的 Sidecar CLI 清单交由系统调度器 7×24 运行 + Data.O.G 插件内轻定时调度（带防重入锁与审计） | 同时覆盖桌面常开轻调度与跳板机/服务器无人值守批处理 |
| **Apple HIG 体验** | 顶栏单一居中分段切换（`新建迁移` \| `方案集` \| `历史回执`）+ **渐进聚焦四步向导**（第 1 步展示可拖拽 `DatabaseTree` 侧栏，第 2–4 步自动收起侧栏）+ 居中 SVG 环形进度 + Apple Pay 回执单 | 极低文字密度、大留白、零视觉噪音，一眼知道下一步点哪里 |

---

## 二、总体分层架构：控制面 / 内置引擎 / Rust Sidecar

### 2.1 三层解耦架构总图

```mermaid
flowchart TD
    subgraph Host["Data.O.G 4.0 底座 (直接复用，零重复建设)"]
        H1["ConnectionHub (双轨原生+JDBC 凭据加密中心)"]
        H2["MetadataHub (Schema/表/主键/分布键缓存)"]
        H3["Dialects (跨方言类型映射/DDL 生成/4级诊断)"]
        H4["StoragePaths (Layer2 私有库 + Layer3 共享工作区)"]
        H5["macOS 桌面壳 (Dock/Modal/DatabaseTree/HIG Tokens)"]
    end

    subgraph Plugin["plugins/data_migrator/ (纯 Python .dogapp 插件)"]
        UI["Apple HIG 前端 (渐进四步向导 / 方案集 / 历史回执)"]
        CP["控制面服务 (安全写锁 / 方案编排 / 智能分片规划 / 断点账本 / 轻调度 / 轧差验收)"]
        RT["自适应执行路由器 (EngineRouter)"]
        PY["内置纯 Python 协议引擎 (psycopg2 COPY / PyMySQL / Stream Load / JPype JDBC Batch / Inceptor / SQLite)"]
        UI --> CP
        CP --> RT
        RT -->|"DM8 / Oracle / DB2 / Inceptor / 自定义JDBC / 无Sidecar兜底"| PY
    end

    subgraph Sidecar["plugins/data_migrator/sidecar/ (独立 Rust 二进制 · 兼任无界面 CLI)"]
        IPC["JSONL Stdin/Stdout 协议控制环 (临时凭据内存投递 · 秒级取消)"]
        PIPE["有界内存环形流水线 (R 并发读 -> SIMD 脱敏/Zstd -> W 并发写)"]
        AD["Rust 原生高速适配器 (PG/DWS COPY · MySQL流 · Doris Stream Load · SQLite · .dogarc)"]
        IPC --> PIPE --> AD
    end

    RT -->|"PG/DWS / MySQL/OB/TiDB / Doris/StarRocks / SQLite / .dogarc (Sidecar 已就绪)"| IPC
    CP --> Host
    PY --> H1
```

### 2.2 仓库与打包隔离边界（严格兼容 Data.O.G 4.0 强合约）
已核验 [pack_plugin.py](.dataog_sdk/pack_plugin.py) 仅收录 `plugin.json`、`backend/` 与 `frontend/`，因此 Rust Sidecar 源码可以直接置于同目录 `sidecar/` 下协同版本化，**零影响 `.dogapp` 纯 Python 强合约校验**：

```text
plugins/data_migrator/
├── plugin.json                         # 插件清单 (api_version="4.0")
├── ARCHITECTURE_AND_PRODUCT_PLAN.md    # 本规划文档
├── backend/                            # 纯 Python 后端（严禁二进制）
│   ├── __init__.py                     # MODULE_SPEC 声明与建表钩子
│   ├── router.py                       # FastAPI 路由（全端点注入 get_platform_context）
│   ├── schemas.py                      # Pydantic 请求/响应契约
│   ├── service.py                      # 编排主服务（连接安全锁、体检、任务生命周期）
│   ├── planner.py                      # 智能分片规划器 & 自适应通道选择器
│   ├── guard.py                        # 环境分级(PROD/UAT/DEV)与只读保护锁内核
│   ├── masking.py                      # 6 类合规流式脱敏算子与规则校验
│   ├── archive.py                      # .dogarc 清单解析与 Gzip/无压缩读写
│   ├── reconciler.py                   # 并发跨库行数/关键金额轧差核对引擎
│   ├── index_guard.py                  # 目标表索引「合并防覆盖」卸载与恢复器
│   ├── scheduler.py                    # 插件内轻定时调度器（防重入 + 审计）
│   ├── audit.py                        # 不可篡改 SHA-256 回执与审计账本
│   ├── sidecar_bridge.py               # Rust Sidecar 探测、校验、JSONL IPC 与 CLI 导出
│   └── engines/                        # 内置纯 Python 协议批量引擎
│       ├── base.py                     # 统一 SourceReader / TargetWriter / Capabilities SPI
│       ├── pg_dws.py                   # psycopg2 COPY 流直通 & 服务端内推
│       ├── mysql_family.py             # PyMySQL SSCursor + LOAD DATA / 多行批量写
│       ├── doris_starrocks.py          # HTTP Stream Load (纯标准库 http.client)
│       ├── jdbc_batch.py               # JPype 直连 raw_jdbc_conn (fetchSize + executeBatch + cancel)
│       ├── inceptor.py                 # 分区切片读取 + 批量加载
│       └── sqlite_engine.py            # WAL + 事务分批 executemany
├── frontend/                           # 零构建 ES Modules Apple HIG 前端
│   ├── register.js
│   ├── api.js
│   ├── view.js                         # 顶栏分段壳 + 侧栏渐进收放 + 状态编排
│   ├── style.css                       # 仅使用 Data.O.G --os-* / --status-* 双色令牌
│   └── views/
│       ├── wizard_view.js              # 四步聚焦卡片（选对象 / 体检映射 / 环形进度 / 回执单）
│       ├── plans_view.js               # 方案集管理、一键带参重跑、轻定时与 CLI 导出
│       ├── history_view.js             # Apple Wallet 风格审计账本与历史回执详情
│       └── sheets.js                   # 按需弹窗 Sheet（字段映射脱敏、性能调优、环境写锁、引擎配置）
├── sidecar/                            # 独立 Rust Cargo 工程（不打入 .dogapp）
│   ├── Cargo.toml
│   └── src/
│       ├── main.rs                     # 双入口：serve-ipc (插件托管) / run (无界面 CLI)
│       ├── protocol.rs                 # JSONL 指令与实时遥测事件协议
│       ├── pipeline.rs                 # 有界内存环形管道、背压、并发读/转换/写调度
│       ├── masking.rs                  # 零拷贝/SIMD 风格流式脱敏与控制字符清洗
│       ├── archive.rs                  # .dogarc Zstd 多线程分帧压解与原子落盘
│       └── adapters/                   # pg_dws.rs / mysql.rs / doris.rs / sqlite.rs
└── tests/
    └── test_plugin.py                  # 离线零主仓依赖完整测试套件
```

### 2.3 插件与 Rust Sidecar 的安全 IPC 通信契约
- **零明文暴露**：严禁通过命令行参数、环境变量明文或临时磁盘文件传递数据库密码；控制面通过 `subprocess.Popen(..., stdin=PIPE, stdout=PIPE)` 启动 Sidecar，由 `stdin` 首行一次性投递 `JobEnvelope` JSON（内存直传，Sidecar 读取后立即进入执行态）。
- **实时遥测流 (`stdout` JSONL)**：Sidecar 每 250ms 推送聚合遥测帧（总行数、总字节、实时速率 MB/s & rows/s、当前各分片状态、背压队列水位、备库延迟毫秒、CPU/内存占用），控制面通过 SSE (`/api/modules/data_migrator/jobs/{id}/events`) 平滑推送至前端环形进度界面。
- **双级停止协议 (`stdin` 控制帧)**：
  - `{"cmd": "graceful_pause"}`：停止派发新分片，等待在途分片自然提交并落盘干净断点。
  - `{"cmd": "force_abort"}`：Sidecar 立即向源/目标库发送原生取消查询指令（如 `pg_cancel_backend` / `KILL QUERY` / `cancel_token`），主动回滚未提交事务，在途分片重置为 `PENDING`，秒级退出释放资源。
- **Sidecar 分发与校验**：GitHub Actions 在 `plugin/data_migrator/vX.Y.Z` 发版时同步产出纯 Python `.dogapp` 与预编译的 `data-migrator-worker-windows-x64.exe` / `macos-arm64`；用户可在插件右上角 `⚡ 引擎状态` Sheet 中指定或导入 Sidecar 路径，控制面自动验证版本兼容性与 SHA-256 摘要，并存放于 Data.O.G Layer 2 私有运行目录。

---

## 三、核心突破一：数据库原生读写协议矩阵与五级自适应通道

### 3.1 自适应数据通道决策顺序（由快到慢自动择优）
用户无需手工选择底层协议，规划器根据“两端指纹、表结构、脱敏规则、引擎可用性”自动路由：

1. **Tier 0 · 同实例库内直传（Zero-Network Pushdown）**：源与目标连接端点指纹一致且无流式脱敏规则时，直接在数据库服务端下推 `INSERT INTO target (cols) SELECT exprs FROM source WHERE ...`，**0 字节经过本机网卡与内存**。
2. **Tier 1 · 同协议零解析流式直通（Zero-Parse Wire Pipe）**：如 PG/DWS → PG/DWS 且无需逐行脱敏时，直接将源端 `COPY (...) TO STDOUT (FORMAT csv)` 字节块经有界内存块管道直灌目标端 `COPY ... FROM STDIN (FORMAT csv)`（或导出/还原 `.dogarc` 无压缩/Zstd 流），**彻底省去逐行反序列化与再序列化开销**。
3. **Tier 2 · Rust 并发原生批量管道（Native Bulk Pipeline）**：异构跨库（如 MySQL → DWS、PG → Doris）或启用了流式脱敏时，由 Rust Sidecar 走各库原生高速读取流 + 多核并发脱敏/格式编码 + 目标端原生高速写接口（`COPY` / `Stream Load` / `LOAD DATA` / Multi-Row Batch）。
4. **Tier 3 · 内置 Python 增强协议引擎（Builtin Protocol Engine）**：面对 DM8 / Oracle / IBM DB2 / 星环 Inceptor / 自定义 JDBC，或尚未部署 Sidecar 的机器，使用内置引擎直连底层原生通道（`psycopg2.copy_expert`、`PyMySQL.SSCursor`、`http.client` Stream Load、`JPype` 直调 `raw_jdbc_conn` 的 `setFetchSize` + `PreparedStatement.addBatch/executeBatch`）。
5. **Tier 4 · 通用 JDBC/DB-API 批量兜底**：任意第三方 `CUSTOM_JDBC` 驱动自动优雅降级至标准参数化批处理。

### 3.2 六大数据库家族读写与护栏协议矩阵

| 数据库家族 | 优先执行器 | 高速读通道 (Reader) | 高速写通道 (Writer) | 零重叠分片键策略 | 强停取消 / 备库延迟 |
| :--- | :--- | :--- | :--- | :--- | :--- |
| **DWS / PG / openGauss / Kingbase** | Rust Sidecar (兜底 `psycopg2`) | `COPY (SELECT ...) TO STDOUT` 分片流 | `COPY tgt FROM STDIN`（`STAGE_UPSERT` 走临时表 + `ON CONFLICT` / `MERGE`） | 分区表按分区名；PG 用 `ctid` 物理页区间；DWS 用分区 + 数值/时间统计分位数 | `pg_cancel_backend(pid)` / `pg_stat_replication` |
| **MySQL / OceanBase / TiDB / GBase** | Rust Sidecar (兜底 `PyMySQL`) | 服务端无缓冲流式游标 (`SSCursor` / `mysql_async` stream) | 自动探测 `LOAD DATA LOCAL INFILE`，不可用时按 `max_allowed_packet` 动态封包多行 `INSERT` | 自增/索引主键范围分位数区间；分区裁剪 | `KILL QUERY <id>` / `SHOW REPLICA STATUS` |
| **Doris / StarRocks** | Rust Sidecar (兜底内置 HTTP) | MySQL 协议流式读 / 按分区并行读 | **HTTP Stream Load** (`PUT /api/{db}/{tbl}/_stream_load`，带 `label` 幂等与 `merge_type=MERGE`) | 按物化分区/分桶条件切片 | `KILL QUERY` + 取消 Stream Load label |
| **达梦 DM8 / Oracle / IBM DB2** | 内置 `JPype` 增强引擎 | 直操 `raw_jdbc_conn`：`setFetchSize(5000)` + 多线程并行（JVM 释放 GIL） | `setAutoCommit(False)` + `PreparedStatement.addBatch()` / `executeBatch()`（2000–5000 行/批）+ `MERGE INTO` | Oracle 用 `ROWID` 物理块区间；DM8/DB2 用分区名或索引列分位数区间 | `Statement.cancel()` 线程安全秒级中断 |
| **星环 Inceptor / ArgoDB / Hive** | 内置 `InceptorThriftClient` | 探测分区元数据 + 按分区并发切片读取 | 依据表属性（ACID/ORC/ArgoDB/普通表）自动择优批量 `INSERT` 或临时表 `INSERT OVERWRITE` | 原生表分区目录 (`SHOW PARTITIONS`) | Thrift `CancelOperation` |
| **SQLite** | Rust (`rusqlite`) / 内置 `sqlite3` | 顺序流 / `rowid` 区间切片 | `PRAGMA journal_mode=WAL; synchronous=NORMAL;` + 大事务分批 `executemany` | `rowid` 范围均分 | `sqlite3_interrupt()` |

---

## 四、核心突破二：榨干本机性能的并发管道与背压调度

### 4.1 彻底根治“N 倍全表扫”的智能分片规划器 (`planner.py`)
旧方案盲目使用 `WHERE MOD(hash(col), N) = i` 会迫使非 MPP 行存库执行 **N 次完整全表扫描**，反而拖垮源库 IO。新版分片规划器遵循严格的**“单遍扫描优先”决策树**：

1. **同实例直传**：满足条件直接走 Tier 0，无需本地切片。
2. **自定义条件分片**（用户显式提供多段条件）：按条件生成分片，单段超大估算行数时支持二次细拆。
3. **原生分区裁剪**：检测到表为分区表（DWS / Oracle / DM8 / MySQL / Doris / Inceptor），优先按分区粒度生成零重叠分片。
4. **物理块零重叠切片**：PG 按 `ctid` 物理页区间切分、Oracle 按 `ROWID` 扩展块区间切分、SQLite 按 `rowid` 区间切分 —— 源表每个磁盘页**只读 1 次**，且无需任何索引！
5. **索引数值/时间列分位数切片**：探测主键或带索引的数值/时间列，先查统计直方图或 `MIN/MAX`（支持按自然日/月/小时或等宽/抽样分位数切分），并**默认附加独立「空值兜底分片 (`col IS NULL`)」**杜绝静默漏数。
6. **无切分键时的“1-to-N 单流扇出模式”**：当源表既无分区也无合适物理块/索引键时，**源端仅开启 1 条高速顺序流（不打爆源库 IO）**，数据进入本机有界内存缓冲池后，**扇出（Fan-out）给 `W` 条并发写入通道**并行灌入目标库！

### 4.2 解耦式有界背压流水线（本机多核与网卡压榨模型）

```mermaid
flowchart LR
    subgraph Readers["源端并发读 (R 路)"]
        R1["Shard Reader 1"]
        R2["Shard Reader 2"]
        RN["Shard Reader R"]
    end

    Q1[["有界块队列 Q1\n(按字节配额控内存)"]]

    subgraph Workers["本机多核处理池 (C 核)"]
        W1["Chunk Transform / 脱敏 / Zstd 压缩"]
        W2["零脱敏时直通零拷贝 Bypass"]
    end

    Q2[["有界块队列 Q2\n(反压自动限速)"]]

    subgraph Writers["目标端并发写 (W 路)"]
        T1["Bulk Writer 1 (COPY / Stream Load / Batch)"]
        T2["Bulk Writer 2"]
        TK["Bulk Writer W"]
    end

    Readers --> Q1 --> Workers --> Q2 --> Writers
```

- **读写并发解耦 (`R ≠ W`)**：读取慢/写入快（如高负载生产库 → 空闲 DWS）时配置 `R=2, W=8`；读取快/写入慢（如本地 `.dogarc` 归档 → MySQL 主从库）时配置 `R=8, W=2`。
- **按字节配额控内存（零 OOM 保证）**：队列容量不按“行数”而按“物理字节数”设限（如每块 4–8MB，全任务在途上限由性能档位封顶）；一旦目标库写入变慢或触发主备延迟限流，背压逐级传导并自动暂停源端拉取，内存曲线保持一条平直线。
- **三档 Apple 性能预设（告别参数轰炸）**：启动前自动探测本机 CPU 核数、可用内存与双端连接数余量，只让用户在三个清晰档位间一键切换（手动微调收纳进「高级调优 Sheet」）：
  - **温和守护**（生产源库默认）：低并发（`R≤2, W≤4`）、开启主备延迟监测与分片间休眠、内存上限 `256 MB`，零影响办公与线上业务。
  - **均衡高速**（常规倒数推荐）：依据双端探测自动分配并发（如 `R=4, W=6`）、启用目标库非主键二级索引卸载重建、内存上限 `1 GB`。
  - **本机满血**（应急/离线大表）：榨干本机多核 CPU（Zstd 并发压解/脱敏）+ 高并发读写通道（如 `R=8, W=12`）+ 大缓冲池（`2–4 GB` 可设），冲击网卡与磁盘极限吞吐。

---

## 五、五大写入语义、断点续传、归档与安全护栏

### 5.1 五大写入策略与临时表高速 Upsert
1. **`APPEND`（追加）**：直接并发批量写入。
2. **`TRUNCATE_INSERT`（清表重灌）**：仅在**全新任务首个阶段**执行 `TRUNCATE`（续跑/重试铁律严禁清表）。
3. **`DELETE_INSERT`（条件/日期幂等重跑）**：先按参数化条件（如 `biz_date = '${biz_date}'`）执行定向清理，再并行灌入同一范围源数据；支持同一方案每日换参一键重跑。
4. **`DROP_RECREATE`（删表重建）**：仅全新任务执行，按体检确认后的目标 DDL 重建表再灌数。
5. **`STAGE_UPSERT`（高速主键合并更新）**：
   - 自动在目标库创建同构临时表 `_dog_stg_<job_short_id>`（无二级索引，最大化写入吞吐）；
   - 所有并发通道先以 `COPY` / `Stream Load` / `executeBatch` 全速灌入临时表；
   - 全部切片落齐后，数据库服务端执行**单条集合级合并语句**（PG/DWS/SQLite `INSERT ... ON CONFLICT DO UPDATE`，Oracle/DM8/DB2/DWS `MERGE INTO`，MySQL `INSERT ... ON DUPLICATE KEY UPDATE`，Doris 直接利用原生 `merge_type=MERGE`），最后清理临时表。

### 5.2 断点续传、防丢索引与 `.dogarc` 极速归档铁律
- **唯一任务指纹**：`SHA256(src_endpoint_fp | src_schema.table | tgt_endpoint_fp | tgt_schema.table | job_mode | write_mode | shard_spec | where_rendered)`，彻底杜绝开发/生产同名表串用断点。
- **三种重跑模式**：`续跑未完成分片`（默认）、`仅重试失败分片`、`强制开启全新任务`。**铁律**：只要处于续跑或重试态，强制跳过 `TRUNCATE` / `DROP` / `DELETE` 等破坏性前置动作。
- **防丢索引保护 (`index_guard.py`)**：
  - 卸载目标表非主键二级索引前，先将索引 DDL 持久化至 `plg_data_migrator_index_backups`；
  - 采用**「只增不减合并写入」**策略（同一目标表若已有未完结备份，只合并新增索引，绝不用空列表覆盖原定义）；
  - 全部数据落齐后自动并发重建索引并执行 `ANALYZE` 刷新统计信息；历史回执与健康检查中提供独立「一键补建遗留索引」入口。
- **纯极速本地归档格式 (`.dogarc`)**：
  ```text
  <export_dir>/<table_name>_<timestamp>.dogarc/
  ├── manifest.json            # 自描述元数据：来源方言、表/列/主键/分布键/索引定义、脱敏留痕、分片清单、精确行数与各片 SHA-256
  ├── shard_00001.csv.zst      # 分片 RFC-4180 CSV（可选 .csv.zst / .csv.gz / .csv）
  ├── shard_00002.csv.zst
  └── ...
  ```
  - **原子落盘**：每个分片先写 `.tmp` 后缀，校验完整刷盘后再原子重命名为正式文件名，最后原子写入 `manifest.json`。
  - **跨引擎互通**：Rust Sidecar 默认使用多线程 Zstd（极限压解），无 Sidecar 时内置引擎默认使用 Gzip（或无压缩），还原时自动依据 `manifest.json` 声明的压缩格式路由解压。

### 5.3 生产安全护栏与闭环质量验收
- **连接分级与默认只读锁 (`guard.py`)**：
  - 所有从 Data.O.G `ConnectionHub` 读取的连接，在本插件中默认处于 **「未定级 · 写入锁定」** 状态（可做源库只读拉取，从内核层拒绝作为目标库写入）。
  - 用户可在 `🛡 环境写锁` Sheet 中将连接标记为 `PROD（红）` / `UAT（琥珀）` / `DEV（绿）`；`DEV`/`UAT` 经显式授权可写，`PROD` 默认强锁定，即使临时解锁（支持限时自动回锁，如 30 分钟后自动恢复只读），执行 `TRUNCATE`/`DROP`/`DELETE_INSERT` 仍须输入目标表名或强确认弹窗，所有越权拦截尝试均记入审计账本。
- **字段映射与流式合规脱敏 (`masking.py`)**：
  - 复用 Data.O.G `core.platform.dialects` 输出四级兼容诊断（`无损` / `精度升档` / `语义提醒` / `需人工确认`），严守**金融高精度 `DECIMAL/NUMERIC` 严禁降级浮点**红线；
  - 内置 6 类流式算子：`手机号掩码`、`身份证掩码`、`银行卡掩码`、`姓名脱敏`、`加盐单向哈希(跨表可关联)`、`控制字符(\x00)清洗`；支持添加常量或源端 SQL 表达式派生列（下推至源端 `SELECT`）。
- **迁移后一键轧差验收 (`reconciler.py`)**：
  - 执行完成后在回执单内嵌「一键轧差核对」，并发对源表与目标表（按相同过滤条件）比对**总行数**及自动识别/手工选定的**关键金额/数值列 `SUM` / `MIN` / `MAX` / `NULL` 计数**，精确采用 `Decimal` 运算输出逐项差值与绿/红验收凭证。
- **不可篡改审计回执账本 (`audit.py`)**：
  - 每笔迁移、归档、还原、轧差核对、索引恢复、强停与越权写拦截均生成带 `SHA-256` 完整性摘要的不可变回执记录，支持导出离线交付凭证（JSON / HTML / Markdown）。

---

## 六、Data.O.G 三层隔离存储表设计

严格遵循 Data.O.G Layer 2（私有库）与 Layer 3（共享工作区 `.dataog.db`）分离规范，所有表通过 `ctx.store.register_table_schema(..., scope=...)` 幂等演进：

| 作用域 | 表名 | 职责与核心字段 |
| :--- | :--- | :--- |
| **`workspace`**<br>*(团队共享，零凭据)* | `plg_data_migrator_plans` | 可复用迁移方案集（`plan_id`, `name`, `job_mode`, `src_conn_id`, `tgt_conn_id`, `perf_profile`, `variables_json`, `updated_at`） |
| **`workspace`** | `plg_data_migrator_plan_tables` | 方案内表级配置（源/目标表名、写入策略、增量 WHERE、分片策略、列映射、脱敏规则、轧差汇总列） |
| **`workspace`** | `plg_data_migrator_schedules` | 插件内轻定时调度规则（`schedule_id`, `plan_id`, `cron_expr`, `enabled`, `skip_if_running`, `last_run_at`, `next_run_at`） |
| **`private`**<br>*(本机隔离)* | `plg_data_migrator_conn_guards` | 连接环境分级与写锁策略（`connection_id`, `env_tier`, `write_locked`, `unlock_until_at`, `updated_at`） |
| **`private`** | `plg_data_migrator_jobs` | 执行作业主表（`job_id`, `fingerprint`, `plan_id`, `engine_used`, `status`, `total_rows`, `total_bytes`, `started_at`, `finished_at`） |
| **`private`** | `plg_data_migrator_shards` | 分片级断点表（`job_id`, `table_key`, `shard_idx`, `predicate_sql`, `status`, `rows_done`, `bytes_done`, `error_msg`） |
| **`private`** | `plg_data_migrator_index_backups` | 防丢索引合并备份表（`backup_id`, `connection_id`, `schema_name`, `table_name`, `indexes_json`, `restored_at`） |
| **`private`** | `plg_data_migrator_audit_receipts` | 不可篡改审计回执账本（`receipt_id`, `job_id`, `action_type`, `summary_json`, `reconcile_json`, `sha256_digest`, `created_at`） |
| **`private`** | `plg_data_migrator_settings` | 本机插件配置（Sidecar 二进制路径与 SHA-256、默认性能预设、默认归档目录、脱敏全局盐值） |

---

## 七、Apple HIG 界面信息架构与四步极简行动线

严格遵循 [apple-hig-ux Skill](../../.agents/skills/apple-hig-ux/SKILL.md) 与 Data.O.G 桌面设计规范：

1. **纯净顶栏（唯一导航）**：
   - 左侧：侧栏折叠/展开按钮（第 2–4 步自动静默收起侧栏，随时一键呼出）；
   - 居中：Apple 分段控件 `新建迁移` ｜ `方案集` ｜ `历史回执`；
   - 右侧：两枚安静胶囊按钮 —— `⚡ Rust 极速`（或 `内置通道`，点击打开引擎与 Sidecar 管理 Sheet）、`🛡 环境写锁`（点击打开连接分级与解锁 Sheet）。
2. **「新建迁移」渐进聚焦四步向导**：
   - **第 1 步 · 选定对象**：左侧可拖拽 `DatabaseTree`（支持忽略 Schema）快速勾选单表或多表；右侧居中 `来源 A ──▶ 目标 B` 双卡片 + 模式胶囊（`库到库` / `导出归档` / `归档还原`），环境红/琥珀/绿安全标签一目了然，目标库若处于锁定态在卡片上直接以温和锁标提示并提供一步安全解锁入口。主按钮：`体检并继续 →`。
   - **第 2 步 · 体检与映射**（侧栏自动安静收起，高留白居中卡片）：顶部以 Apple Inset Grouped 列表展示已选表的自动体检结论（`✓ 无损兼容` / `⚠ 2 列需确认` / 自动推荐的读写通道与分片策略），80% 无风险表零点击即可放行；点击任意表弹出「字段映射与合规脱敏 Sheet」；下方横向三选一性能预设卡片（`温和守护` / `均衡高速` / `本机满血`）+ 写入策略分段选择 + 可选「高级调优 Sheet」「保存为方案」。主按钮：`开始迁移`。
   - **第 3 步 · 执行进度**（Calm Progress Experience）：居中大号 **SVG 环形总进度**（`tabular-nums` 百分比 + 已完成/总分片）+ 柔和脉冲焦点（当前表、活跃通道徽章 `[Rust COPY 直通]` / `[内置 JDBC Batch]`、已耗时与 ETA）+ 简洁实时吞吐曲线（MB/s & 行/s）+ 胶囊分片进度轨道与紧凑表队列；底部安静的双级停止按钮（`安全暂停` / `强行中止`）。
   - **第 4 步 · 完成回执**（Apple Pay Receipt）：居中状态图标 + 一句话标题 + 单行元信息；4 格大字号 KPI 瓷砖（成功表数、写入行数、平均吞吐、轧差状态）；**嵌入式「一键轧差验收」卡片**（点按即刻并发校验行数与金额汇总并就地变为绿色通过凭证）；下方紧凑逐表回执与「索引/SQL 存证」弹窗；底部 `SHA-256` 完整性脚标与收尾动作（`导出回执` / `重试失败项` / `保存为方案` / `再来一笔`）。
3. **「方案集」视图**：Apple Inset Grouped 列表管理已保存的单表/多表迁移方案，卡片右侧提供「带参一键运行」「轻定时开关」「导出 Sidecar CLI 清单」三项克制动作。
4. **「历史回执」视图**：Apple Wallet 交易账单式左右/列表切面，按时间线展示所有迁移、归档、轧差、索引恢复与越权写拦截记录；点选任意一条直接展示同款 Apple Pay 回执单，并支持直接发起「续跑未完成分片」或「补建遗留索引」。

---

## 八、分阶段落地里程碑与验收标准

| 阶段 | 核心交付物 | 验收门禁 |
| :--- | :--- | :--- |
| **阶段 0（当前）**<br>规划与体验验真 | ① 本《新版产品与架构规划书》<br>② **可交互 Apple HIG 高保真前端原型**（覆盖全部 4 步动线、方案集、历史回执、Sheet 抽屉与深浅色自适应） | 用户亲自点选体验原型，确认信息密度、留白手感、核心交互无硬伤后锁定 UI 规范 |
| **阶段 1**<br>插件主链路 MVP (`v1.0.0`) | ① 完整纯 Python 插件后端（安全写锁、智能分片规划器、6 大家族内置协议引擎、5 大写入语义、6 类脱敏、断点续传、合并式防丢索引、一键轧差、SHA-256 审计）<br>② 完整 Apple HIG 正式前端（`register.js`/`view.js`/`views/*`/`style.css`）<br>③ 离线测试沙箱（SQLite + 模拟跨库多类型样本）与全量单测 | `validate_plugin.py` 100% 通过；`unittest` 全绿；`dev_host.py` 与 `app.py --dev-plugin` 真实库端到端验收通过 |
| **阶段 2**<br>Rust Sidecar 性能内核 (`v1.1.0`) | ① `sidecar/` 独立 Rust 工程（JSONL IPC + 无界面 CLI 双入口）<br>② 有界环形背压流水线 + PG/DWS `COPY` 流直通 + MySQL 流式/批量 + Doris `Stream Load` + SQLite + `.dogarc` Zstd 多线程压解<br>③ 控制面 `sidecar_bridge.py` 自动路由与双级取消打通 | 本地真实大表压测（千万行级）吞吐跑满本机网卡/目标库上限，内存稳定受控在预设配额内，秒级强停服务端零残留查询 |
| **阶段 3**<br>采集交换自动化与发布 (`v1.2.0`) | ① 多表方案集批量编排、`${biz_date}` 参数模板与插件内轻定时调度<br>② 一键导出无明文密码 Sidecar CLI 任务清单与调度脚本<br>③ CI 自动构建签名 `.dogapp` + Windows/macOS Sidecar 附件发布 | 覆盖定时重入防护、CLI 脱离桌面独立运行、断电/强杀断点续跑防误清表全场景回归测试 |
