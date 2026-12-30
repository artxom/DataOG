# 数据迁移 (`data_migrator`)

基于 **Data.O.G 4.0 Plugin SDK (`v5.1.0` / ABI `v4.0`)** 构建的官方外置可拼插应用插件：**高性能异构数据库迁移、极速摆渡归档与轧差验收工作台**。

## 核心能力 (`v1.8.0`)

- **目标写入策略动态视觉核心、全库任意逻辑主键合并与极简 Apple HIG 性能条**：第 2 步重构为居中「目标写入策略」视觉主卡，内置 10 支 `1120×400` 2x Retina 深浅双主题无缝循环动态 WebP 图解直观演示 `追加写入` / `清表重灌` / `按条件先删后写` / `删表重建` / `主键合并` 语义；Python 内置引擎与 Rust Sidecar 全方言打通**无物理 PK/UNIQUE 约束表的任意逻辑业务键 Upsert**（PG/Kingbase 含 `42P10` 自动降级单事务 `DISTINCT ON` 合并、SQLite `rowid` 事务合并、MySQL/Doris `JOIN` 事务合并、DWS/Inceptor/JDBC `MERGE INTO`），支持 `覆盖更新 (update)` / `仅插新增 (skip)` 冲突模式及方案持久化；内置多表 `[批量统一]` / 单表切换器、可视化表筛选规则构造器（智能置顶日期/分区列、`${biz_date}` 快捷胶囊与目标列自动翻译）、`按条件先删后写` 空删除条件强护栏、`删表重建` DDL 预览弹窗与 `truncate_method` / `recreate_inherit_keys` 高级选项，并将三卡性能区统一收敛为单行 `温和 | 均衡 | 极速` Apple HIG 紧凑性能条。

- **大 CSV 极速导出（华为 DWS 零解析 `COPY TO STDOUT` & 星环 Inceptor HS2 列式高速流）**：支持单表/多表并发（1–8 路）及只读自定义 `SELECT`/`WITH` SQL 导出（全程只读免写锁，强制经由平台 `ReadOnlySqlGuard` 与双模态词法白名单阻断写操作/DDL/多语句）；支持「保存到本机零拷贝直写」（OS 原生文件/目录选择器 + 一键 Finder/资源管理器定位）与「浏览器托管下载」（Layer 2 隔离仓 TTL 自动清理 + 单文件直下/多文件自动 `.zip` 流式打包，严禁泄露任何私有物理路径）；完整支持 `UTF-8 BOM (Excel 推荐)` / `UTF-8` / `GB18030` / `UTF-16LE` 编码、分隔符、引号/NULL 占位符、`LF`/`CRLF`、`Gzip (.csv.gz)`、按行自动分卷（每卷重复写入 BOM 与表头）、覆盖/自动重命名策略、列筛选重排重命名、在线 PII 脱敏、`${biz_date}` 过滤与行数上限，以及 0 行合法表头落盘。Rust Sidecar `v1.8.0` 针对华为 DWS/PG/openGauss 零解析场景直接将 `CopyData` 字节流写入 4 MB 缓冲/`GzEncoder` + 单遍流式 `SHA-256`，转码/脱敏/分卷场景启用多核借用解析与 `encoding_rs` 转码；星环 Inceptor/ArgoDB 复用 `HS2-V6+` Zero-AST 列式 `FetchResults`（最高 50,000 行/页 + `GetResultSetMetadata` 自动探查列名），并配备内置 Python `psycopg2 copy_expert` 与流式分页兜底通道；支持方案集复用、定时任务、无密码 CLI 导出与行数核对回执。

- **大 CSV 极速导入与 Apple HIG 映射驾驶舱重构（华为 DWS & 星环 Inceptor 专属加速）**：支持本机零拷贝直读（`.csv` / `.tsv` / `.txt` / `.csv.gz` / `.csv.zst`，免二次上传拷贝）与流式安全暂存双通道；256 KB 快速探查自动识别 `UTF-8`/`GB18030`/`GBK`/`UTF-16` 编码、分隔符、多行引号与压缩格式，内置前导零保字符串及金融 `DECIMAL` 精度守护；第 1 步采用 File Hero 拖放卡片、`解析设置` Apple Sheet（带 3 行实时预览）与支持按 Schema 分组/键盘检索/快速新建表的统一目标表组合框；第 2 步升级为 880px 吸顶映射驾驶舱（多文件切换条、可点击速通路由说明胶囊、状态筛选与列检索、按需展开的渐进式脱敏按钮、未映射 `NOT NULL`/分区键一键补值、`映射后落地结果预览` 双页签 Sheet 及紧凑执行脚栏确保主 CTA 首屏直达）；底层由 Rust Sidecar 双通道驱动：**华为 DWS / PG / openGauss** 满足零解析条件直走 `memchr` SIMD 原始字节切块 + 多路并发持久化 `COPY FROM STDIN (FORMAT csv)`，需转码/列裁剪/脱敏走多核并行 `encoding_rs` 转码重投影并行 `COPY`；**星环 Inceptor / ArgoDB** 走多核 CSV 流式解析 + 16 路相位错峰温连接池 + `30,000 行 / 8 MB` 超向量 `LATERAL VIEW explode` 并发写入 + Stargate `20014` 自动 `ADD PARTITION` 自愈，同时覆盖 MySQL/Doris/SQLite 及内置 Python 并行兜底通道，导入完成后自动行数核对并生成可审计回执。

