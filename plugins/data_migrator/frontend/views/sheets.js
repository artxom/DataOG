/**
 * Apple Sheets 按需模态弹窗集 (views/sheets.js)
 * 严格使用 /js/core/dom.js (el / clearEl) 与 /js/ui/modal.js (Modal)，零 innerHTML。
 */

import { clearEl, copyText, el, pickLocalFile } from "/js/core/dom.js";
import { Modal } from "/js/ui/modal.js";
import { Toast } from "/js/ui/toast.js";
import { migratorApi } from "../api.js";

const TIER_OPTIONS = [
  { id: "UNCLASSIFIED", label: "未定级" },
  { id: "PROD", label: "生产 (PROD)" },
  { id: "UAT", label: "准生产 (UAT)" },
  { id: "DEV", label: "开发 (DEV)" },
];

export function tierTagClass(tier) {
  const t = String(tier || "UNCLASSIFIED").toUpperCase();
  if (t === "PROD") return "dm-tag dm-tag-prod";
  if (t === "UAT") return "dm-tag dm-tag-uat";
  if (t === "DEV") return "dm-tag dm-tag-dev";
  return "dm-tag dm-tag-muted";
}

export function openGuardSheet({ connections, focusConnId = "", onUpdated }) {
  let list = (connections || []).map((c) => ({ ...c }));
  const container = el("div", { className: "dm-card dm-list" });

  const render = () => {
    clearEl(container);
    if (!list.length) {
      container.appendChild(
        el("div", { className: "dm-row dm-muted", text: "暂无数据源连接，请先在系统配置中添加数据源。" })
      );
      return;
    }
    for (const c of list) {
      const isFocused = focusConnId && c.connection_id === focusConnId;
      const tierSelect = el(
        "select",
        {
          className: "mac-input",
          style: { width: "126px", padding: "4px 8px", fontSize: "12px" },
          onChange: async (e) => {
            const sel = e.currentTarget;
            const nextTier = sel.value;
            const nextLocked = nextTier === "PROD" || nextTier === "UNCLASSIFIED" ? true : c.write_locked;
            sel.disabled = true;
            try {
              const res = await migratorApi.updateGuard(c.connection_id, {
                env_tier: nextTier,
                write_locked: nextLocked,
                unlock_minutes: 30,
              });
              list = res.items || list;
              onUpdated?.(list);
              render();
              Toast.success(`已更新 [${c.name}] 环境等级为 ${nextTier}`);
            } catch (err) {
              Toast.error(err.message || "更新环境分级失败");
              sel.value = c.env_tier || "UNCLASSIFIED";
              sel.disabled = false;
            }
          },
        },
        TIER_OPTIONS.map((opt) =>
          el("option", { value: opt.id, selected: (c.env_tier || "UNCLASSIFIED") === opt.id, text: opt.label })
        )
      );

      const lockBtn = el("button", {
        type: "button",
        className: c.write_locked ? "mac-btn btn-danger" : "mac-btn",
        style: { padding: "4px 10px", fontSize: "12px" },
        text: c.write_locked ? "🔒 已锁定（点击解锁）" : "🔓 允许写入（点击锁定）",
        onClick: async (e) => {
          const btn = e.currentTarget;
          if (btn.disabled) return;
          const origText = btn.textContent;
          const nextLocked = !c.write_locked;
          const nextTier = !nextLocked && c.env_tier === "UNCLASSIFIED" ? "DEV" : c.env_tier || "DEV";
          btn.disabled = true;
          btn.textContent = "更新中...";
          try {
            const res = await migratorApi.updateGuard(c.connection_id, {
              env_tier: nextTier,
              write_locked: nextLocked,
              unlock_minutes: nextTier === "PROD" ? 30 : 0,
            });
            list = res.items || list;
            onUpdated?.(list);
            render();
            Toast.success(
              nextLocked
                ? `已锁定 [${c.name}] 写入权限`
                : nextTier === "PROD"
                ? `已临时解锁生产库 [${c.name}]（30 分钟后自动回锁）`
                : `已解锁 [${c.name}] 写入权限`
            );
          } catch (err) {
            Toast.error(err.message || "切换写锁失败");
            btn.disabled = false;
            btn.textContent = origText;
          }
        },
      });

      const subParts = [c.db_type, c.host ? `${c.host}:${c.port}/${c.dbname}` : c.dbname || "本地"].filter(Boolean);
      if (!c.write_locked && c.unlock_until_at) {
        subParts.push(`自动回锁：${c.unlock_until_at}`);
      }

      container.appendChild(
        el(
          "div",
          {
            className: "dm-row",
            style: isFocused
              ? { background: "color-mix(in srgb, var(--status-danger) 7%, transparent)" }
              : undefined,
          },
          el(
            "div",
            { style: { minWidth: "0", flex: "1" } },
            el(
              "div",
              { className: "dm-flex-row" },
              el("span", { className: "dm-title-sm", text: c.name || c.connection_id }),
              el("span", { className: tierTagClass(c.env_tier), text: c.env_tier || "UNCLASSIFIED" })
            ),
            el("div", { className: "dm-muted mono", style: { marginTop: "3px" }, text: subParts.join(" · ") })
          ),
          el("div", { className: "dm-flex-row" }, tierSelect, lockBtn)
        )
      );
    }
  };

  render();
  Modal.open({
    title: "环境分级与生产写锁",
    width: "min(660px, 92vw)",
    body: el(
      "div",
      { style: { display: "flex", flexDirection: "column", gap: "12px" } },
      el("div", {
        className: "dm-muted",
        text: "处于锁定状态的连接仅允许作为源库只读拉取，底层拒绝一切目标写入、清表与删表动作并记入审计账本。",
      }),
      container
    ),
    footer: [
      el("button", {
        type: "button",
        className: "mac-btn mac-btn-primary",
        text: "完成",
        onClick: () => Modal.close("done"),
      }),
    ],
  });
}

