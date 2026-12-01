/**
 * Data.O.G 数据探查在线编辑模态框套件 (data_editor_modals.js)
 *
 * 包含：
 * 1. openSqlPreviewModal: 预览待执行正向 SQL 与逆向回滚 SQL；
 * 2. openInsertDeleteConfirmModal: 涉及 INSERT / DELETE 时的二次确认弹窗（含后端签发 4 位随机纯数字验证码）；
 * 3. openRollbackConfirmModal: 变更日志一键在线回滚二次确认弹窗（同样需 4 位随机纯数字验证码）；
 * 4. openVirtualKeyModal: 手动指定自定义虚拟唯一键弹窗。
 */

import { explorerApi } from "../../api/explorer_api.js";
import { badge, clearEl, copyText, el, svgIcon } from "../../core/dom.js";
import { Modal } from "../../ui/modal.js";
import { Toast } from "../../ui/toast.js";

function _locatorTone(tier) {
  switch (String(tier || "").toUpperCase()) {
    case "PRIMARY_KEY":
      return "success";
    case "UNIQUE_KEY":
      return "info";
    case "PHYSICAL_ROWID":
      return "info";
    case "CUSTOM_KEY":
      return "warn";
    default:
      return "warn";
  }
}

function _buildSqlTabsBox(forwardSql, rollbackSql) {
  let activeSqlTab = "forward";
  const codePre = el("pre", { className: "de-sql-pre mono", text: forwardSql || "-- 无语句" });
  const copyBtn = el(
    "button",
    {
      type: "button",
      className: "btn btn-xs btn-ghost",
      onClick: async () => {
        const txt = activeSqlTab === "forward" ? forwardSql : rollbackSql;
        const ok = await copyText(txt || "");
        if (ok) Toast.success(activeSqlTab === "forward" ? "已复制正向 SQL" : "已复制回滚 SQL");
      },
    },
    svgIcon("copy", 12),
    " 复制"
  );

  const btnFwd = el("button", {
    type: "button",
    className: "seg-btn is-active",
    text: "待执行 SQL",
    onClick: () => switchTab("forward"),
  });
  const btnRb = el("button", {
    type: "button",
    className: "seg-btn",
    text: "自动回滚 SQL",
    onClick: () => switchTab("rollback"),
  });

  function switchTab(next) {
    activeSqlTab = next;
    btnFwd.classList.toggle("is-active", next === "forward");
    btnRb.classList.toggle("is-active", next === "rollback");
    codePre.textContent = (next === "forward" ? forwardSql : rollbackSql) || "-- 无语句";
  }

  return el(
    "div",
    { className: "de-sql-preview-box" },
    el(
      "div",
      { className: "de-sql-preview-head" },
      el("div", { className: "seg-group" }, btnFwd, btnRb),
      copyBtn
    ),
    codePre
  );
}

/**
 * 构建 4 位纯随机数字验证码防误触卡片（大号等宽字展示、禁止选中复制、支持刷新、输入框禁粘贴）
 */
