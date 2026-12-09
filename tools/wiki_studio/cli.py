"""Data.O.G Wiki 持续同步与按章增量录制命令行工具 (tools/wiki_studio/cli.py).

纯 Python 标准库实现 `status` / `verify-assets` / `build-data` / `mark-synced` 全部治理子命令，
零外部依赖即可在任意开发机或发布前自检中执行；`record` / `verify-e2e` 按需调度独立虚拟环境中的
Playwright + edge-tts + FFmpeg 对受影响章节执行定向重录（单章 ~70 秒，其余章节保持原样）。
"""

from __future__ import annotations

import argparse
import fnmatch
import hashlib
import importlib
import json
import os
import re
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from tools.wiki_studio.paths import (  # noqa: E402
    CHAPTER_MAP_PATH,
    MANIFESTS_DIR,
    REPO_ROOT,
    STUDIO_DIR,
    STUDIO_STATE_PATH,
    WIKI_DIR,
)


def _load_json(path: Path) -> Dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def _save_json(path: Path, payload: Dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def _run_git(args: Sequence[str], *, cwd: Path = REPO_ROOT) -> Tuple[int, str]:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    return proc.returncode, proc.stdout.strip()


def _detect_app_version() -> str:
    kernel = REPO_ROOT / "core" / "app_kernel.py"
    if kernel.is_file():
        m = re.search(r'^APP_VERSION\s*=\s*"([^"]+)"', kernel.read_text(encoding="utf-8"), re.M)
        if m:
            return m.group(1).strip()
    return "4.9.1"


def _match_glob(rel_path: str, pattern: str) -> bool:
    """支持 `**` 多级递归通配符的 POSIX 路径匹配（不依赖 Python 版本差异）."""
    norm_path = rel_path.replace("\\", "/").lstrip("./")
    norm_pat = pattern.replace("\\", "/").lstrip("./")
    if norm_pat.endswith("/**"):
        prefix = norm_pat[:-3].rstrip("/")
        return norm_path == prefix or norm_path.startswith(prefix + "/")
    if "**" in norm_pat:
        regex = "^" + re.escape(norm_pat).replace(r"\*\*", ".*").replace(r"\*", "[^/]*") + "$"
        return re.match(regex, norm_path) is not None
    return fnmatch.fnmatch(norm_path, norm_pat)


def _compute_part_script_hash(part_name: str) -> str:
    p = STUDIO_DIR / f"{part_name}.py"
    if not p.is_file():
        return ""
    return hashlib.sha256(p.read_bytes()).hexdigest()[:16]


def collect_changed_files(since_ref: str, *, include_working_tree: bool = True, repo_root: Path = REPO_ROOT) -> List[str]:
    """收集自基准提交以来的已提交改动与当前工作区已追踪改动文件路径（不含未追踪用户临时文件）."""
    changed: Set[str] = set()
    if since_ref:
        rc, out = _run_git(["diff", "--name-only", f"{since_ref}..HEAD"], cwd=repo_root)
        if rc == 0 and out:
            for line in out.splitlines():
                line = line.strip()
                if line:
                    changed.add(line.replace("\\", "/"))
    if include_working_tree:
        for cmd in (["diff", "--name-only"], ["diff", "--cached", "--name-only"]):
            rc, out = _run_git(cmd, cwd=repo_root)
            if rc == 0 and out:
                for line in out.splitlines():
                    line = line.strip()
                    if line:
                        changed.add(line.replace("\\", "/"))
    return sorted(changed)


def compute_stale_report(
    *,
    since_ref: Optional[str] = None,
    changed_files: Optional[Sequence[str]] = None,
    include_working_tree: bool = True,
    chapter_map: Optional[Dict[str, Any]] = None,
    studio_state: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """根据源码变更路径与 chapter_map.json 精确计算哪些 Wiki 章节需要重录."""
    cmap = chapter_map if chapter_map is not None else _load_json(CHAPTER_MAP_PATH)
    state = (
        studio_state
        if studio_state is not None
        else (_load_json(STUDIO_STATE_PATH) if STUDIO_STATE_PATH.is_file() else {})
    )
    eff_since = since_ref if since_ref is not None else str(state.get("last_filmed_commit") or "")
    files = (
        sorted(set(f.replace("\\", "/") for f in changed_files))
        if changed_files is not None
        else collect_changed_files(eff_since, include_working_tree=include_working_tree)
    )

    ignored_patterns = list(cmap.get("ignored_paths") or [])
    functional_files: List[str] = []
    ignored_files: List[str] = []
    for f in files:
        if any(_match_glob(f, pat) for pat in ignored_patterns):
            ignored_files.append(f)
        else:
            functional_files.append(f)

    stale_chapters: List[Dict[str, Any]] = []
    fresh_chapters: List[str] = []
    matched_functional: Set[str] = set()

    for ch in cmap.get("chapters") or []:
        cid = ch["id"]
        patterns = ch.get("watch_patterns") or []
        hits = [f for f in functional_files if any(_match_glob(f, pat) for pat in patterns)]
        if hits:
            matched_functional.update(hits)
            stale_chapters.append(
                {
                    "id": cid,
                    "title": ch.get("title", cid),
                    "part": ch.get("part", ""),
                    "function": ch.get("function", ""),
                    "matched_files": hits,
                }
            )
        else:
            fresh_chapters.append(cid)

    unmapped_functional = sorted(set(functional_files) - matched_functional)
    return {
        "since_ref": eff_since,
        "app_version": _detect_app_version(),
        "last_filmed_version": state.get("last_filmed_version", ""),
        "total_changed_files": len(files),
        "functional_changed_files": functional_files,
        "ignored_changed_files": ignored_files,
        "unmapped_functional_files": unmapped_functional,
        "stale_chapters": stale_chapters,
        "fresh_chapters": fresh_chapters,
        "needs_rerecord": len(stale_chapters) > 0,
    }


def verify_wiki_assets(wiki_dir: Path = WIKI_DIR) -> Dict[str, Any]:
    """纯标准库校验 wiki/ 资产完整性、零孤立文件、零内联脚本与零 XSS 注入点."""
    errors: List[str] = []
    index_html = wiki_dir / "index.html"
    data_js = wiki_dir / "assets" / "js" / "wiki_data.js"
    app_js = wiki_dir / "assets" / "js" / "wiki_app.js"
    for req in (index_html, data_js, app_js):
        if not req.is_file():
            errors.append(f"缺少必需文件: {req}")

    if errors:
        return {"ok": False, "errors": errors}

    html_src = index_html.read_text(encoding="utf-8")
    for body in re.findall(r"<script\b[^>]*>(.*?)</script>", html_src, flags=re.DOTALL | re.IGNORECASE):
        if body.strip():
            errors.append("wiki/index.html 存在禁止的内联 <script> 代码块")

    unsafe_dom_re = re.compile(r"\b(innerHTML|outerHTML|insertAdjacentHTML|document\.write)\b")
    blocking_re = re.compile(r"(?<!\.)\b(alert|confirm|prompt)\s*\(")
    for jf in (wiki_dir / "assets" / "js").glob("*.js"):
        for lineno, line in enumerate(jf.read_text(encoding="utf-8").splitlines(), start=1):
            st = line.strip()
            if st.startswith("//") or st.startswith("*") or st.startswith("/*"):
                continue
            if unsafe_dom_re.search(line):
                errors.append(f"{jf.name}:{lineno} 命中不安全 DOM API")
            if blocking_re.search(line):
                errors.append(f"{jf.name}:{lineno} 命中阻塞弹窗 API")

    data_text = data_js.read_text(encoding="utf-8")
    refs = set(re.findall(r"media/[^\x22\x27]+", data_text))
    disk = set(str(p.relative_to(wiki_dir)).replace("\\", "/") for p in (wiki_dir / "media").rglob("*") if p.is_file())
    missing = sorted(refs - disk)
    orphans = sorted(disk - refs)
    if missing:
        errors.append(f"缺失引用媒体资产 ({len(missing)}): {', '.join(missing[:5])}")
    if orphans:
        errors.append(f"存在未引用孤立媒体文件 ({len(orphans)}): {', '.join(orphans[:5])}")

    total_bytes = sum((wiki_dir / p).stat().st_size for p in disk)
    return {
        "ok": len(errors) == 0,
        "errors": errors,
        "referenced_media": len(refs),
        "disk_media": len(disk),
        "missing": missing,
        "orphans": orphans,
        "total_media_mb": round(total_bytes / (1024 * 1024), 2),
    }


def _resolve_chapter_selectors(selectors: Sequence[str], cmap: Dict[str, Any]) -> List[Dict[str, Any]]:
    chapters = list(cmap.get("chapters") or [])
    by_id = {c["id"]: c for c in chapters}
    picked: List[Dict[str, Any]] = []
    seen: Set[str] = set()
    for raw in selectors:
        tok = raw.strip().lower()
        if not tok:
            continue
        matched = None
        if tok in by_id:
            matched = by_id[tok]
        else:
            for c in chapters:
                if c["id"].lower().startswith(tok):
                    matched = c
                    break
        if not matched:
            raise ValueError(f"未识别的章节标识: {raw!r}（可选: {', '.join(by_id.keys())}）")
        if matched["id"] not in seen:
            seen.add(matched["id"])
            picked.append(matched)
    return picked


def _cmd_status(args: argparse.Namespace) -> int:
    report = compute_stale_report(
        since_ref=args.since,
        include_working_tree=not args.committed_only,
    )
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(
            f"[Wiki Studio] 基线版本 v{report['last_filmed_version'] or '?'} "
            f"({report['since_ref'] or 'unknown'}) -> 当前代码 v{report['app_version']}"
        )
        print(
            f"  变动文件: 总计 {report['total_changed_files']} 个 | "
            f"功能源码 {len(report['functional_changed_files'])} 个 | "
            f"非界面/工程文件 {len(report['ignored_changed_files'])} 个"
        )
        if report["stale_chapters"]:
            print(f"\n  [需要重录] 检测到 {len(report['stale_chapters'])} 个受影响章节：")
            for item in report["stale_chapters"]:
                preview = ", ".join(item["matched_files"][:4])
                more = f" (+{len(item['matched_files']) - 4})" if len(item["matched_files"]) > 4 else ""
                print(f"    - {item['id']:<24} | {item['title']}  <-- {preview}{more}")
            ids_csv = ",".join(x["id"] for x in report["stale_chapters"])
            print(f"\n  推荐定向重录命令（仅重录变更章节，约 {len(report['stale_chapters']) * 75} 秒）：")
            print(f"    python3 tools/wiki_studio/cli.py record --chapters {ids_csv}")
        else:
            print("\n  [最新] 所有 14 个 Wiki 章节均与当前功能代码保持同步，无需重录。")
        if report["unmapped_functional_files"]:
            print(
                f"\n  [提示] 另有 {len(report['unmapped_functional_files'])} 个未归属到具体章节的源码改动："
            )
            for uf in report["unmapped_functional_files"][:8]:
                print(f"    * {uf}")
    if args.fail_on_stale and report["needs_rerecord"]:
        return 2
    return 0


def _cmd_verify_assets(_args: argparse.Namespace) -> int:
    res = verify_wiki_assets()
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0 if res["ok"] else 1


def _cmd_build_data(args: argparse.Namespace) -> int:
    from tools.wiki_studio import build_wiki_data

    ver = (args.version or _detect_app_version()).strip().lstrip("v")
    build_wiki_data.write_wiki_data_js(version=ver)
    return 0


def _cmd_mark_synced(args: argparse.Namespace) -> int:
    cmap = _load_json(CHAPTER_MAP_PATH)
    state = _load_json(STUDIO_STATE_PATH) if STUDIO_STATE_PATH.is_file() else {"chapters": {}}
    rc, head_sha = _run_git(["rev-parse", "--short", "HEAD"])
    commit_sha = head_sha if rc == 0 and head_sha else "unknown"
    ver = (args.version or _detect_app_version()).strip().lstrip("v")
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    targets = (
        list(cmap.get("chapters") or [])
        if args.all or not args.chapters
        else _resolve_chapter_selectors([x for x in args.chapters.split(",") if x.strip()], cmap)
    )
    ch_map = state.setdefault("chapters", {})
    for ch in targets:
        cid = ch["id"]
        ch_map[cid] = {
            **ch_map.get(cid, {}),
            "filmed_version": ver,
            "filmed_commit": commit_sha,
            "script_sha256": _compute_part_script_hash(ch["part"]),
            "updated_at": now_iso,
        }
    if args.all or not args.chapters:
        state["last_filmed_commit"] = commit_sha
        state["last_filmed_version"] = ver
    state["updated_at"] = now_iso
    if args.note:
        state["last_note"] = args.note

    _save_json(STUDIO_STATE_PATH, state)
    print(f"[OK] 已更新 {STUDIO_STATE_PATH.relative_to(REPO_ROOT)} (version=v{ver}, commit={commit_sha}, 章节={len(targets)})")
    return 0


def _cmd_record(args: argparse.Namespace) -> int:
    if args.base_url:
        os.environ["DATAOG_WIKI_BASE_URL"] = args.base_url.rstrip("/")

    # 验证可选录制依赖（Playwright / edge-tts / Pillow / FFmpeg）
    missing_deps: List[str] = []
    for mod in ("playwright", "edge_tts", "PIL"):
        try:
            importlib.import_module(mod)
        except ImportError:
            missing_deps.append(mod)
    if missing_deps:
        print(
            "[错误] 当前 Python 环境缺少实景录制依赖: "
            + ", ".join(missing_deps)
            + "\n请先创建独立录制虚拟环境并安装：pip install playwright edge-tts pillow && playwright install ffmpeg"
        )
        return 1

    cmap = _load_json(CHAPTER_MAP_PATH)
    if args.all:
        targets = list(cmap.get("chapters") or [])
    elif args.stale:
        rep = compute_stale_report(since_ref=args.since)
        stale_ids = [x["id"] for x in rep["stale_chapters"]]
        if not stale_ids:
            print("[OK] 所有 Wiki 章节均已是最新，无需重录。")
            return 0
        targets = _resolve_chapter_selectors(stale_ids, cmap)
    elif args.chapters:
        targets = _resolve_chapter_selectors([x for x in args.chapters.split(",") if x.strip()], cmap)
    else:
        print("[错误] 请指定 --stale、--all 或 --chapters ch06,ch09")
        return 1

    print(f"[Wiki Studio] 即将按章定向重录 {len(targets)} 个章节: {', '.join(c['id'] for c in targets)}")
    for ch in targets:
        mod = importlib.import_module(f"tools.wiki_studio.{ch['part']}")
        fn = getattr(mod, ch["function"])
        item = fn()
        m_path = MANIFESTS_DIR / ch["manifest"]
        arr = json.loads(m_path.read_text(encoding="utf-8")) if m_path.is_file() else []
        replaced = False
        for idx, old in enumerate(arr):
            if old.get("chapter_id") == item["chapter_id"]:
                arr[idx] = item
                replaced = True
                break
        if not replaced:
            arr.append(item)
        m_path.write_text(json.dumps(arr, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    # 自动重建 wiki_data.js 并清理未引用孤立截图
    from tools.wiki_studio import build_wiki_data

    ver = (args.version or _detect_app_version()).strip().lstrip("v")
    build_wiki_data.write_wiki_data_js(version=ver)

    check = verify_wiki_assets()
    if check.get("orphans"):
        for rel in check["orphans"]:
            p = WIKI_DIR / rel
            if p.is_file():
                p.unlink()
        print(f"[清理] 已自动清理 {len(check['orphans'])} 个未引用冗余媒体文件")

    # 同步刷新 studio_state.json
    sync_ns = argparse.Namespace(
        all=bool(args.all or args.stale),
        chapters=",".join(c["id"] for c in targets),
        version=ver,
        note=f"Recorded {len(targets)} chapter(s)",
    )
    _cmd_mark_synced(sync_ns)
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python3 tools/wiki_studio/cli.py",
        description="Data.O.G 实景 Wiki 持续同步感知与按章增量录制 CLI",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_status = sub.add_parser("status", help="扫描 git diff 并精确列出已过时需重录的 Wiki 章节")
    p_status.add_argument("--since", default=None, help="覆盖基准 git commit/tag（默认取 studio_state.json）")
    p_status.add_argument("--committed-only", action="store_true", help="仅比对已提交改动，忽略工作区未提交修改")
    p_status.add_argument("--json", action="store_true", help="输出机器可读 JSON 报告")
    p_status.add_argument("--fail-on-stale", action="store_true", help="若存在过时章节则返回退出码 2（发版门禁）")
    p_status.set_defaults(func=_cmd_status)

    p_verify = sub.add_parser("verify-assets", help="零依赖校验 wiki/ 全量媒体完整性、零孤立文件与零 XSS 防线")
    p_verify.set_defaults(func=_cmd_verify_assets)

    p_build = sub.add_parser("build-data", help="根据 manifests/ 与文本编排重新生成 wiki/assets/js/wiki_data.js")
    p_build.add_argument("--version", default="", help="指定写入 wiki_data.js 的版本号")
    p_build.set_defaults(func=_cmd_build_data)

    p_sync = sub.add_parser("mark-synced", help="将指定或全部章节标记为已与当前 HEAD 同步")
    p_sync.add_argument("--all", action="store_true", help="标记全部 14 个章节与全局基线同步")
    p_sync.add_argument("--chapters", default="", help="逗号分隔的章节 ID 前缀（如 ch06,ch09）")
    p_sync.add_argument("--version", default="", help="指定记录版本号")
    p_sync.add_argument("--note", default="", help="同步备注")
    p_sync.set_defaults(func=_cmd_mark_synced)

    p_rec = sub.add_parser("record", help="按章增量重录受影响或指定的 Wiki 视频与截图并重建 wiki_data.js")
    p_rec.add_argument("--stale", action="store_true", help="自动仅重录 status 检出的受影响章节")
    p_rec.add_argument("--all", action="store_true", help="全量重录 14 个章节")
    p_rec.add_argument("--chapters", default="", help="逗号分隔的章节 ID 或前缀（如 ch06,ch09）")
    p_rec.add_argument("--since", default=None, help="配合 --stale 指定基准 git ref")
    p_rec.add_argument("--base-url", default="", help="隔离演练服务地址（默认 http://127.0.0.1:18088）")
    p_rec.add_argument("--version", default="", help="指定构建版本号")
    p_rec.set_defaults(func=_cmd_record)

    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
