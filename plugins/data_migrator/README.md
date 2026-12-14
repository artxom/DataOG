# 数据迁移 (`data_migrator`)

基于 **Data.O.G 4.0 Plugin SDK (`v5.1.0` / ABI `v4.0`)** 构建的官方外置可拼插应用插件：**高性能异构数据库迁移、极速摆渡归档与轧差验收工作台**。

## 核心能力 (`v1.2.0`)

- **六大数据库家族协议适配**：华为 DWS / PostgreSQL / openGauss / Kingbase (`COPY FROM STDIN`)、MySQL / OceanBase / TiDB / GBase (`SSCursor` + 多行批量写)、Doris / StarRocks (纯标准库 HTTP Stream Load)、达梦 DM8 / Oracle / IBM DB2 (直连 JDBC `fetchSize` + `executeBatch`)、星环 Inceptor / ArgoDB / Hive、SQLite (WAL + 事务批量写)。
- **智能分片与解耦有界管道**：支持同实例服务端内推（0 网卡）、物理块/数值区间零重叠切片（默认空值兜底）与无切分键时的「源端单流顺序读 + 本机内存扇出并发写」，彻底消除 N 倍全表扫描，按字节配额控内存防 OOM。
- **五大写入语义与容灾铁律**：支持 `追加`、`清表重灌`、`按日期/条件先删后写 (${biz_date})`、`删表重建` 与 `临时表高速主键合并 (STAGE_UPSERT)`；断点续跑严禁重复清表/删表；二级索引采用「只增不减合并备份」卸建与一键恢复；`.dogarc` 本地归档强制 `.tmp → fsync → rename` 原子落盘。
- **合规安全闭环**：插件独立托管连接环境分级 (`PROD`/`UAT`/`DEV`) 与默认只读保护锁、6 类流式脱敏算子、金融高精度小数禁降浮点红线、迁移后并发跨库行数/金额 `Decimal` 轧差核对与不可篡改 `SHA-256` 审计回执账本。
- **内置 Rust Sidecar 极速执行引擎 (`sidecar/`)**：内置独立 Rust Cargo 工程 (`data-migrator-worker`)，零影响 `.dogapp` 纯 Python 强合约；自动发现插件内置/托管二进制（支持前端一键上传托管、本地一键编译、性能自检与数据源握手诊断）；针对华为 DWS / PostgreSQL / openGauss 提供**双栈 TLS（Windows Schannel / macOS SecureTransport / Linux 静态 OpenSSL + `rustls` 自动切换，完整兼容 CBC/DHE/RSA 套件与 `libpq` `sslmode` 状态机）**、多 CN 主机容灾、`SCRAM-SHA-256` / `SCRAM-SHA-256-PLUS` / MD5 / openGauss `SHA-256` / `MD5SHA256` / 国密 `SM3` 全认证矩阵、纯 Rust `COPY TO STDOUT → 有界多 MB 内存环 → 多路并发持久化 COPY FROM STDIN` 零解析直通与带外 `CancelRequest` 秒级撤查；**原生内置星环 Inceptor / ArgoDB HiveServer2 Thrift 二进制流式引擎**（`SASL PLAIN`/`NOSASL` 自动协商、真分页 `FetchResults` 零截断读取、`TColumn.nulls` 位图精确解码与并发批量写入），同时覆盖 MySQL/OceanBase/TiDB、Doris/StarRocks HTTP Stream Load、SQLite WAL 及多线程 Zstd `.dogarc` 原子归档。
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

# 4. 触发 GitHub Actions 独立插件签名打包与多平台 Rust Sidecar (.exe / macOS / Linux) Release 发布
git tag -a plugin/data_migrator/v1.2.0 -m "Release plugin data_migrator v1.2.0"
git push origin plugin/data_migrator/v1.2.0
```