function _buildNumericCaptchaSection({ fetchChallenge, onCodeStateChange }) {
  let challengeId = "";
  let currentCode = "";
  let inputVal = "";
  let loading = false;

  const digitsWrap = el("div", {
    className: "de-captcha-digits mono",
    "aria-label": "4 位随机数字验证码",
    onCopy: (e) => e.preventDefault(),
    onCut: (e) => e.preventDefault(),
    onContextmenu: (e) => e.preventDefault(),
  });

  const errorBanner = el("div", {
    className: "de-captcha-error",
    hidden: true,
  });

  const codeInput = el("input", {
    type: "text",
    className: "mac-input mono de-captcha-input",
    placeholder: "输入左侧 4 位数字",
    maxlength: "4",
    inputmode: "numeric",
    autocomplete: "off",
    spellcheck: "false",
    "aria-label": "请输入 4 位数字验证码",
    onPaste: (e) => {
      e.preventDefault();
      Toast.warn("为防止误操作，请手动键入 4 位数字验证码");
    },
    onInput: (e) => {
      const cleaned = String(e.target.value || "").replace(/\D+/g, "").slice(0, 4);
      if (e.target.value !== cleaned) e.target.value = cleaned;
      inputVal = cleaned;
      errorBanner.hidden = true;
      onCodeStateChange?.({ challengeId, code: inputVal, ready: Boolean(challengeId && inputVal.length === 4) });
    },
  });

  const refreshBtn = el(
    "button",
    {
      type: "button",
      className: "mac-btn mac-btn-sm mac-btn-ghost",
      title: "换一组 4 位数字验证码",
      onClick: () => reloadChallenge(),
    },
    svgIcon("refresh", 13),
    " 换一组"
  );

  function renderDigits(codeStr) {
    clearEl(
      digitsWrap,
      ...String(codeStr || "----")
        .split("")
        .map((ch) => el("span", { className: "de-captcha-digit", text: ch }))
    );
  }

  async function reloadChallenge() {
    if (loading) return;
    loading = true;
    refreshBtn.disabled = true;
    renderDigits("····");
    try {
      const res = await fetchChallenge();
      challengeId = String(res?.challenge_id || "");
      currentCode = String(res?.code || "");
      inputVal = "";
      codeInput.value = "";
      renderDigits(currentCode);
      errorBanner.hidden = true;
      onCodeStateChange?.({ challengeId, code: "", ready: false });
      setTimeout(() => {
        try {
          codeInput.focus();
        } catch (_e) {
          // 忽略焦点异常
        }
      }, 30);
    } catch (err) {
      renderDigits("ERR!");
      errorBanner.textContent = err.message || "验证码获取失败，请点击换一组重试";
      errorBanner.hidden = false;
      onCodeStateChange?.({ challengeId: "", code: "", ready: false });
    } finally {
      loading = false;
      refreshBtn.disabled = false;
    }
  }

  const root = el(
    "div",
    { className: "de-captcha-card" },
    el(
      "div",
      { className: "de-captcha-header" },
      el(
        "div",
        { className: "de-captcha-title" },
        svgIcon("shield", 14),
        el("span", { text: "安全二次验证：请手动输入下方 4 位数字验证码" })
      ),
      refreshBtn
    ),
    el("div", { className: "de-captcha-row" }, digitsWrap, codeInput),
    errorBanner
  );

  reloadChallenge();

  return {
    root,
    reloadChallenge,
    showError: (msg) => {
      errorBanner.textContent = String(msg || "验证码有误");
      errorBanner.hidden = false;
      codeInput.select?.();
      codeInput.focus?.();
    },
    getValue: () => ({ challengeId, code: inputVal }),
    inputEl: codeInput,
  };
}

/**
 * 1. 纯 SQL 预览弹窗（从暂存条随时查看正向 SQL 与逆向回滚 SQL）
 */
export function openSqlPreviewModal(preview) {
  const targetLabel = `${preview.schema_name ? `${preview.schema_name}.` : ""}${preview.table_name}`;
  const statStrip = el(
    "div",
    { className: "de-confirm-stats" },
    el(
      "div",
      { className: "de-stat-pill is-insert" },
      el("span", { className: "de-stat-num mono", text: `+${preview.insert_count || 0}` }),
      el("span", { text: "新增行" })
    ),
    el(
      "div",
      { className: "de-stat-pill is-update" },
      el("span", { className: "de-stat-num mono", text: `~${preview.update_count || 0}` }),
      el("span", { text: "修改行" })
    ),
    el(
      "div",
      { className: "de-stat-pill is-delete" },
      el("span", { className: "de-stat-num mono", text: `-${preview.delete_count || 0}` }),
      el("span", { text: "删除行" })
    )
  );

  const warningsEl =
    (preview.warnings || []).length > 0
      ? el(
          "div",
          { className: "de-confirm-warnings" },
          ...(preview.warnings || []).map((w) => el("div", { text: `⚠ ${w}` }))
        )
      : null;

  const body = el(
    "div",
    { className: "de-modal-stack" },
    el(
      "div",
      { className: "de-confirm-meta" },
      el("span", { className: "mono", style: { fontWeight: "600" }, text: targetLabel }),
      badge(`${preview.db_type || "DB"}`, "neutral"),
      badge(preview.locator_tier || "LOCATOR", _locatorTone(preview.locator_tier))
    ),
    statStrip,
    warningsEl,
    _buildSqlTabsBox(preview.forward_sql_text, preview.rollback_sql_text)
  );

  Modal.open({
    title: "变更 SQL 与回滚脚本预览",
    width: "min(680px, 92vw)",
    body,
    footer: [
      el("button", {
        type: "button",
        className: "mac-btn mac-btn-primary",
        text: "关闭",
        onClick: () => Modal.close("close"),
      }),
    ],
  });
}