export function openSidecarSheet({ sidecar, connections = [], onUpdated }) {
  let cur = { ...(sidecar || {}) };
  let enabled = cur.enabled !== false;
  let buildPollTimer = null;
  let busyAction = false;
  let closed = false;

  const stopBuildPoll = (markClosed = false) => {
    if (markClosed) closed = true;
    if (buildPollTimer) {
      clearTimeout(buildPollTimer);
      buildPollTimer = null;
    }
  };

  const pathInput = el("input", {
    type: "text",
    className: "mac-input mono",
    placeholder: "留空自动探测（支持内置托管、插件集成与 PATH）",
    value: cur.configured_path || "",
    style: { width: "100%" },
  });
  const archiveInput = el("input", {
    type: "text",
    className: "mac-input mono",
    placeholder: "可选：默认本地归档输出目录",
    value: cur.default_archive_dir || "",
    style: { width: "100%" },
  });
  const sw = el("button", {
    type: "button",
    className: `dm-switch ${enabled ? "is-on" : ""}`,
    onClick: () => {
      enabled = !enabled;
      sw.classList.toggle("is-on", enabled);
    },
  });

  const statusBadge = el("span", { className: "dm-tag" });
  const versionLine = el("div", { className: "dm-title-sm mono" });
  const detailLine = el("div", { className: "dm-muted" });
  const benchLine = el("div", { className: "dm-muted mono tnum", style: { display: "none" } });

  const uploadBtn = el("button", { type: "button", className: "mac-btn", text: "导入引擎二进制" });
  const buildBtn = el("button", { type: "button", className: "mac-btn", text: "本地编译引擎" });
  const selftestBtn = el("button", { type: "button", className: "mac-btn", text: "性能自检" });
  const probeConnList = (connections || []).filter(
    (c) => String(c.driver_track || "NATIVE").toUpperCase() !== "JDBC"
  );
  const probeSelect = el(
    "select",
    {
      className: "mac-input",
      style: { flex: "1", minWidth: "180px", padding: "4px 8px", fontSize: "12px" },
    },
    probeConnList.length
      ? probeConnList.map((c) =>
          el("option", {
            value: c.connection_id,
            text: `${c.name || c.connection_id} (${c.db_type || ""})`,
          })
        )
      : [el("option", { value: "", text: "暂无可探测的原生数据源" })]
  );
  const probeBtn = el("button", {
    type: "button",
    className: "mac-btn",
    style: { padding: "4px 12px", fontSize: "12px" },
    text: "握手诊断",
  });
  const probeResultLine = el("div", {
    className: "dm-muted mono tnum",
    style: { display: "none", fontSize: "12px", wordBreak: "break-all" },
  });
  const saveSidecarBtn = el("button", {
    type: "button",
    className: "mac-btn mac-btn-primary",
    text: "保存并重新探测",
    onClick: async (e) => {
      const btn = e.currentTarget;
      if (btn.disabled || busyAction) return;
      btn.disabled = true;
      btn.textContent = "保存探测中...";
      try {
        const res = await migratorApi.updateSidecar({
          sidecar_path: pathInput.value.trim(),
          enabled,
          default_archive_dir: archiveInput.value.trim(),
        });
        stopBuildPoll(true);
        onUpdated?.(res.sidecar);
        Toast.success(res.sidecar?.available ? "Rust Sidecar 已就绪" : "引擎配置已保存");
        Modal.close("saved");
      } catch (err) {
        Toast.error(err.message || "保存失败");
      } finally {
        btn.disabled = false;
        btn.textContent = "保存并重新探测";
      }
    },
  });

  const syncStatusUi = () => {
    const ready = Boolean(cur.available);
    const found = Boolean(cur.binary_found);
    statusBadge.className = ready ? "dm-tag dm-tag-ok" : found ? "dm-tag dm-tag-uat" : "dm-tag dm-tag-info";
    statusBadge.textContent = ready ? "Rust 极速就绪" : found ? "已暂停（走内置）" : "内置高速通道";
    versionLine.textContent = cur.version
      ? `${cur.version}`
      : `本机 ${cur.local_cpu_count || 4} 核 · 内置 COPY 流通道已就绪`;
    const metaParts = [cur.display_path, cur.sha256 ? `SHA-256 ${cur.sha256.slice(0, 12)}…` : ""].filter(Boolean);
    detailLine.textContent = metaParts.length ? `${metaParts.join(" · ")} — ${cur.note || ""}` : cur.note || "";
    buildBtn.style.display = cur.can_local_build ? "" : "none";
    selftestBtn.disabled = busyAction || !ready;
    probeBtn.disabled = busyAction || !ready || !probeConnList.length;
    probeSelect.disabled = busyAction || !ready || !probeConnList.length;
    uploadBtn.disabled = busyAction;
    saveSidecarBtn.disabled = busyAction;
    buildBtn.disabled = busyAction || cur.build_state?.status === "building";
    if (cur.build_state?.status === "building") {
      buildBtn.textContent = "编译中...";
    } else {
      buildBtn.textContent = found ? "重新编译引擎" : "一键编译引擎";
    }
  };

  uploadBtn.addEventListener("click", async () => {
    if (busyAction) return;
    const file = await pickLocalFile("");
    if (!file) return;
    busyAction = true;
    uploadBtn.textContent = "上传校验中 0%";
    syncStatusUi();
    try {
      const res = await migratorApi.uploadSidecar(file, (ratio) => {
        uploadBtn.textContent = `上传校验中 ${Math.round(ratio * 100)}%`;
      });
      cur = res.sidecar || cur;
      enabled = cur.enabled !== false;
      sw.classList.toggle("is-on", enabled);
      pathInput.value = cur.configured_path || "";
      onUpdated?.(cur);
      Toast.success("Rust Sidecar 已验证并托管安装就绪");
    } catch (err) {
      Toast.error(err.message || "上传 Rust Sidecar 失败");
    } finally {
      busyAction = false;
      uploadBtn.textContent = "导入引擎二进制";
      syncStatusUi();
    }
  });

  const pollBuild = async () => {
    if (closed) return;
    try {
      const res = await migratorApi.getSidecarBuildStatus();
      if (closed) return;
      cur = res.sidecar || cur;
      cur.build_state = res.build_state || cur.build_state;
      syncStatusUi();
      if (res.build_state?.status === "building") {
        detailLine.textContent = res.build_state.message || "正在后台编译 Rust Sidecar...";
        if (!closed) {
          buildPollTimer = setTimeout(pollBuild, 1200);
        }
        return;
      }
      stopBuildPoll();
      onUpdated?.(cur);
      if (res.build_state?.status === "done") {
        Toast.success(res.build_state.message || "Rust Sidecar 编译就绪");
      } else if (res.build_state?.status === "failed") {
        Toast.error(res.build_state.message || "编译失败");
      }
    } catch (_err) {
      stopBuildPoll();
    }
  };

  buildBtn.addEventListener("click", async () => {
    if (busyAction) return;
    busyAction = true;
    syncStatusUi();
    try {
      const res = await migratorApi.buildSidecar();
      cur.build_state = res.build_state;
      Toast.info("已启动后台 Release 编译，界面可照常操作");
      pollBuild();
    } catch (err) {
      Toast.error(err.message || "启动本地编译失败");
    } finally {
      busyAction = false;
      syncStatusUi();
    }
  });

  selftestBtn.addEventListener("click", async () => {
    if (busyAction) return;
    busyAction = true;
    selftestBtn.textContent = "压测中...";
    syncStatusUi();
    try {
      const res = await migratorApi.selftestSidecar();
      const s = res.selftest || {};
      benchLine.style.display = "";
      benchLine.textContent = `自检通过 · CSV 零解析扫描 ${s.csv_scan_mb_per_sec || 0} MB/s · Zstd 压缩比 ${s.zstd_ratio || 0}x · RSS ${s.rss_mb || 0} MB · ${s.elapsed_ms || 0} ms`;
      Toast.success(`Rust 引擎自检通过 (${s.csv_scan_mb_per_sec || 0} MB/s)`);
    } catch (err) {
      Toast.error(err.message || "引擎自检失败");
    } finally {
      busyAction = false;
      selftestBtn.textContent = "性能自检";
      syncStatusUi();
    }
  });

  probeBtn.addEventListener("click", async () => {
    const cid = String(probeSelect.value || "").trim();
    if (busyAction || !cid) return;
    busyAction = true;
    probeBtn.textContent = "探测中...";
    syncStatusUi();
    try {
      const res = await migratorApi.probeSidecarConnection(cid);
      const p = res.probe || {};
      probeResultLine.style.display = "";
      if (p.ok) {
        probeResultLine.style.color = "var(--status-success)";
        const meta = [p.dialect, p.transport, p.auth_mechanism, p.protocol_version, `${p.elapsed_ms || 0} ms`]
          .filter(Boolean)
          .join(" · ");
        probeResultLine.textContent = `✓ Rust 握手通过 · ${meta}${p.server_version ? ` · ${p.server_version}` : ""}`;
        Toast.success("Rust 原生连接握手通过");
      } else {
        probeResultLine.style.color = "var(--status-danger)";
        probeResultLine.textContent = `✕ Rust 握手失败 (${p.elapsed_ms || 0} ms)：${p.error || "未知原因"}`;
        Toast.error(p.error || "Rust 握手失败");
      }
    } catch (err) {
      probeResultLine.style.display = "";
      probeResultLine.style.color = "var(--status-danger)";
      probeResultLine.textContent = `✕ 诊断异常：${err.message || "未知错误"}`;
      Toast.error(err.message || "握手诊断失败");
    } finally {
      busyAction = false;
      probeBtn.textContent = "握手诊断";
      syncStatusUi();
    }
  });

  syncStatusUi();
  if (cur.build_state?.status === "building") {
    pollBuild();
  }

  const body = el(
    "div",
    { style: { display: "flex", flexDirection: "column", gap: "14px" } },
    el(
      "div",
      { className: "dm-card dm-card-pad", style: { display: "flex", flexDirection: "column", gap: "8px" } },
      el("div", { className: "dm-flex-between" }, versionLine, statusBadge),
      detailLine,
      benchLine,
      el("div", { className: "dm-flex-row", style: { paddingTop: "4px" } }, uploadBtn, buildBtn, selftestBtn)
    ),
    el(
      "div",
      { className: "dm-card dm-list" },
      el(
        "div",
        { className: "dm-row" },
        el(
          "div",
          {},
          el("div", { className: "dm-title-sm", text: "优先路由至 Rust Sidecar 极速引擎" }),
          el("div", {
            className: "dm-muted",
            text: "DWS/PGSQL/Inceptor/MySQL/Doris/SQLite 与 .dogarc 走 Rust；DM8/Oracle/DB2 走 JDBC 内置通道",
          })
        ),
        sw
      ),
      el(
        "div",
        { className: "dm-row", style: { flexDirection: "column", alignItems: "stretch", gap: "8px" } },
        el("div", { className: "dm-title-sm", text: "数据源原生握手诊断（DWS / PGSQL / Inceptor）" }),
        el("div", { className: "dm-flex-row" }, probeSelect, probeBtn),
        probeResultLine
      ),
      el(
        "div",
        { className: "dm-row", style: { flexDirection: "column", alignItems: "stretch" } },
        el("div", { className: "dm-title-sm", text: "自定义 Sidecar 路径（可选，留空自动发现）" }),
        pathInput
      ),
      el(
        "div",
        { className: "dm-row", style: { flexDirection: "column", alignItems: "stretch" } },
        el("div", { className: "dm-title-sm", text: "默认归档输出目录 (.dogarc)" }),
        archiveInput
      )
    )
  );

  Modal.open({
    title: "执行引擎与 Rust Sidecar",
    width: "min(620px, 92vw)",
    body,
    onClose: () => stopBuildPoll(true),
    footer: [
      el("button", {
        type: "button",
        className: "mac-btn",
        text: "关闭",
        onClick: () => {
          stopBuildPoll(true);
          Modal.close("cancel");
        },
      }),
      saveSidecarBtn,
    ],
  });
}

