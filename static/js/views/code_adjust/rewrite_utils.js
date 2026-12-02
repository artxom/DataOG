/**
 * Data.O.G 「4. 贯标后代码调整」共享工具库（SQL / XML 改写共用）
 *
 * 包含：
 * 1. 两阶段交互式补丁合成器（与后端 apply_patches 严格一致，0ms 前端实时勾选重算）
 * 2. 大文件高性能行级 Diff（公共前后缀裁剪 + Myers O(ND) 精确最小编辑脚本）
 * 3. 多编码容错解码（UTF-8 BOM / GB18030 / GBK）、通用文本下载、离线 JSON 底座解析
 */

import { el } from "../../core/dom.js";

function buildLineOffsets(text) {
  const offsets = [0];
  let idx = text.indexOf("\n");
  while (idx !== -1) {
    offsets.push(idx + 1);
    idx = text.indexOf("\n", idx + 1);
  }
  return offsets;
}

function offsetToLineCol(offsets, pos) {
  let lo = 0;
  let hi = offsets.length - 1;
  while (lo < hi) {
    const mid = (lo + hi + 1) >> 1;
    if (offsets[mid] <= pos) lo = mid;
    else hi = mid - 1;
  }
  return { line: lo + 1, col: pos - offsets[lo] + 1 };
}

function applySnippetNearLine(text, targetLine, oldSnippet, newSnippet, targetCol = 0) {
  if (!oldSnippet || oldSnippet === newSnippet) return { text, applied: false };
  const offsets = buildLineOffsets(text);
  const totalLines = offsets.length;
  if (!totalLines) return { text, applied: false };

  let effOld = oldSnippet;
  let effNew = newSnippet;
  const winStartLine = Math.max(1, targetLine - 3);
  const newlineCnt = (effOld.match(/\n/g) || []).length;
  const winEndLine = Math.min(totalLines, targetLine + 3 + newlineCnt);
  const charStart = offsets[winStartLine - 1];
  const charEnd = winEndLine < totalLines ? offsets[winEndLine] : text.length;
  const win = text.slice(charStart, charEnd);

  if (!win.includes(effOld) && win.includes("\r\n") && effOld.includes("\n") && !effOld.includes("\r\n")) {
    effOld = effOld.replace(/\n/g, "\r\n");
    effNew = effNew.replace(/\r\n/g, "\n").replace(/\n/g, "\r\n");
  }

  let bestAbs = -1;
  let bestLineDist = Infinity;
  let bestColDist = Infinity;
  let from = 0;
  while (true) {
    const found = win.indexOf(effOld, from);
    if (found === -1) break;
    const absPos = charStart + found;
    const lc = offsetToLineCol(offsets, absPos);
    const lDist = Math.abs(lc.line - targetLine);
    const cDist = targetCol > 0 ? Math.abs(lc.col - targetCol) : 0;
    if (lDist < bestLineDist || (lDist === bestLineDist && cDist < bestColDist)) {
      bestLineDist = lDist;
      bestColDist = cDist;
      bestAbs = absPos;
    }
    from = found + 1;
  }
  if (bestAbs === -1) return { text, applied: false };
  return {
    text: text.slice(0, bestAbs) + effNew + text.slice(bestAbs + effOld.length),
    applied: true,
  };
}

/**
 * 与后端严格一致的两阶段补丁合成器（返回最终文本 + 实际生效/因依赖跳过集合）
 * 兼容历史字段 `.sql` 与通用字段 `.text`
 */
