"""单库落标贯标模块 — 基于变更日志与元数据缓存的 XML 脚本智能改写服务混入类."""

from __future__ import annotations

import datetime
import io
import json
import os
import re
import zipfile
from typing import Any, Callable, Dict, List, Optional, Sequence, Set, Tuple

from core.platform.dialects import clean_identifier_input
from core.platform.import_progress import ProgressCallback, noop_progress
from modules.standard_migrator.sql_rewrite_mixin import (
    MAX_BATCH_SCRIPTS,
    MAX_SQL_SCRIPT_BYTES,
    _decode_sql_bytes,
    _safe_script_filename,
)
from modules.standard_migrator.sql_rewriter import build_unified_diff
from modules.standard_migrator.xml_rewrite_llm import (
    _check_xml_well_formed_safe,
    enhance_xml_rewrite_with_llm,
)
from modules.standard_migrator.xml_rewriter import (
    MetaColumnSpec,
    MetadataIndex,
    TableMetadataSpec,
    XmlRewriteOptions,
    rewrite_xml_deterministic,
)

MAX_XML_SCRIPT_BYTES = MAX_SQL_SCRIPT_BYTES  # 4 MB per XML file
ALLOWED_XML_EXTENSIONS = (".xml", ".jbo", ".hbm", ".mapper", ".txt")


