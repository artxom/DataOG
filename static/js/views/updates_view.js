/**
 * Data.O.G 系统配置子面板：版本与增量升级管理 (UpdatesView)
 *
 * 架构红线：
 * 1. 严格禁止在前端渲染或推断任何本地私有保险箱物理路径；
 * 2. 100% 使用安全 DOM 工厂 (el / clearEl)，零 innerHTML，零阻塞弹窗；
 * 3. 双通道统一：系统目录 updates/ 覆盖投放与应用内直接上传同一份 DataOG-Update-vX.Y.Z.zip 均走 Ed25519 + SHA-256 双校验。
 */

import {
  badge,
  clearEl,
  el,
  pickLocalFile,
  statusDot,
  svgIcon,
} from "../core/dom.js";
import { platformApi } from "../core/platform_api.js";
import { store } from "../core/state.js";
import { Modal } from "../ui/modal.js";
import {
  confirmAndRestartBackend,
  promptRestartAfterInstall,
} from "../ui/restart_manager.js";
import { openWikiManual } from "../ui/system_menu.js";
import { Toast } from "../ui/toast.js";

export class UpdatesView {
  constructor({ onChange = null } = {}) {
    this.onChange = onChange;
    this.status = null;
    this.wikiStatus = store.state.wikiStatus ? { ...store.state.wikiStatus } : null;
    this.wikiZipPath = "";
    this.wikiLastMessage = "";
    this.loading = false;
    this.busyAction = "";
    this.lastScanSkipped = [];

    this.root = el("div", { className: "ws-view-root" });
  }

  destroy() {
    // 无常驻定时器，随 SettingsView 一并销毁
  }

  syncWikiFromStore(wikiStatus) {
    if (!wikiStatus || typeof wikiStatus !== "object") return;
    this.wikiStatus = { ...wikiStatus };
    this.render();
  }

  async refreshFromServer() {
    this.loading = true;
    this.render();
    try {
      const [updRes, wikiRes] = await Promise.allSettled([
        platformApi.getUpdateStatus(),
        platformApi.getWikiStatus(),
      ]);
      if (updRes.status === "fulfilled" && updRes.value?.update) {
        this.status = updRes.value.update;
        store.updateUpdateSummary(updRes.value.update);
      } else if (updRes.status === "rejected") {
        Toast.error(updRes.reason?.message || "获取版本与升级状态失败");
      }
      if (wikiRes.status === "fulfilled" && wikiRes.value?.wiki) {
        this.wikiStatus = wikiRes.value.wiki;
        store.updateWikiStatus(wikiRes.value.wiki);
      }
    } finally {
      this.loading = false;
      this.render();
      this.onChange?.();
    }
  }

  async installWikiByPath() {
    if (this.busyAction) return;
    const raw = String(this.wikiZipPath || "").trim();
    if (!raw) {
      Toast.warn("请先输入或粘贴离线手册 .zip 压缩包的本地路径");
      return;
    }
    this.busyAction = "wiki_path";
    this.wikiLastMessage = "";
    this.render();
    try {
      const res = await platformApi.installWikiFromPath(raw);
      if (res?.wiki) {
        this.wikiStatus = res.wiki;
        store.updateWikiStatus(res.wiki);
      }
      this.wikiZipPath = "";
      this.wikiLastMessage = res?.message || "离线手册已解压至程序目录，零重启生效";
      Toast.success(this.wikiLastMessage);
      this.onChange?.();
    } catch (err) {
      Toast.error(err?.message || "离线手册压缩包解压失败");
    } finally {
      this.busyAction = "";
      this.render();
    }
  }

  async uploadWikiPackage() {
    if (this.busyAction) return;
    const file = await pickLocalFile(".zip");
    if (!file) return;
    this.busyAction = "wiki_upload";
    this.wikiLastMessage = "";
    this.render();
    try {
      const res = await platformApi.uploadWikiPackage(file);
      if (res?.wiki) {
        this.wikiStatus = res.wiki;
        store.updateWikiStatus(res.wiki);
      }
      this.wikiLastMessage = res?.message || "离线手册已解压至程序目录，零重启生效";
      Toast.success(this.wikiLastMessage);
      this.onChange?.();
    } catch (err) {
      Toast.error(err?.message || "上传并解压离线手册失败");
    } finally {
      this.busyAction = "";
      this.render();
    }
  }