const SHARD_STRATEGY_OPTIONS = [
  { id: "auto", label: "自动择优" },
  { id: "partition", label: "原生分区" },
  { id: "dws_dn", label: "DWS 物理 DN (xc_node_id)", dialects: ["DWS"] },
  { id: "inceptor_bucket", label: "Inceptor 分桶 (TABLESAMPLE)", dialects: ["INCEPTOR"] },
  { id: "range_numeric", label: "数值列区间" },
  { id: "range_time", label: "日期时间区间" },
  { id: "ctid", label: "PG 物理页 (ctid)", dialects: ["PGSQL", "KINGBASE"] },
  { id: "hash_mod", label: "哈希取模并行" },
  { id: "custom", label: "自定义切片条件" },
  { id: "single_stream", label: "单流顺序读" },
];

export function openMappingSheet({ tablePlan, maskRules, onSave }) {
  const mappings = (tablePlan.column_mappings || []).map((c) => ({ ...c }));
  const derived = (tablePlan.derived_columns || []).map((d) => ({ ...d }));
  const srcDbType = String(tablePlan.src_db_type || "").toUpperCase();
  const curStrategy = String(tablePlan.shard_strategy || "auto").toLowerCase();
  const curShardCol = String(tablePlan.shard_column || "");
  const curShardCount = Number(tablePlan.shard_count || 0);
  const curCustomPreds = Array.isArray(tablePlan.custom_predicates) ? tablePlan.custom_predicates : [];

  const tgtTableInput = el("input", {
    type: "text",
    className: "mac-input mono",
    value: tablePlan.tgt_table || tablePlan.src_table || "",
    style: { width: "200px" },
  });
  const whereInput = el("input", {
    type: "text",
    className: "mac-input mono",
    placeholder: "可选过滤条件，如 biz_date = '${biz_date}'",
    value: tablePlan.where_sql || "",
    style: { flex: "1", minWidth: "200px" },
  });

  const strategyChoices = SHARD_STRATEGY_OPTIONS.filter(
    (opt) => !opt.dialects || !srcDbType || opt.dialects.includes(srcDbType) || curStrategy === opt.id
  );
  const shardStrategySel = el(
    "select",
    {
      className: "mac-input",
      style: { minWidth: "168px", padding: "4px 8px", fontSize: "12px" },
    },
    strategyChoices.map((opt) =>
      el("option", { value: opt.id, selected: curStrategy === opt.id, text: opt.label })
    )
  );

  const colNames = mappings.map((m) => String(m.source_column || "")).filter(Boolean);
  const shardColSel = el(
    "select",
    {
      className: "mac-input mono",
      style: { minWidth: "136px", padding: "4px 8px", fontSize: "12px" },
    },
    [
      el("option", { value: "", selected: !curShardCol, text: "自动探测" }),
      ...colNames.map((cn) => el("option", { value: cn, selected: curShardCol === cn, text: cn })),
    ]
  );

  const shardCountInput = el("input", {
    type: "number",
    className: "mac-input mono tnum",
    min: "0",
    max: "64",
    placeholder: "自动",
    value: curShardCount > 0 ? String(curShardCount) : "",
    style: { width: "74px", padding: "4px 8px", fontSize: "12px", textAlign: "center" },
  });

  const customPredInput = el("textarea", {
    className: "mac-input mono",
    rows: "3",
    placeholder: "每行一条互斥 WHERE 条件，例如：\nregion_id = 1\nregion_id = 2",
    value: curCustomPreds.join("\n"),
    style: {
      width: "100%",
      height: "auto",
      minHeight: "76px",
      lineHeight: "1.45",
      fontSize: "12px",
      resize: "vertical",
      padding: "6px 8px",
    },
  });

  const shardColWrap = el(
    "div",
    { className: "dm-flex-row" },
    el("span", { className: "dm-muted", text: "切片列" }),
    shardColSel
  );
  const shardCountWrap = el(
    "div",
    { className: "dm-flex-row" },
    el("span", { className: "dm-muted", text: "分片数" }),
    shardCountInput
  );
  const customPredRow = el(
    "div",
    { className: "dm-row", style: { flexDirection: "column", alignItems: "stretch", gap: "6px", padding: "10px 14px" } },
    el("span", { className: "dm-muted", text: "自定义互斥条件（每行 1 个分片）" }),
    customPredInput
  );

  const syncShardInputs = () => {
    const st = shardStrategySel.value || "auto";
    const needCol = ["auto", "range_numeric", "range_time", "hash_mod"].includes(st);
    const needCount = st !== "single_stream" && st !== "custom";
    shardColWrap.style.display = needCol ? "" : "none";
    shardCountWrap.style.display = needCount ? "" : "none";
    customPredRow.style.display = st === "custom" ? "" : "none";
  };
  shardStrategySel.addEventListener("change", syncShardInputs);
  syncShardInputs();

  const shardCard = el(
    "div",
    { className: "dm-card dm-list" },
    el(
      "div",
      { className: "dm-row", style: { padding: "10px 14px" } },
      el(
        "div",
        { className: "dm-flex-row" },
        el("span", { className: "dm-title-sm", text: "并行切片" }),
        el("span", {
          className: (tablePlan.shards?.length || 0) > 1 ? "dm-tag dm-tag-info" : "dm-tag dm-tag-muted",
          text: tablePlan.shard_strategy_label || "单流",
        })
      ),
      el("div", { className: "dm-flex-row" }, shardStrategySel, shardColWrap, shardCountWrap)
    ),
    customPredRow
  );

  const listEl = el("div", { className: "dm-card dm-list" });
  const derivedListEl = el("div", { className: "dm-chips" });

  const renderCols = () => {
    clearEl(listEl);
    for (const col of mappings) {
      const cb = el("input", {
        type: "checkbox",
        checked: col.keep !== false,
        onChange: (e) => {
          col.keep = e.target.checked;
        },
      });
      const tgtNameInp = el("input", {
        type: "text",
        className: "mac-input mono",
        value: col.target_column || col.source_column,
        style: { width: "130px", padding: "3px 7px", fontSize: "12px" },
        onInput: (e) => {
          col.target_column = e.target.value;
        },
      });
      const tgtTypeInp = el("input", {
        type: "text",
        className: "mac-input mono",
        value: col.target_type || col.source_type,
        style: { width: "128px", padding: "3px 7px", fontSize: "12px" },
        onInput: (e) => {
          col.target_type = e.target.value;
        },
      });
      const maskSel = el(
        "select",
        {
          className: "mac-input",
          style: { width: "148px", padding: "3px 7px", fontSize: "12px" },
          onChange: (e) => {
            col.mask_rule = e.target.value;
          },
        },
        (maskRules || []).map((r) =>
          el("option", { value: r.id, selected: (col.mask_rule || "none") === r.id, text: r.label })
        )
      );

      let diagTag = el("span", { className: "dm-tag dm-tag-ok", text: "无损" });
      if (col.is_financial_decimal) {
        diagTag = el("span", { className: "dm-tag dm-tag-info", title: col.diag_note || "", text: "高精度锁" });
      } else if (col.diag_level === "manual_confirm") {
        diagTag = el("span", { className: "dm-tag dm-tag-prod", title: col.diag_note || "", text: "需确认" });
      } else if (col.diag_level === "semantic_warn" || col.diag_level === "precision_adjust") {
        diagTag = el("span", { className: "dm-tag dm-tag-uat", title: col.diag_note || "", text: "提醒" });
      }

      listEl.appendChild(
        el(
          "div",
          { className: "dm-row", style: { padding: "9px 12px" } },
          el(
            "div",
            { className: "dm-flex-row", style: { minWidth: "170px", flex: "1" } },
            cb,
            el(
              "div",
              {},
              el("div", { className: "mono dm-title-sm", text: col.source_column }),
              el("div", { className: "mono dm-muted", text: col.source_type })
            )
          ),
          el("div", { className: "dm-flex-row" }, diagTag, tgtNameInp, tgtTypeInp, maskSel)
        )
      );
    }
  };

  const renderDerived = () => {
    clearEl(derivedListEl);
    for (let i = 0; i < derived.length; i += 1) {
      const d = derived[i];
      derivedListEl.appendChild(
        el(
          "span",
          { className: "dm-chip mono" },
          el("span", { text: `${d.expr} AS ${d.target_column}` }),
          el("button", {
            type: "button",
            className: "dm-chip-x",
            text: "×",
            onClick: () => {
              derived.splice(i, 1);
              renderDerived();
            },
          })
        )
      );
    }
  };

  renderCols();
  renderDerived();

  const body = el(
    "div",
    { style: { display: "flex", flexDirection: "column", gap: "12px" } },
    el(
      "div",
      { className: "dm-flex-row" },
      el("span", { className: "dm-muted", text: "目标表名" }),
      tgtTableInput,
      el("span", { className: "dm-muted", text: "过滤条件" }),
      whereInput
    ),
    shardCard,
    listEl,
    el(
      "div",
      { className: "dm-flex-between" },
      derivedListEl,
      el("button", {
        type: "button",
        className: "mac-btn",
        text: "+ 派生批次列 (${biz_date})",
        onClick: () => {
          if (!derived.some((d) => d.target_column === "etl_batch_dt")) {
            derived.push({ expr: "'${biz_date}'", target_column: "etl_batch_dt", target_type: "CHAR(8)", keep: true });
            renderDerived();
          }
        },
      })
    )
  );

  Modal.open({
    title: `映射、切片与脱敏 · ${tablePlan.src_table}`,
    width: "min(760px, 94vw)",
    body,
    footer: [
      el("button", { type: "button", className: "mac-btn", text: "取消", onClick: () => Modal.close("cancel") }),
      el("button", {
        type: "button",
        className: "mac-btn mac-btn-primary",
        text: "应用修改",
        onClick: () => {
          const strategy = shardStrategySel.value || "auto";
          const parsedPredicates = customPredInput.value
            .split("\n")
            .map((s) => s.trim())
            .filter(Boolean);
          if (strategy === "custom" && !parsedPredicates.length) {
            Toast.error("自定义切片至少需填写 1 行 WHERE 条件");
            return;
          }
          const rawCount = Number(shardCountInput.value);
          onSave?.({
            tgt_table: tgtTableInput.value.trim() || tablePlan.src_table,
            where_sql: whereInput.value.trim(),
            shard_strategy: strategy,
            shard_column: shardColSel.value || "",
            shard_count: Number.isFinite(rawCount) && rawCount > 0 ? Math.min(64, Math.floor(rawCount)) : 0,
            custom_predicates: strategy === "custom" ? parsedPredicates : [],
            column_mappings: mappings,
            derived_columns: derived,
          });
          Modal.close("saved");
        },
      }),
    ],
  });
}