class _StandardXmlRewriteMixin:
    """XML 映射/脚本自动改写（确定性精确 Span + 元数据漂移比对 + `<class>` 级 AI 手术刀 + 批量导出）."""

    def _load_cached_table_metadata_specs(
        self, connection_id: str = ""
    ) -> MetadataIndex:
        """从工作区 Layer 3 `meta_columns` 与 `meta_tables` 加载完整列类型、注释与主键缓存（含多连接冲突防线）."""
        eff_cid = (connection_id or "").strip()
        per_conn_tables: Dict[Tuple[str, str], Dict[str, TableMetadataSpec]] = {}
        pk_from_meta_tables: Dict[Tuple[str, str, str], List[str]] = {}
        try:
            with self.ctx.store.module_db(scope="workspace") as conn:
                if eff_cid:
                    t_rows = conn.execute(
                        "SELECT connection_id, schema_name, table_name, primary_keys_json FROM meta_tables WHERE connection_id = ?",
                        (eff_cid,),
                    ).fetchall()
                    c_rows = conn.execute(
                        """
                        SELECT connection_id, schema_name, table_name, ordinal_position, column_name,
                               data_type, normalized_type, column_comment, is_primary_key
                        FROM meta_columns
                        WHERE connection_id = ?
                        ORDER BY schema_name ASC, table_name ASC, ordinal_position ASC
                        """,
                        (eff_cid,),
                    ).fetchall()
                else:
                    t_rows = conn.execute(
                        "SELECT connection_id, schema_name, table_name, primary_keys_json FROM meta_tables"
                    ).fetchall()
                    c_rows = conn.execute(
                        """
                        SELECT connection_id, schema_name, table_name, ordinal_position, column_name,
                               data_type, normalized_type, column_comment, is_primary_key
                        FROM meta_columns
                        ORDER BY connection_id ASC, schema_name ASC, table_name ASC, ordinal_position ASC
                        """
                    ).fetchall()

            for tr in t_rows:
                cid = str(tr["connection_id"] or "").strip()
                sch = clean_identifier_input(str(tr["schema_name"] or "")) or "public"
                tbl = clean_identifier_input(str(tr["table_name"] or ""))
                if not tbl:
                    continue
                raw_pks = str(tr["primary_keys_json"] or "[]")
                try:
                    pk_list = json.loads(raw_pks)
                except Exception:
                    pk_list = []
                if isinstance(pk_list, list) and pk_list:
                    pk_from_meta_tables[(sch.lower(), tbl.lower(), cid)] = [
                        clean_identifier_input(str(x))
                        for x in pk_list
                        if clean_identifier_input(str(x))
                    ]

            for cr in c_rows:
                cid = str(cr["connection_id"] or "").strip()
                sch = clean_identifier_input(str(cr["schema_name"] or "")) or "public"
                tbl = clean_identifier_input(str(cr["table_name"] or ""))
                col = clean_identifier_input(str(cr["column_name"] or ""))
                if not tbl or not col:
                    continue
                tbl_key = (sch.lower(), tbl.lower())
                conn_bucket = per_conn_tables.setdefault(tbl_key, {})
                tspec = conn_bucket.get(cid)
                if tspec is None:
                    tspec = TableMetadataSpec(schema_name=sch, table_name=tbl)
                    conn_bucket[cid] = tspec
                col_l = col.lower()
                is_pk = bool(int(cr["is_primary_key"] or 0))
                if col_l not in tspec.columns:
                    tspec.columns[col_l] = MetaColumnSpec(
                        column_name=col,
                        data_type=str(cr["data_type"] or ""),
                        normalized_type=str(cr["normalized_type"] or ""),
                        column_comment=str(cr["column_comment"] or ""),
                        is_primary_key=is_pk,
                        ordinal_position=int(cr["ordinal_position"] or 0),
                    )
                    if is_pk and all(p.lower() != col_l for p in tspec.primary_keys):
                        tspec.primary_keys.append(col)

            for (sch_l, tbl_l), conn_bucket in per_conn_tables.items():
                for cid, tspec in conn_bucket.items():
                    if not tspec.primary_keys and (sch_l, tbl_l, cid) in pk_from_meta_tables:
                        tspec.primary_keys = list(pk_from_meta_tables[(sch_l, tbl_l, cid)])
        except Exception:
            pass

        resolved_specs: List[TableMetadataSpec] = []
        conflicting_tables: Dict[Tuple[str, str], List[str]] = {}
        for tbl_key, conn_bucket in per_conn_tables.items():
            if len(conn_bucket) == 1:
                resolved_specs.append(next(iter(conn_bucket.values())))
                continue
            # Multiple connections cached the same (schema, table): allow only if column types & PKs agree
            sigs = set()
            for tspec in conn_bucket.values():
                col_sig = tuple(
                    sorted(
                        (
                            c_l,
                            (mc.normalized_type or mc.data_type or "").strip().lower(),
                        )
                        for c_l, mc in tspec.columns.items()
                    )
                )
                pk_sig = tuple(p.lower() for p in tspec.primary_keys)
                sigs.add((col_sig, pk_sig))
            if len(sigs) == 1:
                resolved_specs.append(next(iter(conn_bucket.values())))
            else:
                conflicting_tables[tbl_key] = sorted(conn_bucket.keys())

        return MetadataIndex(resolved_specs, conflicting_tables=conflicting_tables)

    def analyze_and_rewrite_xml_scripts(
        self,
        *,
        scripts: Sequence[Dict[str, str]],
        connection_id: str = "",
        since_checkpoint_id: Optional[int] = None,
        external_changelog_json: Optional[str] = None,
        profile: str = "auto",
        default_schema: str = "",
        rewrite_types: bool = True,
        rewrite_comments: bool = False,
        sync_with_metadata: bool = False,
        auto_apply_medium: bool = False,
        fix_encoding_declaration: bool = False,
        mode: str = "deterministic",
        provider_id: str = "",
        model: str = "",
        llm_audit: bool = False,
        dialect: str = "",
        progress_cb: ProgressCallback = noop_progress,
        cancel_check: Optional[Callable[[], bool]] = None,
    ) -> Dict[str, Any]:
        """对单个或多个 XML 文件执行「确定性精确 Span + 可选元数据漂移比对 + `<class>` 级 AI 手术刀」改写."""
        report = progress_cb or noop_progress
        used_batch_names: Set[str] = set()
        script_list: List[Dict[str, str]] = []
        for i, s in enumerate(scripts or [], start=1):
            raw_name = str(s.get("filename") or f"mapping_{i}.xml")
            base_safe = _safe_script_filename(raw_name, fallback=f"mapping_{i}.xml")
            stem, ext = os.path.splitext(base_safe)
            if not ext:
                ext = ".xml"
            cand = f"{stem}{ext}"
            suffix = 2
            while cand.lower() in used_batch_names:
                cand = f"{stem}_{suffix}{ext}"
                suffix += 1
            used_batch_names.add(cand.lower())
            script_list.append(
                {
                    "filename": cand,
                    "original_filename": raw_name,
                    "content": str(s.get("content") or ""),
                }
            )
        if not script_list:
            raise ValueError("请先上传或粘贴至少一个 XML 文件")
        if len(script_list) > MAX_BATCH_SCRIPTS:
            raise ValueError(f"单次批量改写上限为 {MAX_BATCH_SCRIPTS} 个 XML 文件")

        report(10.0, "加载变更台账与元数据缓存", "正在加载工作区生效变更链与表字段主键缓存...", 0, len(script_list))
        registry, source_info = self._build_change_registry(
            connection_id=connection_id,
            since_checkpoint_id=since_checkpoint_id,
            external_changelog_json=external_changelog_json,
        )
        eff_cid = str(source_info.get("connection_id") or connection_id or "").strip()
        metadata_index = self._load_cached_table_metadata_specs(connection_id=eff_cid)

        eff_dialect = (dialect or "").strip().upper()
        if not eff_dialect and eff_cid:
            prof = self.ctx.connection_hub.get_profile(eff_cid)
            if prof and prof.db_type:
                eff_dialect = prof.db_type
        if not eff_dialect and registry.mappings:
            eff_dialect = registry.mappings[0].db_type or "DWS"
        if not eff_dialect:
            eff_dialect = "DWS"

        eff_profile = (profile or "auto").strip().lower()
        if eff_profile not in ("auto", "jbo", "mybatis", "generic_xml"):
            eff_profile = "auto"

        eff_mode = (mode or "deterministic").strip().lower()
        if eff_mode not in ("deterministic", "hybrid"):
            eff_mode = "deterministic"

        opts = XmlRewriteOptions(
            profile=eff_profile,
            default_schema=(default_schema or "").strip(),
            rewrite_types=bool(rewrite_types),
            rewrite_comments=bool(rewrite_comments),
            sync_with_metadata=bool(sync_with_metadata),
            auto_apply_medium_confidence=bool(auto_apply_medium),
            fix_encoding_declaration=bool(fix_encoding_declaration),
            db_type=eff_dialect,
        )

        total_files = len(script_list)
        file_results: List[Dict[str, Any]] = []
        agg_det_patches = 0
        agg_llm_patches = 0
        agg_selected_patches = 0
        agg_advisories = 0
        agg_changed_files = 0
        agg_total_tokens = 0
        agg_stale_keys = 0
        agg_dup_defs = 0
        agg_meta_drifts = 0

        for idx, item in enumerate(script_list, start=1):
            if cancel_check and cancel_check():
                raise ValueError("任务已取消")
            fname = item["filename"]
            xml_text = item["content"]
            base_pct = 15.0 + 75.0 * ((idx - 1) / max(1, total_files))
            report(
                base_pct,
                "Stage 1 精确 Span 确定性改写与体检",
                f"[{idx}/{total_files}] 正在解析 {fname}...",
                idx - 1,
                total_files,
            )

            det_res = rewrite_xml_deterministic(
                xml_text,
                registry,
                opts,
                metadata_index=metadata_index,
            )

            has_hotspots = any(a.needs_llm for a in (det_res.get("advisories") or [])) or any(
                p.confidence == "MEDIUM" and not p.selected for p in (det_res.get("patches") or [])
            )
            should_run_llm = eff_mode == "hybrid" and (
                has_hotspots or bool(llm_audit)
            )

            if should_run_llm:
                def _batch_cb(cur_b: int, tot_b: int, label: str) -> None:
                    sub_pct = min(
                        94.0,
                        base_pct + (75.0 / max(1, total_files)) * (0.4 + 0.55 * (cur_b / max(1, tot_b))),
                    )
                    report(
                        sub_pct,
                        "Stage 2 AI 手术刀分批增强",
                        f"[{idx}/{total_files}] {fname}：{label}",
                        idx - 1,
                        total_files,
                    )

                final_res = enhance_xml_rewrite_with_llm(
                    original_xml=xml_text,
                    det_result=det_res,
                    registry=registry,
                    llm_hub=self.ctx.llm_hub,
                    metadata_index=metadata_index,
                    provider_id=provider_id,
                    model=model,
                    dialect=eff_dialect,
                    llm_audit=bool(llm_audit),
                    cancel_check=cancel_check,
                    progress_cb=_batch_cb,
                )
            else:
                final_res = dict(det_res)
                final_res["llm_meta"] = {
                    "used": False,
                    "provider_id": provider_id or "",
                    "model": model or "",
                    "hunks_sent": 0,
                    "batches_sent": 0,
                    "prompt_tokens": 0,
                    "completion_tokens": 0,
                    "total_tokens": 0,
                    "latency_ms": 0,
                    "accepted_patches": 0,
                    "rejected_patches": 0,
                    "rejected_reasons": [],
                    "notes": [],
                    "skipped_reason": (
                        "当前处于纯确定性规则模式（0 Token）"
                        if eff_mode == "deterministic"
                        else "确定性规则引擎已 100% 覆盖全部命中项，无陈旧主键或待判定热点（0 Token 短路）"
                    ),
                    "error": "",
                }

            patches_objs = final_res.get("patches") or []
            advisories_objs = final_res.get("advisories") or []
            rewritten_xml = str(final_res.get("rewritten_xml") or xml_text)
            diff_text = build_unified_diff(xml_text, rewritten_xml, filename=fname)
            health_sum = dict(final_res.get("health_summary") or {})
            wf_ok, wf_err = _check_xml_well_formed_safe(
                rewritten_xml, allow_fragment_wrap=False
            )
            if (
                not wf_ok
                and "junk after document element" in wf_err.lower()
                and not re.match(r"^\s*(?:<\?xml\b|<!DOCTYPE\b)", rewritten_xml, re.I)
                and rewritten_xml.strip().startswith("<")
                and rewritten_xml.strip().endswith(">")
            ):
                frag_ok, _ = _check_xml_well_formed_safe(
                    rewritten_xml, allow_fragment_wrap=True
                )
                if frag_ok:
                    wf_ok, wf_err = True, ""
            health_sum["well_formed"] = bool(wf_ok)
            health_sum["well_formed_error"] = "" if wf_ok else wf_err

            det_cnt = sum(1 for p in patches_objs if p.source == "DETERMINISTIC")
            llm_cnt = sum(1 for p in patches_objs if p.source == "LLM")
            sel_cnt = sum(1 for p in patches_objs if p.selected)
            high_cnt = sum(1 for p in patches_objs if p.confidence == "HIGH")
            med_cnt = sum(1 for p in patches_objs if p.confidence == "MEDIUM")
            low_cnt = sum(1 for p in patches_objs if p.confidence == "LOW")
            err_adv = sum(1 for a in advisories_objs if a.severity == "ERROR")
            warn_adv = sum(1 for a in advisories_objs if a.severity == "WARN")
            changed = rewritten_xml != xml_text

            agg_det_patches += det_cnt
            agg_llm_patches += llm_cnt
            agg_selected_patches += sel_cnt
            agg_advisories += len(advisories_objs)
            agg_total_tokens += int((final_res.get("llm_meta") or {}).get("total_tokens") or 0)
            agg_stale_keys += int(health_sum.get("stale_key_count") or 0)
            agg_dup_defs += int(health_sum.get("duplicate_class_count") or 0) + int(
                health_sum.get("duplicate_attr_count") or 0
            )
            agg_meta_drifts += int(health_sum.get("metadata_drift_count") or 0)
            if changed:
                agg_changed_files += 1

            file_results.append(
                {
                    "script_index": idx - 1,
                    "filename": fname,
                    "original_filename": item.get("original_filename") or fname,
                    "profile": str(final_res.get("profile") or "jbo"),
                    "encoding_declared": str(final_res.get("encoding_declared") or "UTF-8"),
                    "changed": changed,
                    "line_count": len(xml_text.splitlines()),
                    "original_xml": xml_text,
                    "rewritten_xml": rewritten_xml,
                    "unified_diff": diff_text,
                    "touched_tables": final_res.get("touched_tables") or [],
                    "patches": [p.to_dict() for p in patches_objs],
                    "advisories": [a.to_dict() for a in advisories_objs],
                    "health_summary": health_sum,
                    "llm_meta": final_res.get("llm_meta") or {},
                    "stats": {
                        "total_patches": len(patches_objs),
                        "deterministic_patches": det_cnt,
                        "llm_patches": llm_cnt,
                        "selected_patches": sel_cnt,
                        "high_confidence": high_cnt,
                        "medium_confidence": med_cnt,
                        "low_confidence": low_cnt,
                        "advisory_count": len(advisories_objs),
                        "error_advisories": err_adv,
                        "warn_advisories": warn_adv,
                    },
                }
            )

        msg = (
            f"已完成 {total_files} 份 XML 改写与结构体检：命中 {agg_det_patches} 处确定性补丁"
            + (f"、{agg_llm_patches} 处 AI 建议" if agg_llm_patches else "")
            + (f"、{agg_advisories} 处体检/风险预警" if agg_advisories else "")
        )
        if not registry.mappings and not opts.sync_with_metadata and agg_det_patches == 0:
            msg += "（当前变更台账为空；可先执行贯标、导入 JSON 底座或开启「库表元数据漂移比对」）"

        report(98.0, "生成 Diff 与审计清单", msg, total_files, total_files)
        return {
            "ok": True,
            "mode": eff_mode,
            "dialect": eff_dialect,
            "source": {
                **source_info,
                "metadata_cached_tables": metadata_index.table_count,
            },
            "options": {
                "profile": opts.profile,
                "default_schema": opts.default_schema,
                "rewrite_types": opts.rewrite_types,
                "rewrite_comments": opts.rewrite_comments,
                "sync_with_metadata": opts.sync_with_metadata,
                "auto_apply_medium": opts.auto_apply_medium_confidence,
                "fix_encoding_declaration": opts.fix_encoding_declaration,
                "llm_audit": bool(llm_audit),
            },
            "aggregate": {
                "total_files": total_files,
                "changed_files": agg_changed_files,
                "deterministic_patches": agg_det_patches,
                "llm_patches": agg_llm_patches,
                "selected_patches": agg_selected_patches,
                "advisory_count": agg_advisories,
                "total_tokens": agg_total_tokens,
                "stale_key_count": agg_stale_keys,
                "duplicate_def_count": agg_dup_defs,
                "metadata_drift_count": agg_meta_drifts,
            },
            "files": file_results,
            "message": msg,
        }

    def export_rewritten_xml_zip(
        self, files: Sequence[Dict[str, Any]]
    ) -> bytes:
        """将确认后的改写 XML 文件与 Diff / Markdown 审计报告打包为 .zip 字节流."""
        if not files:
            raise ValueError("没有可导出的改写 XML 文件")
        now_str = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        buf = io.BytesIO()
        used_names: Set[str] = set()
        report_lines = [
            "# Data.O.G XML 映射/脚本落标自动改写与结构体检报告",
            "",
            f"- 导出时间：{now_str}",
            f"- XML 文件总数：{len(files)}",
            "",
            "| XML 文件名 | 方言 Profile | 采纳改动数 | 体检/风险预警数 | 状态 |",
            "| :--- | :---: | :---: | :---: | :--- |",
        ]
        audit_items: List[Dict[str, Any]] = []

        with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            for idx, item in enumerate(files, start=1):
                base_name = _safe_script_filename(str(item.get("filename") or f"mapping_{idx}.xml"), fallback=f"mapping_{idx}.xml")
                stem, ext = os.path.splitext(base_name)
                if not ext:
                    ext = ".xml"
                candidate = f"{stem}{ext}"
                suffix = 2
                while candidate.lower() in used_names:
                    candidate = f"{stem}_{suffix}{ext}"
                    suffix += 1
                used_names.add(candidate.lower())

                rewritten_xml = str(item.get("rewritten_xml") or "")
                diff_txt = str(item.get("unified_diff") or "")
                profile = str(item.get("profile") or "jbo")
                applied_cnt = int(item.get("applied_patch_count") or 0)
                adv_cnt = int(item.get("advisory_count") or 0)
                changed = bool(item.get("changed"))

                zf.writestr(f"rewritten/{candidate}", rewritten_xml.encode("utf-8"))
                if diff_txt.strip():
                    zf.writestr(f"diffs/{candidate}.diff", diff_txt.encode("utf-8"))

                status_lbl = "已改写" if changed else "无变更"
                report_lines.append(
                    f"| `{candidate}` | `{profile}` | {applied_cnt} | {adv_cnt} | {status_lbl} |"
                )
                audit_items.append(
                    {
                        "filename": candidate,
                        "profile": profile,
                        "changed": changed,
                        "applied_patch_count": applied_cnt,
                        "advisory_count": adv_cnt,
                    }
                )

            zf.writestr("XML_REWRITE_REPORT.md", "\n".join(report_lines).encode("utf-8"))
            zf.writestr(
                "XML_REWRITE_AUDIT.json",
                json.dumps(
                    {
                        "exported_at": now_str,
                        "file_count": len(audit_items),
                        "files": audit_items,
                    },
                    ensure_ascii=False,
                    indent=2,
                ).encode("utf-8"),
            )

        return buf.getvalue()
