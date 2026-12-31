"""Data.O.G 4.0 独立插件离线强合约、Apple HIG 前端守卫与基础冒烟测试 (tests/test_plugin.py)."""

from __future__ import annotations

import ast
import io
import os
import re
import sys
import tempfile
import tokenize
import unittest

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_SDK_DIR = os.environ.get("DATAOG_SDK_DIR", "").strip() or os.path.join(_ROOT, ".dataog_sdk")
if _SDK_DIR not in sys.path:
    sys.path.insert(0, _SDK_DIR)

import dev_host
import pack_plugin
import validate_plugin


class TestPluginStandalone(unittest.TestCase):
    def test_contract_validation_and_pack_check(self) -> None:
        res = validate_plugin.validate_plugin_dir(_ROOT)
        self.assertTrue(res["ok"])
        self.assertEqual(res["plugin_id"], "toolkit")

        pack_res = pack_plugin.pack_plugin(_ROOT, check_only=True)
        self.assertTrue(pack_res["ok"])
        self.assertGreaterEqual(pack_res["file_count"], 16)

    def test_dev_host_bootstrap_and_frontend_assets(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            app = dev_host.create_dev_app(_ROOT, data_dir=tmp)
            client = dev_host.DevTestClient(app)

            boot = client.get("/api/platform/bootstrap")
            self.assertEqual(boot.status_code, 200)
            self.assertTrue(boot.json()["ok"])

            ov = client.get("/api/modules/toolkit/overview")
            self.assertEqual(ov.status_code, 200)
            data = ov.json()
            self.assertTrue(data["ok"])
            self.assertEqual(data["plugin_id"], "toolkit")
            self.assertIn("plg_toolkit_presets", data["tables"]["workspace"])
            self.assertIn("plg_toolkit_ddl_snapshots", data["tables"]["workspace"])
            self.assertIn("plg_toolkit_audit_runs", data["tables"]["private"])
            self.assertIn("plg_toolkit_audit_items", data["tables"]["private"])

            for asset in (
                "register.js",
                "api.js",
                "view.js",
                "style.css",
                "views/receipt_card.js",
                "views/copy_date_panel.js",
                "views/kill_lock_panel.js",
                "views/ddl_sync_panel.js",
                "views/audit_panel.js",
                "views/roadmap_panel.js",
            ):
                r = client.get(f"/plugins/toolkit/{asset}")
                self.assertEqual(r.status_code, 200, msg=f"Missing frontend asset {asset}")

            prog_miss = client.get("/api/modules/toolkit/tools/copy-date/progress/nonexistent_task")
            self.assertEqual(prog_miss.status_code, 200)
            self.assertFalse(prog_miss.json()["found"])

            kl_prog_miss = client.get("/api/modules/toolkit/tools/kill-lock/progress/nonexistent_task")
            self.assertEqual(kl_prog_miss.status_code, 200)
            self.assertFalse(kl_prog_miss.json()["found"])

            ddl_prog_miss = client.get("/api/modules/toolkit/tools/ddl-sync/progress/nonexistent_task")
            self.assertEqual(ddl_prog_miss.status_code, 200)
            self.assertFalse(ddl_prog_miss.json()["found"])

    @staticmethod
    def _extract_balanced_braces(src: str, start_brace_idx: int) -> str:
        depth = 0
        for idx in range(start_brace_idx, len(src)):
            ch = src[idx]
            if ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    return src[start_brace_idx + 1 : idx]
        raise AssertionError("Unbalanced braces while parsing JS object literal")

    def test_frontend_readonly_sqlbox_and_select_truncation_guards(self) -> None:
        # 1. Every read-only SqlCodeBox across all frontend views must declare explicit readOnly & placeholder
        sqlbox_count = 0
        for rel in (
            "frontend/views/receipt_card.js",
            "frontend/views/copy_date_panel.js",
            "frontend/views/kill_lock_panel.js",
            "frontend/views/ddl_sync_panel.js",
            "frontend/views/audit_panel.js",
        ):
            with open(os.path.join(_ROOT, rel), "r", encoding="utf-8") as f:
                src = f.read()
            for match in re.finditer(r"new\s+SqlCodeBox\(\s*\{", src):
                block = self._extract_balanced_braces(src, match.end() - 1)
                sqlbox_count += 1
                self.assertIn("readOnly: true", block, msg=f"Expected readOnly SqlCodeBox in {rel}")
                m = re.search(r'placeholder:\s*"([^"]+)"', block)
                self.assertIsNotNone(m, msg=f"Read-only SqlCodeBox missing placeholder in {rel}")
                self.assertNotIn("输入 SQL", m.group(1))
                self.assertTrue(m.group(1).strip())
        self.assertGreaterEqual(sqlbox_count, 2)

        # 2. Every <select> created via el("select", {...}) must declare aria-label
        select_count = 0
        for rel in (
            "frontend/view.js",
            "frontend/views/receipt_card.js",
            "frontend/views/copy_date_panel.js",
            "frontend/views/kill_lock_panel.js",
            "frontend/views/ddl_sync_panel.js",
            "frontend/views/audit_panel.js",
        ):
            with open(os.path.join(_ROOT, rel), "r", encoding="utf-8") as f:
                src = f.read()
            for match in re.finditer(r'el\(\s*"select"\s*,\s*\{', src):
                props = self._extract_balanced_braces(src, match.end() - 1)
                select_count += 1
                self.assertRegex(
                    props,
                    r'"aria-label"\s*:',
                    msg=f"<select> missing aria-label in {rel}",
                )
        self.assertGreaterEqual(select_count, 4)

        # 3. CSS must keep select.mac-input single-line with ellipsis truncation & flex container clamping
        with open(os.path.join(_ROOT, "frontend/style.css"), "r", encoding="utf-8") as f:
            css = f.read()
        m_sel = re.search(r"\.tk-root\s+select\.mac-input[^{]*\{([^}]+)\}", css)
        self.assertIsNotNone(m_sel, msg="Missing .tk-root select.mac-input rule")
        sel_body = m_sel.group(1)
        self.assertIn("white-space: nowrap;", sel_body)
        self.assertIn("overflow: hidden;", sel_body)
        self.assertIn("text-overflow: ellipsis;", sel_body)
        self.assertIn("min-width: 0;", sel_body)
        self.assertIn("max-width: 100%;", sel_body)

        for cls in (".tk-card", ".tk-card-header", ".tk-row"):
            m_cls = re.search(rf"{re.escape(cls)}\s*\{{([^}}]+)\}}", css)
            self.assertIsNotNone(m_cls, msg=f"Missing {cls} rule")
            self.assertIn("min-width: 0;", m_cls.group(1), msg=f"{cls} missing min-width: 0")
            self.assertIn("max-width: 100%;", m_cls.group(1), msg=f"{cls} missing max-width: 100%")

    def test_frontend_apple_hig_four_step_and_disclosure_guards(self) -> None:
        with open(os.path.join(_ROOT, "frontend/view.js"), "r", encoding="utf-8") as f:
            view_src = f.read()
        with open(os.path.join(_ROOT, "frontend/style.css"), "r", encoding="utf-8") as f:
            css_src = f.read()
        with open(os.path.join(_ROOT, "frontend/views/copy_date_panel.js"), "r", encoding="utf-8") as f:
            copy_src = f.read()
        with open(os.path.join(_ROOT, "frontend/views/kill_lock_panel.js"), "r", encoding="utf-8") as f:
            kill_src = f.read()
        with open(os.path.join(_ROOT, "frontend/views/ddl_sync_panel.js"), "r", encoding="utf-8") as f:
            ddl_src = f.read()
        with open(os.path.join(_ROOT, "frontend/views/receipt_card.js"), "r", encoding="utf-8") as f:
            receipt_src = f.read()
        with open(os.path.join(_ROOT, "frontend/views/audit_panel.js"), "r", encoding="utf-8") as f:
            audit_src = f.read()
        with open(os.path.join(_ROOT, "frontend/views/roadmap_panel.js"), "r", encoding="utf-8") as f:
            roadmap_src = f.read()

        # 1. Single topbar navigation & no duplicate sidebar nav / noise badges
        self.assertNotIn("tk-nav-section", view_src)
        self.assertNotIn("tk-nav-section", css_src)
        self.assertNotIn("AI 辅助就绪", view_src)
        self.assertIn("tk-header-seg", view_src)

        # 2. Left sidebar keeps SidebarResizer + DatabaseTree ignore-schema wiring
        self.assertIn("SidebarResizer", view_src)
        self.assertIn("DatabaseTree", view_src)
        for cb in ("onIgnoreSchema", "onIgnoreOtherSchemas", "onManageIgnoredSchemas", "openIgnoredSchemasModal"):
            self.assertIn(cb, view_src)

        # 3. Apple HIG 4-step card flow + SVG circular progress ring + live progress polling + receipt card
        for stage_label in ("选定范围", "核对清单", "执行进度", "完成回执"):
            self.assertIn(stage_label, copy_src)
        for stage_label in ("选定目标", "核对会话", "守护清场", "完成回执"):
            self.assertIn(stage_label, kill_src)
        for stage_label in ("选定范围", "核对结构", "同步进度", "完成回执"):
            self.assertIn(stage_label, ddl_src)
        self.assertIn("tk-ring-svg", ddl_src)
        self.assertIn("getDdlSyncProgress", ddl_src)
        self.assertIn("buildReceiptCard", ddl_src)
        self.assertIn("tk-ring-svg", kill_src)
        self.assertIn("getKillLockProgress", kill_src)
        self.assertIn("buildReceiptCard", kill_src)
        self.assertIn("tk-ring-svg", copy_src)
        self.assertIn("document.createElementNS", copy_src)
        self.assertIn("getCopyDateProgress", copy_src)
        self.assertIn("buildReceiptCard", copy_src)
        self.assertIn("buildReceiptCard", audit_src)
        self.assertIn("tk-receipt-hero", receipt_src)
        self.assertIn("tk-kpi-4", receipt_src)

        # 4. Secondary controls (AI, templates, strategy, SQL evidence, raw report) tucked into Modal / <details>
        self.assertIn("Modal.open", copy_src)
        self.assertIn("Modal.open", receipt_src)
        self.assertIn("超时时间 (秒)", copy_src)
        self.assertIn("timeout_sec", copy_src)
        self.assertIn("存证与环境快照", audit_src)
        self.assertIn("规划详情", roadmap_src)

        # 5. Verbose boilerplate descriptions eliminated from main canvases
        self.assertNotIn("仅填参 · 绝不盲执 SQL", copy_src)
        self.assertNotIn("私有库永久留存 · 只增不删", audit_src)
        self.assertNotIn("可扩展工具箱架构与后续能力路线图", roadmap_src)

        # 6. Anti-flicker / anti-jump guards: in-place Step 3 patching, step-change-only entrance, stable layout
        for rel_name, src in (
            ("ddl_sync_panel.js", ddl_src),
            ("copy_date_panel.js", copy_src),
            ("kill_lock_panel.js", kill_src),
        ):
            self.assertIn("_patchStep3Progress", src, msg=f"{rel_name} missing in-place Step 3 patcher")
            self.assertIn("_renderedStep", src, msg=f"{rel_name} missing step-change guard")
            self.assertNotIn(
                '"tk-apple-card tk-stage-enter"',
                src,
                msg=f"{rel_name} must not unconditionally attach tk-stage-enter on every render",
            )
            self.assertNotIn(
                "is-centered-y",
                src,
                msg=f"{rel_name} must not use vertical auto-centering that jumps as content height changes",
            )
            m_poll = re.search(r"_startProgressPolling\(taskId\)\s*\{", src)
            self.assertIsNotNone(m_poll, msg=f"{rel_name} missing _startProgressPolling")
            poll_body = self._extract_balanced_braces(src, m_poll.end() - 1)
            self.assertNotIn(
                "this.render()",
                poll_body,
                msg=f"{rel_name} _startProgressPolling must patch DOM in-place instead of calling this.render()",
            )
            self.assertIn(
                "this._patchStep3Progress()",
                poll_body,
                msg=f"{rel_name} _startProgressPolling must invoke _patchStep3Progress()",
            )

        self.assertNotIn(".tk-center-stage.is-centered-y", css_src)
        self.assertIn("scrollbar-gutter: stable;", css_src)
        m_act = re.search(r"\.tk-activity-wrap\s*\{([^}]+)\}", css_src)
        self.assertIsNotNone(m_act, msg="Missing .tk-activity-wrap rule")
        self.assertIn("position: absolute;", m_act.group(1))

        # 7. One-click backup table cleanup modal & receipt wiring
        self.assertIn("openBackupCleanupModal", receipt_src)
        self.assertIn("extractReceiptBackupTables", receipt_src)
        self.assertIn("openBackupCleanupModal", ddl_src)
        self.assertIn("openBackupCleanupModal", audit_src)
        self.assertIn("清理备份表", receipt_src)

        # 8. DDL direct-sync source/target decoupling, swap button, restore_snapshot isolation & target tree refresh
        self.assertIn("sourceConnectionId", ddl_src)
        self.assertIn("setTargetConnection", ddl_src)
        self.assertIn("swapSourceAndTarget", ddl_src)
        self.assertIn("fromSidebarBrowse", ddl_src)
        self.assertIn("handleTreeFocusChanged", ddl_src)
        self.assertIn("来源表范围", ddl_src)
        self.assertNotIn('"目标表范围"', ddl_src)
        self.assertIn("对调来源与目标并重试", ddl_src)
        self.assertIn('mode === "restore_snapshot" ? [] : [...this.form.selectedTables]', ddl_src)
        self.assertIn("_handleDdlSyncCompleted", view_src)
        self.assertIn("fromSidebarBrowse", view_src)
        self.assertIn('this.activeTab !== "ddl_extract_restore"', view_src)

    def test_frontend_inceptor_hardening_and_async_polling_guards(self) -> None:
        with open(os.path.join(_ROOT, "frontend/api.js"), "r", encoding="utf-8") as f:
            api_src = f.read()
        with open(os.path.join(_ROOT, "frontend/views/copy_date_panel.js"), "r", encoding="utf-8") as f:
            copy_src = f.read()
        with open(os.path.join(_ROOT, "frontend/views/ddl_sync_panel.js"), "r", encoding="utf-8") as f:
            ddl_src = f.read()
        with open(os.path.join(_ROOT, "frontend/views/kill_lock_panel.js"), "r", encoding="utf-8") as f:
            kill_src = f.read()

        # 1. All progress polling endpoints in api.js must pass trackInRing: false
        def _extract_api_member(name: str) -> str:
            m_mem = re.search(rf"^  {re.escape(name)}\s*:\s*([\s\S]*?)(?=^  [a-zA-Z0-9_]+\s*:|^\}};)", api_src, re.M)
            self.assertIsNotNone(m_mem, msg=f"Missing {name} in frontend/api.js")
            return m_mem.group(1)

        for fn_name in ("getCopyDateProgress", "getKillLockProgress", "getDdlSyncProgress"):
            body = _extract_api_member(fn_name)
            self.assertIn(
                "trackInRing: false",
                body,
                msg=f"{fn_name} in frontend/api.js must pass trackInRing: false to avoid pulsing ActivityHub",
            )

        # 2. Async 202 execute & run_id polling support in api.js
        for fn_name in ("executeCopyDate", "executeDdlSync"):
            body = _extract_api_member(fn_name)
            self.assertIn("async_mode=true", body, msg=f"{fn_name} must support async_mode=true")
        for fn_name in ("getCopyDateProgress", "getDdlSyncProgress"):
            body = _extract_api_member(fn_name)
            self.assertIn("run_id=", body, msg=f"{fn_name} must forward optional run_id query param")

        # 3. copy_date_panel.js: dialect-smart defaults, Inceptor-honest copy, DWS preservation, async + backoff polling & sampling controls
        for token in (
            "_isInceptorConn",
            "_userTouchedOptions",
            "retry_transient",
            "verify_rowcount",
            "中止当前任务",
            "执行失败",
            "停止并回滚当前表",
            "已回滚",
            "asyncMode: true",
            "_handleExecutionSettled",
            "POLL_BACKOFF_DELAYS_MS",
            "连接波动，重连探询中…",
            "sample_mode",
            "sample_limit",
            "sample_percent",
            "validateSamplingOptions",
            "formatSamplingLabel",
            "tkSampleLimitInput",
            "tkSamplePercentInput",
            "tkSampleCapInput",
        ):
            self.assertIn(token, copy_src, msg=f"copy_date_panel.js missing expected token: {token}")

        # 4. ddl_sync_panel.js: dialect-smart defaults, timeout_sec, Inceptor contextual modal, DWS preservation, async + backoff polling
        for token in (
            "_isInceptorConn",
            "_userTouchedOptions",
            "timeout_sec",
            "执行超时 (秒)",
            "延迟外键",
            "asyncMode: true",
            "_handleExecutionSettled",
            "POLL_BACKOFF_DELAYS_MS",
            "连接波动，重连探询中…",
        ):
            self.assertIn(token, ddl_src, msg=f"ddl_sync_panel.js missing expected token: {token}")

        # 5. kill_lock_panel.js, receipt_card.js & audit_panel.js: Inceptor lock/txn diagnostics + DWS target_kind="backend" non-regression
        with open(os.path.join(_ROOT, "frontend/views/receipt_card.js"), "r", encoding="utf-8") as f:
            receipt_src = f.read()
        with open(os.path.join(_ROOT, "frontend/views/audit_panel.js"), "r", encoding="utf-8") as f:
            audit_src = f.read()

        for token in (
            "_isInceptorConn",
            "inceptor_lock_txn",
            "INCEPTOR_TARGET_KINDS",
            "isInceptorTargetKind",
            "锁与事务诊断",
            "终止事务 / 查询",
            "仅诊断",
            "target_id",
            "target_kind",
            "can_terminate",
            "跨 CN 强杀会话",
            "pg_terminate_backend",
        ):
            self.assertIn(token, kill_src, msg=f"kill_lock_panel.js missing expected token: {token}")

        # target_kind="backend" emitted on DWS/PG sessions must NEVER trigger Inceptor rendering
        self.assertNotIn(
            "Boolean(sess.target_kind)",
            kill_src,
            msg='kill_lock_panel.js must gate on isInceptorTargetKind, never truthiness of target_kind ("backend" is DWS)',
        )
        self.assertNotIn(
            'ev.target_id ? "Inceptor-HS2"',
            kill_src,
            msg="kill_lock_panel.js Step 3 event fallback node must not treat DWS target_id as Inceptor-HS2",
        )
        self.assertNotIn(
            "tId && tKind",
            receipt_src,
            msg='receipt_card.js must gate sqlTargetFq on kindLabel (txn/query/lock), never raw tKind ("backend" is DWS)',
        )
        self.assertIn("const isInceptorTarget = Boolean(kindLabel);", receipt_src)
        self.assertIn("^(TXN|QUERY|LOCK):(.+)$", audit_src)
        self.assertIn("replace(/^PID:/i", audit_src)
        self.assertIn("target_kind: targetKind", audit_src)
        self.assertIn("target_id: targetId", audit_src)

        # 6. Anti-flicker guard explicitly verified on both copy_date_panel.js & ddl_sync_panel.js _startProgressPolling
        for rel_name, src in (
            ("copy_date_panel.js", copy_src),
            ("ddl_sync_panel.js", ddl_src),
        ):
            m_poll = re.search(r"_startProgressPolling\(taskId\)\s*\{", src)
            self.assertIsNotNone(m_poll, msg=f"{rel_name} missing _startProgressPolling")
            poll_body = self._extract_balanced_braces(src, m_poll.end() - 1)
            self.assertNotIn("this.render()", poll_body)
            self.assertIn("this._patchStep3Progress()", poll_body)
            self.assertIn("this._handleExecutionSettled(", poll_body)

    def test_python311_syntax_compatibility_all_py_files(self) -> None:
        """守卫 Python 3.11 语法兼容性（杜绝 Python 3.12+ PEP 701 f-string 反斜杠/同引号嵌套在 CI 3.11 报错）."""
        fstring_start = getattr(tokenize, "FSTRING_START", None)
        fstring_end = getattr(tokenize, "FSTRING_END", None)
        issues = []
        for sub in ("backend", "tests"):
            sub_dir = os.path.join(_ROOT, sub)
            if not os.path.isdir(sub_dir):
                continue
            for root_dir, dirs, files in os.walk(sub_dir):
                dirs[:] = [d for d in dirs if d != "__pycache__"]
                for fname in sorted(files):
                    if not fname.endswith(".py"):
                        continue
                    fpath = os.path.join(root_dir, fname)
                    rel = os.path.relpath(fpath, _ROOT)
                    with open(fpath, "r", encoding="utf-8") as fh:
                        src = fh.read()
                    try:
                        ast.parse(src, filename=rel, feature_version=(3, 11))
                    except SyntaxError as exc:
                        issues.append(f"{rel}:{exc.lineno}: ast(3.11) {exc.msg}")
                        continue
                    if fstring_start is None or fstring_end is None:
                        continue
                    stack = []
                    for tok in tokenize.generate_tokens(io.StringIO(src).readline):
                        tt, tstr, (sline, _scol), _end, _line_txt = tok
                        if tt == fstring_start:
                            q = tstr.lstrip("fFrRuUbB")
                            if stack:
                                parent_q, parent_depth = stack[-1]
                                if parent_depth > 0 and len(parent_q) == 1 and parent_q in q:
                                    issues.append(f"{rel}:{sline}: PEP701 nested f-string same quote {q!r}")
                            stack.append([q, 0])
                        elif tt == fstring_end:
                            if stack:
                                stack.pop()
                        elif stack:
                            outer_q, depth = stack[-1]
                            if tt == tokenize.OP and tstr == "{":
                                stack[-1][1] += 1
                            elif tt == tokenize.OP and tstr == "}":
                                stack[-1][1] = max(0, depth - 1)
                            elif depth > 0:
                                if tt == tokenize.NL and len(outer_q) == 1:
                                    issues.append(f"{rel}:{sline}: PEP701 newline in single-quote f-string expr")
                                elif tt == tokenize.COMMENT:
                                    issues.append(f"{rel}:{sline}: PEP701 comment in f-string expr")
                                elif tt == tokenize.STRING:
                                    if "\\" in tstr:
                                        issues.append(f"{rel}:{sline}: PEP701 backslash in f-string expr: {tstr!r}")
                                    if len(outer_q) == 1 and outer_q in tstr:
                                        issues.append(f"{rel}:{sline}: PEP701 same-quote ({outer_q}) in f-string expr: {tstr!r}")
                                elif "\\" in tstr:
                                    issues.append(f"{rel}:{sline}: PEP701 backslash token in f-string expr: {tstr!r}")
        self.assertEqual(issues, [], msg="Python 3.11 语法不兼容项:\n" + "\n".join(issues))


if __name__ == "__main__":
    unittest.main()