export function applySelectedPatchesDetailed(originalText, patches, selectedIds) {
  const active = (patches || []).filter((p) => selectedIds.has(p.patch_id));
  const appliedIds = new Set();
  const skippedPhase2Ids = new Set();

  // Phase 1: exact spans on originalText (descending by (start, end) for zero-width safety)
  const p1 = active
    .filter((p) => (p.phase || 1) === 1)
    .sort((a, b) => b.start - a.start || b.end - a.end);
  let res = originalText;
  let lastStart = originalText.length + 1;
  for (const p of p1) {
    if (p.start < 0 || p.end > originalText.length || p.start > p.end) continue;
    if (p.end > lastStart) continue;
    res = res.slice(0, p.start) + p.replacement_text + res.slice(p.end);
    lastStart = p.start;
    appliedIds.add(p.patch_id);
  }

  // Phase 2: post-rename deterministic & LLM surgical patches anchored on phase-1 output
  for (const p2Group of [
    active.filter((p) => p.phase === 2 && p.source !== "LLM"),
    active.filter((p) => p.phase === 2 && p.source === "LLM"),
  ]) {
    p2Group.sort((a, b) => b.line - a.line || (b.col || 0) - (a.col || 0) || b.start - a.start);
    for (const p of p2Group) {
      const out = applySnippetNearLine(
        res,
        Number(p.line || 1),
        p.original_text,
        p.replacement_text,
        Number(p.col || 0)
      );
      res = out.text;
      if (out.applied) appliedIds.add(p.patch_id);
      else skippedPhase2Ids.add(p.patch_id);
    }
  }
  return { sql: res, text: res, appliedIds, skippedPhase2Ids };
}

/**
 * 与后端严格一致的两阶段补丁合成器（0ms 前端实时勾选重算）
 */
export function applySelectedPatchesClient(originalText, patches, selectedIds) {
  return applySelectedPatchesDetailed(originalText, patches, selectedIds).text;
}

/**
 * Myers O(ND) 精确最小行级编辑脚本（用于公共前后缀裁剪后的差异中段，彻底解决 >700 行 XML Diff 退化问题）
 */
function computeMyersOps(midA, midB, baseOldLine, baseNewLine, maxEditDistance = 1200) {
  const N = midA.length;
  const M = midB.length;
  const maxD = Math.min(N + M, maxEditDistance);
  const offset = maxD;
  const v = new Int32Array(2 * maxD + 1);
  const trace = [];

  let foundD = -1;
  for (let d = 0; d <= maxD; d++) {
    for (let k = -d; k <= d; k += 2) {
      let x;
      if (k === -d || (k !== d && v[offset + k - 1] < v[offset + k + 1])) {
        x = v[offset + k + 1];
      } else {
        x = v[offset + k - 1] + 1;
      }
      let y = x - k;
      while (x < N && y < M && midA[x] === midB[y]) {
        x += 1;
        y += 1;
      }
      v[offset + k] = x;
      if (x >= N && y >= M) {
        foundD = d;
        break;
      }
    }
    const snap = new Int32Array(2 * d + 1);
    for (let k = -d; k <= d; k++) {
      snap[k + d] = v[offset + k];
    }
    trace.push(snap);
    if (foundD !== -1) break;
  }

  if (foundD === -1) return null;

  const revOps = [];
  let x = N;
  let y = M;
  for (let d = foundD; d > 0; d--) {
    const prev = trace[d - 1];
    const k = x - y;
    let prevK;
    if (k === -d || (k !== d && prev[k - 1 + (d - 1)] < prev[k + 1 + (d - 1)])) {
      prevK = k + 1;
    } else {
      prevK = k - 1;
    }
    const prevX = prev[prevK + (d - 1)];
    const prevY = prevX - prevK;

    while (x > prevX && y > prevY) {
      revOps.push({
        type: "eq",
        oldLine: baseOldLine + x,
        newLine: baseNewLine + y,
        text: midA[x - 1],
      });
      x -= 1;
      y -= 1;
    }
    if (x === prevX) {
      revOps.push({
        type: "add",
        oldLine: null,
        newLine: baseNewLine + y,
        text: midB[y - 1],
      });
      y -= 1;
    } else {
      revOps.push({
        type: "del",
        oldLine: baseOldLine + x,
        newLine: null,
        text: midA[x - 1],
      });
      x -= 1;
    }
  }
  while (x > 0 && y > 0) {
    revOps.push({
      type: "eq",
      oldLine: baseOldLine + x,
      newLine: baseNewLine + y,
      text: midA[x - 1],
    });
    x -= 1;
    y -= 1;
  }
  revOps.reverse();
  return revOps;
}