export function openAdvancedSheet({ advanced, onSave }) {
  const cur = {
    reader_concurrency: advanced?.reader_concurrency ?? 4,
    writer_concurrency: advanced?.writer_concurrency ?? 8,
    table_concurrency: advanced?.table_concurrency ?? 2,
    batch_size: advanced?.batch_size ?? 20000,
    chunk_bytes_mb: advanced?.chunk_bytes_mb ?? 8,
    commit_bytes_mb: advanced?.commit_bytes_mb ?? 64,
    memory_budget_mb: advanced?.memory_budget_mb ?? 1024,
    drop_indexes: advanced?.drop_indexes !== false,
    null_fallback_shard: advanced?.null_fallback_shard !== false,
    lag_limit_ms: advanced?.lag_limit_ms ?? 5000,
  };

  const makeNumRow = (label, key, min, max, step = 1, unit = "") => {
    const valLbl = el("span", { className: "tnum dm-title-sm", text: `${cur[key]}${unit}` });
    const inp = el("input", {
      type: "range",
      min: String(min),
      max: String(max),
      step: String(step),
      value: String(cur[key]),
      onInput: (e) => {
        cur[key] = Number(e.target.value);
        valLbl.textContent = `${cur[key]}${unit}`;
      },
    });
    return el("div", { className: "dm-row" }, el("span", { className: "dm-title-sm", text: label }), el("div", { className: "dm-flex-row" }, inp, valLbl));
  };

  const makeToggleRow = (label, key) => {
    const sw = el("button", {
      type: "button",
      className: `dm-switch ${cur[key] ? "is-on" : ""}`,
      onClick: () => {
        cur[key] = !cur[key];
        sw.classList.toggle("is-on", cur[key]);
      },
    });
    return el("div", { className: "dm-row" }, el("span", { className: "dm-title-sm", text: label }), sw);
  };

  const card = el(
    "div",
    { className: "dm-card dm-list" },
    makeNumRow("源端读取并发 (R)", "reader_concurrency", 1, 16, 1, " 路"),
    makeNumRow("目标写入并发 (W)", "writer_concurrency", 1, 24, 1, " 路"),
    makeNumRow("多表并行度", "table_concurrency", 1, 8, 1, " 表"),
    makeNumRow("单块传输大小", "chunk_bytes_mb", 1, 32, 1, " MB"),
    makeNumRow("持久化提交窗口 (DWS/PG)", "commit_bytes_mb", 8, 256, 8, " MB"),
    makeNumRow("本机内存配额上限", "memory_budget_mb", 128, 6144, 128, " MB"),
    makeNumRow("非 COPY 模式批大小", "batch_size", 1000, 50000, 1000, " 行"),
    makeToggleRow("导入前合并备份并临时卸载二级索引", "drop_indexes"),
    makeToggleRow("默认开启空值兜底分片 (IS NULL 防漏数)", "null_fallback_shard")
  );

  Modal.open({
    title: "高级调优与护栏参数",
    width: "min(540px, 92vw)",
    body: card,
    footer: [
      el("button", { type: "button", className: "mac-btn", text: "取消", onClick: () => Modal.close("cancel") }),
      el("button", {
        type: "button",
        className: "mac-btn mac-btn-primary",
        text: "应用参数",
        onClick: () => {
          onSave?.(cur);
          Modal.close("saved");
        },
      }),
    ],
  });
}