/**
 * 2. 涉及 INSERT / DELETE 的二次确认弹窗（含 4 位随机数字验证码 + 自动保存回滚日志说明）
 */
export function openInsertDeleteConfirmModal({
  preview,
  connectionId,
  schemaName,
  tableName,
  onConfirmCommit,
}) {
  const targetLabel = `${schemaName ? `${schemaName}.` : ""}${tableName}`;
  const hasDelete = Number(preview.delete_count || 0) > 0;
  let submitting = false;
  let noteValue = "";
  let captchaReady = false;

  const noteInput = el("input", {
    type: "text",
    className: "mac-input mac-input-sm",
    placeholder: "可选：填写本次修改备注（将保存在变更日志中方便后续追溯）",
    maxlength: "200",
    onInput: (e) => {
      noteValue = e.target.value;
    },
  });

  const cancelBtn = el("button", {
    type: "button",
    className: "mac-btn",
    text: "取消",
    onClick: () => Modal.close("cancel"),
  });

  const submitBtn = el("button", {
    type: "button",
    className: hasDelete ? "mac-btn btn-danger" : "mac-btn mac-btn-primary",
    disabled: true,
    text: hasDelete ? "验证并提交变更" : "验证并保存新增/变更",
    onClick: () => handleSubmit(),
  });

  const captcha = _buildNumericCaptchaSection({
    fetchChallenge: () =>
      explorerApi.issueChallenge({
        action_kind: "commit",
        connection_id: connectionId,
        schema_name: schemaName,
        table_name: tableName,
      }),
    onCodeStateChange: ({ ready }) => {
      captchaReady = ready;
      submitBtn.disabled = submitting || !captchaReady;
    },
  });

  captcha.inputEl.addEventListener("keydown", (e) => {
    if (e.key === "Enter" && !submitBtn.disabled) {
      e.preventDefault();
      handleSubmit();
    }
  });

  async function handleSubmit() {
    if (submitting || !captchaReady) return;
    const { challengeId, code } = captcha.getValue();
    submitting = true;
    submitBtn.disabled = true;
    cancelBtn.disabled = true;
    Modal.setCloseLocked(true);
    submitBtn.textContent = "正在原子提交...";
    try {
      const ok = await onConfirmCommit({
        challengeId,
        verificationCode: code,
        note: noteValue.trim(),
      });
      if (ok) {
        Modal.close("committed");
      } else {
        submitting = false;
        cancelBtn.disabled = false;
        Modal.setCloseLocked(false);
        submitBtn.textContent = hasDelete ? "验证并提交变更" : "验证并保存新增/变更";
        submitBtn.disabled = !captchaReady;
      }
    } catch (err) {
      submitting = false;
      cancelBtn.disabled = false;
      Modal.setCloseLocked(false);
      submitBtn.textContent = hasDelete ? "验证并提交变更" : "验证并保存新增/变更";
      if (err?.data?.error_code === "INVALID_VERIFICATION_CODE") {
        captcha.showError(err.message);
        if (String(err.message || "").includes("过期") || String(err.message || "").includes("失效")) {
          captcha.reloadChallenge();
        }
        submitBtn.disabled = !captchaReady;
      } else {
        // 业务/冲突错误关闭弹窗以便回到表格看高亮报错行
        Modal.close("error");
      }
    }
  }

  const statStrip = el(
    "div",
    { className: "de-confirm-stats" },
    el(
      "div",
      { className: "de-stat-pill is-insert" },
      el("span", { className: "de-stat-num mono", text: `+${preview.insert_count || 0}` }),
      el("span", { text: "新增行" })
    ),
    el(
      "div",
      { className: "de-stat-pill is-update" },
      el("span", { className: "de-stat-num mono", text: `~${preview.update_count || 0}` }),
      el("span", { text: "修改行" })
    ),
    el(
      "div",
      { className: "de-stat-pill is-delete" },
      el("span", { className: "de-stat-num mono", text: `-${preview.delete_count || 0}` }),
      el("span", { text: "删除行" })
    )
  );

  const warningsEl =
    (preview.warnings || []).length > 0
      ? el(
          "div",
          { className: "de-confirm-warnings" },
          ...(preview.warnings || []).map((w) => el("div", { text: `⚠ ${w}` }))
        )
      : null;

  const body = el(
    "div",
    { className: "de-modal-stack" },
    el(
      "div",
      { className: "de-confirm-meta" },
      el("span", { className: "mono", style: { fontWeight: "600" }, text: targetLabel }),
      badge(`${preview.connection_name || connectionId} · ${preview.db_type || "DB"}`, "neutral"),
      badge(preview.locator_tier || "LOCATOR", _locatorTone(preview.locator_tier))
    ),
    statStrip,
    warningsEl,
    _buildSqlTabsBox(preview.forward_sql_text, preview.rollback_sql_text),
    el(
      "div",
      { className: "de-note-row" },
      el("label", { className: "de-field-label", text: "变更备注（自动留存本地回滚日志）" }),
      noteInput
    ),
    captcha.root
  );

  Modal.open({
    title: hasDelete ? "高危数据变更二次确认（含删除操作）" : "数据新增/变更二次确认",
    width: "min(680px, 92vw)",
    body,
    footer: [cancelBtn, submitBtn],
  });
}