/**
 * 生成紧凑的行级上下文 Diff 行列表（先裁公共前后缀，再对中段执行精确 Myers O(ND) Diff）
 */
export function computeLineDiffRows(originalText, rewrittenText, contextRadius = 2) {
  const normOrig = String(originalText || "").replace(/\r\n/g, "\n");
  const normNew = String(rewrittenText || "").replace(/\r\n/g, "\n");
  const a = normOrig.split("\n");
  const b = normNew.split("\n");
  if (normOrig === normNew) {
    return { rows: [], unifiedText: "", changedLines: 0 };
  }

  const n = a.length;
  const m = b.length;

  // 1. Trim common prefix & suffix first (O(N))
  let pre = 0;
  while (pre < n && pre < m && a[pre] === b[pre]) {
    pre += 1;
  }
  let suf = 0;
  while (n - 1 - suf >= pre && m - 1 - suf >= pre && a[n - 1 - suf] === b[m - 1 - suf]) {
    suf += 1;
  }

  const ops = [];
  for (let i = 0; i < pre; i++) {
    ops.push({ type: "eq", oldLine: i + 1, newLine: i + 1, text: a[i] });
  }

  const midA = a.slice(pre, n - suf);
  const midB = b.slice(pre, m - suf);

  if (midA.length === 0) {
    for (let j = 0; j < midB.length; j++) {
      ops.push({ type: "add", oldLine: null, newLine: pre + j + 1, text: midB[j] });
    }
  } else if (midB.length === 0) {
    for (let i = 0; i < midA.length; i++) {
      ops.push({ type: "del", oldLine: pre + i + 1, newLine: null, text: midA[i] });
    }
  } else {
    // 2. Run Myers O(ND) on trimmed middle slice (fast & exact even for 1000+ line XML with top+bottom edits)
    const myersOps = computeMyersOps(midA, midB, pre, pre, 1200);
    if (myersOps !== null) {
      for (const op of myersOps) ops.push(op);
    } else if (midA.length === midB.length) {
      for (let i = 0; i < midA.length; i++) {
        if (midA[i] === midB[i]) {
          ops.push({ type: "eq", oldLine: pre + i + 1, newLine: pre + i + 1, text: midA[i] });
        } else {
          ops.push({ type: "del", oldLine: pre + i + 1, newLine: null, text: midA[i] });
          ops.push({ type: "add", oldLine: null, newLine: pre + i + 1, text: midB[i] });
        }
      }
    } else {
      for (let i = 0; i < midA.length; i++) {
        ops.push({ type: "del", oldLine: pre + i + 1, newLine: null, text: midA[i] });
      }
      for (let j = 0; j < midB.length; j++) {
        ops.push({ type: "add", oldLine: null, newLine: pre + j + 1, text: midB[j] });
      }
    }
  }

  for (let k = 0; k < suf; k++) {
    ops.push({
      type: "eq",
      oldLine: n - suf + k + 1,
      newLine: m - suf + k + 1,
      text: a[n - suf + k],
    });
  }

  // Keep only changed ops + contextRadius surrounding equal lines
  const keep = new Array(ops.length).fill(false);
  let changedLines = 0;
  for (let i = 0; i < ops.length; i++) {
    if (ops[i].type !== "eq") {
      changedLines += 1;
      for (let k = Math.max(0, i - contextRadius); k <= Math.min(ops.length - 1, i + contextRadius); k++) {
        keep[k] = true;
      }
    }
  }

  const rows = [];
  const unifiedLines = ["--- original", "+++ rewritten"];
  let skipping = false;
  for (let i = 0; i < ops.length; i++) {
    if (!keep[i]) {
      if (!skipping && rows.length > 0) {
        rows.push({ type: "hunk", text: "..." });
        unifiedLines.push("@@ ... @@");
        skipping = true;
      }
      continue;
    }
    skipping = false;
    rows.push(ops[i]);
    const prefix = ops[i].type === "del" ? "-" : ops[i].type === "add" ? "+" : " ";
    unifiedLines.push(prefix + ops[i].text);
  }
  return { rows, unifiedText: unifiedLines.join("\n"), changedLines };
}