  async uploadPackage() {
    if (this.busyAction) return;
    const file = await pickLocalFile(".zip,.dgp,.dat");
    if (!file) return;
    this.busyAction = "upload";
    this.render();
    let restartPromptInfo = null;
    try {
      const res = await platformApi.uploadUpdatePackage(file);
      if (res?.update) {
        this.status = res.update;
        store.updateUpdateSummary(res.update);
      }
      Toast.success(res?.message || "增量更新包已校验安装，重启 DataOG 后生效");
      this.onChange?.();
      if (res?.restart_required || res?.update?.restart_required) {
        restartPromptInfo = {
          kind: "update",
          itemLabel: "增量更新包",
          version: res.installed_version || res.update?.active_patch_version || "",
        };
      }
    } catch (err) {
      Toast.error(err.message || "增量更新包校验或安装失败");
    } finally {
      this.busyAction = "";
      this.render();
    }
    if (restartPromptInfo) {
      await promptRestartAfterInstall(restartPromptInfo);
    }
  }

  async scanInstallDir() {
    if (this.busyAction) return;
    this.busyAction = "scan";
    this.lastScanSkipped = [];
    this.render();
    let restartPromptInfo = null;
    try {
      const res = await platformApi.scanUpdatePackages();
      if (res?.update) {
        this.status = res.update;
        store.updateUpdateSummary(res.update);
      }
      this.lastScanSkipped = Array.isArray(res?.skipped) ? res.skipped : [];
      Toast.success(res?.message || "目录扫描完成");
      this.onChange?.();
      if (res?.installed_version && (res?.restart_required || res?.update?.restart_required)) {
        restartPromptInfo = {
          kind: "update",
          itemLabel: "增量更新包",
          version: res.installed_version,
        };
      }
    } catch (err) {
      Toast.error(err.message || "扫描 updates 目录失败");
    } finally {
      this.busyAction = "";
      this.render();
    }
    if (restartPromptInfo) {
      await promptRestartAfterInstall(restartPromptInfo);
    }
  }

  async handleRollback() {
    if (this.busyAction || !this.status?.can_rollback) return;
    const prevVer = this.status.previous_version;
    const ok = await Modal.confirm({
      title: "回退增量补丁版本",
      message: `确定将下次启动目标切换回上一稳定增量补丁 v${prevVer} 吗？切换后需重启 DataOG 生效。`,
      confirmText: "确认回退",
    });
    if (!ok) return;
    this.busyAction = "rollback";
    this.render();
    try {
      const res = await platformApi.rollbackUpdate();
      if (res?.update) {
        this.status = res.update;
        store.updateUpdateSummary(res.update);
      }
      Toast.success(res?.message || `已回退至 v${prevVer}，重启后生效`);
      this.onChange?.();
    } catch (err) {
      Toast.error(err.message || "回退版本失败");
    } finally {
      this.busyAction = "";
      this.render();
    }
  }

  async handleResetToBase() {
    if (this.busyAction || !this.status?.can_reset_to_base) return;
    const baseVer = this.status.base_version || "";
    const ok = await Modal.confirm({
      title: "恢复内置基础版本",
      message: `确定停用增量补丁并在下次启动时恢复内置基础客户端版本 v${baseVer} 吗？所有数据源、工作区、标准与 AI 配置均完整保留。`,
      confirmText: "恢复基础版",
    });
    if (!ok) return;
    this.busyAction = "reset";
    this.render();
    try {
      const res = await platformApi.resetUpdateToBase();
      if (res?.update) {
        this.status = res.update;
        store.updateUpdateSummary(res.update);
      }
      Toast.success(res?.message || "已恢复内置基础版本，重启后生效");
      this.onChange?.();
    } catch (err) {
      Toast.error(err.message || "恢复内置基础版本失败");
    } finally {
      this.busyAction = "";
      this.render();
    }
  }

