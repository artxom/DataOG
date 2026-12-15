"""Data.O.G Wiki 按需录制与 CHANGELOG 变更感知命令行工具 (tools/wiki_studio/cli.py).

设计原则：
1. 纯 Python 标准库实现 `status` / `verify-assets` / `build-data` / `mark-synced` 全部治理命令；
2. 日常发版不强制录制，仅当用户明确提出更新 Wiki 时，通过 `status` 解析 `CHANGELOG.md` 中自上次录制基线
   (`studio_state.json["last_filmed_version"]`) 以来的新增版本条目并结合 `git diff` 精准定位受影响的
   「应用串讲视频 (7 支)」与「功能操作页微视频 (13 章)」；
3. `record` 支持按需单独重录串讲视频 (`--videos`)、章节步骤微视频 (`--chapters`)、全部过时项 (`--stale`)
   或全量重建 (`--all`)，并在完成后自动重建 `wiki_data.js`、清理孤立媒体并刷新基线。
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

FORBIDDEN_READER_TOKENS: Tuple[str, ...] = (
    "磁性低沉男声",
    "磁性低沉中文男声",
    "实景高清录屏",
    "内嵌中文字幕",
    "PingFang 磨砂",
    "启明商业银行",
    "启明银行",
    "qiming_dws",
    # wiki-editorial 双向红线：禁用叫卖口癖、土味俗语、降智比喻与职场讨好腔
    "大白话",
    "一键活",
    "抓漏网之鱼",
    "向领导证明",
    "给领导汇报",
    "给领导评审",
    "放心交差",
    "拍脑袋",
    "不串味",
    "升坏了",
    "当成一台桌面电脑",
    "全行的统一尺子",
    "像时光机一样",
    "像改 Excel 一样",
    "像翻电子账单一样",
    "随叫随到的资深数仓同事",
    "抽丝剥茧",
    "跨库搬家",
    "省下大半天",
    "高危雷区",
    "顺手好用",
    "越用越聪明",
    "秒通",
    "秒搜",
    "摸清强弱",
    "瞎编",
    "胡编",
    "偷偷执行",
    "看花眼",
    "心里完全有底",
    "心里有底",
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
    return "5.0.0"


def _parse_semver(ver: str) -> Tuple[int, int, int]:
    m = re.search(r"(\d+)\.(\d+)\.(\d+)", str(ver or ""))
    if not m:
        return (0, 0, 0)
    return (int(m.group(1)), int(m.group(2)), int(m.group(3)))


def _match_glob(rel_path: str, pattern: str) -> bool:
    """支持 `**` 多级递归通配符的 POSIX 路径匹配."""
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


def parse_changelog_since(
    since_version: str,
    *,
    changelog_path: Optional[Path] = None,
    changelog_text: Optional[str] = None,
) -> Dict[str, Any]:
    """解析 CHANGELOG.md 中严格高于 since_version 的全部版本与非空 [Unreleased] 条目."""
    if changelog_text is None:
        p = changelog_path or (REPO_ROOT / "CHANGELOG.md")
        if not p.is_file():
            return {"since_version": since_version, "versions": [], "entries": []}
        changelog_text = p.read_text(encoding="utf-8", errors="replace")

    base_tuple = _parse_semver(since_version)
    header_re = re.compile(r"^##\s+\[([^\]]+)\](?:\s*-\s*(\S+))?\s*$")
    sub_re = re.compile(r"^###\s+(.+?)\s*$")
    bullet_re = re.compile(r"^\s*-\s+(.+?)\s*$")

    versions: List[Dict[str, Any]] = []
    all_entries: List[Dict[str, str]] = []
    cur_ver: Optional[Dict[str, Any]] = None
    cur_section = ""
    collecting = False

    for raw_line in changelog_text.splitlines():
        hm = header_re.match(raw_line.strip())
        if hm:
            tag = hm.group(1).strip()
            date_str = (hm.group(2) or "").strip()
            if tag.lower() == "unreleased":
                collecting = True
            else:
                ver_tuple = _parse_semver(tag)
                collecting = ver_tuple > base_tuple
            cur_section = ""
            if collecting:
                cur_ver = {"version": tag, "date": date_str, "entries": []}
                versions.append(cur_ver)
            else:
                cur_ver = None
            continue

        if not collecting or cur_ver is None:
            continue

        sm = sub_re.match(raw_line.strip())
        if sm:
            cur_section = sm.group(1).strip()
            continue

        bm = bullet_re.match(raw_line)
        if bm:
            text = re.sub(r"\s+", " ", bm.group(1)).strip()
            if text:
                entry = {
                    "version": cur_ver["version"],
                    "section": cur_section,
                    "text": text,
                }
                cur_ver["entries"].append(entry)
                all_entries.append(entry)

    non_empty_versions = [v for v in versions if v["entries"]]
    return {
        "since_version": since_version,
        "versions": non_empty_versions,
        "entries": all_entries,
    }


def collect_changed_files(since_ref: str, *, include_working_tree: bool = True, repo_root: Path = REPO_ROOT) -> List[str]:
    """收集自基准提交以来的已提交改动与当前工作区已追踪改动文件路径."""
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
    since_version: Optional[str] = None,
    changed_files: Optional[Sequence[str]] = None,
    changelog_text: Optional[str] = None,
    use_changelog: bool = True,
    include_working_tree: bool = True,
    chapter_map: Optional[Dict[str, Any]] = None,
    studio_state: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """结合 CHANGELOG 新增条目与源码路径改动，精确推算需要重录的操作页与串讲视频."""
    cmap = chapter_map if chapter_map is not None else _load_json(CHAPTER_MAP_PATH)
    state = (
        studio_state
        if studio_state is not None
        else (_load_json(STUDIO_STATE_PATH) if STUDIO_STATE_PATH.is_file() else {})
    )
    eff_since_ref = since_ref if since_ref is not None else str(state.get("last_filmed_commit") or "")
    eff_since_ver = since_version if since_version is not None else str(state.get("last_filmed_version") or "5.0.0")

    files = (
        sorted(set(f.replace("\\", "/") for f in changed_files))
        if changed_files is not None
        else collect_changed_files(eff_since_ref, include_working_tree=include_working_tree)
    )

    cl_info = (
        parse_changelog_since(eff_since_ver, changelog_text=changelog_text)
        if use_changelog and (changed_files is None or changelog_text is not None)
        else {"since_version": eff_since_ver, "versions": [], "entries": []}
    )
    cl_entries = cl_info["entries"]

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
    stale_chapter_ids: Set[str] = set()

    for ch in cmap.get("chapters") or []:
        cid = ch["id"]
        patterns = ch.get("watch_patterns") or []
        keywords = [kw.lower() for kw in (ch.get("changelog_keywords") or []) if kw]
        file_hits = [f for f in functional_files if any(_match_glob(f, pat) for pat in patterns)]
        cl_hits: List[str] = []
        if keywords and cl_entries:
            for entry in cl_entries:
                low = entry["text"].lower()
                if any(kw in low for kw in keywords):
                    cl_hits.append(f"[{entry['version']}] {entry['text'][:90]}")
        if file_hits or cl_hits:
            matched_functional.update(file_hits)
            stale_chapter_ids.add(cid)
            stale_chapters.append(
                {
                    "id": cid,
                    "title": ch.get("title", cid),
                    "app_video_id": ch.get("app_video_id", ""),
                    "part": ch.get("part", ""),
                    "function": ch.get("function", ""),
                    "matched_files": file_hits,
                    "matched_changelog": cl_hits,
                }
            )
        else:
            fresh_chapters.append(cid)

    # 推导受影响的 7 支串讲视频
    stale_videos: List[Dict[str, Any]] = []
    fresh_videos: List[str] = []
    stale_app_video_count = 0

    videos = list(cmap.get("videos") or [])
    for vid in videos:
        vid_id = vid["id"]
        if vid_id == "vid-overview":
            continue
        covered = list(vid.get("chapter_ids") or [])
        hit_chs = [cid for cid in covered if cid in stale_chapter_ids]
        if hit_chs:
            stale_app_video_count += 1
            stale_videos.append(
                {
                    "id": vid_id,
                    "title": vid.get("title", vid_id),
                    "reason_chapters": hit_chs,
                    "matched_files": [],
                    "matched_changelog": [],
                }
            )
        else:
            fresh_videos.append(vid_id)

    for vid in videos:
        if vid["id"] != "vid-overview":
            continue
        v_pats = vid.get("watch_patterns") or []
        v_kws = [kw.lower() for kw in (vid.get("changelog_keywords") or []) if kw]
        v_file_hits = [f for f in functional_files if any(_match_glob(f, pat) for pat in v_pats)]
        v_cl_hits = [
            f"[{e['version']}] {e['text'][:90]}"
            for e in cl_entries
            if any(kw in e["text"].lower() for kw in v_kws)
        ]
        if v_file_hits or v_cl_hits or stale_app_video_count >= 2:
            stale_videos.insert(
                0,
                {
                    "id": "vid-overview",
                    "title": vid.get("title", "全景导览"),
                    "reason_chapters": [v["id"] for v in stale_videos],
                    "matched_files": v_file_hits,
                    "matched_changelog": v_cl_hits,
                },
            )
        else:
            fresh_videos.insert(0, "vid-overview")

    unmapped_functional = sorted(set(functional_files) - matched_functional)
    return {
        "since_ref": eff_since_ref,
        "since_version": eff_since_ver,
        "app_version": _detect_app_version(),
        "last_filmed_version": state.get("last_filmed_version", ""),
        "changelog_versions": [v["version"] for v in cl_info["versions"]],
        "changelog_entry_count": len(cl_entries),
        "changelog_details": cl_info["versions"],
        "total_changed_files": len(files),
        "functional_changed_files": functional_files,
        "ignored_changed_files": ignored_files,
        "unmapped_functional_files": unmapped_functional,
        "stale_videos": stale_videos,
        "fresh_videos": fresh_videos,
        "stale_chapters": stale_chapters,
        "fresh_chapters": fresh_chapters,
        "needs_rerecord": len(stale_chapters) > 0 or len(stale_videos) > 0,
    }


def verify_wiki_assets(wiki_dir: Path = WIKI_DIR) -> Dict[str, Any]:
    """纯标准库校验 wiki/ 资产完整性、零孤立文件、零内联脚本、零 XSS 与零录制提示词/旧银行名泄露."""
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
        jf_text = jf.read_text(encoding="utf-8")
        for lineno, line in enumerate(jf_text.splitlines(), start=1):
            st = line.strip()
            if st.startswith("//") or st.startswith("*") or st.startswith("/*"):
                continue
            if unsafe_dom_re.search(line):
                errors.append(f"{jf.name}:{lineno} 命中不安全 DOM API")
            if blocking_re.search(line):
                errors.append(f"{jf.name}:{lineno} 命中阻塞弹窗 API")

    # 校验面向读者页面严禁泄露录制提示词与旧银行名
    for target_file in (index_html, app_js, data_js):
        txt = target_file.read_text(encoding="utf-8")
        for tok in FORBIDDEN_READER_TOKENS:
            if tok in txt:
                errors.append(f"{target_file.name} 包含禁止呈现给读者的字样: {tok!r}")

    data_text = data_js.read_text(encoding="utf-8")
    refs = set(re.findall(r"media/[^\x22\x27]+", data_text))
    disk = set(
        str(p.relative_to(wiki_dir)).replace("\\", "/")
        for p in (wiki_dir / "media").rglob("*")
        if p.is_file()
    )
    missing = sorted(refs - disk)
    orphans = sorted(disk - refs)
    if missing:
        errors.append(f"缺失引用媒体资产 ({len(missing)}): {', '.join(missing[:5])}")
    if orphans:
        errors.append(f"存在未引用孤立媒体文件 ({len(orphans)}): {', '.join(orphans[:5])}")

    total_bytes = sum((wiki_dir / p).stat().st_size for p in disk)
    videos_count = len([r for r in refs if r.startswith("media/videos/") and r.endswith(".mp4")])
    clips_count = len([r for r in refs if r.startswith("media/clips/") and r.endswith(".mp4")])
    return {
        "ok": len(errors) == 0,
        "errors": errors,
        "referenced_media": len(refs),
        "disk_media": len(disk),
        "videos_count": videos_count,
        "clips_count": clips_count,
        "missing": missing,
        "orphans": orphans,
        "total_media_mb": round(total_bytes / (1024 * 1024), 2),
    }


def _resolve_selectors(selectors: Sequence[str], items: Sequence[Dict[str, Any]], label: str) -> List[Dict[str, Any]]:
    by_id = {c["id"]: c for c in items}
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
            for c in items:
                if c["id"].lower().startswith(tok):
                    matched = c
                    break
        if not matched:
            raise ValueError(f"未识别的{label}标识: {raw!r}（可选: {', '.join(by_id.keys())}）")
        if matched["id"] not in seen:
            seen.add(matched["id"])
            picked.append(matched)
    return picked


def _cmd_status(args: argparse.Namespace) -> int:
    report = compute_stale_report(
        since_ref=args.since,
        since_version=args.since_version,
        include_working_tree=not args.committed_only,
    )
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(
            f"[Wiki Studio] 录制基线 v{report['last_filmed_version'] or '?'} "
            f"({report['since_ref'] or 'unknown'}) -> 当前代码 v{report['app_version']}"
        )
        if report["changelog_versions"]:
            print(
                f"  近期 CHANGELOG 新增版本 ({len(report['changelog_versions'])}): "
                f"{', '.join(report['changelog_versions'])}（共 {report['changelog_entry_count']} 条变更）"
            )
            for vblock in report["changelog_details"][:4]:
                print(f"    * v{vblock['version']} ({vblock['date'] or '未定日期'}): {len(vblock['entries'])} 条变更")
                for ent in vblock["entries"][:3]:
                    print(f"        - {ent['text'][:86]}")
        else:
            print("  近期 CHANGELOG：自上次录制基线以来无新增版本条目。")

        print(
            f"  代码改动统计: 总计 {report['total_changed_files']} 个 | "
            f"功能源码 {len(report['functional_changed_files'])} 个 | "
            f"工程/文档忽略 {len(report['ignored_changed_files'])} 个"
        )

        if report["stale_videos"]:
            print(f"\n  [建议重录串讲视频] 共 {len(report['stale_videos'])} 支：")
            for v in report["stale_videos"]:
                reasons = ", ".join(v.get("reason_chapters") or v.get("matched_files")[:3] or ["CHANGELOG 命中"])
                print(f"    - {v['id']:<18} | {v['title']}  <-- {reasons}")

        if report["stale_chapters"]:
            print(f"\n  [建议重录章节步骤微视频] 共 {len(report['stale_chapters'])} 章：")
            for item in report["stale_chapters"]:
                reasons: List[str] = []
                if item.get("matched_changelog"):
                    reasons.append(f"CHANGELOG×{len(item['matched_changelog'])}")
                if item.get("matched_files"):
                    reasons.append(", ".join(item["matched_files"][:3]))
                print(f"    - {item['id']:<24} | {item['title']}  <-- {' ; '.join(reasons)}")

        if report["needs_rerecord"]:
            v_csv = ",".join(x["id"] for x in report["stale_videos"])
            c_csv = ",".join(x["id"] for x in report["stale_chapters"])
            print("\n  确认后可执行定向重录：")
            parts = ["python3 tools/wiki_studio/cli.py record"]
            if v_csv:
                parts.append(f"--videos {v_csv}")
            if c_csv:
                parts.append(f"--chapters {c_csv}")
            print("    " + " ".join(parts))
        else:
            v_tot = len(report.get("fresh_videos") or [])
            c_tot = len(report.get("fresh_chapters") or [])
            print(f"\n  [最新] {v_tot} 支串讲视频与 {c_tot} 个操作页均与当前基线同步，无需重录。")

        if report["unmapped_functional_files"]:
            print(f"\n  [提示] 另有 {len(report['unmapped_functional_files'])} 个未归属到具体章节的源码改动：")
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
    state = _load_json(STUDIO_STATE_PATH) if STUDIO_STATE_PATH.is_file() else {"videos": {}, "chapters": {}}
    rc, head_sha = _run_git(["rev-parse", "--short", "HEAD"])
    commit_sha = head_sha if rc == 0 and head_sha else "unknown"
    ver = (args.version or _detect_app_version()).strip().lstrip("v")
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    all_videos = list(cmap.get("videos") or [])
    all_chapters = list(cmap.get("chapters") or [])
    sel_videos = (
        all_videos
        if args.all or (not args.videos and not args.chapters)
        else (_resolve_selectors([x for x in args.videos.split(",") if x.strip()], all_videos, "串讲视频") if args.videos else [])
    )
    sel_chapters = (
        all_chapters
        if args.all or (not args.videos and not args.chapters)
        else (_resolve_selectors([x for x in args.chapters.split(",") if x.strip()], all_chapters, "操作章节") if args.chapters else [])
    )

    v_map = state.setdefault("videos", {})
    for v in sel_videos:
        vid = v["id"]
        v_map[vid] = {
            **v_map.get(vid, {}),
            "filmed_version": ver,
            "filmed_commit": commit_sha,
            "script_sha256": _compute_part_script_hash(v["part"]),
            "updated_at": now_iso,
        }

    ch_map = state.setdefault("chapters", {})
    for ch in sel_chapters:
        cid = ch["id"]
        ch_map[cid] = {
            **ch_map.get(cid, {}),
            "filmed_version": ver,
            "filmed_commit": commit_sha,
            "script_sha256": _compute_part_script_hash(ch["part"]),
            "updated_at": now_iso,
        }

    if args.all or (not args.videos and not args.chapters):
        state["last_filmed_commit"] = commit_sha
        state["last_filmed_version"] = ver
    state["updated_at"] = now_iso
    if args.note:
        state["last_note"] = args.note

    _save_json(STUDIO_STATE_PATH, state)
    print(
        f"[OK] 已更新 {STUDIO_STATE_PATH.relative_to(REPO_ROOT)} "
        f"(version=v{ver}, commit={commit_sha}, 串讲视频={len(sel_videos)}, 操作章节={len(sel_chapters)})"
    )
    return 0


def _upsert_manifest(manifest_name: str, key_field: str, item: Dict[str, Any]) -> None:
    m_path = MANIFESTS_DIR / manifest_name
    m_path.parent.mkdir(parents=True, exist_ok=True)
    arr = json.loads(m_path.read_text(encoding="utf-8")) if m_path.is_file() else []
    replaced = False
    for idx, old in enumerate(arr):
        if old.get(key_field) == item.get(key_field):
            arr[idx] = item
            replaced = True
            break
    if not replaced:
        arr.append(item)
    m_path.write_text(json.dumps(arr, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def _cmd_record(args: argparse.Namespace) -> int:
    if args.base_url:
        os.environ["DATAOG_WIKI_BASE_URL"] = args.base_url.rstrip("/")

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
    all_videos = list(cmap.get("videos") or [])
    all_chapters = list(cmap.get("chapters") or [])
    target_videos: List[Dict[str, Any]] = []
    target_chapters: List[Dict[str, Any]] = []

    if args.all:
        target_videos = all_videos if not args.chapters_only else []
        target_chapters = all_chapters if not args.videos_only else []
    elif args.stale:
        rep = compute_stale_report(since_ref=args.since, since_version=args.since_version)
        if not args.chapters_only and rep["stale_videos"]:
            target_videos = _resolve_selectors([x["id"] for x in rep["stale_videos"]], all_videos, "串讲视频")
        if not args.videos_only and rep["stale_chapters"]:
            target_chapters = _resolve_selectors([x["id"] for x in rep["stale_chapters"]], all_chapters, "操作章节")
        if not target_videos and not target_chapters:
            print("[OK] 所有串讲视频与章节微视频均已是最新，无需重录。")
            return 0
    else:
        if args.videos:
            target_videos = _resolve_selectors([x for x in args.videos.split(",") if x.strip()], all_videos, "串讲视频")
        if args.chapters:
            target_chapters = _resolve_selectors([x for x in args.chapters.split(",") if x.strip()], all_chapters, "操作章节")
        if not target_videos and not target_chapters:
            print("[错误] 请指定 --all、--stale、--videos vid-overview,vid-comparator 或 --chapters ch08,ch10")
            return 1

    ver = (args.version or _detect_app_version()).strip().lstrip("v")
    os.environ["DATAOG_WIKI_VERSION"] = ver

    if target_videos:
        print(f"[Wiki Studio] 即将录制 {len(target_videos)} 支串讲视频: {', '.join(v['id'] for v in target_videos)}", flush=True)
        for v in target_videos:
            mod = importlib.import_module(f"tools.wiki_studio.{v['part']}")
            fn = getattr(mod, v["function"])
            item = fn()
            _upsert_manifest(v["manifest"], "video_id", item)

    if target_chapters:
        print(f"[Wiki Studio] 即将录制 {len(target_chapters)} 个操作章节步骤微视频: {', '.join(c['id'] for c in target_chapters)}", flush=True)
        for ch in target_chapters:
            mod = importlib.import_module(f"tools.wiki_studio.{ch['part']}")
            fn = getattr(mod, ch["function"])
            item = fn()
            _upsert_manifest(ch["manifest"], "chapter_id", item)

    from tools.wiki_studio import build_wiki_data

    build_wiki_data.write_wiki_data_js(version=ver)

    check = verify_wiki_assets()
    if check.get("orphans") and not args.keep_orphans:
        for rel in check["orphans"]:
            p = WIKI_DIR / rel
            if p.is_file():
                p.unlink()
        print(f"[清理] 已自动清理 {len(check['orphans'])} 个未引用冗余媒体文件")

    sync_ns = argparse.Namespace(
        all=bool(args.all or args.stale),
        videos=",".join(v["id"] for v in target_videos),
        chapters=",".join(c["id"] for c in target_chapters),
        version=ver,
        note=f"Recorded {len(target_videos)} video(s), {len(target_chapters)} chapter clip set(s)",
    )
    _cmd_mark_synced(sync_ns)
    return 0


def _cmd_audit_pronunciation(args: argparse.Namespace) -> int:
    from tools.wiki_studio.pronunciation import (
        audit_texts,
        extract_film_video_narrations,
        prepare_azure_ssml,
    )

    if args.text:
        items: List[Tuple[str, str]] = [("inline_text", args.text)]
    else:
        items = extract_film_video_narrations()
        if args.scene:
            prefixes = [s.strip().lower() for s in args.scene.split(",") if s.strip()]
            items = [(sid, txt) for sid, txt in items if any(sid.lower().startswith(p) for p in prefixes)]

    report = audit_texts(items)
    if args.sample_audio:
        out_dir = Path(args.sample_audio)
        out_dir.mkdir(parents=True, exist_ok=True)
        try:
            import asyncio
            import edge_tts  # type: ignore
        except ImportError:
            print("[错误] --sample-audio 需要安装 edge-tts 依赖（请在录制虚拟环境中运行）。")
            return 1
        voice = os.environ.get("DATAOG_TTS_VOICE", "zh-CN-YunjianNeural").strip() or "zh-CN-YunjianNeural"
        pitch = os.environ.get("DATAOG_TTS_PITCH", "-10Hz").strip() or "-10Hz"
        rate = os.environ.get("DATAOG_TTS_RATE", "-5%").strip() or "-5%"
        provider = os.environ.get("DATAOG_TTS_PROVIDER", "edge").strip().lower()
        synth_files: List[str] = []
        raw_by_id = dict(items)
        for idx, it in enumerate(report["items"]):
            if not it["applied_fixes"] and not it["uncovered_risks"] and not args.text:
                continue
            mp3_path = out_dir / f"{idx:02d}_{it['id']}.mp3"
            if provider == "azure":
                from tools.wiki_studio.media_engine import _synth_one_azure_tts

                ssml = prepare_azure_ssml(raw_by_id.get(it["id"], it["subtitle"]), voice=voice, pitch=pitch, rate=rate)
                _synth_one_azure_tts(ssml, str(mp3_path))
            else:
                asyncio.run(
                    edge_tts.Communicate(it["edge_text"], voice=voice, pitch=pitch, rate=rate).save(str(mp3_path))
                )
            synth_files.append(str(mp3_path))
        report["sample_audio_files"] = synth_files

    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(
            f"[Pronunciation Audit] 扫描 {report['item_count']} 段解说 | "
            f"自动纠偏 {report['total_fixes']} 处 | "
            f"未覆盖高危多音字 {report['total_uncovered_risks']} 处"
        )
        for it in report["items"]:
            if not it["applied_fixes"] and not it["uncovered_risks"]:
                continue
            print(f"\n  [{it['id']}]")
            if it["applied_fixes"]:
                fxs = ", ".join(f"{f['original']} -> {f['edge_spoken']} ({f['source']})" for f in it["applied_fixes"])
                print(f"    已纠偏: {fxs}")
            if it["uncovered_risks"]:
                rks = ", ".join(f"{r['char']}「{r['context']}」" for r in it["uncovered_risks"])
                print(f"    [!] 待人工核验多音字: {rks}")
        if report.get("sample_audio_files"):
            print(f"\n  已生成 {len(report['sample_audio_files'])} 段试听音频至: {args.sample_audio}")
        elif report["ok"]:
            print("\n  [OK] 全部高危多音字均已由词典、白名单或内联注音覆盖。")

    if args.strict and not report["ok"]:
        return 2
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python3 tools/wiki_studio/cli.py",
        description="Data.O.G 实景 Wiki 按需录制与 CHANGELOG 变更感知 CLI",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_status = sub.add_parser("status", help="结合 CHANGELOG 新增版本与 git diff 列出建议重录的视频与章节")
    p_status.add_argument("--since", default=None, help="覆盖基准 git commit/tag（默认取 studio_state.json）")
    p_status.add_argument("--since-version", default=None, help="覆盖 CHANGELOG 基准版本号（默认取 last_filmed_version）")
    p_status.add_argument("--committed-only", action="store_true", help="仅比对已提交改动，忽略工作区未提交修改")
    p_status.add_argument("--json", action="store_true", help="输出机器可读 JSON 报告")
    p_status.add_argument("--fail-on-stale", action="store_true", help="若存在过时项则返回退出码 2")
    p_status.set_defaults(func=_cmd_status)

    p_verify = sub.add_parser("verify-assets", help="零依赖校验 wiki/ 全量媒体完整性、零孤立、零 XSS 与零敏感提示词")
    p_verify.set_defaults(func=_cmd_verify_assets)

    p_pron = sub.add_parser(
        "audit-pronunciation",
        help="零依赖扫描解说词中的汉语多音字纠偏命中与未覆盖高危词，可选输出短试听音频",
    )
    p_pron.add_argument("--scene", default="", help="仅审计指定前缀的 scene_id（逗号分隔，如 overview_,cmp_）")
    p_pron.add_argument("--text", default="", help="直接审计指定的一段临时解说词文本")
    p_pron.add_argument("--json", action="store_true", help="输出机器可读 JSON 审计报告")
    p_pron.add_argument("--strict", action="store_true", help="存在未覆盖高危多音字时返回退出码 2")
    p_pron.add_argument("--sample-audio", default="", help="可选目录：为命中的段落合成短 MP3 供快速听检")
    p_pron.set_defaults(func=_cmd_audit_pronunciation)

    p_build = sub.add_parser("build-data", help="根据 manifests/ 与通俗化文案重新生成 wiki/assets/js/wiki_data.js")
    p_build.add_argument("--version", default="", help="指定写入 wiki_data.js 的版本号")
    p_build.set_defaults(func=_cmd_build_data)

    p_sync = sub.add_parser("mark-synced", help="将指定或全部串讲视频与操作章节标记为已与当前 HEAD 同步")
    p_sync.add_argument("--all", action="store_true", help="标记全部串讲视频与操作章节同步")
    p_sync.add_argument("--videos", default="", help="逗号分隔的串讲视频 ID 前缀（如 vid-overview,vid-comparator）")
    p_sync.add_argument("--chapters", default="", help="逗号分隔的章节 ID 前缀（如 ch08,ch10）")
    p_sync.add_argument("--version", default="", help="指定记录版本号")
    p_sync.add_argument("--note", default="", help="同步备注")
    p_sync.set_defaults(func=_cmd_mark_synced)

    p_rec = sub.add_parser("record", help="按需定向录制串讲视频与章节步骤微视频并重建 wiki_data.js")
    p_rec.add_argument("--stale", action="store_true", help="仅重录 status 识别出的受影响视频与章节")
    p_rec.add_argument("--all", action="store_true", help="全量重录 7 支串讲视频 + 13 个章节步骤微视频")
    p_rec.add_argument("--videos", default="", help="逗号分隔的串讲视频 ID 或前缀")
    p_rec.add_argument("--chapters", default="", help="逗号分隔的操作章节 ID 或前缀")
    p_rec.add_argument("--videos-only", action="store_true", help="配合 --all / --stale 仅录制串讲视频")
    p_rec.add_argument("--chapters-only", action="store_true", help="配合 --all / --stale 仅录制章节步骤微视频")
    p_rec.add_argument("--since", default=None, help="配合 --stale 指定基准 git ref")
    p_rec.add_argument("--since-version", default=None, help="配合 --stale 指定基准 CHANGELOG 版本")
    p_rec.add_argument("--base-url", default="", help="隔离演练服务地址（默认 http://127.0.0.1:18088）")
    p_rec.add_argument("--version", default="", help="指定构建版本号")
    p_rec.add_argument("--keep-orphans", action="store_true", help="暂不自动清理孤立媒体文件")
    p_rec.set_defaults(func=_cmd_record)

    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
