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

function fmtBytesCompact(nbytes) {
  const b = Number(nbytes || 0);
  if (!Number.isFinite(b) || b <= 0) return "0 B";
  if (b >= 1024 * 1024) return `${(b / (1024 * 1024)).toFixed(2)} MB`;
  if (b >= 1024) return `${(b / 1024).toFixed(1)} KB`;
  return `${Math.round(b)} B`;
}

export function openDiagnosticSettingsSheet({ diagnostic, onUpdated }) {
  const cur = {
    enabled: Boolean(diagnostic?.enabled),
    slow_threshold_ms: Number(diagnostic?.slow_threshold_ms || 1000),
    sample_interval_ms: Number(diagnostic?.sample_interval_ms || 1000),
    capture_sql_preview: diagnostic?.capture_sql_preview !== false,
    trace_count: Number(diagnostic?.trace_count || 0),
    total_compressed_bytes: Number(diagnostic?.total_compressed_bytes || 0),
  };

  let busy = false;

  const enableSw = el("button", {
    type: "button",
    className: `dm-switch ${cur.enabled ? "is-on" : ""}`,
    "aria-label": "开启底层诊断模式",
    onClick: () => {
      cur.enabled = !cur.enabled;
      enableSw.classList.toggle("is-on", cur.enabled);
    },
  });

  const slowSeg = el("div", { className: "dm-seg" });
  const renderSlowSeg = () => {
    clearEl(
      slowSeg,
      ...[
        [200, "200ms"],
        [500, "500ms"],
        [1000, "1s"],
        [3000, "3s"],
        [5000, "5s"],
      ].map(([ms, lbl]) =>
        el("button", {
          type: "button",
          className: `dm-seg-btn tnum ${cur.slow_threshold_ms === ms ? "is-active" : ""}`.trim(),
          text: lbl,
          onClick: () => {
            cur.slow_threshold_ms = ms;
            renderSlowSeg();
          },
        })
      )
    );
  };
  renderSlowSeg();

  const sampleSeg = el("div", { className: "dm-seg" });
  const renderSampleSeg = () => {
    clearEl(
      sampleSeg,
      ...[
        [500, "500ms"],
        [1000, "1s"],
        [2000, "2s"],
      ].map(([ms, lbl]) =>
        el("button", {
          type: "button",
          className: `dm-seg-btn tnum ${cur.sample_interval_ms === ms ? "is-active" : ""}`.trim(),
          text: lbl,
          onClick: () => {
            cur.sample_interval_ms = ms;
            renderSampleSeg();
          },
        })
      )
    );
  };
  renderSampleSeg();

  const sqlSw = el("button", {
    type: "button",
    className: `dm-switch ${cur.capture_sql_preview ? "is-on" : ""}`,
    "aria-label": "记录脱敏 SQL 预览",
    onClick: () => {
      cur.capture_sql_preview = !cur.capture_sql_preview;
      sqlSw.classList.toggle("is-on", cur.capture_sql_preview);
    },
  });

  const storageLabel = el("span", {
    className: "dm-muted tnum",
    text: `${cur.trace_count} 份轨迹 · ${fmtBytesCompact(cur.total_compressed_bytes)}`,
  });

  const purgeBtn = el("button", {
    type: "button",
    className: "mac-btn",
    disabled: cur.trace_count <= 0,
    style: { padding: "3px 10px", fontSize: "12px" },
    text: "清空缓存",
    onClick: async () => {
      if (busy || cur.trace_count <= 0) return;
      busy = true;
      purgeBtn.disabled = true;
      purgeBtn.textContent = "清理中...";
      try {
        const res = await migratorApi.purgeDiagnosticTraces(0);
        cur.trace_count = Number(res.trace_count || 0);
        cur.total_compressed_bytes = Number(res.total_compressed_bytes || 0);
        storageLabel.textContent = `${cur.trace_count} 份轨迹 · ${fmtBytesCompact(cur.total_compressed_bytes)}`;
        onUpdated?.({ ...cur });
        Toast.success(`已清理 ${res.deleted || 0} 份本地诊断轨迹`);
      } catch (err) {
        Toast.error(err.message || "清理诊断轨迹失败");
      } finally {
        busy = false;
        purgeBtn.textContent = "清空缓存";
        purgeBtn.disabled = cur.trace_count <= 0;
      }
    },
  });

  // 刷新最新统计（含真实压缩占用）
  migratorApi
    .getDiagnosticSettings()
    .then((res) => {
      if (!res?.diagnostic) return;
      const d = res.diagnostic;
      cur.trace_count = Number(d.trace_count || 0);
      cur.total_compressed_bytes = Number(d.total_compressed_bytes || 0);
      storageLabel.textContent = `${cur.trace_count} 份轨迹 · ${fmtBytesCompact(cur.total_compressed_bytes)}`;
      purgeBtn.disabled = cur.trace_count <= 0;
    })
    .catch(() => {});

  const card = el(
    "div",
    { className: "dm-card dm-list" },
    el(
      "div",
      { className: "dm-row" },
      el(
        "div",
        {},
        el("div", { className: "dm-title-sm", text: "开启底层诊断模式" }),
        el("div", {
          className: "dm-muted",
          text: "采集 Rust / Python 建连、分片、写入、锁等待、重试与慢动作明细；关闭时零开销",
        })
      ),
      enableSw
    ),
    el(
      "div",
      { className: "dm-row" },
      el(
        "div",
        {},
        el("div", { className: "dm-title-sm", text: "慢动作阈值" }),
        el("div", { className: "dm-muted", text: "单次底层动作超过该耗时将标黄并强制保留" })
      ),
      slowSeg
    ),
    el(
      "div",
      { className: "dm-row" },
      el(
        "div",
        {},
        el("div", { className: "dm-title-sm", text: "遥测采样间隔" }),
        el("div", { className: "dm-muted", text: "记录吞吐、并发、队列与内存/硬盘中转曲线" })
      ),
      sampleSeg
    ),
    el(
      "div",
      { className: "dm-row" },
      el(
        "div",
        {},
        el("div", { className: "dm-title-sm", text: "采集脱敏 SQL 预览" }),
        el("div", { className: "dm-muted", text: "自动剔除连接密码与本机私有路径，仅保留脱敏片段" })
      ),
      sqlSw
    ),
    el(
      "div",
      { className: "dm-row" },
      el(
        "div",
        {},
        el("div", { className: "dm-title-sm", text: "本地轨迹缓存" }),
        storageLabel
      ),
      purgeBtn
    )
  );

  const saveBtn = el("button", {
    type: "button",
    className: "mac-btn mac-btn-primary",
    text: "保存配置",
    onClick: async () => {
      if (busy) return;
      busy = true;
      saveBtn.disabled = true;
      saveBtn.textContent = "保存中...";
      try {
        const res = await migratorApi.updateDiagnosticSettings({
          enabled: cur.enabled,
          slow_threshold_ms: cur.slow_threshold_ms,
          sample_interval_ms: cur.sample_interval_ms,
          capture_sql_preview: cur.capture_sql_preview,
        });
        onUpdated?.(res.diagnostic || cur);
        Toast.success(cur.enabled ? "已开启底层诊断模式（后续迁移与续跑自动采集）" : "已关闭底层诊断模式");
        Modal.close("saved");
      } catch (err) {
        Toast.error(err.message || "保存诊断模式配置失败");
      } finally {
        busy = false;
        saveBtn.disabled = false;
        saveBtn.textContent = "保存配置";
      }
    },
  });

  Modal.open({
    title: "底层诊断模式",
    width: "min(560px, 92vw)",
    body: card,
    footer: [
      el("button", { type: "button", className: "mac-btn", text: "取消", onClick: () => Modal.close("cancel") }),
      saveBtn,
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

export function openCompareImportSheet({ onImport }) {
  let loading = true;
  let catalog = { available: false, links: [], unassigned_pairs: [], total_pairs: 0 };
  let searchText = "";
  let reversed = false;
  let importing = false;
  const selectedKeys = new Set();

  const searchInp = el("input", {
    type: "text",
    className: "mac-input",
    placeholder: "搜索链路名、源表或目标表...",
    style: { flex: "1", minWidth: "200px" },
    onInput: (e) => {
      searchText = e.target.value.trim().toLowerCase();
      renderBody();
    },
  });

  const dirFwdBtn = el("button", {
    type: "button",
    className: "dm-seg-btn is-active",
    text: "正向 (源 → 目标)",
    onClick: () => {
      reversed = false;
      syncDirBtns();
      renderBody();
    },
  });
  const dirRevBtn = el("button", {
    type: "button",
    className: "dm-seg-btn",
    text: "反向 (目标 → 源)",
    onClick: () => {
      reversed = true;
      syncDirBtns();
      renderBody();
    },
  });
  const syncDirBtns = () => {
    dirFwdBtn.classList.toggle("is-active", !reversed);
    dirRevBtn.classList.toggle("is-active", reversed);
  };

  const listHost = el("div", {
    style: { display: "flex", flexDirection: "column", gap: "12px", maxHeight: "54vh", overflowY: "auto" },
  });
  const countEl = el("span", { className: "dm-muted tnum", text: "已选 0 对" });
  const importBtn = el("button", {
    type: "button",
    className: "mac-btn mac-btn-primary",
    disabled: true,
    text: "导入并体检 →",
    onClick: async () => {
      if (importing || !selectedKeys.size) return;
      importing = true;
      importBtn.disabled = true;
      importBtn.textContent = "导入映射中...";
      try {
        const res = await migratorApi.importCompareSpecs({
          table_keys: Array.from(selectedKeys),
          reversed,
        });
        Modal.close("imported");
        onImport?.(res);
      } catch (err) {
        Toast.error(err.message || "导入对比映射失败");
        importing = false;
        syncFooter();
      }
    },
  });

  const syncFooter = () => {
    countEl.textContent = `已选 ${selectedKeys.size} 对表`;
    importBtn.disabled = importing || selectedKeys.size === 0;
    importBtn.textContent = importing ? "导入映射中..." : reversed ? "反向导入并体检 →" : "导入并体检 →";
  };

  const renderGroup = (title, subTitle, pairs) => {
    const visible = pairs.filter((p) => {
      if (!searchText) return true;
      const hay = `${title} ${subTitle} ${p.source_schema}.${p.source_table} ${p.target_schema}.${p.target_table} ${p.notes || ""}`.toLowerCase();
      return hay.includes(searchText);
    });
    if (!visible.length) return null;

    const allChecked = visible.every((p) => selectedKeys.has(p.std_table_key));
    const card = el("div", { className: "dm-card dm-list" });
    card.appendChild(
      el(
        "div",
        { className: "dm-compare-group-hd" },
        el(
          "div",
          { className: "dm-flex-row" },
          el("span", { className: "dm-title-sm", text: title }),
          subTitle ? el("span", { className: "dm-muted mono", text: subTitle }) : null
        ),
        el("button", {
          type: "button",
          className: "mac-btn",
          style: { padding: "3px 10px", fontSize: "12px" },
          text: allChecked ? "取消全选" : `全选 (${visible.length})`,
          onClick: () => {
            if (allChecked) {
              for (const p of visible) selectedKeys.delete(p.std_table_key);
            } else {
              for (const p of visible) selectedKeys.add(p.std_table_key);
            }
            syncFooter();
            renderBody();
          },
        })
      )
    );

    for (const p of visible) {
      const checked = selectedKeys.has(p.std_table_key);
      const leftRef = reversed
        ? `${p.target_schema ? `${p.target_schema}.` : ""}${p.target_table}`
        : `${p.source_schema ? `${p.source_schema}.` : ""}${p.source_table}`;
      const rightRef = reversed
        ? `${p.source_schema ? `${p.source_schema}.` : ""}${p.source_table}`
        : `${p.target_schema ? `${p.target_schema}.` : ""}${p.target_table}`;

      const tags = [
        el("span", { className: "dm-tag dm-tag-ok tnum", text: `${p.paired_count || 0} 列已配` }),
      ];
      if (p.is_renamed_table) tags.push(el("span", { className: "dm-tag dm-tag-info", text: "异名表" }));
      if (p.key_count > 0) tags.push(el("span", { className: "dm-tag dm-tag-muted tnum", text: `${p.key_count} 键` }));
      if (p.has_filter) tags.push(el("span", { className: "dm-tag dm-tag-muted", text: "过滤" }));
      if (p.has_transform) tags.push(el("span", { className: "dm-tag dm-tag-uat", text: "含逻辑参考" }));
      if (p.is_multi_source) tags.push(el("span", { className: "dm-tag dm-tag-uat", text: "多源副表将跳过" }));

      const cb = el("input", {
        type: "checkbox",
        checked,
        onChange: (e) => {
          if (e.target.checked) selectedKeys.add(p.std_table_key);
          else selectedKeys.delete(p.std_table_key);
          syncFooter();
        },
      });

      const row = el(
        "label",
        { className: "dm-row", style: { cursor: "pointer", padding: "10px 14px" } },
        el(
          "div",
          { className: "dm-flex-row", style: { minWidth: "0", flex: "1" } },
          cb,
          el("span", { className: "mono dm-title-sm", text: `${leftRef} → ${rightRef}` })
        ),
        el("div", { className: "dm-flex-row" }, ...tags)
      );
      card.appendChild(row);
    }
    return card;
  };

  const renderBody = () => {
    clearEl(listHost);
    if (loading) {
      listHost.appendChild(
        el("div", { className: "dm-card dm-card-pad dm-muted", style: { textAlign: "center" }, text: "正在读取工作区「数据对比」映射..." })
      );
      return;
    }
    if (!catalog.available || !catalog.total_pairs) {
      listHost.appendChild(
        el(
          "div",
          { className: "dm-card dm-card-pad", style: { textAlign: "center", padding: "28px 16px" } },
          el("div", { className: "dm-title-sm", text: "当前工作区暂无「数据对比」映射表对" }),
          el("div", {
            className: "dm-muted",
            style: { marginTop: "6px" },
            text: "先在「数据对比」中建立链路与表对，或直接在迁移弹窗自选目标表智能配对。",
          })
        )
      );
      return;
    }

    let renderedCount = 0;
    for (const lk of catalog.links || []) {
      const sub = reversed
        ? `${lk.target_connection_name || "目标"} → ${lk.source_connection_name || "来源"}`
        : `${lk.source_connection_name || "来源"} → ${lk.target_connection_name || "目标"}`;
      const node = renderGroup(lk.name || "未命名链路", sub, lk.pairs || []);
      if (node) {
        listHost.appendChild(node);
        renderedCount += 1;
      }
    }
    if ((catalog.unassigned_pairs || []).length) {
      const node = renderGroup("未归属历史表对", "导入后按当前选定连接执行", catalog.unassigned_pairs);
      if (node) {
        listHost.appendChild(node);
        renderedCount += 1;
      }
    }
    if (!renderedCount) {
      listHost.appendChild(
        el("div", { className: "dm-card dm-card-pad dm-muted", style: { textAlign: "center" }, text: "没有匹配搜索关键词的映射表对" })
      );
    }
  };

  renderBody();
  migratorApi
    .getCompareCatalog()
    .then((res) => {
      catalog = res || catalog;
      loading = false;
      renderBody();
    })
    .catch((err) => {
      loading = false;
      Toast.error(err.message || "读取数据对比映射失败");
      renderBody();
    });

  Modal.open({
    title: "从「数据对比」导入映射表对",
    width: "min(760px, 94vw)",
    body: el(
      "div",
      { style: { display: "flex", flexDirection: "column", gap: "12px" } },
      el("div", { className: "dm-flex-between" }, searchInp, el("div", { className: "dm-seg" }, dirFwdBtn, dirRevBtn)),
      listHost
    ),
    footer: [
      countEl,
      el("button", { type: "button", className: "mac-btn", text: "取消", onClick: () => Modal.close("cancel") }),
      importBtn,
    ],
  });
}

export function openCsvPreviewSheet({ csvInfo }) {
  if (!csvInfo) return;
  const cols = Array.isArray(csvInfo.columns) ? csvInfo.columns : [];
  const rows = Array.isArray(csvInfo.sample_rows)
    ? csvInfo.sample_rows
    : Array.isArray(csvInfo.preview_rows)
    ? csvInfo.preview_rows
    : [];

  const metaPills = el(
    "div",
    { className: "dm-flex-row" },
    el("span", { className: "dm-tag dm-tag-info tnum", text: `${cols.length} 列` }),
    el("span", {
      className: "dm-tag dm-tag-muted tnum",
      text: `约 ${Number(csvInfo.estimated_rows || 0).toLocaleString()} 行`,
    }),
    el("span", { className: "dm-tag dm-tag-muted mono", text: String(csvInfo.encoding || "utf-8").toUpperCase() }),
    el("span", { className: "dm-tag dm-tag-muted", text: csvInfo.delimiter_label || csvInfo.delimiter || "," }),
    csvInfo.compression && csvInfo.compression !== "none"
      ? el("span", { className: "dm-tag dm-tag-ok mono", text: String(csvInfo.compression).toUpperCase() })
      : null
  );

  const theadRow = el(
    "tr",
    {},
    el("th", { className: "num", text: "#" }),
    ...cols.map((c) =>
      el(
        "th",
        {},
        el("div", { className: "mono", style: { fontWeight: "600", color: "var(--os-text)" }, text: c.column_name || "" }),
        el("div", { className: "mono", style: { fontSize: "10.5px", fontWeight: "400" }, text: c.data_type || "TEXT" })
      )
    )
  );

  const tbody = el("tbody");
  if (!rows.length) {
    tbody.appendChild(
      el(
        "tr",
        {},
        el("td", {
          colSpan: String(cols.length + 1),
          className: "dm-muted",
          style: { textAlign: "center", padding: "24px" },
          text: "无数据样本行",
        })
      )
    );
  } else {
    rows.forEach((r, idx) => {
      const cells = [el("td", { className: "num dm-muted", text: String(idx + 1) })];
      for (let i = 0; i < cols.length; i += 1) {
        const v = Array.isArray(r) ? r[i] : null;
        if (v === null || v === undefined) {
          cells.push(el("td", { className: "mono dm-csv-null", text: "NULL" }));
        } else {
          const s = String(v);
          cells.push(
            el("td", {
              className: "mono",
              title: s.length > 48 ? s : "",
              text: s.length > 48 ? `${s.slice(0, 48)}…` : s,
            })
          );
        }
      }
      tbody.appendChild(el("tr", {}, ...cells));
    });
  }

  const tableWrap = el(
    "div",
    { className: "dm-card dm-csv-preview-wrap" },
    el("table", { className: "dm-diag-table" }, el("thead", {}, theadRow), tbody)
  );

  Modal.open({
    title: `数据样本预览 · ${csvInfo.display_name || "CSV"}`,
    width: "min(900px, 95vw)",
    body: el(
      "div",
      { style: { display: "flex", flexDirection: "column", gap: "12px" } },
      el(
        "div",
        { className: "dm-flex-between" },
        metaPills,
        el("span", { className: "dm-muted tnum", text: `展示前 ${rows.length} 行样本` })
      ),
      tableWrap
    ),
    footer: [el("button", { type: "button", className: "mac-btn mac-btn-primary", text: "关闭", onClick: () => Modal.close("ok") })],
  });
}

export function openMappingSheet({
  tablePlan,
  srcConnId = "",
  tgtConnId = "",
  jobMode = "db2db",
  maskRules = [],
  onSave,
}) {
  let mappings = (tablePlan.column_mappings || []).map((c) => ({ ...c }));
  const derived = (tablePlan.derived_columns || []).map((d) => ({ ...d }));
  const srcDbType = String(tablePlan.src_db_type || "").toUpperCase();
  const curStrategy = String(tablePlan.shard_strategy || "auto").toLowerCase();
  const curShardCol = String(tablePlan.shard_column || "");
  const curShardCount = Number(tablePlan.shard_count || 0);
  const curCustomPreds = Array.isArray(tablePlan.custom_predicates) ? tablePlan.custom_predicates : [];

  let targetExists = Boolean(tablePlan.target_exists);
  let targetMode = targetExists ? "existing" : "new"; // existing | new
  let targetSchema = String(tablePlan.tgt_schema || "");
  let targetTable = String(tablePlan.tgt_table || tablePlan.src_table || "");
  let targetColumns = Array.isArray(tablePlan.target_columns) ? [...tablePlan.target_columns] : [];
  let targetPrimaryKeys = Array.isArray(tablePlan.target_primary_keys) ? [...tablePlan.target_primary_keys] : [];
  let targetPartitionKeys = Array.isArray(tablePlan.target_partition_keys) ? [...tablePlan.target_partition_keys] : [];
  let mappingSource = String(tablePlan.mapping_source || "");
  let compareTableKey = String(tablePlan.compare_table_key || "");
  let compareLinkId = String(tablePlan.compare_link_id || "");
  let compareReversed = Boolean(tablePlan.compare_reversed);
  let skippedMultiSource = Array.isArray(tablePlan.skipped_multi_source_columns)
    ? [...tablePlan.skipped_multi_source_columns]
    : [];
  const selectedKeys = new Set((tablePlan.key_columns || []).map((k) => String(k).trim()).filter(Boolean));
  const expandedFxCols = new Set(
    mappings.filter((m) => String(m.source_expr || "").trim()).map((m) => String(m.source_column || ""))
  );

  let targetCatalog = null;
  let targetCatalogEverTruncated = false;
  let targetTableFilter = "";
  let targetCatalogReqSeq = 0;
  let targetCatalogDebounce = null;
  let busyMatch = false;

  const canPickTarget = jobMode !== "export" && Boolean(tgtConnId);

  const fetchTargetCatalog = (sch = targetSchema, q = targetTableFilter) => {
    if (!canPickTarget) return;
    const seq = ++targetCatalogReqSeq;
    migratorApi
      .getTargetCatalog(tgtConnId, { schemaName: sch || "", query: q || "", limit: 500 })
      .then((res) => {
        if (seq !== targetCatalogReqSeq) return;
        targetCatalog = res;
        if (res?.truncated) targetCatalogEverTruncated = true;
        if (!targetSchema && res.default_schema) targetSchema = res.default_schema;
        renderTargetPicker();
      })
      .catch(() => {
        // 静默兜底
      });
  };

  const sourceBadgeEl = el("span", { className: "dm-tag dm-tag-muted" });
  const targetStateBadgeEl = el("span", { className: "dm-tag dm-tag-muted" });

  const syncHeaderBadges = () => {
    const srcLabels = {
      compare: ["对比映射", "dm-tag dm-tag-ok"],
      compare_reverse: ["对比反向映射", "dm-tag dm-tag-info"],
      target_smart: ["智能配对", "dm-tag dm-tag-info"],
      csv_smart: ["智能配对", "dm-tag dm-tag-info"],
      csv_positional: ["按列序映射", "dm-tag dm-tag-info"],
      manual: ["手工映射", "dm-tag dm-tag-muted"],
    };
    const [lbl, cls] = srcLabels[mappingSource] || ["自动同名", "dm-tag dm-tag-muted"];
    sourceBadgeEl.textContent = lbl;
    sourceBadgeEl.className = cls;
    targetStateBadgeEl.textContent = targetMode === "existing" && targetExists ? "已有目标表" : "将自动建表";
    targetStateBadgeEl.className = targetMode === "existing" && targetExists ? "dm-tag dm-tag-ok" : "dm-tag dm-tag-info";
  };

  // 目标表绑定控件（支持「已有目标表检索选择」与「新建目标表」双模式）
  const tgtModeExistBtn = el("button", { type: "button", className: "dm-seg-btn", text: "已有目标表" });
  const tgtModeNewBtn = el("button", { type: "button", className: "dm-seg-btn", text: "新建目标表" });
  const tgtPickerBody = el("div", { className: "dm-flex-row", style: { width: "100%" } });

  const whereInput = el("input", {
    type: "text",
    className: "mac-input mono",
    placeholder: "源端抽取条件，如 dt = '${biz_date}'",
    value: tablePlan.where_sql || "",
    style: { flex: "1", minWidth: "180px", fontSize: "12px" },
  });
  const tgtWhereInput = el("input", {
    type: "text",
    className: "mac-input mono",
    placeholder: "留空自动按列名翻译源端条件",
    value: tablePlan.tgt_where_sql || tablePlan.delete_where_sql || "",
    style: { flex: "1", minWidth: "180px", fontSize: "12px" },
  });

  const keysBarEl = el("div", { className: "dm-chips" });
  const alertsHost = el("div", { style: { display: "flex", flexDirection: "column", gap: "8px" } });
  const listEl = el("div", { className: "dm-card dm-list" });
  const derivedListEl = el("div", { className: "dm-chips" });

  const _suggestRequiredExpr = (colName, colType) => {
    const low = String(colName || "").toLowerCase();
    if (/dt|date|batch|biz_date|etl_dt/.test(low)) return "'${biz_date}'";
    if (/int|num|dec|float|double|real|money/.test(String(colType || "").toLowerCase())) return "0";
    if (/bool|bit/.test(String(colType || "").toLowerCase())) return "FALSE";
    return "''";
  };

  const computeMissingRequired = () => {
    if (targetMode !== "existing" || !targetExists || !targetColumns.length) return [];
    const covered = new Set();
    for (const m of mappings) {
      if (m.keep !== false && String(m.target_column || "").trim()) {
        covered.add(String(m.target_column).trim().toLowerCase());
      }
    }
    for (const d of derived) {
      if (d.keep !== false && String(d.target_column || "").trim()) {
        covered.add(String(d.target_column).trim().toLowerCase());
      }
    }
    const missing = [];
    const reqPartSet = new Set(targetPartitionKeys.map((k) => String(k || "").trim().toLowerCase()).filter(Boolean));
    for (const tc of targetColumns) {
      const cn = String(tc.column_name || "").trim();
      if (!cn || covered.has(cn.toLowerCase())) continue;
      const isPart = reqPartSet.has(cn.toLowerCase());
      const hasDef = tc.column_default !== undefined && tc.column_default !== null && String(tc.column_default).trim() !== "";
      if (isPart || (tc.is_not_null && !hasDef)) {
        missing.push({
          column_name: cn,
          data_type: String(tc.data_type || "TEXT"),
          is_partition_key: isPart,
          suggested_expr: _suggestRequiredExpr(cn, tc.data_type),
        });
      }
    }
    return missing;
  };

  const renderAlerts = () => {
    clearEl(alertsHost);
    const missingReq = computeMissingRequired();
    if (missingReq.length) {
      const banner = el("div", { className: "dm-danger-banner" });
      banner.appendChild(
        el(
          "div",
          { className: "dm-flex-between" },
          el("span", {
            className: "dm-title-sm",
            style: { color: "var(--status-danger)" },
            text: `目标表有 ${missingReq.length} 个必填列 (NOT NULL 无默认值) 尚未映射`,
          }),
          el("button", {
            type: "button",
            className: "mac-btn",
            style: { padding: "3px 10px", fontSize: "12px" },
            text: "全部补默认值",
            onClick: () => {
              for (const req of missingReq) {
                if (!derived.some((d) => String(d.target_column || "").toLowerCase() === req.column_name.toLowerCase())) {
                  derived.push({
                    expr: req.suggested_expr,
                    target_column: req.column_name,
                    target_type: req.data_type || "VARCHAR(64)",
                    keep: true,
                  });
                }
              }
              renderDerived();
              renderAlerts();
              renderKeyPills();
            },
          })
        )
      );
      const chips = el("div", { className: "dm-chips" });
      for (const req of missingReq) {
        chips.appendChild(
          el(
            "span",
            { className: "dm-chip mono" },
            el("span", { text: `${req.column_name} (${req.data_type})` }),
            el("button", {
              type: "button",
              className: "mac-btn",
              style: { padding: "1px 6px", fontSize: "11px" },
              text: `+ ${req.suggested_expr}`,
              onClick: () => {
                derived.push({
                  expr: req.suggested_expr,
                  target_column: req.column_name,
                  target_type: req.data_type || "VARCHAR(64)",
                  keep: true,
                });
                renderDerived();
                renderAlerts();
                renderKeyPills();
              },
            })
          )
        );
      }
      banner.appendChild(chips);
      alertsHost.appendChild(banner);
    }

    if (skippedMultiSource.length) {
      const names = skippedMultiSource.map((s) => `${s.target_column} (${s.source_table})`).join("、");
      alertsHost.appendChild(
        el(
          "div",
          { className: "dm-warn-banner" },
          el("span", {
            className: "dm-muted",
            style: { color: "var(--status-warn)", fontWeight: "600" },
            text: `已自动跳过 ${skippedMultiSource.length} 个多源副表字段：${names}`,
          })
        )
      );
    }
  };

  let keySearchText = "";
  const renderKeyPills = () => {
    clearEl(keysBarEl);
    const activeTargetCols = [];
    const seen = new Set();
    for (const m of mappings) {
      const tc = String(m.target_column || "").trim();
      if (m.keep !== false && tc && !seen.has(tc.toLowerCase())) {
        seen.add(tc.toLowerCase());
        activeTargetCols.push(tc);
      }
    }
    for (const d of derived) {
      const tc = String(d.target_column || "").trim();
      if (d.keep !== false && tc && !seen.has(tc.toLowerCase())) {
        seen.add(tc.toLowerCase());
        activeTargetCols.push(tc);
      }
    }
    // 清理不再存在的键
    for (const k of Array.from(selectedKeys)) {
      if (!seen.has(k.toLowerCase())) selectedKeys.delete(k);
    }
    if (!activeTargetCols.length) {
      keysBarEl.appendChild(el("span", { className: "dm-muted", text: "暂无可选合并主键" }));
      return;
    }
    // 覆盖全部映射目标列（绝不截断），支持即时搜索筛选
    const pkLowers = new Set(targetPrimaryKeys.map((k) => String(k).toLowerCase()));
    const sorted = [...activeTargetCols].sort((a, b) => {
      const aScore = (selectedKeys.has(a) ? 2 : 0) + (pkLowers.has(a.toLowerCase()) ? 1 : 0);
      const bScore = (selectedKeys.has(b) ? 2 : 0) + (pkLowers.has(b.toLowerCase()) ? 1 : 0);
      return bScore - aScore;
    });

    const pillsWrap = el("div", { className: "dm-chips dm-key-scroll-box" });
    const renderFilteredPills = () => {
      clearEl(pillsWrap);
      const q = keySearchText.trim().toLowerCase();
      const visible = q ? sorted.filter((c) => c.toLowerCase().includes(q)) : sorted;
      if (!visible.length) {
        pillsWrap.appendChild(el("span", { className: "dm-muted", text: "无匹配列" }));
        return;
      }
      for (const colName of visible) {
        const active = selectedKeys.has(colName);
        const isPk = pkLowers.has(colName.toLowerCase());
        pillsWrap.appendChild(
          el("button", {
            type: "button",
            className: `dm-key-pill ${active ? "is-active" : ""}`.trim(),
            text: `${active ? "✓ " : ""}${colName}${isPk ? " [PK]" : ""}`,
            onClick: () => {
              if (selectedKeys.has(colName)) selectedKeys.delete(colName);
              else selectedKeys.add(colName);
              renderKeyPills();
            },
          })
        );
      }
    };

    if (sorted.length > 10) {
      keysBarEl.appendChild(
        el("input", {
          type: "search",
          className: "mac-input",
          placeholder: `搜索全部 ${sorted.length} 列...`,
          value: keySearchText,
          style: { width: "100%", marginBottom: "6px", padding: "4px 8px", fontSize: "12px" },
          onInput: (e) => {
            keySearchText = e.target.value;
            renderFilteredPills();
          },
        })
      );
    }
    renderFilteredPills();
    keysBarEl.appendChild(pillsWrap);
  };

  const applySmartMatchForTarget = async (sch, tbl, matchMode = "smart") => {
    const isCsv = jobMode === "csv_import";
    if (!canPickTarget || (!isCsv && !srcConnId) || !tbl || busyMatch) return;
    busyMatch = true;
    renderTargetPicker();
    try {
      const res = isCsv
        ? await migratorApi.smartMatchCsvColumns({
            file_path: tablePlan.csv_path || "",
            csv_columns: tablePlan.csv_info?.columns || [],
            csv_options: tablePlan.csv_options || {},
            tgt_conn_id: tgtConnId,
            tgt_schema: sch,
            tgt_table: tbl,
            mode: matchMode,
          })
        : await migratorApi.smartMatchColumns({
            src_conn_id: srcConnId,
            src_schema: tablePlan.src_schema || "",
            src_table: tablePlan.src_table,
            tgt_conn_id: tgtConnId,
            tgt_schema: sch,
            tgt_table: tbl,
          });
      targetExists = Boolean(res.target_exists);
      targetColumns = res.target_columns || [];
      targetPrimaryKeys = res.target_primary_keys || [];
      if (Array.isArray(res.target_partition_keys)) {
        targetPartitionKeys = res.target_partition_keys;
      }
      mappingSource = isCsv ? (matchMode === "positional" ? "csv_positional" : "csv_smart") : "target_smart";
      compareTableKey = "";
      compareLinkId = "";
      compareReversed = false;
      skippedMultiSource = [];
      const prevBySrc = new Map(mappings.map((m) => [String(m.source_column || "").toLowerCase(), m]));
      mappings = (res.column_mappings || []).map((m) => {
        const old = prevBySrc.get(String(m.source_column || "").toLowerCase());
        return {
          ...m,
          mask_rule: old?.mask_rule || m.mask_rule || "none",
          source_expr: isCsv ? "" : old?.source_expr || m.source_expr || "",
        };
      });
      selectedKeys.clear();
      for (const pk of targetPrimaryKeys) selectedKeys.add(pk);
      syncHeaderBadges();
      renderCols();
      renderAlerts();
      renderKeyPills();
      Toast.success(
        `已为目标表 ${tbl} ${matchMode === "positional" ? "按列序映射" : "智能配对"} ${res.matched_count}/${res.total_source_columns} 列`
      );
    } catch (err) {
      Toast.error(err.message || "目标表配对失败");
    } finally {
      busyMatch = false;
      renderTargetPicker();
    }
  };

  const applyCompareCandidate = async (cand) => {
    if (!cand?.std_table_key) return;
    try {
      const res = await migratorApi.importCompareSpecs({
        table_keys: [cand.std_table_key],
        reversed: Boolean(cand.reversed),
      });
      const spec = res.tables?.[0];
      if (!spec) return;
      targetSchema = spec.tgt_schema || targetSchema;
      targetTable = spec.tgt_table || targetTable;
      whereInput.value = spec.where_sql || whereInput.value;
      tgtWhereInput.value = spec.tgt_where_sql || spec.delete_where_sql || tgtWhereInput.value;
      mappingSource = spec.mapping_source || "compare";
      compareTableKey = spec.compare_table_key || cand.std_table_key;
      compareLinkId = spec.compare_link_id || "";
      compareReversed = Boolean(spec.compare_reversed);
      skippedMultiSource = spec.skipped_multi_source_columns || [];

      if (canPickTarget) {
        const meta = await migratorApi.getTargetTableMeta(tgtConnId, targetSchema, targetTable).catch(() => null);
        if (meta?.exists) {
          targetExists = true;
          targetMode = "existing";
          targetColumns = meta.columns || [];
          targetPrimaryKeys = meta.primary_keys || [];
        } else {
          targetExists = false;
          targetMode = "new";
          targetColumns = [];
          targetPrimaryKeys = [];
        }
      }
      const bySrc = new Map((spec.column_mappings || []).map((c) => [String(c.source_column || "").toLowerCase(), c]));
      const tgtTypeByCol = new Map(targetColumns.map((tc) => [String(tc.column_name || "").toLowerCase(), tc]));
      mappings = mappings.map((m) => {
        const hit = bySrc.get(String(m.source_column || "").toLowerCase());
        if (hit) {
          const tMeta = tgtTypeByCol.get(String(hit.target_column || "").toLowerCase());
          return {
            ...m,
            keep: hit.keep !== false,
            target_column: tMeta?.column_name || hit.target_column || "",
            target_type: tMeta?.data_type || m.target_type || "",
            transform_hint: hit.transform_hint || "",
            compare_ignored: Boolean(hit.compare_ignored),
            match_reason: hit.match_reason || "数据对比映射",
            target_col_missing: targetExists && !tMeta,
          };
        }
        return {
          ...m,
          keep: false,
          target_column: "",
          match_reason: "未在对比中配对",
          target_col_missing: false,
        };
      });
      selectedKeys.clear();
      for (const k of spec.key_columns || []) selectedKeys.add(k);
      syncHeaderBadges();
      renderTargetPicker();
      renderCols();
      renderAlerts();
      renderKeyPills();
      Toast.success(`已套用对比映射 → ${targetTable}`);
    } catch (err) {
      Toast.error(err.message || "套用对比映射失败");
    }
  };

  const renderTargetPicker = () => {
    tgtModeExistBtn.classList.toggle("is-active", targetMode === "existing");
    tgtModeNewBtn.classList.toggle("is-active", targetMode === "new");
    clearEl(tgtPickerBody);

    if (!canPickTarget || targetMode === "new") {
      const schInp = el("input", {
        type: "text",
        className: "mac-input mono",
        placeholder: "目标 Schema",
        value: targetSchema,
        style: { width: "120px", fontSize: "12px" },
        onInput: (e) => {
          targetSchema = e.target.value.trim();
        },
      });
      const tblInp = el("input", {
        type: "text",
        className: "mac-input mono",
        placeholder: "新目标表名",
        value: targetTable,
        style: { flex: "1", minWidth: "180px", fontSize: "12px" },
        onInput: (e) => {
          targetTable = e.target.value.trim();
          mappingSource = "manual";
          syncHeaderBadges();
        },
      });
      tgtPickerBody.append(
        el("span", { className: "dm-muted", text: "Schema" }),
        schInp,
        el("span", { className: "dm-muted", text: "目标表名" }),
        tblInp
      );
      return;
    }

    const schemas = targetCatalog?.schemas?.length ? targetCatalog.schemas : [targetSchema || "main"];
    if (!schemas.includes(targetSchema) && targetSchema) schemas.unshift(targetSchema);

    const schSel = el(
      "select",
      {
        className: "mac-input mono",
        style: { width: "126px", padding: "4px 8px", fontSize: "12px" },
        onChange: (e) => {
          targetSchema = e.target.value;
          renderTargetPicker();
          fetchTargetCatalog(targetSchema, targetTableFilter);
        },
      },
      schemas.map((sn) => el("option", { value: sn, selected: sn === targetSchema, text: sn }))
    );

    const wasFilterFocused =
      typeof document !== "undefined" &&
      document.activeElement?.dataset?.targetFilterInput === "1";
    const prevSelStart = wasFilterFocused ? document.activeElement.selectionStart : null;
    const prevSelEnd = wasFilterFocused ? document.activeElement.selectionEnd : null;

    const filterInp = el("input", {
      type: "text",
      className: "mac-input",
      placeholder: "筛选目标表...",
      value: targetTableFilter,
      dataset: { targetFilterInput: "1" },
      style: { width: "124px", padding: "4px 8px", fontSize: "12px" },
      onInput: (e) => {
        targetTableFilter = e.target.value.trim().toLowerCase();
        renderTargetPicker();
        if (targetCatalogDebounce) clearTimeout(targetCatalogDebounce);
        if (targetCatalogEverTruncated || targetCatalog?.truncated || !targetCatalog) {
          targetCatalogDebounce = setTimeout(() => {
            targetCatalogDebounce = null;
            fetchTargetCatalog(targetSchema, targetTableFilter);
          }, 180);
        }
      },
    });

    const catTables = (targetCatalog?.tables || []).filter((t) => {
      if (targetSchema && String(t.schema_name || "").toLowerCase() !== targetSchema.toLowerCase()) return false;
      if (targetTableFilter && !String(t.table_name || "").toLowerCase().includes(targetTableFilter)) return false;
      return true;
    });
    const tblOptions = catTables.map((t) => t.table_name);
    if (targetTable && !tblOptions.some((n) => n.toLowerCase() === targetTable.toLowerCase())) {
      tblOptions.unshift(targetTable);
    }

    const tblSel = el(
      "select",
      {
        className: "mac-input mono",
        style: { flex: "1", minWidth: "170px", padding: "4px 8px", fontSize: "12px" },
        onChange: async (e) => {
          const picked = e.target.value;
          if (!picked) return;
          targetTable = picked;
          await applySmartMatchForTarget(targetSchema, targetTable);
        },
      },
      tblOptions.length
        ? tblOptions.map((tn) =>
            el("option", { value: tn, selected: tn.toLowerCase() === targetTable.toLowerCase(), text: tn })
          )
        : [el("option", { value: "", text: targetCatalog ? "当前 Schema 无可选表" : "加载目标表目录中..." })]
    );

    const smartBtn = el("button", {
      type: "button",
      className: "mac-btn",
      disabled: busyMatch || !targetTable,
      style: { padding: "4px 10px", fontSize: "12px" },
      text: busyMatch ? "配对中..." : "⚡ 智能配对",
      onClick: () => applySmartMatchForTarget(targetSchema, targetTable, "smart"),
    });

    if (jobMode === "csv_import") {
      const posBtn = el("button", {
        type: "button",
        className: "mac-btn",
        disabled: busyMatch || !targetTable,
        style: { padding: "4px 9px", fontSize: "12px" },
        text: "按列序",
        onClick: () => applySmartMatchForTarget(targetSchema, targetTable, "positional"),
      });
      tgtPickerBody.append(schSel, filterInp, tblSel, smartBtn, posBtn);
    } else {
      tgtPickerBody.append(schSel, filterInp, tblSel, smartBtn);
    }
    if (wasFilterFocused && typeof filterInp.focus === "function") {
      filterInp.focus();
      if (typeof prevSelStart === "number" && typeof filterInp.setSelectionRange === "function") {
        try {
          filterInp.setSelectionRange(prevSelStart, prevSelEnd ?? prevSelStart);
        } catch (_e) {
          // ignore
        }
      }
    }
  };

  tgtModeExistBtn.addEventListener("click", () => {
    targetMode = "existing";
    syncHeaderBadges();
    renderTargetPicker();
    renderCols();
    renderAlerts();
  });
  tgtModeNewBtn.addEventListener("click", () => {
    targetMode = "new";
    mappingSource = "manual";
    syncHeaderBadges();
    renderTargetPicker();
    renderCols();
    renderAlerts();
  });

  if (canPickTarget) {
    fetchTargetCatalog(targetSchema, "");
  }

  // 并行切片卡片
  const strategyChoices = SHARD_STRATEGY_OPTIONS.filter(
    (opt) => !opt.dialects || !srcDbType || opt.dialects.includes(srcDbType) || curStrategy === opt.id
  );
  const shardStrategySel = el(
    "select",
    { className: "mac-input", style: { minWidth: "160px", padding: "4px 8px", fontSize: "12px" } },
    strategyChoices.map((opt) =>
      el("option", { value: opt.id, selected: curStrategy === opt.id, text: opt.label })
    )
  );
  const colNames = mappings.map((m) => String(m.source_column || "")).filter(Boolean);
  const shardColSel = el(
    "select",
    { className: "mac-input mono", style: { minWidth: "130px", padding: "4px 8px", fontSize: "12px" } },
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
    style: { width: "70px", padding: "4px 8px", fontSize: "12px", textAlign: "center" },
  });
  const customPredInput = el("textarea", {
    className: "mac-input mono",
    rows: "3",
    placeholder: "每行一条互斥 WHERE 条件，例如：\nregion_id = 1\nregion_id = 2",
    value: curCustomPreds.join("\n"),
    style: { width: "100%", minHeight: "72px", lineHeight: "1.45", fontSize: "12px", resize: "vertical", padding: "6px 8px" },
  });
  const shardColWrap = el("div", { className: "dm-flex-row" }, el("span", { className: "dm-muted", text: "切片列" }), shardColSel);
  const shardCountWrap = el("div", { className: "dm-flex-row" }, el("span", { className: "dm-muted", text: "分片数" }), shardCountInput);
  const customPredRow = el(
    "div",
    { className: "dm-row", style: { flexDirection: "column", alignItems: "stretch", gap: "6px", padding: "10px 14px" } },
    el("span", { className: "dm-muted", text: "自定义互斥条件（每行 1 个分片）" }),
    customPredInput
  );
  const syncShardInputs = () => {
    const st = shardStrategySel.value || "auto";
    shardColWrap.style.display = ["auto", "range_numeric", "range_time", "hash_mod"].includes(st) ? "" : "none";
    shardCountWrap.style.display = st !== "single_stream" && st !== "custom" ? "" : "none";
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

  // 字段映射列表（支持真实目标列下拉 + 内联源端 SQL 表达式下推 + 对比参考一键套用）
  const renderCols = () => {
    clearEl(listEl);
    const useTargetDropdown = targetMode === "existing" && targetExists && targetColumns.length > 0;
    const tgtColMap = new Map(targetColumns.map((tc) => [String(tc.column_name || "").toLowerCase(), tc]));

    for (const col of mappings) {
      const colKey = String(col.source_column || "");
      const isKept = col.keep !== false;
      const hasExpr = Boolean(String(col.source_expr || "").trim());
      const hasHint = Boolean(String(col.transform_hint || "").trim() || String(col.suggested_expr || "").trim());
      const isFxOpen = expandedFxCols.has(colKey);

      const cb = el("input", {
        type: "checkbox",
        checked: isKept,
        onChange: (e) => {
          col.keep = e.target.checked;
          if (col.keep && !col.target_column && !useTargetDropdown) {
            col.target_column = col.source_column;
          }
          renderCols();
          renderAlerts();
          renderKeyPills();
        },
      });

      let tgtColControl;
      let tgtTypeControl;

      if (useTargetDropdown) {
        const curTgt = String(col.target_column || "");
        const opts = [el("option", { value: "", selected: !curTgt, text: "— 不映射 —" })];
        for (const tc of targetColumns) {
          const cn = String(tc.column_name || "");
          const ct = String(tc.data_type || "");
          const pkMark = tc.is_primary_key ? " [PK]" : tc.is_not_null ? " *" : "";
          opts.push(
            el("option", {
              value: cn,
              selected: curTgt.toLowerCase() === cn.toLowerCase(),
              text: `${cn} (${ct})${pkMark}`,
            })
          );
        }
        if (curTgt && !tgtColMap.has(curTgt.toLowerCase())) {
          opts.push(el("option", { value: curTgt, selected: true, text: `${curTgt} (目标缺失)` }));
        }
        tgtColControl = el(
          "select",
          {
            className: "mac-input mono",
            style: { width: "196px", padding: "3px 7px", fontSize: "12px" },
            onChange: (e) => {
              const v = e.target.value;
              col.target_column = v;
              col.keep = Boolean(v);
              const tMeta = tgtColMap.get(v.toLowerCase());
              col.target_type = tMeta ? String(tMeta.data_type || "") : "";
              col.target_col_missing = Boolean(v && !tMeta);
              col.match_reason = v ? "手工选定" : "未映射";
              renderCols();
              renderAlerts();
              renderKeyPills();
            },
          },
          opts
        );
        tgtTypeControl = el("span", {
          className: "mono dm-muted",
          style: { minWidth: "82px", textAlign: "right", fontSize: "11px" },
          text: col.target_type || "—",
        });
      } else {
        tgtColControl = el("input", {
          type: "text",
          className: "mac-input mono",
          value: col.target_column || col.source_column,
          style: { width: "130px", padding: "3px 7px", fontSize: "12px" },
          onInput: (e) => {
            col.target_column = e.target.value;
            renderKeyPills();
          },
        });
        tgtTypeControl = el("input", {
          type: "text",
          className: "mac-input mono",
          value: col.target_type || col.source_type,
          style: { width: "116px", padding: "3px 7px", fontSize: "12px" },
          onInput: (e) => {
            col.target_type = e.target.value;
          },
        });
      }

      const maskSel = el(
        "select",
        {
          className: "mac-input",
          style: { width: "116px", padding: "3px 6px", fontSize: "12px" },
          onChange: (e) => {
            col.mask_rule = e.target.value;
          },
        },
        (maskRules || []).map((r) =>
          el("option", { value: r.id, selected: (col.mask_rule || "none") === r.id, text: r.label })
        )
      );

      const fxBtn = el("button", {
        type: "button",
        className: `dm-fx-btn ${hasExpr ? "is-active" : ""} ${!hasExpr && hasHint ? "has-hint" : ""}`.trim(),
        title: hasExpr
          ? `已启用源端表达式：${col.source_expr}`
          : hasHint
          ? "有数据对比参考逻辑或推荐转换表达式，点击展开"
          : "展开源端 SQL 转换表达式",
        text: "fx",
        onClick: () => {
          if (expandedFxCols.has(colKey)) expandedFxCols.delete(colKey);
          else expandedFxCols.add(colKey);
          renderCols();
        },
      });

      let diagTag = el("span", { className: "dm-tag dm-tag-ok", title: col.diag_note || "", text: "无损" });
      if (!isKept) {
        diagTag = el("span", { className: "dm-tag dm-tag-muted", text: "跳过" });
      } else if (col.target_col_missing) {
        diagTag = el("span", { className: "dm-tag dm-tag-prod", title: col.diag_note || "", text: "目标缺列" });
      } else if (col.is_financial_decimal && col.diag_level !== "manual_confirm") {
        diagTag = el("span", { className: "dm-tag dm-tag-info", title: col.diag_note || "", text: "高精度锁" });
      } else if (col.diag_level === "manual_confirm") {
        diagTag = el("span", { className: "dm-tag dm-tag-prod", title: col.diag_note || "", text: "需确认" });
      } else if (col.diag_level === "semantic_warn" || col.diag_level === "precision_adjust") {
        diagTag = el("span", { className: "dm-tag dm-tag-uat", title: col.diag_note || "", text: "提醒" });
      }

      const nameBadges = [];
      if (col.compare_ignored) {
        nameBadges.push(el("span", { className: "dm-tag dm-tag-muted", title: "在数据对比中标记为核对忽略，默认仍同步", text: "对比忽略" }));
      }
      if (col.match_reason && isKept && col.match_reason !== "同名推导" && col.match_reason !== "精确同名") {
        nameBadges.push(el("span", { className: "dm-muted", style: { fontSize: "11px" }, text: col.match_reason }));
      }

      const sampleFirst =
        jobMode === "csv_import" && Array.isArray(col.sample_values) && col.sample_values.length
          ? String(col.sample_values[0])
          : "";
      const wrap = el("div", { className: `dm-col-row-wrap ${isKept ? "" : "is-unkept"}`.trim() });
      wrap.appendChild(
        el(
          "div",
          { className: "dm-col-row-main" },
          el(
            "div",
            { className: "dm-flex-row", style: { minWidth: "160px", flex: "1" } },
            cb,
            el(
              "div",
              {},
              el("div", { className: "dm-flex-row", style: { gap: "5px" } }, el("span", { className: "mono dm-title-sm", text: col.source_column }), ...nameBadges),
              el(
                "div",
                { className: "dm-flex-row", style: { gap: "6px" } },
                el("span", { className: "mono dm-muted", text: col.source_type }),
                sampleFirst
                  ? el("span", {
                      className: "dm-csv-sample-pill mono",
                      title: sampleFirst,
                      text: sampleFirst.length > 20 ? `${sampleFirst.slice(0, 20)}…` : sampleFirst,
                    })
                  : null
              )
            )
          ),
          el(
            "div",
            { className: "dm-flex-row", style: { gap: "6px" } },
            diagTag,
            tgtColControl,
            tgtTypeControl,
            maskSel,
            jobMode === "csv_import" ? null : fxBtn
          )
        )
      );

      if (isFxOpen) {
        const exprInp = el("input", {
          type: "text",
          className: "mac-input mono",
          placeholder: `可选源端 SQL 表达式（留空原样直取），如 TRIM("${col.source_column}")`,
          value: col.source_expr || "",
          style: { flex: "1", minWidth: "240px", fontSize: "12px", padding: "4px 8px" },
          onInput: (e) => {
            col.source_expr = e.target.value;
          },
        });
        const fxPane = el(
          "div",
          { className: "dm-col-fx-pane" },
          el(
            "div",
            { className: "dm-flex-row" },
            el("span", { className: "dm-muted", text: "源端表达式" }),
            exprInp,
            col.source_expr
              ? el("button", {
                  type: "button",
                  className: "mac-btn",
                  style: { padding: "3px 8px", fontSize: "11px" },
                  text: "清除",
                  onClick: () => {
                    col.source_expr = "";
                    renderCols();
                  },
                })
              : null
          )
        );
        const hintBtns = [];
        if (col.transform_hint) {
          const isReverseNote = col.transform_hint.startsWith("[原方向逻辑参考]");
          hintBtns.push(
            el(
              "span",
              { className: "dm-chip mono", style: { fontSize: "11px" } },
              el("span", { text: `对比参考：${col.transform_hint}` }),
              !isReverseNote
                ? el("button", {
                    type: "button",
                    className: "mac-btn",
                    style: { padding: "1px 6px", fontSize: "11px" },
                    text: "作为 SQL 下推",
                    onClick: () => {
                      col.source_expr = col.transform_hint;
                      renderCols();
                    },
                  })
                : null
            )
          );
        }
        if (col.suggested_expr) {
          hintBtns.push(
            el("button", {
              type: "button",
              className: "mac-btn mono",
              style: { padding: "2px 8px", fontSize: "11px" },
              text: `推荐：${col.suggested_expr}`,
              onClick: () => {
                col.source_expr = col.suggested_expr;
                renderCols();
              },
            })
          );
        }
        if (hintBtns.length) {
          fxPane.appendChild(el("div", { className: "dm-chips" }, ...hintBtns));
        }
        wrap.appendChild(fxPane);
      }

      listEl.appendChild(wrap);
    }
  };

  // 派生列 / 常量列
  let customDerivedOpen = false;
  const customDerivedBar = el("div", { className: "dm-flex-row", style: { display: "none", width: "100%" } });
  const cdColInp = el("input", { type: "text", className: "mac-input mono", placeholder: "目标列名", style: { width: "140px", fontSize: "12px", padding: "4px 8px" } });
  const cdExprInp = el("input", { type: "text", className: "mac-input mono", placeholder: "源端 SQL 表达式或常量，如 'CORE' 或 '${biz_date}'", style: { flex: "1", minWidth: "200px", fontSize: "12px", padding: "4px 8px" } });
  customDerivedBar.append(
    cdColInp,
    cdExprInp,
    el("button", {
      type: "button",
      className: "mac-btn mac-btn-primary",
      style: { padding: "4px 10px", fontSize: "12px" },
      text: "添加",
      onClick: () => {
        const tc = cdColInp.value.trim();
        const ex = cdExprInp.value.trim();
        if (!tc || !ex) {
          Toast.error("请填写目标列名和表达式");
          return;
        }
        derived.push({ expr: ex, target_column: tc, target_type: "VARCHAR(64)", keep: true });
        cdColInp.value = "";
        cdExprInp.value = "";
        customDerivedOpen = false;
        customDerivedBar.style.display = "none";
        renderDerived();
        renderAlerts();
        renderKeyPills();
      },
    })
  );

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
              renderAlerts();
              renderKeyPills();
            },
          })
        )
      );
    }
  };

  syncHeaderBadges();
  renderTargetPicker();
  renderCols();
  renderAlerts();
  renderKeyPills();
  renderDerived();

  // 目标绑定卡片（含数据对比候选一键套用）
  const compareCands = Array.isArray(tablePlan.compare_candidates) ? tablePlan.compare_candidates : [];
  let compareCandControl = null;
  if (compareCands.length === 1) {
    compareCandControl = el("button", {
      type: "button",
      className: "mac-btn",
      style: { padding: "3px 10px", fontSize: "12px" },
      text: compareCands[0].reversed ? "套用对比反向映射" : "重新套用对比映射",
      onClick: () => applyCompareCandidate(compareCands[0]),
    });
  } else if (compareCands.length > 1) {
    compareCandControl = el(
      "select",
      {
        className: "mac-input",
        style: { maxWidth: "220px", padding: "3px 8px", fontSize: "12px" },
        onChange: (e) => {
          const hit = compareCands.find((c) => c.std_table_key === e.target.value);
          if (hit) applyCompareCandidate(hit);
        },
      },
      [
        el("option", { value: "", text: `切换对比映射 (${compareCands.length})` }),
        ...compareCands.map((c) =>
          el("option", {
            value: c.std_table_key,
            selected: c.std_table_key === compareTableKey,
            text: `${c.reversed ? "[反] " : ""}${c.reversed ? c.source_table : c.target_table} (${c.paired_count}列)`,
          })
        ),
      ]
    );
  }

  const targetCard = el(
    "div",
    { className: "dm-card dm-list" },
    el(
      "div",
      { className: "dm-row", style: { padding: "10px 14px" } },
      el("div", { className: "dm-flex-row" }, el("span", { className: "dm-title-sm", text: "目标表映射" }), sourceBadgeEl, targetStateBadgeEl),
      el(
        "div",
        { className: "dm-flex-row" },
        compareCandControl,
        canPickTarget ? el("div", { className: "dm-seg" }, tgtModeExistBtn, tgtModeNewBtn) : null
      )
    ),
    el("div", { className: "dm-row", style: { padding: "10px 14px" } }, tgtPickerBody)
  );

  const filterKeyCard = el(
    "div",
    { className: "dm-card dm-list" },
    jobMode !== "csv_import"
      ? el(
          "div",
          { className: "dm-row", style: { padding: "9px 14px" } },
          el("span", { className: "dm-muted", style: { minWidth: "82px" }, text: "源端过滤" }),
          whereInput
        )
      : null,
    jobMode !== "export"
      ? el(
          "div",
          { className: "dm-row", style: { padding: "9px 14px" } },
          el("span", { className: "dm-muted", style: { minWidth: "82px" }, text: "目标清理条件" }),
          tgtWhereInput
        )
      : null,
    jobMode !== "export"
      ? el(
          "div",
          { className: "dm-row", style: { padding: "9px 14px" } },
          el("span", { className: "dm-muted", style: { minWidth: "82px" }, text: "合并主键" }),
          el("div", { style: { flex: "1" } }, keysBarEl)
        )
      : null
  );

  const body = el(
    "div",
    { style: { display: "flex", flexDirection: "column", gap: "12px" } },
    targetCard,
    alertsHost,
    filterKeyCard,
    jobMode === "csv_import" ? null : shardCard,
    listEl,
    el(
      "div",
      { style: { display: "flex", flexDirection: "column", gap: "8px" } },
      el(
        "div",
        { className: "dm-flex-between" },
        derivedListEl,
        el(
          "div",
          { className: "dm-flex-row" },
          el("button", {
            type: "button",
            className: "mac-btn",
            style: { fontSize: "12px" },
            text: "+ 批次列 (${biz_date})",
            onClick: () => {
              if (!derived.some((d) => d.target_column === "etl_batch_dt")) {
                derived.push({ expr: "'${biz_date}'", target_column: "etl_batch_dt", target_type: "CHAR(8)", keep: true });
                renderDerived();
                renderAlerts();
                renderKeyPills();
              }
            },
          }),
          el("button", {
            type: "button",
            className: "mac-btn",
            style: { fontSize: "12px" },
            text: "+ 常量/派生列",
            onClick: () => {
              customDerivedOpen = !customDerivedOpen;
              customDerivedBar.style.display = customDerivedOpen ? "flex" : "none";
            },
          })
        )
      ),
      customDerivedBar
    )
  );

  Modal.open({
    title:
      jobMode === "csv_import"
        ? `列映射与脱敏 · ${tablePlan.src_table}`
        : `映射、切片与脱敏 · ${tablePlan.src_schema ? `${tablePlan.src_schema}.` : ""}${tablePlan.src_table}`,
    width: "min(840px, 95vw)",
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
          const keptCount = mappings.filter((m) => m.keep !== false && String(m.target_column || "").trim()).length;
          if (keptCount + derived.filter((d) => d.keep !== false).length <= 0) {
            Toast.error("请至少保留 1 个有效同步字段");
            return;
          }
          const rawCount = Number(shardCountInput.value);
          const effTgtWhere = tgtWhereInput.value.trim();
          onSave?.({
            tgt_schema: targetSchema.trim(),
            tgt_table: targetTable.trim() || tablePlan.src_table,
            where_sql: whereInput.value.trim(),
            delete_where_sql: effTgtWhere,
            tgt_where_sql: effTgtWhere,
            key_columns: Array.from(selectedKeys),
            auto_create_target: targetMode === "new",
            mapping_source: mappingSource || "manual",
            compare_table_key: compareTableKey,
            compare_link_id: compareLinkId,
            compare_reversed: compareReversed,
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

export function openDdlPreviewSheet({ tables = [] }) {
  const list = Array.isArray(tables) ? tables : [];
  let activeIdx = 0;

  const tabsHost = el("div", { className: "dm-scope-bar", style: { borderBottom: "none", padding: "0" } });
  const metaLine = el("div", { className: "dm-muted mono" });
  const codePre = el("pre", { className: "dm-code-block", style: { maxHeight: "52vh" } });

  const getCurDdl = () => {
    const t = list[activeIdx];
    return String(t?.create_ddl || "").trim() || "-- 当前表尚未生成建表 DDL（请确认目标表映射列）";
  };

  const renderActive = () => {
    const t = list[activeIdx];
    if (list.length > 1) {
      clearEl(
        tabsHost,
        ...list.map((item, idx) =>
          el("button", {
            type: "button",
            className: `dm-scope-pill mono ${idx === activeIdx ? "is-active" : ""}`.trim(),
            text: item.tgt_table || item.src_table || item.table_key || `表 ${idx + 1}`,
            onClick: () => {
              activeIdx = idx;
              renderActive();
            },
          })
        )
      );
    }
    const tgtRef = t
      ? `${t.tgt_schema ? `${t.tgt_schema}.` : ""}${t.tgt_table || t.src_table || ""}`
      : "";
    const dialect = t?.tgt_db_type ? `方言 ${t.tgt_db_type}` : "";
    metaLine.textContent = [tgtRef, dialect].filter(Boolean).join(" · ");
    codePre.textContent = getCurDdl();
  };

  renderActive();

  const body = el(
    "div",
    { style: { display: "flex", flexDirection: "column", gap: "10px" } },
    list.length > 1 ? tabsHost : null,
    metaLine,
    codePre
  );

  const footer = [
    el("button", {
      type: "button",
      className: "mac-btn",
      text: "复制当前 DDL",
      onClick: () => {
        copyText(getCurDdl());
        Toast.success("已复制建表 DDL");
      },
    }),
  ];
  if (list.length > 1) {
    footer.push(
      el("button", {
        type: "button",
        className: "mac-btn",
        text: "复制全部 DDL",
        onClick: () => {
          const allTxt = list
            .map((t) => {
              const title = `${t.tgt_schema ? `${t.tgt_schema}.` : ""}${t.tgt_table || t.src_table || ""}`;
              return `-- ${title}\n${String(t.create_ddl || "-- 无 DDL").trim()}`;
            })
            .join("\n\n");
          copyText(allTxt);
          Toast.success(`已复制全部 ${list.length} 张表 DDL`);
        },
      })
    );
  }
  footer.push(
    el("button", {
      type: "button",
      className: "mac-btn mac-btn-primary",
      text: "关闭",
      onClick: () => Modal.close("done"),
    })
  );

  Modal.open({
    title: "建表 DDL 预览",
    width: "min(700px, 92vw)",
    body,
    footer,
  });
}

export function openAdvancedSheet({ advanced, jobMode = "db2db", onSave }) {
  const isCsvExport = jobMode === "csv_export";
  const isExport = jobMode === "export" || isCsvExport;
  const cur = {
    reader_concurrency: advanced?.reader_concurrency ?? 4,
    writer_concurrency: advanced?.writer_concurrency ?? 8,
    table_concurrency: advanced?.table_concurrency ?? 2,
    batch_size: advanced?.batch_size ?? 20000,
    chunk_bytes_mb: advanced?.chunk_bytes_mb ?? 8,
    commit_bytes_mb: advanced?.commit_bytes_mb ?? 64,
    memory_budget_mb: Math.min(32768, Math.max(128, Number(advanced?.memory_budget_mb ?? 1024))),
    disk_spill_enabled: Boolean(advanced?.disk_spill_enabled),
    disk_spill_limit_gb: Math.min(512, Math.max(8, Number(advanced?.disk_spill_limit_gb ?? 128))),
    drop_indexes: advanced?.drop_indexes !== false,
    null_fallback_shard: advanced?.null_fallback_shard !== false,
    lag_limit_ms: advanced?.lag_limit_ms ?? 5000,
    truncate_method: advanced?.truncate_method === "delete" ? "delete" : "truncate",
    recreate_inherit_keys: advanced?.recreate_inherit_keys !== false,
    ...(advanced?.upsert_conflict_mode ? { upsert_conflict_mode: advanced.upsert_conflict_mode } : {}),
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

  const makeToggleRow = (label, key, onChange) => {
    const sw = el("button", {
      type: "button",
      className: `dm-switch ${cur[key] ? "is-on" : ""}`,
      onClick: () => {
        cur[key] = !cur[key];
        sw.classList.toggle("is-on", cur[key]);
        onChange?.(cur[key]);
      },
    });
    return el("div", { className: "dm-row" }, el("span", { className: "dm-title-sm", text: label }), sw);
  };

  const spillLimitRow = makeNumRow("硬盘中转空间上限", "disk_spill_limit_gb", 8, 512, 8, " GB");
  const syncSpillLimitState = (on) => {
    spillLimitRow.style.opacity = on ? "1" : "0.45";
    const rng = spillLimitRow.querySelector("input");
    if (rng) rng.disabled = !on;
  };
  syncSpillLimitState(cur.disk_spill_enabled);

  const truncSeg = el("div", { className: "dm-seg" });
  const renderTruncSeg = () => {
    clearEl(
      truncSeg,
      ...[
        ["truncate", "TRUNCATE 极速"],
        ["delete", "DELETE 事务"],
      ].map(([mid, mlbl]) =>
        el("button", {
          type: "button",
          className: `dm-seg-btn ${cur.truncate_method === mid ? "is-active" : ""}`.trim(),
          text: mlbl,
          onClick: () => {
            cur.truncate_method = mid;
            renderTruncSeg();
          },
        })
      )
    );
  };
  renderTruncSeg();

  const cardRows = [
    makeNumRow("源端读取并发 (R)", "reader_concurrency", 1, 16, 1, " 路"),
    isCsvExport ? null : makeNumRow("目标写入并发 (W)", "writer_concurrency", 1, 24, 1, " 路"),
    makeNumRow("多表并行度", "table_concurrency", 1, 8, 1, " 表"),
    makeNumRow("单块传输大小", "chunk_bytes_mb", 1, 32, 1, " MB"),
    isCsvExport ? null : makeNumRow("持久化提交窗口 (DWS/PG)", "commit_bytes_mb", 8, 256, 8, " MB"),
    makeNumRow("本机内存配额上限", "memory_budget_mb", 128, 32768, 128, " MB"),
    isCsvExport ? null : makeToggleRow("内存满后启用硬盘临时中转", "disk_spill_enabled", syncSpillLimitState),
    isCsvExport ? null : spillLimitRow,
    isCsvExport ? null : makeNumRow("非 COPY 模式批大小", "batch_size", 1000, 50000, 1000, " 行"),
    isExport ? null : el("div", { className: "dm-row" }, el("span", { className: "dm-title-sm", text: "清表重灌方式" }), truncSeg),
    isExport ? null : makeToggleRow("删表重建继承主键与分布键", "recreate_inherit_keys"),
    isCsvExport ? null : makeToggleRow("导入前合并备份并临时卸载二级索引", "drop_indexes"),
    makeToggleRow("默认开启空值兜底分片 (IS NULL 防漏数)", "null_fallback_shard"),
  ].filter(Boolean);

  const card = el("div", { className: "dm-card dm-list" }, ...cardRows);

  Modal.open({
    title: isCsvExport ? "导出性能调优" : "高级调优与护栏参数",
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

function buildLocalDiagnosticPlainText(report, scope = "all") {
  const r = report || {};
  const summary = r.summary || {};
  const meta = summary.job_meta || {};
  const onlyIssues = scope === "slow_errors";
  const diag =
    r.diagnostic_trace && r.diagnostic_trace.enabled
      ? r.diagnostic_trace
      : summary.diagnostic_summary && summary.diagnostic_summary.enabled
      ? summary.diagnostic_summary
      : null;
  const errs = Array.isArray(summary.error_details) ? summary.error_details : [];
  const shards = Array.isArray(summary.failed_shards_detail) ? summary.failed_shards_detail : [];
  const logs = Array.isArray(summary.logs) ? summary.logs : [];
  const lines = [
    `Data.O.G 数据迁移详细诊断摘要 (${onlyIssues ? "仅慢动作与报错" : "全量明细"})`,
    `回执/作业: ${r.receipt_id || "-"} / ${r.job_id || "-"}`,
    `状态: ${r.status || "-"} · 引擎: ${r.engine_used || "-"} · 耗时: ${Number(r.elapsed_ms || 0).toLocaleString()} ms`,
    `链路: ${r.source_label || "-"} -> ${r.target_label || "-"}`,
  ];
  if (meta.write_mode || meta.src_db_type) {
    lines.push(
      `配置: ${meta.src_db_type || "-"} -> ${meta.tgt_db_type || "-"} · 策略=${meta.write_mode || "-"} · 并发=读${meta.reader_concurrency || "-"}/写${meta.writer_concurrency || "-"}/表${meta.table_concurrency || "-"}`
    );
  }
  if (diag) {
    const findings = Array.isArray(diag.findings) ? diag.findings : [];
    if (findings.length) {
      lines.push("");
      lines.push(`=== 性能瓶颈剖析 (${findings.length} 项) ===`);
      findings.forEach((f, i) => {
        lines.push(`#${i + 1} [${String(f.severity || "info").toUpperCase()}] ${f.title || ""}`);
        if (f.evidence) lines.push(`  依据: ${f.evidence}`);
        if (f.suggestion) lines.push(`  建议: ${f.suggestion}`);
      });
    }
    const slowOps = Array.isArray(diag.top_slow_ops) ? diag.top_slow_ops.slice(0, 15) : [];
    if (slowOps.length) {
      lines.push("");
      lines.push(`=== 最慢底层动作 Top ${slowOps.length} ===`);
      slowOps.forEach((op, i) => {
        lines.push(
          `#${i + 1} ${Number(op.duration_ms || 0).toLocaleString()}ms [${String(op.source || "").toUpperCase()}/${op.op || ""}] ${op.table_key || ""} ${op.shard_label || ""} - ${op.message || ""}`
        );
        if (op.sql) lines.push(`  SQL: ${op.sql}`);
      });
    }
  }
  lines.push("");
  lines.push(`=== 异常诊断 (${errs.length} 项) ===`);
  if (!errs.length) {
    lines.push("无异常记录。");
  } else {
    errs.forEach((ed, idx) => {
      lines.push(
        `#${idx + 1} [${ed.category || "执行异常"}] [${ed.stage_label || ed.stage || "-"}]` +
          (ed.sqlstate ? ` [SQLSTATE=${ed.sqlstate}]` : "") +
          (ed.table_key ? ` 表=${ed.table_key}` : "") +
          (ed.shard_label ? ` 分片=${ed.shard_label}` : "")
      );
      lines.push(`  错误: ${ed.message || ""}`);
      if (ed.db_detail) lines.push(`  数据库诊断: ${ed.db_detail}`);
      if (ed.cause) lines.push(`  底层原因: ${ed.cause}`);
      if (ed.hint) lines.push(`  建议: ${ed.hint}`);
      if (ed.sql) lines.push(`  SQL: ${ed.sql}`);
    });
  }
  if (shards.length) {
    lines.push("");
    lines.push(`=== 失败分片 (${shards.length} 片) ===`);
    for (const sh of shards) {
      lines.push(
        `- ${sh.table_key || "-"} · ${sh.shard_label || sh.label || `#${sh.shard_idx ?? ""}`}` +
          (sh.partition_name ? ` · 分区=${sh.partition_name}` : "") +
          (sh.predicate_sql ? ` · 条件=${sh.predicate_sql}` : "") +
          ` -> ${sh.error_msg || ""}`
      );
    }
  }
  const filteredLogs = onlyIssues
    ? logs.filter((e) => ["ERROR", "WARN"].includes(String(e?.level || "INFO").toUpperCase()))
    : logs;
  if (filteredLogs.length) {
    lines.push("");
    lines.push(`=== 执行时间线 (${filteredLogs.length} 条) ===`);
    for (const entry of filteredLogs) {
      const scopeStr = [entry.table_key, entry.shard_label].filter(Boolean).join(" / ");
      lines.push(
        `[${entry.ts || ""}] [${entry.level || "INFO"}] [${entry.stage_label || entry.stage || ""}]` +
          (scopeStr ? ` [${scopeStr}]` : "") +
          ` ${entry.message || ""}`
      );
      if (entry.detail) lines.push(`    详情: ${entry.detail}`);
    }
  }
  return lines.join("\n");
}

function normalizeReportPayload(raw) {
  if (!raw || typeof raw !== "object") {
    return {
      receipt_id: "",
      job_id: "",
      status: "",
      engine_used: "",
      source_label: "",
      target_label: "",
      elapsed_ms: 0,
      summary: { tables: [], error_details: [], failed_shards_detail: [], logs: [], fallback_reasons: [], sidecar_stderr: [] },
    };
  }
  // 兼容直接传入 jobSnap（无 summary 包裹）或 receipt 对象
  if (raw.summary && typeof raw.summary === "object") {
    return raw;
  }
  const tables = Array.isArray(raw.table_states) ? raw.table_states : [];
  const shards = Array.isArray(raw.shards) ? raw.shards : [];
  const failedShards = Array.isArray(raw.failed_shards_detail)
    ? raw.failed_shards_detail
    : shards.filter((s) => s && s.status === "failed");
  const errDetails = Array.isArray(raw.error_details) ? [...raw.error_details] : [];
  if (!errDetails.length && raw.error_msg) {
    errDetails.push({
      stage: "unknown",
      stage_label: "执行异常",
      category: "执行异常",
      message: String(raw.error_msg),
      hint: "可导出详细诊断日志或展开下方表/分片明细排查。",
    });
  }
  return {
    receipt_id: raw.receipt?.receipt_id || "",
    job_id: raw.job_id || "",
    status: raw.status || "",
    engine_used: raw.engine_used || "",
    source_label: raw.src_label || raw.source_label || "",
    target_label: raw.tgt_label || raw.target_label || "",
    elapsed_ms: Number(raw.elapsed_ms || 0),
    created_at: raw.finished_at || raw.started_at || "",
    diagnostic_trace: raw.diagnostic_trace || null,
    summary: {
      diagnostic_mode: Boolean(raw.diagnostic_mode || raw.receipt?.summary?.diagnostic_mode),
      diagnostic_summary: raw.diagnostic_summary || raw.receipt?.summary?.diagnostic_summary || null,
      job_meta: raw.job_meta || {
        job_mode: raw.job_mode || "",
        write_mode: raw.write_mode || "",
        perf_preset: raw.perf_preset || "",
        diagnostic_mode: Boolean(raw.diagnostic_mode),
        started_at: raw.started_at || "",
        finished_at: raw.finished_at || "",
      },
      total_tables: raw.total_tables ?? tables.length,
      done_tables: raw.done_tables ?? 0,
      total_shards: raw.total_shards ?? shards.length,
      done_shards: raw.done_shards ?? 0,
      failed_shards: raw.failed_shards ?? failedShards.length,
      total_rows: raw.rows_done ?? 0,
      tables,
      errors: raw.error_msg ? [raw.error_msg] : [],
      error_details: errDetails,
      failed_shards_detail: failedShards,
      fallback_reasons: Array.isArray(raw.fallback_reasons) ? raw.fallback_reasons : [],
      logs: Array.isArray(raw.logs) ? raw.logs : [],
      sidecar_stderr: Array.isArray(raw.sidecar_stderr) ? raw.sidecar_stderr : [],
    },
  };
}

export function openDiagnosticLogSheet({
  jobId = "",
  receiptId = "",
  initialReport = null,
  focusTable = "",
  initialTab = "",
} = {}) {
  let report = normalizeReportPayload(initialReport);
  let activeTableFilter = String(focusTable || "").trim();
  let logLevelFilter = "ALL"; // ALL | SLOW | WARN_ERR | ERROR
  let timelineMode = "trace"; // trace | logs
  let logSearch = "";
  let traceLimit = 250;
  let exportScope = "all"; // all | slow_errors
  let loadingRemote = Boolean(jobId || receiptId);
  let closed = false;

  const getDiagData = () => {
    if (report.diagnostic_trace && report.diagnostic_trace.enabled) return report.diagnostic_trace;
    const ds = report.summary?.diagnostic_summary;
    if (ds && ds.enabled) return ds;
    return null;
  };

  const getErrDetails = () => {
    const summary = report.summary || {};
    const list = Array.isArray(summary.error_details) ? [...summary.error_details] : [];
    if (!list.length && Array.isArray(summary.errors) && summary.errors.length) {
      for (const e of summary.errors) {
        if (String(e || "").trim()) {
          list.push({
            stage: "unknown",
            stage_label: "执行异常",
            category: "执行异常",
            message: String(e),
            hint: "",
          });
        }
      }
    }
    if (!list.length && summary.reason) {
      list.push({
        stage: "prepare",
        stage_label: "安全护栏拦截",
        category: "写入保护拦截",
        message: String(summary.reason),
        hint: "请先在顶栏「环境写锁」中确认目标环境并临时解锁写入。",
      });
    }
    return list;
  };

  const hasInitialDiag = Boolean(getDiagData() || report.summary?.diagnostic_mode);
  let activeTab =
    initialTab ||
    (getErrDetails().length > 0 ? "errors" : hasInitialDiag ? "perf" : "timeline"); // perf | errors | timeline | artifacts

  const tabBar = el("div", { className: "dm-seg" });
  const metaLine = el("div", { className: "dm-muted tnum", style: { fontSize: "12px" } });
  const contentHost = el("div", { className: "dm-diag-scroll" });

  const renderTabs = () => {
    const diag = getDiagData();
    const errCnt = getErrDetails().length;
    const traceCnt = Array.isArray(diag?.trace_events) ? diag.trace_events.length : Number(diag?.counts?.trace_events || 0);
    const logCnt = (report.summary?.logs || []).length;
    const failedShCnt = (report.summary?.failed_shards_detail || []).length;
    const items = [];
    if (diag || report.summary?.diagnostic_mode) {
      items.push(["perf", "性能剖析"]);
    }
    items.push(["errors", errCnt ? `异常诊断 (${errCnt})` : "异常诊断"]);
    items.push([
      "timeline",
      traceCnt ? `底层轨迹 (${traceCnt})` : logCnt ? `执行时间线 (${logCnt})` : "执行时间线",
    ]);
    items.push(["artifacts", failedShCnt ? `分片与 SQL (${failedShCnt})` : "分片与 SQL"]);
    if (!items.some(([id]) => id === activeTab)) {
      activeTab = items[0][0];
    }
    clearEl(
      tabBar,
      ...items.map(([id, label]) =>
        el("button", {
          type: "button",
          className: `dm-seg-btn ${activeTab === id ? "is-active" : ""}`.trim(),
          text: label,
          onClick: () => {
            activeTab = id;
            renderTabs();
            renderContent();
          },
        })
      )
    );
  };

  const renderMetaLine = () => {
    const meta = report.summary?.job_meta || {};
    const diag = getDiagData();
    const parts = [
      report.receipt_id || report.job_id || "-",
      `${report.source_label || "-"} → ${report.target_label || "-"}`,
      report.engine_used || "-",
    ];
    if (diag) parts.push(`诊断阈值 ≥${diag.slow_threshold_ms || 1000}ms`);
    if (meta.write_mode) parts.push(`策略 ${meta.write_mode}`);
    if (meta.reader_concurrency || meta.writer_concurrency) {
      parts.push(`并发 R${meta.reader_concurrency || "-"}/W${meta.writer_concurrency || "-"}/T${meta.table_concurrency || "-"}`);
    }
    if (loadingRemote) parts.push("正在加载完整轨迹...");
    metaLine.textContent = parts.join(" · ");
  };

  const renderPerfTab = () => {
    const diag = getDiagData();
    if (!diag) {
      contentHost.appendChild(
        el(
          "div",
          { className: "dm-card dm-card-pad", style: { textAlign: "center", padding: "28px 16px" } },
          el("div", { className: "dm-title-sm", text: loadingRemote ? "正在读取底层诊断轨迹..." : "本次任务未开启底层诊断模式" }),
          el("div", {
            className: "dm-muted",
            style: { marginTop: "6px" },
            text: "点击顶栏「诊断模式」开启后，新迁移与续跑任务将自动记录全链路耗时剖析。",
          })
        )
      );
      return;
    }

    const counts = diag.counts || {};
    const peaks = diag.peaks || {};
    const env = diag.environment || {};

    // 1. 核心诊断 KPI
    contentHost.appendChild(
      el(
        "div",
        { className: "dm-kpi-grid" },
        [
          ["采集事件", `${Number(counts.trace_events || 0).toLocaleString()} 条`],
          ["慢动作", `${Number(counts.slow_events || 0)} 项`],
          ["重试 / 降级", `${Number(counts.retries || 0)} / ${Number(counts.fallbacks || 0)}`],
          [
            "峰值 RSS / 缓冲",
            `${Number(peaks.rss_mb || 0).toFixed(0)} / ${Number(peaks.buffer_mb || 0).toFixed(0)} MB`,
          ],
        ].map(([lbl, val]) =>
          el(
            "div",
            { className: "dm-kpi-tile" },
            el("div", { className: "dm-kpi-val tnum", style: { fontSize: "14px" }, text: val }),
            el("div", { className: "dm-kpi-lbl", text: lbl })
          )
        )
      )
    );

    if (env.os || env.cpu_count) {
      contentHost.appendChild(
        el("div", {
          className: "dm-muted mono tnum",
          style: { fontSize: "11.5px", padding: "0 2px" },
          text: `环境：${env.os || "-"} ${env.arch || ""} · ${env.cpu_count || "-"} CPU · ${env.host_ram_mb || "-"} MB RAM · Sidecar ${env.sidecar_version || "内置"}${Number(peaks.total_spill_chunks || 0) > 0 ? ` · 盘中转 ${peaks.total_spill_chunks} 块 (${fmtBytesCompact(peaks.total_spilled_bytes)})` : ""}`,
        })
      );
    }

    // 2. 自动瓶颈结论
    const findings = Array.isArray(diag.findings) ? diag.findings : [];
    if (findings.length) {
      for (const fd of findings) {
        const sev = String(fd.severity || "info").toLowerCase();
        const tagCls = sev === "high" ? "dm-tag-prod" : sev === "medium" ? "dm-tag-uat" : "dm-tag-info";
        contentHost.appendChild(
          el(
            "div",
            { className: `dm-perf-finding is-${sev}` },
            el(
              "div",
              { className: "dm-flex-row" },
              el("span", { className: `dm-tag ${tagCls}`, text: sev === "high" ? "高优瓶颈" : sev === "medium" ? "瓶颈提醒" : "运行结论" }),
              el("span", { className: "dm-title-sm", text: fd.title || "" }),
              fd.code ? el("span", { className: "dm-tag dm-tag-muted mono", text: fd.code }) : null
            ),
            fd.evidence ? el("div", { className: "dm-muted", text: fd.evidence }) : null,
            fd.suggestion ? el("div", { className: "dm-diag-hint", text: `建议：${fd.suggestion}` }) : null
          )
        );
      }
    }

    // 3. 阶段耗时分布
    const phases = Array.isArray(diag.phase_breakdown) ? diag.phase_breakdown : [];
    if (phases.length) {
      const pCard = el("div", { className: "dm-card dm-list" });
      pCard.appendChild(
        el("div", { className: "dm-compare-group-hd" }, el("span", { className: "dm-title-sm", text: "阶段耗时分布（多线程累计）" }))
      );
      const tbl = el(
        "table",
        { className: "dm-diag-table" },
        el(
          "thead",
          {},
          el(
            "tr",
            {},
            el("th", { text: "阶段" }),
            el("th", { className: "num", text: "次数" }),
            el("th", { className: "num", text: "累计耗时" }),
            el("th", { text: "占比" }),
            el("th", { className: "num", text: "最大单次" }),
            el("th", { className: "num", text: "慢/错" })
          )
        ),
        el(
          "tbody",
          {},
          ...phases.map((pr) => {
            const pct = Math.max(0, Math.min(100, Number(pr.pct_share || 0)));
            return el(
              "tr",
              {},
              el("td", { text: pr.stage_label || pr.stage || "-" }),
              el("td", { className: "num", text: Number(pr.count || 0).toLocaleString() }),
              el("td", { className: "num", text: `${Number(pr.total_ms || 0).toLocaleString()} ms` }),
              el(
                "td",
                {},
                el(
                  "div",
                  { className: "dm-perf-bar-wrap tnum" },
                  el("div", { className: "dm-perf-bar-track" }, el("div", { className: "dm-perf-bar-fill", style: { width: `${pct.toFixed(1)}%` } })),
                  el("span", { className: "dm-muted", text: `${pct.toFixed(1)}%` })
                )
              ),
              el("td", { className: "num", text: `${Number(pr.max_ms || 0).toLocaleString()} ms` }),
              el("td", { className: "num", text: `${Number(pr.slow_count || 0)} / ${Number(pr.error_count || 0)}` })
            );
          })
        )
      );
      pCard.appendChild(el("div", { className: "dm-diag-table-wrap" }, tbl));
      contentHost.appendChild(pCard);
    }

    // 4. 最慢分片 Top 排行
    const slowShards = (Array.isArray(diag.top_slow_shards) ? diag.top_slow_shards : diag.shard_profiles || []).slice(0, 15);
    if (slowShards.length) {
      const shCard = el("div", { className: "dm-card dm-list" });
      shCard.appendChild(
        el("div", { className: "dm-compare-group-hd" }, el("span", { className: "dm-title-sm", text: `最慢分片拆解 (Top ${slowShards.length})` }))
      );
      const tbl = el(
        "table",
        { className: "dm-diag-table" },
        el(
          "thead",
          {},
          el(
            "tr",
            {},
            el("th", { text: "表 / 分片" }),
            el("th", { text: "状态" }),
            el("th", { className: "num", text: "总耗时" }),
            el("th", { className: "num", text: "连/读/写/提交 (ms)" }),
            el("th", { className: "num", text: "反压/锁/中转 (ms)" }),
            el("th", { className: "num", text: "重试" }),
            el("th", { className: "num", text: "行数" })
          )
        ),
        el(
          "tbody",
          {},
          ...slowShards.map((sp) => {
            const connMs = Number(sp.connect_ms || 0) + Number(sp.pool_wait_ms || 0);
            const spillMs = Number(sp.spill_write_ms || 0) + Number(sp.spill_read_ms || 0);
            const stOk = sp.status === "done";
            return el(
              "tr",
              {},
              el("td", { className: "mono", text: `${sp.table_key || "-"} / ${sp.label || `#${sp.shard_idx ?? ""}`}` }),
              el("td", {}, el("span", { className: `dm-tag ${stOk ? "dm-tag-ok" : "dm-tag-prod"}`, text: sp.status || "-" })),
              el("td", { className: "num", style: { fontWeight: "600" }, text: `${Number(sp.elapsed_ms || 0).toLocaleString()} ms` }),
              el("td", { className: "num mono", text: `${connMs} / ${Number(sp.read_ms || 0)} / ${Number(sp.write_ms || 0)} / ${Number(sp.commit_ms || 0)}` }),
              el("td", { className: "num mono", text: `${Number(sp.backpressure_wait_ms || 0)} / ${Number(sp.lock_wait_ms || 0)} / ${spillMs}` }),
              el("td", { className: "num", text: String(Number(sp.retries || 0)) }),
              el("td", { className: "num", text: Number(sp.rows_done || 0).toLocaleString() })
            );
          })
        )
      );
      shCard.appendChild(el("div", { className: "dm-diag-table-wrap" }, tbl));
      contentHost.appendChild(shCard);
    }

    // 5. 最慢底层动作 Top 排行
    const slowOps = (Array.isArray(diag.top_slow_ops) ? diag.top_slow_ops : []).slice(0, 20);
    if (slowOps.length) {
      const opCard = el("div", { className: "dm-card dm-list" });
      opCard.appendChild(
        el("div", { className: "dm-compare-group-hd" }, el("span", { className: "dm-title-sm", text: `最慢底层动作 (Top ${slowOps.length})` }))
      );
      for (const opEv of slowOps) {
        const durMs = Number(opEv.duration_ms || 0);
        const scopeStr = [opEv.table_key, opEv.shard_label].filter(Boolean).join(" / ");
        opCard.appendChild(
          el(
            "div",
            { className: `dm-log-item ${opEv.level === "ERROR" ? "is-err" : opEv.slow ? "is-warn" : ""}`.trim() },
            el(
              "div",
              { className: "dm-flex-row", style: { gap: "6px" } },
              el("span", { className: `dm-tag tnum ${opEv.slow ? "dm-tag-uat" : "dm-tag-info"}`, text: `${durMs.toLocaleString()} ms` }),
              el("span", { className: "dm-tag dm-tag-muted mono", text: `${String(opEv.source || "py").toUpperCase()}/${opEv.op || ""}` }),
              scopeStr ? el("span", { className: "mono dm-muted", style: { fontSize: "11.5px" }, text: scopeStr }) : null,
              Number(opEv.rows || 0) > 0 ? el("span", { className: "dm-muted tnum", style: { fontSize: "11px" }, text: `${Number(opEv.rows).toLocaleString()} 行` }) : null,
              Number(opEv.bytes || 0) > 0 ? el("span", { className: "dm-muted tnum", style: { fontSize: "11px" }, text: fmtBytesCompact(opEv.bytes) }) : null
            ),
            el("div", { className: "dm-log-msg", text: opEv.message || "" }),
            opEv.sql
              ? el("details", { className: "dm-details" }, el("summary", { text: "查看 SQL 预览" }), el("pre", { className: "dm-code-block", text: opEv.sql }))
              : null
          )
        );
      }
      contentHost.appendChild(opCard);
    }
  };

  const renderErrorsTab = () => {
    const allErrs = getErrDetails();
    const filtered = activeTableFilter
      ? allErrs.filter((ed) => {
          const tk = String(ed.table_key || "").toLowerCase();
          return !tk || tk === activeTableFilter.toLowerCase();
        })
      : allErrs;

    if (activeTableFilter) {
      contentHost.appendChild(
        el(
          "div",
          { className: "dm-flex-between", style: { marginBottom: "8px" } },
          el("span", { className: "dm-tag dm-tag-info mono", text: `聚焦表：${activeTableFilter}` }),
          el("button", {
            type: "button",
            className: "mac-btn",
            style: { padding: "2px 9px", fontSize: "11.5px" },
            text: "显示全部表",
            onClick: () => {
              activeTableFilter = "";
              renderContent();
            },
          })
        )
      );
    }

    if (!filtered.length) {
      contentHost.appendChild(
        el(
          "div",
          { className: "dm-card dm-card-pad", style: { textAlign: "center", padding: "28px 16px" } },
          el("div", { className: "dm-title-sm", text: "本次作业无执行异常" }),
          el("div", { className: "dm-muted", style: { marginTop: "4px" }, text: "可切换至「性能剖析」或「底层轨迹」查看详细耗时分布。" })
        )
      );
      return;
    }

    filtered.forEach((ed, idx) => {
      const badges = [
        el("span", { className: "dm-tag dm-tag-prod", text: ed.category || "执行异常" }),
        el("span", { className: "dm-tag dm-tag-muted", text: ed.stage_label || ed.stage || "执行异常" }),
      ];
      if (ed.sqlstate) badges.push(el("span", { className: "dm-tag dm-tag-uat mono", text: ed.sqlstate }));
      if (ed.error_type) badges.push(el("span", { className: "dm-tag dm-tag-muted mono", text: ed.error_type }));

      const scopeParts = [];
      if (ed.table_key) scopeParts.push(ed.tgt_key ? `${ed.table_key} → ${ed.tgt_key}` : ed.table_key);
      if (ed.shard_label) scopeParts.push(`分片 ${ed.shard_label}`);
      if (ed.partition_name) scopeParts.push(`分区 ${ed.partition_name}`);
      if (ed.ts) scopeParts.push(ed.ts);
      if (Number(ed.rows_read || 0) > 0 || Number(ed.rows_done || 0) > 0) {
        scopeParts.push(`已读 ${Number(ed.rows_read || 0).toLocaleString()} / 已写 ${Number(ed.rows_done || 0).toLocaleString()} 行`);
      }
      if (Number(ed.elapsed_ms || 0) > 0) scopeParts.push(`${Number(ed.elapsed_ms).toLocaleString()} ms`);

      const card = el(
        "div",
        { className: "dm-diag-card" },
        el("div", { className: "dm-flex-row" }, el("span", { className: "dm-title-sm tnum", text: `#${idx + 1}` }), ...badges),
        scopeParts.length ? el("div", { className: "dm-muted mono tnum", style: { fontSize: "11.5px" }, text: scopeParts.join(" · ") }) : null,
        ed.predicate_sql
          ? el("div", { className: "dm-muted mono", style: { fontSize: "11.5px" }, text: `分片条件：${ed.predicate_sql}` })
          : null,
        el("pre", { className: "dm-code-block dm-code-err", text: ed.message || "" }),
        ed.db_detail
          ? el("div", { className: "dm-diag-kv" }, el("b", { text: "数据库诊断：" }), el("span", { text: ed.db_detail }))
          : null,
        ed.cause
          ? el("div", { className: "dm-diag-kv" }, el("b", { text: "底层原因：" }), el("span", { text: ed.cause }))
          : null,
        ed.hint
          ? el("div", { className: "dm-diag-hint" }, el("b", { text: "排查建议：" }), el("span", { text: ed.hint }))
          : null
      );

      if (ed.sql) {
        card.appendChild(
          el(
            "details",
            { className: "dm-details", open: true },
            el("summary", { text: "关联失败 SQL" }),
            el("pre", { className: "dm-code-block", text: ed.sql })
          )
        );
      }
      if (ed.traceback_tail) {
        card.appendChild(
          el(
            "details",
            { className: "dm-details" },
            el("summary", { text: "调用栈尾部" }),
            el("pre", { className: "dm-code-block", text: ed.traceback_tail })
          )
        );
      }
      contentHost.appendChild(card);
    });
  };

  const renderTimelineTab = () => {
    const diag = getDiagData();
    const traceEvents = Array.isArray(diag?.trace_events) ? diag.trace_events : [];
    const rawLogs = Array.isArray(report.summary?.logs) ? report.summary.logs : [];
    const hasTraces = traceEvents.length > 0;
    if (!hasTraces && timelineMode === "trace") {
      timelineMode = "logs";
    }

    const modeSwitch = hasTraces
      ? el(
          "div",
          { className: "dm-seg" },
          [
            ["trace", `底层轨迹 (${traceEvents.length})`],
            ["logs", `作业日志 (${rawLogs.length})`],
          ].map(([md, lbl]) =>
            el("button", {
              type: "button",
              className: `dm-seg-btn ${timelineMode === md ? "is-active" : ""}`.trim(),
              text: lbl,
              onClick: () => {
                timelineMode = md;
                traceLimit = 250;
                renderContent();
              },
            })
          )
        )
      : null;

    const filterBtns = [
      ["ALL", "全部"],
      ...(timelineMode === "trace" ? [["SLOW", "仅慢动作"]] : []),
      ["WARN_ERR", "告警+错误"],
      ["ERROR", "仅错误"],
    ];

    const toolbar = el(
      "div",
      { className: "dm-flex-between", style: { marginBottom: "8px" } },
      el(
        "div",
        { className: "dm-flex-row" },
        modeSwitch,
        el(
          "div",
          { className: "dm-seg" },
          filterBtns.map(([lv, lbl]) =>
            el("button", {
              type: "button",
              className: `dm-seg-btn ${logLevelFilter === lv ? "is-active" : ""}`.trim(),
              text: lbl,
              onClick: () => {
                logLevelFilter = lv;
                renderContent();
              },
            })
          )
        )
      ),
      el("input", {
        type: "search",
        className: "mac-input",
        placeholder: "过滤动作/表名/关键字...",
        value: logSearch,
        style: { width: "200px", padding: "4px 9px", fontSize: "12px" },
        onInput: (e) => {
          logSearch = e.target.value.trim().toLowerCase();
          renderRowsOnly();
        },
      })
    );

    const listWrap = el("div", { className: "dm-card dm-list dm-log-list" });
    const renderRowsOnly = () => {
      clearEl(listWrap);
      const sourceList = timelineMode === "trace" && hasTraces ? traceEvents : rawLogs;
      const visible = sourceList.filter((entry) => {
        const lv = String(entry?.level || "INFO").toUpperCase();
        if (logLevelFilter === "SLOW" && !entry?.slow) return false;
        if (logLevelFilter === "ERROR" && lv !== "ERROR") return false;
        if (logLevelFilter === "WARN_ERR" && lv !== "ERROR" && lv !== "WARN") return false;
        if (logSearch) {
          const hay = `${entry.ts || ""} ${lv} ${entry.source || ""} ${entry.op || ""} ${entry.stage_label || ""} ${entry.table_key || ""} ${entry.shard_label || ""} ${entry.message || ""} ${entry.detail || ""} ${entry.sql || ""}`.toLowerCase();
          if (!hay.includes(logSearch)) return false;
        }
        return true;
      });
      if (!visible.length) {
        listWrap.appendChild(
          el("div", {
            className: "dm-card-pad dm-muted",
            style: { textAlign: "center" },
            text: sourceList.length ? "当前筛选条件下无匹配记录" : "暂无时间线记录",
          })
        );
        return;
      }
      const slice = visible.slice(0, traceLimit);
      for (const entry of slice) {
        const lv = String(entry.level || "INFO").toUpperCase();
        const lvCls = lv === "ERROR" ? "dm-tag-prod" : lv === "WARN" ? "dm-tag-uat" : "dm-tag-muted";
        const scopeStr = [entry.table_key, entry.shard_label].filter(Boolean).join(" / ");
        const durMs = Number(entry.duration_ms || 0);
        const item = el(
          "div",
          { className: `dm-log-item ${lv === "ERROR" ? "is-err" : lv === "WARN" || entry.slow ? "is-warn" : ""}`.trim() },
          el(
            "div",
            { className: "dm-flex-row", style: { gap: "6px" } },
            el("span", { className: "mono dm-muted tnum", style: { fontSize: "11px" }, text: entry.ts || "" }),
            el("span", { className: `dm-tag ${lvCls}`, text: lv }),
            entry.source
              ? el("span", {
                  className: `dm-tag mono ${entry.source === "rust" ? "dm-tag-ok" : "dm-tag-info"}`,
                  text: String(entry.source).toUpperCase(),
                })
              : null,
            entry.op
              ? el("span", { className: "dm-tag dm-tag-muted mono", text: entry.op })
              : el("span", { className: "dm-tag dm-tag-muted", text: entry.stage_label || entry.stage || "" }),
            durMs > 0
              ? el("span", {
                  className: `dm-tag tnum ${entry.slow ? "dm-tag-uat" : "dm-tag-muted"}`,
                  text: `${durMs.toLocaleString()} ms${entry.slow ? " 慢" : ""}`,
                })
              : null,
            scopeStr ? el("span", { className: "mono dm-muted", style: { fontSize: "11.5px" }, text: scopeStr }) : null,
            entry.sqlstate ? el("span", { className: "dm-tag dm-tag-uat mono", text: entry.sqlstate }) : null
          ),
          el("div", { className: "dm-log-msg", text: entry.message || "" }),
          entry.detail ? el("div", { className: "dm-muted mono", style: { fontSize: "11.5px" }, text: entry.detail }) : null,
          entry.hint ? el("div", { className: "dm-diag-hint", text: `建议：${entry.hint}` }) : null,
          entry.sql
            ? el("details", { className: "dm-details" }, el("summary", { text: "查看 SQL 预览" }), el("pre", { className: "dm-code-block", text: entry.sql }))
            : null
        );
        listWrap.appendChild(item);
      }
      if (visible.length > slice.length) {
        listWrap.appendChild(
          el(
            "div",
            { className: "dm-card-pad", style: { textAlign: "center" } },
            el("button", {
              type: "button",
              className: "mac-btn",
              text: `加载更多 (已显 ${slice.length} / ${visible.length})`,
              onClick: () => {
                traceLimit += 300;
                renderRowsOnly();
              },
            })
          )
        );
      }
    };
    renderRowsOnly();
    contentHost.append(toolbar, listWrap);
  };

  const renderArtifactsTab = () => {
    const failedShards = Array.isArray(report.summary?.failed_shards_detail) ? report.summary.failed_shards_detail : [];
    const fallbacks = Array.isArray(report.summary?.fallback_reasons) ? report.summary.fallback_reasons : [];
    const stderrs = Array.isArray(report.summary?.sidecar_stderr) ? report.summary.sidecar_stderr : [];
    const tables = Array.isArray(report.summary?.tables) ? report.summary.tables : [];

    if (failedShards.length) {
      const shCard = el("div", { className: "dm-card dm-list" });
      shCard.appendChild(
        el("div", { className: "dm-compare-group-hd" }, el("span", { className: "dm-title-sm", text: `失败分片明细 (${failedShards.length})` }))
      );
      for (const sh of failedShards) {
        const cond = [sh.partition_name ? `分区 ${sh.partition_name}` : "", sh.predicate_sql || ""].filter(Boolean).join(" · ");
        shCard.appendChild(
          el(
            "div",
            { className: "dm-row", style: { flexDirection: "column", alignItems: "stretch", gap: "4px", padding: "10px 14px" } },
            el(
              "div",
              { className: "dm-flex-between" },
              el("span", { className: "mono dm-title-sm", text: `${sh.table_key || "-"} · ${sh.shard_label || sh.label || `#${sh.shard_idx ?? ""}`}` }),
              el("span", { className: "dm-muted tnum", text: `已写 ${Number(sh.rows_done || 0).toLocaleString()} 行 · ${Number(sh.elapsed_ms || 0).toLocaleString()} ms` })
            ),
            cond ? el("div", { className: "mono dm-muted", style: { fontSize: "11.5px" }, text: cond }) : null,
            sh.error_msg ? el("div", { className: "mono", style: { fontSize: "12px", color: "var(--status-danger)" }, text: sh.error_msg }) : null
          )
        );
      }
      contentHost.appendChild(shCard);
    }

    if (fallbacks.length || stderrs.length) {
      const fbCard = el("div", { className: "dm-card dm-card-pad", style: { display: "flex", flexDirection: "column", gap: "6px" } });
      fbCard.appendChild(el("div", { className: "dm-title-sm", text: "引擎降级与 Sidecar 诊断输出" }));
      for (const fb of fallbacks) {
        fbCard.appendChild(el("div", { className: "dm-muted mono", style: { fontSize: "12px", color: "var(--status-warn)" }, text: `[握手降级] ${fb}` }));
      }
      for (const se of stderrs) {
        fbCard.appendChild(el("pre", { className: "dm-code-block", text: se }));
      }
      contentHost.appendChild(fbCard);
    }

    const sqlCard = el("div", { className: "dm-card dm-list" });
    sqlCard.appendChild(el("div", { className: "dm-compare-group-hd" }, el("span", { className: "dm-title-sm", text: "对象 SQL 存证" })));
    let hasSql = false;
    for (const t of tables) {
      const proofs = Array.isArray(t.sql_proofs) ? t.sql_proofs : [];
      if (!proofs.length) continue;
      hasSql = true;
      sqlCard.appendChild(
        el(
          "div",
          { className: "dm-row", style: { flexDirection: "column", alignItems: "stretch", padding: "10px 14px" } },
          el(
            "details",
            { className: "dm-details", open: tables.length <= 2 },
            el("summary", { text: `${t.table_key} → ${t.tgt_key || ""} (${proofs.length} 条 SQL · ${t.status || ""})` }),
            el("pre", { className: "dm-code-block", text: proofs.join("\n\n") })
          )
        )
      );
    }
    if (!hasSql) {
      sqlCard.appendChild(el("div", { className: "dm-card-pad dm-muted", text: "本次作业暂未记录 SQL 存证。" }));
    }
    contentHost.appendChild(sqlCard);
  };

  const renderContent = () => {
    clearEl(contentHost);
    if (activeTab === "perf") renderPerfTab();
    else if (activeTab === "errors") renderErrorsTab();
    else if (activeTab === "timeline") renderTimelineTab();
    else renderArtifactsTab();
  };

  const doExport = async (fmt, btn, origLabel) => {
    if (btn.disabled) return;
    btn.disabled = true;
    btn.textContent = "导出中...";
    try {
      const rid = receiptId || report.receipt_id;
      const jid = jobId || report.job_id;
      if (rid) {
        await migratorApi.downloadReceipt(rid, fmt, exportScope);
      } else if (jid) {
        await migratorApi.downloadJobDiagnosticLog(jid, fmt, exportScope);
      } else {
        copyText(buildLocalDiagnosticPlainText(report, exportScope));
        Toast.success("已复制详细诊断文本至剪贴板");
      }
    } catch (err) {
      Toast.error(err.message || `导出 ${fmt} 报告失败`);
    } finally {
      btn.disabled = false;
      btn.textContent = origLabel;
    }
  };

  const scopeSeg = el("div", { className: "dm-seg" });
  const renderScopeSeg = () => {
    clearEl(
      scopeSeg,
      ...[
        ["all", "导出全量"],
        ["slow_errors", "仅慢动作与报错"],
      ].map(([sc, lbl]) =>
        el("button", {
          type: "button",
          className: `dm-seg-btn ${exportScope === sc ? "is-active" : ""}`.trim(),
          text: lbl,
          onClick: () => {
            exportScope = sc;
            renderScopeSeg();
          },
        })
      )
    );
  };
  renderScopeSeg();

  renderTabs();
  renderMetaLine();
  renderContent();

  const remoteKey = jobId || receiptId;
  if (remoteKey) {
    migratorApi
      .getJobDiagnosticLog(remoteKey, { includeTrace: true, maxEvents: 4000 })
      .then((res) => {
        if (closed || !res?.report) return;
        report = normalizeReportPayload(res.report);
        loadingRemote = false;
        if (!initialTab) {
          if (focusTable && getErrDetails().length > 0) {
            activeTab = "errors";
          } else if (getErrDetails().length === 0 && getDiagData()) {
            activeTab = "perf";
          }
        }
        renderTabs();
        renderMetaLine();
        renderContent();
      })
      .catch(() => {
        if (closed) return;
        loadingRemote = false;
        renderMetaLine();
      });
  }

  Modal.open({
    title: `详细执行日志与性能诊断 · ${report.receipt_id || report.job_id || ""}`,
    width: "min(920px, 96vw)",
    onClose: () => {
      closed = true;
    },
    body: el(
      "div",
      { style: { display: "flex", flexDirection: "column", gap: "10px" } },
      el("div", { className: "dm-flex-between" }, tabBar, metaLine),
      contentHost
    ),
    footer: [
      el(
        "div",
        { className: "dm-diag-footer-bar" },
        scopeSeg,
        el(
          "div",
          { className: "dm-flex-row" },
          el("button", {
            type: "button",
            className: "mac-btn",
            text: "复制摘要",
            onClick: () => {
              copyText(buildLocalDiagnosticPlainText(report, exportScope));
              Toast.success("已复制诊断摘要");
            },
          }),
          el("button", {
            type: "button",
            className: "mac-btn",
            text: "导出 .md",
            title: "Markdown 深度分析报告（推荐发给 AI 分析改良）",
            onClick: (e) => doExport("md", e.currentTarget, "导出 .md"),
          }),
          el("button", {
            type: "button",
            className: "mac-btn",
            text: "导出 .jsonl",
            title: "原始无截断 JSONL 底层执行事件流",
            onClick: (e) => doExport("jsonl", e.currentTarget, "导出 .jsonl"),
          }),
          el("button", {
            type: "button",
            className: "mac-btn",
            text: "导出 .log",
            onClick: (e) => doExport("log", e.currentTarget, "导出 .log"),
          }),
          el("button", {
            type: "button",
            className: "mac-btn",
            text: "导出 HTML",
            onClick: (e) => doExport("html", e.currentTarget, "导出 HTML"),
          }),
          el("button", {
            type: "button",
            className: "mac-btn mac-btn-primary",
            text: "关闭",
            onClick: () => {
              closed = true;
              Modal.close("done");
            },
          })
        )
      ),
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