/**
 * 3. 一键在线回滚二次确认弹窗（含 4 位随机数字验证码）
 */
export function openRollbackConfirmModal({ batch, onConfirmRollback }) {
  const targetLabel = `${batch.schema_name ? `${batch.schema_name}.` : ""}${batch.table_name}`;
  let submitting = false;
  let captchaReady = false;
  let noteValue = "";

  const noteInput = el("input", {
    type: "text",
    className: "mac-input mac-input-sm",
    placeholder: "可选：填写回滚原因备注",
    maxlength: "200",
    onInput: (e) => {
      noteValue = e.target.value;
    },
  });

  const cancelBtn = el("button", {
    type: "button",
    className: "mac-btn",
    text: "取消",
    onClick: () => Modal.close("cancel"),
  });

  const submitBtn = el("button", {
    type: "button",
    className: "mac-btn btn-danger",
    disabled: true,
    text: "验证并一键回滚",
    onClick: () => handleSubmit(),
  });

  const captcha = _buildNumericCaptchaSection({
    fetchChallenge: () =>
      explorerApi.issueChallenge({
        action_kind: "rollback",
        batch_id: batch.batch_id,
      }),
    onCodeStateChange: ({ ready }) => {
      captchaReady = ready;
      submitBtn.disabled = submitting || !captchaReady;
    },
  });

  captcha.inputEl.addEventListener("keydown", (e) => {
    if (e.key === "Enter" && !submitBtn.disabled) {
      e.preventDefault();
      handleSubmit();
    }
  });

  async function handleSubmit() {
    if (submitting || !captchaReady) return;
    const { challengeId, code } = captcha.getValue();
    submitting = true;
    submitBtn.disabled = true;
    cancelBtn.disabled = true;
    Modal.setCloseLocked(true);
    submitBtn.textContent = "正在执行原子回滚...";
    try {
      await onConfirmRollback({
        challengeId,
        verificationCode: code,
        note: noteValue.trim(),
      });
      Modal.close("rolled_back");
    } catch (err) {
      submitting = false;
      cancelBtn.disabled = false;
      Modal.setCloseLocked(false);
      submitBtn.textContent = "验证并一键回滚";
      if (err?.data?.error_code === "INVALID_VERIFICATION_CODE") {
        captcha.showError(err.message);
        if (String(err.message || "").includes("过期") || String(err.message || "").includes("失效")) {
          captcha.reloadChallenge();
        }
        submitBtn.disabled = !captchaReady;
      } else {
        Modal.close("error");
      }
    }
  }

  const body = el(
    "div",
    { className: "de-modal-stack" },
    el(
      "div",
      { className: "de-confirm-meta" },
      el("span", { className: "mono", style: { fontWeight: "600" }, text: targetLabel }),
      badge(`批次 ${batch.batch_id}`, "neutral"),
      badge(batch.created_at || "", "neutral")
    ),
    el("div", {
      className: "de-confirm-warnings",
      text: `⚠ 将按 LIFO 逆序在一个原子事务内还原该批次全部 ${batch.total_count} 条变更（若数据在提交后已被再次修改，将自动中止并回滚事务）。`,
    }),
    el(
      "div",
      { className: "de-sql-preview-box" },
      el(
        "div",
        { className: "de-sql-preview-head" },
        el("span", { style: { fontWeight: "600", fontSize: "12px" }, text: "即将执行的逆向回滚 SQL" }),
        el(
          "button",
          {
            type: "button",
            className: "btn btn-xs btn-ghost",
            onClick: async () => {
              const ok = await copyText(batch.rollback_sql_text || "");
              if (ok) Toast.success("已复制回滚 SQL");
            },
          },
          svgIcon("copy", 12),
          " 复制"
        )
      ),
      el("pre", { className: "de-sql-pre mono", text: batch.rollback_sql_text || "-- 无可执行回滚 SQL" })
    ),
    el("div", { className: "de-note-row" }, el("label", { className: "de-field-label", text: "回滚备注（可选）" }), noteInput),
    captcha.root
  );

  Modal.open({
    title: "确认一键在线回滚数据变更",
    width: "min(680px, 92vw)",
    body,
    footer: [cancelBtn, submitBtn],
  });
}