  async handleDeleteRelease(rel) {
    if (this.busyAction) return;
    const ok = await Modal.confirm({
      title: "清理缓存补丁",
      message: `确定删除本地缓存的增量补丁 v${rel.version} 吗？删除后如再次需要该版本可重新导入更新包。`,
      confirmText: "删除",
      danger: true,
    });
    if (!ok) return;
    this.busyAction = `del:${rel.version}`;
    this.render();
    try {
      const res = await platformApi.deleteCachedUpdate(rel.version);
      if (res?.update) {
        this.status = res.update;
        store.updateUpdateSummary(res.update);
      }
      Toast.success(res?.message || `已清理缓存补丁 v${rel.version}`);
      this.onChange?.();
    } catch (err) {
      Toast.error(err.message || "删除缓存补丁失败");
    } finally {
      this.busyAction = "";
      this.render();
    }
  }

  render() {
    const bootSummary = store.state.updateSummary || {};
    const fallbackSeries = bootSummary.series || "5";
    const fallbackMinBase =
      bootSummary.min_compatible_base ||
      (String(fallbackSeries).includes(".") ? `${fallbackSeries}.0` : `${fallbackSeries}.0.0`);
    const st = this.status || {
      running_version: store.state.version || bootSummary.running_version || "5.4.0",
      base_version: bootSummary.base_version || store.state.version || "5.4.0",
      series: fallbackSeries,
      min_compatible_base: fallbackMinBase,
      patch_active: Boolean(bootSummary.patch_active),
      running_patch_version: bootSummary.running_patch_version || null,
      active_patch_version: bootSummary.active_patch_version || null,
      previous_version: null,
      restart_required: Boolean(bootSummary.restart_required),
      pending_target_version: bootSummary.active_patch_version || null,
      can_rollback: false,
      can_reset_to_base: Boolean(bootSummary.active_patch_version),
      retired_reason: null,
      last_rollback_reason: null,
      install_dir_pending_count: 0,
      installed_releases: [],
    };

    const releases = Array.isArray(st.installed_releases) ? st.installed_releases : [];
    const busy = Boolean(this.busyAction);

    // 1. 当前版本状态总览卡片
    const minBaseDisplay =
      st.min_compatible_base ||
      (String(st.series || "").includes(".") ? `${st.series}.0` : `${st.series}.0.0`);
    const statusHeaderBadges = [
      st.patch_active ? badge("增量补丁已激活", "info") : badge("内置底座版", "neutral"),
      badge(`适用 ${minBaseDisplay ? `v${minBaseDisplay}+` : `${st.series}.x`} 同大版本增量包`, "success"),
      st.restart_required ? badge("待重启生效", "warn") : null,
    ].filter(Boolean);

    const kpiGrid = el(
      "div",
      { className: "ws-arch-grid", style: { marginBottom: "10px" } },
      el(
        "div",
        { className: "ws-arch-card" },
        el("div", { className: "ws-kpi-lbl", text: "当前运行版本" }),
        el(
          "div",
          { style: { display: "flex", alignItems: "center", gap: "8px", flexWrap: "wrap" } },
          el("span", { className: "mono", style: { fontSize: "17px", fontWeight: "700" }, text: `v${st.running_version}` }),
          ...statusHeaderBadges
        )
      ),
      el(
        "div",
        { className: "ws-arch-card" },
        el("div", { className: "ws-kpi-lbl", text: "本地基础客户端底座" }),
        el(
          "div",
          { style: { display: "flex", alignItems: "center", gap: "8px", flexWrap: "wrap" } },
          el("span", { className: "mono", style: { fontSize: "15px", fontWeight: "600" }, text: `DataOG.exe v${st.base_version}` }),
          badge(`系列 ${st.series}.x`, "neutral")
        )
      )
    );

    const restartBanner = st.restart_required
      ? el(
          "div",
          {
            className: "ws-security-banner restart-banner-flex",
            style: {
              marginBottom: "10px",
              borderColor: "color-mix(in srgb, var(--status-warn, #f59e0b) 45%, var(--os-border))",
              background: "color-mix(in srgb, var(--status-warn, #f59e0b) 10%, var(--os-subtle-bg))",
              color: "var(--status-warn, #b45309)",
            },
          },
          el(
            "div",
            { className: "restart-banner-main" },
            svgIcon("refresh", 16),
            el(
              "div",
              {},
              el("div", {
                className: "ws-security-banner-title",
                text: st.active_patch_version
                  ? `待生效目标：增量补丁 v${st.active_patch_version}（请重启后台服务以应用）`
                  : `待生效目标：恢复内置基础版本 v${st.base_version}（请重启后台服务以应用）`,
              }),
              el("div", {
                className: "ws-security-banner-sub",
                text: "新版本已验签落盘至本机私有保险箱，重启程序后将在服务极早期自动切换，原有连接、标准与工作区进度 100% 保留。",
              })
            )
          ),
          el("button", {
            type: "button",
            className: "mac-btn mac-btn-sm mac-btn-primary",
            disabled: busy,
            text: "立即重启后端",
            onClick: () => confirmAndRestartBackend({ reason: "updates_banner" }),
          })
        )
      : null;

    const noticeText = st.last_rollback_reason || st.retired_reason || "";
    const noticeBanner = noticeText
      ? el(
          "div",
          { className: "ws-security-banner", style: { marginBottom: "10px" } },
          svgIcon("shield", 16),
          el(
            "div",
            {},
            el("div", { className: "ws-security-banner-title", text: st.last_rollback_reason ? "安全自愈提示" : "底座版本同步提示" }),
            el("div", { className: "ws-security-banner-sub", text: noticeText })
          )
        )
      : null;

    const statusCard = el(
      "div",
      { className: "mac-section" },
      el(
        "div",
        { className: "mac-section-header" },
        el("h3", { className: "mac-section-title", text: "版本与升级状态" }),
        el("button", {
          type: "button",
          className: "btn btn-xs",
          disabled: this.loading || busy,
          text: this.loading ? "刷新中..." : "刷新状态",
          onClick: () => this.refreshFromServer(),
        })
      ),
      kpiGrid,
      restartBanner,
      noticeBanner
    );

    // 2. 双渠道升级操作区 + 指南
    const actionBar = el(
      "div",
      { className: "ws-action-bar", style: { marginBottom: "12px" } },
      el(
        "button",
        {
          type: "button",
          className: "mac-btn mac-btn-primary",
          disabled: busy,
          onClick: () => this.uploadPackage(),
        },
        svgIcon("upload", 14),
        el("span", { text: this.busyAction === "upload" ? "正在验签解密安装..." : "上传增量更新包 (.zip / .dgp / .dat)" })
      ),
      el(
        "button",
        {
          type: "button",
          className: "mac-btn",
          disabled: busy,
          onClick: () => this.scanInstallDir(),
        },
        svgIcon("search", 14),
        el("span", { text: this.busyAction === "scan" ? "扫描中..." : "扫描安装目录 updates/" }),
        st.install_dir_pending_count > 0 ? badge(st.install_dir_pending_count, "info") : null
      ),
      el(
        "button",
        {
          type: "button",
          className: "mac-btn",
          disabled: busy || !st.can_rollback,
          onClick: () => this.handleRollback(),
        },
        svgIcon("swap", 14),
        el("span", { text: st.previous_version ? `回退至 v${st.previous_version}` : "回退至上一版本" })
      ),
      el(
        "button",
        {
          type: "button",
          className: "mac-btn",
          disabled: busy || !st.can_reset_to_base,
          onClick: () => this.handleResetToBase(),
        },
        svgIcon("shield", 14),
        el("span", { text: "恢复内置基础版本" })
      )
    );

    const skippedList = this.lastScanSkipped.length
      ? el(
          "div",
          {
            className: "ws-arch-card",
            style: { marginBottom: "12px" },
          },
          el("div", { className: "ws-arch-card-head", text: `本次扫描跳过的候选包 (${this.lastScanSkipped.length})` }),
          ...this.lastScanSkipped.map((item) =>
            el("div", {
              style: { fontSize: "11.5px", color: "var(--os-text-secondary)" },
              text: `${item.filename}: ${item.reason}`,
            })
          )
        )
      : null;

    const guideGrid = el(
      "div",
      { className: "ws-arch-grid" },
      el(
        "div",
        { className: "ws-arch-card" },
        el("div", { className: "ws-arch-card-head" }, svgIcon("folder", 14), el("span", { text: "方式一：系统目录解压覆盖升级（邮件网关友好）" })),
        el("div", {
          className: "ws-security-banner-sub",
          text: "下载 DataOG-Update-vX.Y.Z.zip（约 1 MB），内部载荷已采用 DGP2 加密混淆信封封装，不含任何明文代码、脚本或可执行特征头，可安全通过银行/企业邮件网关传输；解压覆盖到 DataOG 目录后，下次启动自动完成 Ed25519 + HMAC 验签解密并生效。",
        })
      ),
      el(
        "div",
        { className: "ws-arch-card" },
        el("div", { className: "ws-arch-card-head" }, svgIcon("shield", 14), el("span", { text: "方式二：应用内上传 & 同大版本累积规则" })),
        el("div", {
          className: "ws-security-banner-sub",
          text: `点击上方「上传增量更新包」直接上传 .zip、.dgp 或改名 .dat 文件即可自动解密校验并就地更新。同大版本同系列 (v${minBaseDisplay}+) 累积通用，支持跨小版本平滑直升；跨大版本（如 ${st.series}.x → 下一大版本）请下载完整客户端。`,
        })
      )
    );

    const upgradeCard = el(
      "div",
      { className: "mac-section" },
      el(
        "div",
        { className: "mac-section-header" },
        el("h3", { className: "mac-section-title", text: "导入与回退控制" })
      ),
      actionBar,
      skippedList,
      guideGrid
    );

    // 3. 离线功能演示手册 (Wiki) 压缩包解压融合区
    const wikiSt = this.wikiStatus || store.state.wikiStatus || {};
    const wikiInstalled = Boolean(wikiSt.installed);
    const wikiVer = wikiSt.version ? `v${wikiSt.version}` : "";
    const expectedWikiPkg = wikiSt.expected_package_name || `DataOG-Wiki-Offline-v${st.running_version}.zip`;
    const wikiMetaParts = [];
    if (wikiInstalled) {
      if (wikiVer) wikiMetaParts.push(wikiVer);
      if (wikiSt.file_count) wikiMetaParts.push(`${wikiSt.file_count} 文件`);
      if (wikiSt.video_count || wikiSt.clip_count) {
        wikiMetaParts.push(`${wikiSt.video_count || 0} 串讲 / ${wikiSt.clip_count || 0} 微视频`);
      }
      if (wikiSt.total_mb) wikiMetaParts.push(`${wikiSt.total_mb} MB`);
    }
    const wikiSummaryText = wikiInstalled
      ? `已融合至 ${wikiSt.target_label || "程序目录/wiki"}（${wikiMetaParts.join(" · ") || "就绪"}），可随时指定新包覆盖更新。`
      : `尚未检测到本地 wiki/ 目录，指定 ${expectedWikiPkg} 路径后将自动校验并解压至程序目录，零重启生效。`;

    const wikiPathInput = el("input", {
      type: "text",
      className: "mac-input mono wiki-pkg-path-input",
      placeholder: `输入或粘贴本地 .zip 路径，如 D:\\Downloads\\${expectedWikiPkg}`,
      value: this.wikiZipPath,
      disabled: busy,
      onInput: (e) => {
        this.wikiZipPath = e.target.value;
      },
      onKeyDown: (e) => {
        if (e.key === "Enter" && !busy) {
          e.preventDefault();
          this.installWikiByPath();
        }
      },
    });

    const wikiCard = el(
      "div",
      { className: "mac-section" },
      el(
        "div",
        { className: "mac-section-header" },
        el(
          "div",
          { style: { display: "flex", alignItems: "center", gap: "8px", flexWrap: "wrap" } },
          el("h3", { className: "mac-section-title", text: "离线功能演示手册 (Wiki)" }),
          wikiInstalled ? badge(wikiVer ? `已安装 ${wikiVer}` : "已安装", "success") : badge("未安装", "warn")
        ),
        wikiInstalled
          ? el(
              "button",
              {
                type: "button",
                className: "btn btn-xs",
                disabled: busy,
                onClick: () => openWikiManual(),
              },
              svgIcon("book", 12),
              el("span", { text: "打开手册" })
            )
          : null
      ),
      el(
        "div",
        { className: "ws-arch-card" },
        el("div", {
          className: "wiki-pkg-settings-meta",
          text: wikiSummaryText,
        }),
        el(
          "div",
          { className: "wiki-pkg-settings-row" },
          wikiPathInput,
          el(
            "button",
            {
              type: "button",
              className: "mac-btn mac-btn-primary",
              disabled: busy,
              onClick: () => this.installWikiByPath(),
            },
            el("span", { text: this.busyAction === "wiki_path" ? "正在解压..." : "解压安装" })
          ),
          el(
            "button",
            {
              type: "button",
              className: "mac-btn",
              disabled: busy,
              onClick: () => this.uploadWikiPackage(),
            },
            svgIcon("upload", 13),
            el("span", { text: this.busyAction === "wiki_upload" ? "导入中..." : "浏览 .zip 文件" })
          )
        ),
        this.wikiLastMessage
          ? el(
              "div",
              { className: "wiki-pkg-settings-receipt" },
              el("span", { text: this.wikiLastMessage }),
              el(
                "button",
                {
                  type: "button",
                  className: "btn btn-xs",
                  onClick: () => openWikiManual(),
                },
                el("span", { text: "立即打开手册" })
              )
            )
          : null
      )
    );

    // 4. 本地缓存补丁历史列表
    const releaseRows = releases.length
      ? releases.map((rel) => {
          const isHighlight = rel.is_active || rel.is_running;
          const statusBadges = [
            rel.is_running ? badge("当前运行", "success") : null,
            rel.is_active && !rel.is_running ? badge("下次启动生效", "info") : null,
            rel.is_active && rel.is_running ? badge("已激活", "success") : null,
            rel.is_previous ? badge("上一版本", "neutral") : null,
            rel.encrypted || Number(rel.format_version || 1) >= 2 ? badge("加密混淆包", "info") : null,
            rel.verified ? badge("签名通过", "success") : badge("校验异常", "danger"),
          ].filter(Boolean);

          const metaLine = [
            `适用 v${rel.min_base_version}+`,
            `代码 ${rel.code_file_count || 0} 文件`,
            `前端 ${rel.static_file_count || 0} 文件`,
            rel.built_at ? `构建 ${rel.built_at}` : "",
            rel.source === "install_dir" ? "来源 updates 目录" : rel.source === "upload" ? "来源 界面上传" : "",
          ]
            .filter(Boolean)
            .join(" · ");

          return el(
            "div",
            { className: `list-row-card ${isHighlight ? "ws-row-active" : ""}` },
            el(
              "div",
              { style: { minWidth: "0", flex: "1" } },
              el(
                "div",
                { style: { display: "flex", alignItems: "center", gap: "7px", flexWrap: "wrap" } },
                isHighlight
                  ? statusDot(`v${rel.version}`, rel.is_running ? "success" : "info")
                  : el("span", { className: "mono", style: { fontWeight: "600", fontSize: "13px" }, text: `v${rel.version}` }),
                ...statusBadges
              ),
              el("div", {
                className: "mono",
                style: { fontSize: "11px", color: "var(--os-muted)", marginTop: "3px" },
                text: metaLine,
              }),
              rel.summary
                ? el("div", { style: { fontSize: "11.5px", color: "var(--os-text-secondary)", marginTop: "3px" }, text: rel.summary })
                : null,
              rel.verify_error
                ? el("div", { style: { fontSize: "11.5px", color: "var(--status-danger, #dc2626)", marginTop: "2px" }, text: rel.verify_error })
                : null
            ),
            el(
              "div",
              { style: { display: "flex", gap: "6px", flexShrink: "0" } },
              !rel.is_active && !rel.is_running
                ? el("button", {
                    type: "button",
                    className: "btn btn-xs btn-danger",
                    disabled: busy,
                    text: "删除缓存",
                    onClick: () => this.handleDeleteRelease(rel),
                  })
                : null
            )
          );
        })
      : [
          el("div", {
            className: "grid-empty",
            text: `当前尚未安装任何增量补丁，系统正直接运行 DataOG.exe v${st.base_version} 内置底座代码。`,
          }),
        ];

    const historyCard = el(
      "div",
      { className: "mac-section" },
      el(
        "div",
        { className: "mac-section-header" },
        el("h3", { className: "mac-section-title", text: `已缓存增量补丁版本 (${releases.length})` })
      ),
      el("div", {}, ...releaseRows)
    );

    clearEl(this.root, statusCard, upgradeCard, wikiCard, historyCard);
  }
}