export function openSqlProofSheet({ title, sqls }) {
  const txt = (sqls && sqls.length ? sqls : ["-- 暂无记录 SQL"]).join("\n\n");
  Modal.open({
    title: `SQL 与执行存证 · ${title}`,
    width: "min(680px, 92vw)",
    body: el("pre", { className: "dm-code-block", text: txt }),
    footer: [
      el("button", {
        type: "button",
        className: "mac-btn",
        text: "复制 SQL",
        onClick: () => {
          copyText(txt);
          Toast.success("已复制 SQL 存证");
        },
      }),
      el("button", {
        type: "button",
        className: "mac-btn mac-btn-primary",
        text: "关闭",
        onClick: () => Modal.close("done"),
      }),
    ],
  });
}

export function openCliExportSheet({ bundle }) {
  const manifestText = JSON.stringify(bundle.manifest || {}, null, 2);
  const body = el(
    "div",
    { style: { display: "flex", flexDirection: "column", gap: "12px" } },
    el("div", {
      className: "dm-muted",
      text: "该清单已物理剔除全部数据库密码，运行期由环境变量注入凭据，可直接部署至 Windows 任务计划 / Linux Cron / 海豚调度。",
    }),
    el("div", { className: "dm-title-sm", text: "macOS / Linux 命令" }),
    el("pre", { className: "dm-code-block", text: bundle.unix_command || "" }),
    el("div", { className: "dm-title-sm", text: "Windows PowerShell 命令" }),
    el("pre", { className: "dm-code-block", text: bundle.windows_command || "" }),
    el("div", { className: "dm-title-sm", text: `零密码任务清单 (${bundle.filename || "plan.json"})` }),
    el("pre", { className: "dm-code-block", style: { maxHeight: "200px" }, text: manifestText })
  );

  Modal.open({
    title: `导出 Sidecar 无界面 CLI · ${bundle.manifest?.name || ""}`,
    width: "min(680px, 92vw)",
    body,
    footer: [
      el("button", {
        type: "button",
        className: "mac-btn",
        text: "复制清单 JSON",
        onClick: () => {
          copyText(manifestText);
          Toast.success("已复制无密码清单 JSON");
        },
      }),
      el("button", {
        type: "button",
        className: "mac-btn mac-btn-primary",
        text: "完成",
        onClick: () => Modal.close("done"),
      }),
    ],
  });
}