export function downloadTextFile(filename, content, mimeType = "text/plain;charset=utf-8") {
  const blob = new Blob([content], { type: mimeType });
  const url = URL.createObjectURL(blob);
  const a = document.createElement("a");
  a.href = url;
  a.download = filename;
  document.body.appendChild(a);
  a.click();
  a.remove();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}

/**
 * 优先按严格 UTF-8 解码上传脚本/XML，若遇 GB18030/GBK 字节流则自动回退解码避免中文乱码
 */
export async function decodeFileWithFallback(file) {
  if (!file) return "";
  if (typeof file.arrayBuffer === "function" && typeof TextDecoder !== "undefined") {
    const buf = await file.arrayBuffer();
    const bytes = new Uint8Array(buf);
    try {
      return new TextDecoder("utf-8", { fatal: true }).decode(bytes).replace(/^\uFEFF/, "");
    } catch (_utfErr) {
      for (const enc of ["gb18030", "gbk"]) {
        try {
          return new TextDecoder(enc).decode(bytes);
        } catch (_encErr) {
          // try next encoding
        }
      }
      return new TextDecoder("utf-8").decode(bytes);
    }
  }
  return await file.text();
}

/**
 * 解析当前生效字段净映射列表（支持离线 JSON 底座与工作区上下文）
 */
export function getMappingsListFromSource(externalJsonText, context) {
  if (externalJsonText) {
    try {
      const obj = JSON.parse(externalJsonText);
      if (Array.isArray(obj.effective_column_mappings) && obj.effective_column_mappings.length) {
        return obj.effective_column_mappings;
      }
      if (Array.isArray(obj.changes) && obj.changes.length) {
        return obj.changes
          .filter(
            (c) =>
              String(c.event_type || "MIGRATION").toUpperCase() === "MIGRATION" &&
              String(c.status || "APPLIED").toUpperCase() === "APPLIED"
          )
          .map((c) => ({
            schema_name: c.schema_name || "public",
            table_name: c.table_name || "",
            original_col_name: c.before_col_name || "",
            current_col_name: c.after_col_name || c.before_col_name || "",
            original_col_type: c.before_col_type || "",
            current_col_type: c.after_col_type || c.before_col_type || "",
            name_changed:
              String(c.before_col_name || "").toLowerCase() !==
              String(c.after_col_name || c.before_col_name || "").toLowerCase(),
            type_changed: Boolean(c.type_changed),
            risk_level: c.risk_level || "L4",
            std_code: c.std_code || "",
          }));
      }
      return [];
    } catch (_e) {
      return [];
    }
  }
  return context?.effective_mappings || [];
}

/**
 * 共享纯安全 DOM 交互式 Diff 渲染器
 */
export function renderDiffViewer(live, emptyText) {
  if (!live.changed || !live.diff.rows.length) {
    return el("div", {
      className: "grid-empty",
      style: { padding: "36px 20px" },
      text: emptyText,
    });
  }
  return el(
    "div",
    { className: "sql-diff-viewer mono" },
    live.diff.rows.map((r) => {
      if (r.type === "hunk") {
        return el("div", { className: "sql-diff-line is-hunk", text: "···" });
      }
      const cls =
        r.type === "del"
          ? "sql-diff-line is-del"
          : r.type === "add"
          ? "sql-diff-line is-add"
          : "sql-diff-line is-eq";
      const sign = r.type === "del" ? "-" : r.type === "add" ? "+" : " ";
      return el(
        "div",
        { className: cls },
        el("span", { className: "sql-diff-ln", text: r.oldLine != null ? String(r.oldLine) : "" }),
        el("span", { className: "sql-diff-ln", text: r.newLine != null ? String(r.newLine) : "" }),
        el("span", { className: "sql-diff-sign", text: sign }),
        el("span", { className: "sql-diff-code", text: r.text })
      );
    })
  );
}