- **深度复用「数据对比」映射与自由异构同步（双轨融合）**：零耦合只读读取工作区 `cmp_links` / `cross_table_bindings` / `cross_column_bindings`，支持第 1 步「从数据对比导入」（按链路分组勾选与一键反向 `目标 → 来源` 翻转）及手动选表静默自动命中；自动继承异名表/列、目标侧翻译后的合并主键 (`STAGE_UPSERT`) 与双端过滤条件 (`where_sql` / `tgt_where_sql`，贯通 `DELETE_INSERT` 与轧差核对)，安全跳过多源副表字段并将 `transform_expr` 保留为参考提示由用户按需一键开启源端 SQL 表达式下推；目标表已存在时主动探测真实结构（默认跳过建表、仅写已映射列、逐列严检截断/精度与未映射 `NOT NULL` 无默认值列护栏并可一键补常量）；未命中对比映射时内置目标表检索选择器与本地零延迟智能配对（`field_standard_bindings.std_code` 同标准 > 同名 > 归一化与注释相似度），并支持方案集编辑回填与一键从数据对比刷新最新映射。

- **六大数据库家族协议适配**：华为 DWS / PostgreSQL / openGauss / Kingbase (`COPY FROM STDIN`)、MySQL / OceanBase / TiDB / GBase (`SSCursor` + 多行批量写)、Doris / StarRocks (纯标准库 HTTP Stream Load)、达梦 DM8 / Oracle / IBM DB2 (直连 JDBC `fetchSize` + `executeBatch`)、星环 Inceptor / ArgoDB / Hive、SQLite (WAL + 事务批量写)。
- **智能分片、多表并行与混合内存+硬盘有界管道**：支持同实例服务端内推（0 网卡）、华为 DWS 物理 DN 节点并行 (`xc_node_id`，严格避开 Replication 复制表) 与大分区表均衡打包（最高 10,000 分区）、星环 Inceptor 分桶表 `TABLESAMPLE(BUCKET i OUT OF d)`、零扫描 `SHOW CREATE TABLE` `RANGE`/`LIST` 精确范围分片、强类型分区裁剪（`INT` 免引号/`DATE` `CAST` 常量折叠）与大分区打包（最高 5,000 分区，优雅兜底 `__HIVE_DEFAULT_PARTITION__`）、数值/日期时间区间（含 `pg_stats` 直方图）、PG 物理页 `ctid`、显式哈希取模与自定义条件切片，并支持 1–8 路多表并发调度；极速模式自适应按宿主机物理内存（最高 16 GB 默认 / 32 GB 手动）吃满高速缓存，满内存后自动落盘本地临时中转仓异步排空（任务结束或中止 100% 物理自毁清理），源端永不被慢速目标反压阻塞。
- **五大写入语义与容灾铁律**：支持 `追加`、`清表重灌`、`按日期/条件先删后写 (${biz_date})`、`删表重建` 与 `临时表高速主键合并 (STAGE_UPSERT)`；断点续跑严禁重复清表/删表；二级索引采用「只增不减合并备份」卸建与一键恢复；`.dogarc` 本地归档强制 `.tmp → fsync → rename` 原子落盘。
- **合规安全、底层诊断模式与全阶段性能剖析闭环**：插件独立托管连接环境分级 (`PROD`/`UAT`/`DEV`) 与默认只读保护锁、6 类流式脱敏算子、金融高精度小数禁降浮点红线、迁移后并发跨库行数/金额 `Decimal` 轧差核对与不可篡改 `SHA-256` 审计回执账本；内置**可开关底层诊断模式（关闭时零开销）**，贯穿 Rust Sidecar 与 Python 内置通道实时追踪前置体检、建连握手、连接池排队、分片读写/协议解码 (`decode_ms`、`protocol_used`、`rowset_mode`)/提交/反压/锁等待/硬盘中转、星环 `explode` 降级/批折半/Stargate `20014`/Doris 回退、自动重试与吞吐内存时间序列，按有效读写并发归一化精准生成瓶颈剖析结论（含 `DECODE_CPU_BOUND` / `READER_BOUND` / `WRITER_BOUND`）与 `P95`/最慢分片/最慢动作排行，原始事件流经严格脱敏后以 Gzip 压缩 JSONL 存入 Layer 2 私有表，支持运行中实时查看并在完成回执与「历史回执」一键导出全量或「仅慢动作与报错」范围的 `.md` / `.jsonl` / `.log` / `.html` / `.json` 深度诊断报告。
- **内置 Rust Sidecar 极速执行引擎 (`sidecar/`)**：内置独立 Rust Cargo 工程 (`data-migrator-worker`)，零影响 `.dogapp` 纯 Python 强合约；自动发现插件内置/托管二进制（支持前端一键上传托管、本地一键编译、性能自检与数据源握手诊断）；针对华为 DWS / PostgreSQL / openGauss 提供**双栈 TLS（Windows Schannel / macOS SecureTransport / Linux 静态 OpenSSL + `rustls` 自动切换，完整兼容 CBC/DHE/RSA 套件与 `libpq` `sslmode` 状态机）**、多 CN 主机轮询负载均衡与故障切换、认证后自动解除读超时并启用 `15s/5s` TCP Keepalive（彻底杜绝亿级大表慢启动或反压下的误报 `os error 10060` 握手降级）、零提交断流安全重试、`SCRAM-SHA-256` / `SCRAM-SHA-256-PLUS` / MD5 / openGauss `SHA-256` / `MD5SHA256` / 国密 `SM3` 全认证矩阵、纯 Rust `COPY TO STDOUT → 有界多 MB 内存环 → 多路并发持久化 COPY FROM STDIN` 零解析直通与带外 `CancelRequest` 秒级撤查；**原生内置星环 Inceptor / ArgoDB HiveServer2 Thrift 二进制超向量流式引擎**（`SASL PLAIN`/`NOSASL` 协议缓存热建连、优先协商 `HS2-V6+` 列式传输与单遍 Zero-AST `TRowSet.columns` / 老式 `TRowSet.rows` 双模零堆膨胀直通解码、接收帧缓冲复用、真分页最高 `50,000` 行 `FetchResults` 零截断读取、`TColumn.nulls` 位图与 `TBinaryColumn` 精确解码、`30,000 行 / 8 MB` 超向量 `LATERAL VIEW explode` 单字符零正则分隔 + 零堆分配借用式行解析与 `CompactRows` 紧凑字节池 + 16 路并发温连接池对齐 `6 MB` 扇出与非分区满块即时刷写 + 并行快速收尾），同时覆盖 MySQL/OceanBase/TiDB、Doris/StarRocks HTTP Stream Load、SQLite WAL 及多线程并发 Zstd `.dogarc` 原子归档与还原。
- **双轨自动化**：支持保存团队共享方案集（零密码）、插件内轻定时调度（带防并发重入锁），以及一键导出无明文密码的 Rust Sidecar 无界面 CLI 清单 (`data-migrator-worker run --plan ...`)。
- **零卡顿 Apple HIG 极简交互**：非阻塞异步任务启动、SSE 250ms 实时遥测流（自动重连与串行兜底）、独立本地平滑计时器与原地增量 DOM 更新（零闪烁、零按钮丢点击），实时呈现写入行数、MB/s 与行/s 吞吐曲线、RSS/缓冲内存与 ETA。

## 本地隔离开发、校验与发版

```bash
# 1. 插件目录内离线强合约校验、单元测试与沙箱预览
python3 .dataog_sdk/validate_plugin.py
python3 -m unittest discover -s tests -p "test_*.py" -v
python3 .dataog_sdk/dev_host.py --port 18090

# 2. 主仓统一零漂移校验（在 Data.O.G 主仓根目录执行）
python3 tools/ci_plugin_runner.py verify data_migrator

# 3. 热挂载到本机真实 Data.O.G 联调真实数据库
python3 app.py --dev-plugin plugins/data_migrator

# 4. 触发 GitHub Actions 独立插件签名打包与 Windows x64 Rust Sidecar (.exe) Release 发布
git tag -a plugin/data_migrator/v1.8.0 -m "Release plugin data_migrator v1.8.0"
git push origin plugin/data_migrator/v1.8.0
```