/**
 * 4. 手动指定自定义虚拟唯一键弹窗（供无主键表/复杂场景覆盖默认定位键）
 */
export function openVirtualKeyModal({ editContext, currentCustomKeys = [], onApply }) {
  const tableCols = editContext?.table_columns || [];
  const selected = new Set((currentCustomKeys || []).map((c) => String(c)));
  const pkSet = new Set((editContext?.primary_keys || []).map((c) => String(c).toLowerCase()));
  const ukSet = new Set(
    (editContext?.unique_keys || []).flat().map((c) => String(c).toLowerCase())
  );

  const listWrap = el(
    "div",
    { className: "de-vkey-list" },
    ...tableCols.map((col) => {
      const colName = String(col.column_name || "");
      const low = colName.toLowerCase();
      const cb = el("input", {
        type: "checkbox",
        checked: selected.has(colName),
        onChange: (e) => {
          if (e.target.checked) selected.add(colName);
          else selected.delete(colName);
        },
      });
      return el(
        "label",
        { className: "de-vkey-item" },
        cb,
        el("span", { className: "mono", style: { fontWeight: "600" }, text: colName }),
        el("span", { className: "mono muted", style: { fontSize: "11px" }, text: col.data_type || "" }),
        pkSet.has(low) ? badge("PK", "info") : null,
        ukSet.has(low) ? badge("UK", "success") : null,
        col.is_not_null ? badge("NOT NULL", "neutral") : null
      );
    })
  );

  const body = el(
    "div",
    { className: "de-modal-stack" },
    el("p", {
      style: { margin: "0", fontSize: "12px", color: "var(--os-text-secondary)", lineHeight: "1.5" },
      text:
        "系统默认按「主键 PK → 非空唯一索引 UK → 物理/分布式行号 → 全字段快照」自动定位目标行。若目标表无物理主键但存在业务唯一列组合，可在此手动指定虚拟唯一键（提交前仍会自动做单行命中校验）。",
    }),
    listWrap
  );

  Modal.open({
    title: "行定位策略 · 自定义虚拟唯一键",
    width: "min(520px, 90vw)",
    body,
    footer: [
      el("button", {
        type: "button",
        className: "mac-btn mac-btn-ghost",
        text: "恢复自动四级探测",
        onClick: () => {
          Modal.close("auto");
          onApply?.([]);
        },
      }),
      el("button", {
        type: "button",
        className: "mac-btn",
        text: "取消",
        onClick: () => Modal.close("cancel"),
      }),
      el("button", {
        type: "button",
        className: "mac-btn mac-btn-primary",
        text: "应用虚拟唯一键",
        onClick: () => {
          const picked = [...selected];
          Modal.close("apply");
          onApply?.(picked);
        },
      }),
    ],
  });
}
