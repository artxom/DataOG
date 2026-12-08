"""Data.O.G Git / SVN 团队工作区自动发现、15 分钟自动保存提交与版本回退端到端测试."""

from __future__ import annotations

import base64
import datetime
import http.server
import inspect
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
import typing
import unittest

from app import create_app
from core.platform.context import PlatformContext
from core.platform.license_hub import (
    SCOPE_GLOBAL,
    ed25519_derive_pubkey,
    issue_activation_code_for_seed,
)
from core.platform.routes import vcs_sync as vcs_routes
from tests.test_modules_and_api import TestClient


def _activate_ctx(ctx: PlatformContext) -> None:
    seed = b"dataog-vcs-sync-test-seed-000001"
    ctx.license_hub._bind_test_pubkey(ed25519_derive_pubkey(seed))
    code = issue_activation_code_for_seed(
        seed,
        scope=SCOPE_GLOBAL,
        duration_days=90,
        expiry_date=datetime.date.today() + datetime.timedelta(days=89),
    )
    ctx.license_hub.activate(code)


def _git_cmd(args: list[str], cwd: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=True,
        timeout=30,
    )


def _init_bare_git_repo(path: str) -> str:
    os.makedirs(path, exist_ok=True)
    _git_cmd(["init", "--bare", "--initial-branch=main"], cwd=path)
    return path


def _create_svn_shim_executable(tmp_dir: str, repo_store_dir: str) -> str:
    """在临时目录构造真实可执行的 SVN CLI 模拟脚本，端到端验证 SvnBackend 子进程与 XML 解析."""
    shim_code = f'''#!{sys.executable}
import datetime
import json
import os
import shutil
import sys
import xml.sax.saxutils as sx

REPO_STORE = {repo_store_dir!r}
STATE_FILE = os.path.join(REPO_STORE, "repo_state.json")
REVS_DIR = os.path.join(REPO_STORE, "revs")
os.makedirs(REVS_DIR, exist_ok=True)

def load_state():
    if os.path.isfile(STATE_FILE):
        with open(STATE_FILE, "r", encoding="utf-8") as fh:
            return json.load(fh)
    return {{"head": 0, "revisions": []}}

def save_state(st):
    with open(STATE_FILE, "w", encoding="utf-8") as fh:
        json.dump(st, fh, ensure_ascii=False, indent=2)

def parse_args(argv):
    opts = {{
        "username": "",
        "password": "",
        "rev": None,
        "message": "",
        "msg_file": "",
        "targets_file": "",
        "encoding": "",
        "xml": False,
        "limit": 50,
        "recursive": False,
        "stdin_pwd": False,
        "version": False,
        "auth_opts_seen": [],
        "opt_after_target": "",
    }}
    pos = []
    i = 0
    while i < len(argv):
        a = argv[i]
        is_opt = a.startswith("-")
        if is_opt and len(pos) >= 2 and not opts["opt_after_target"]:
            opts["opt_after_target"] = a
        if a in ("--parents", "--force", "--quiet", "--no-ignore"):
            i += 1
        elif a in ("--non-interactive", "--no-auth-cache", "--trust-server-cert") or a.startswith("--trust-server-cert-failures="):
            opts["auth_opts_seen"].append(a)
            i += 1
        elif a == "--version":
            opts["version"] = True
            i += 1
        elif a == "--xml":
            opts["xml"] = True
            i += 1
        elif a in ("-R", "--recursive"):
            opts["recursive"] = True
            i += 1
        elif a == "--password-from-stdin":
            opts["stdin_pwd"] = True
            opts["auth_opts_seen"].append(a)
            i += 1
        elif a in ("--username", "--password", "-r", "-m", "-F", "--file", "--targets", "--encoding", "-l", "--accept"):
            val = argv[i + 1] if i + 1 < len(argv) else ""
            if a == "--username":
                opts["username"] = val
                opts["auth_opts_seen"].append(a)
            elif a == "--password":
                opts["password"] = val
                opts["auth_opts_seen"].append(a)
            elif a == "-r": opts["rev"] = int(val)
            elif a == "-m": opts["message"] = val
            elif a in ("-F", "--file"): opts["msg_file"] = val
            elif a == "--targets": opts["targets_file"] = val
            elif a == "--encoding": opts["encoding"] = val
            elif a == "-l": opts["limit"] = int(val)
            i += 2
        else:
            pos.append(a)
            i += 1
    if opts["stdin_pwd"] and not sys.stdin.isatty():
        opts["password"] = sys.stdin.read().strip()
    return opts, pos

raw_argv = sys.argv[1:]
opts, pos = parse_args(raw_argv)
if opts["version"]:
    print("1.14.3")
    sys.exit(0)

if not pos:
    sys.stderr.write("missing subcommand\\n")
    sys.exit(1)

# 严格校验标准 svn <subcommand> [options] [args] 参数顺序，禁止将选项置于子命令之前或目标参数之后
if not raw_argv or raw_argv[0].startswith("-"):
    sys.stderr.write(f"Non-canonical SVN command order: option '{{raw_argv[0] if raw_argv else ''}}' before subcommand\\n")
    sys.exit(1)
if opts["opt_after_target"]:
    sys.stderr.write(f"Non-canonical SVN command order: option '{{opts['opt_after_target']}}' after target argument\\n")
    sys.exit(1)

# 严格校验 locale：禁止 LC_ALL=C/POSIX 或 LC_CTYPE=C/POSIX 强制降级 ASCII（真实 Apache Subversion 中文消息/路径会报 E000022）
lc_all_val = (os.environ.get("LC_ALL") or "").strip().upper()
lc_ctype_val = (os.environ.get("LC_CTYPE") or "").strip().upper()
if lc_all_val in ("C", "POSIX") or lc_ctype_val in ("C", "POSIX"):
    sys.stderr.write("svn: E000022: Can't convert string from native encoding to 'UTF-8' (ASCII locale)\\n")
    sys.exit(1)
if (os.environ.get("LC_MESSAGES") or "").strip() != "C" or (os.environ.get("LANGUAGE") or "").strip() != "C":
    sys.stderr.write("Expected LC_MESSAGES=C and LANGUAGE=C for deterministic SVN diagnostics\\n")
    sys.exit(1)

sub = pos[0]
rest = [p[:-1] if (p.endswith("@") and "://" not in p) else p for p in pos[1:]]
st = load_state()

# 严格还原真实 Subversion CLI 行为：add / delete / revert / cleanup 严禁接收任何认证或 --non-interactive 选项
if sub in ("add", "delete", "revert", "cleanup") and opts["auth_opts_seen"]:
    sys.stderr.write(f"Subcommand '{{sub}}' doesn't accept option '{{opts['auth_opts_seen'][0]}}'\\n")
    sys.exit(1)

# 支持测试错误凭据拦截与脱敏校验
if opts["username"] == "baduser":
    sys.stderr.write(f"svn: E170001: Authentication failed for user {{opts['username']}} with secret {{opts['password']}}\\n")
    sys.exit(1)

def rev_dir(r):
    return os.path.join(REVS_DIR, f"r{{r}}")

def sync_tree(src, dst):
    os.makedirs(dst, exist_ok=True)
    # 清理 dst 非 .svn 文件（仅用于全新 checkout / export）
    for entry in list(os.listdir(dst)):
        if entry == ".svn":
            continue
        p = os.path.join(dst, entry)
        if os.path.isdir(p):
            shutil.rmtree(p)
        else:
            os.remove(p)
    if src and os.path.isdir(src):
        for root, dirs, files in os.walk(src):
            rel_root = os.path.relpath(root, src)
            for fn in files:
                sp = os.path.join(root, fn)
                dp = os.path.join(dst, fn) if rel_root == "." else os.path.join(dst, rel_root, fn)
                os.makedirs(os.path.dirname(dp), exist_ok=True)
                shutil.copy2(sp, dp)

def sync_versioned_tree(old_src, new_src, dst):
    """忠实还原真实 Apache Subversion 的 revert / update 行为：仅更新或删除受控文件，绝不删除工作副本中的 unversioned 文件."""
    os.makedirs(dst, exist_ok=True)
    new_rels = set()
    if new_src and os.path.isdir(new_src):
        for root, _dirs, files in os.walk(new_src):
            rel_root = os.path.relpath(root, new_src)
            for fn in files:
                rel = fn if rel_root == "." else os.path.join(rel_root, fn).replace("\\\\", "/")
                new_rels.add(rel)
    if old_src and os.path.isdir(old_src):
        for root, _dirs, files in os.walk(old_src):
            rel_root = os.path.relpath(root, old_src)
            for fn in files:
                rel = fn if rel_root == "." else os.path.join(rel_root, fn).replace("\\\\", "/")
                if rel not in new_rels:
                    dp = os.path.join(dst, *rel.split("/"))
                    if os.path.isfile(dp):
                        os.remove(dp)
    if new_src and os.path.isdir(new_src):
        for root, _dirs, files in os.walk(new_src):
            rel_root = os.path.relpath(root, new_src)
            for fn in files:
                sp = os.path.join(root, fn)
                dp = os.path.join(dst, fn) if rel_root == "." else os.path.join(dst, rel_root, fn)
                os.makedirs(os.path.dirname(dp), exist_ok=True)
                shutil.copy2(sp, dp)

def find_wc_root(p):
    cur = os.path.abspath(p)
    if os.path.isfile(cur):
        cur = os.path.dirname(cur)
    while True:
        if os.path.isdir(os.path.join(cur, ".svn")):
            return cur
        par = os.path.dirname(cur)
        if par == cur:
            return None
        cur = par

def load_wc_meta(wc_root):
    mp = os.path.join(wc_root, ".svn", "meta.json")
    with open(mp, "r", encoding="utf-8") as fh:
        return json.load(fh)

def save_wc_meta(wc_root, meta):
    os.makedirs(os.path.join(wc_root, ".svn"), exist_ok=True)
    with open(os.path.join(wc_root, ".svn", "meta.json"), "w", encoding="utf-8") as fh:
        json.dump(meta, fh, ensure_ascii=False)

if sub == "info":
    target = rest[0] if rest else os.getcwd()
    if "://" in target:
        head = st["head"]
        last = st["revisions"][-1] if st["revisions"] else None
        date_s = last["date"] if last else "2026-01-01T00:00:00.000000Z"
        author = last["author"] if last else "system"
        print(f"""<?xml version="1.0" encoding="UTF-8"?>
<info><entry kind="dir" path="." revision="{{head}}"><url>{{sx.escape(target)}}</url><repository><root>{{sx.escape(target)}}</root></repository><commit revision="{{head}}"><author>{{sx.escape(author)}}</author><date>{{date_s}}</date></commit></entry></info>""")
        sys.exit(0)
    wc_root = find_wc_root(target)
    if not wc_root:
        sys.stderr.write("svn: E155007: not a working copy\\n")
        sys.exit(1)
    meta = load_wc_meta(wc_root)
    rel = os.path.relpath(os.path.abspath(target), wc_root).replace("\\\\", "/")
    if rel == ".":
        c_rev = meta["rev"]
        last = next((r for r in reversed(st["revisions"]) if r["rev"] <= c_rev), None)
        date_s = last["date"] if last else "2026-01-01T00:00:00.000000Z"
        author = last["author"] if last else "system"
        url = meta["url"]
    else:
        matched = None
        for r in reversed(st["revisions"]):
            if r["rev"] <= meta["rev"] and (
                rel in r.get("files", [])
                or any(f.startswith(rel + "/") for f in r.get("files", []))
            ):
                matched = r
                break
        if matched is None and rel not in meta.get("added", []) and not any(
            a.startswith(rel + "/") for a in meta.get("added", [])
        ):
            sys.stderr.write("svn: E155010: node not found (unversioned)\\n")
            sys.exit(1)
        c_rev = matched["rev"] if matched else meta["rev"]
        date_s = matched["date"] if matched else "2026-01-01T00:00:00.000000Z"
        author = matched["author"] if matched else "system"
        url = meta["url"].rstrip("/") + "/" + rel
    kind_attr = "dir" if os.path.isdir(target) else "file"
    print(f"""<?xml version="1.0" encoding="UTF-8"?>
<info><entry kind="{{kind_attr}}" path="{{sx.escape(rel)}}" revision="{{meta['rev']}}"><url>{{sx.escape(url)}}</url><repository><root>{{sx.escape(meta['url'])}}</root></repository><commit revision="{{c_rev}}"><author>{{sx.escape(author)}}</author><date>{{date_s}}</date></commit></entry></info>""")
    sys.exit(0)

if sub == "cleanup":
    sys.exit(0)

if sub == "list":
    head = st["head"]
    entries_xml = []
    if head > 0 and os.path.isdir(rev_dir(head)):
        base = rev_dir(head)
        for root, _dirs, files in os.walk(base):
            rel_root = os.path.relpath(root, base)
            for fn in sorted(files):
                rel = fn if rel_root == "." else os.path.join(rel_root, fn).replace("\\\\", "/")
                matched = next((r for r in reversed(st["revisions"]) if rel in r.get("files", [])), st["revisions"][-1])
                entries_xml.append(f'<entry kind="file"><name>{{sx.escape(rel)}}</name><commit revision="{{matched["rev"]}}"><author>{{sx.escape(matched["author"])}}</author><date>{{matched["date"]}}</date></commit></entry>')
    print('<?xml version="1.0" encoding="UTF-8"?><lists><list path=".">' + "".join(entries_xml) + "</list></lists>")
    sys.exit(0)

if sub == "checkout":
    url, dst = rest[0], rest[1]
    head = st["head"]
    sync_tree(rev_dir(head) if head > 0 else "", dst)
    save_wc_meta(dst, {{"url": url, "rev": head, "added": [], "deleted": []}})
    print(f"Checked out revision {{head}}.")
    sys.exit(0)

if sub == "export":
    src_arg, dst = rest[0], rest[1]
    rev_num = opts["rev"] or st["head"]
    if "@" in src_arg and "://" in src_arg:
        url_part, peg = src_arg.rsplit("@", 1)
        if peg.isdigit():
            rev_num = int(peg)
    else:
        url_part = src_arg
    base_url = st["revisions"][0].get("_repo_url", "") if st["revisions"] else ""
    rel_sub = ""
    if "://" in url_part:
        if base_url and url_part.startswith(base_url.rstrip("/") + "/"):
            rel_sub = url_part[len(base_url.rstrip("/")) + 1:]
        else:
            rel_sub = "/".join(url_part.split("://", 1)[1].split("/")[3:]) if len(url_part.split("://", 1)[1].split("/")) > 3 else ""
    rbase = rev_dir(rev_num)
    src_dir = os.path.join(rbase, *rel_sub.split("/")) if rel_sub else rbase
    if not os.path.isdir(src_dir):
        sys.stderr.write(f"svn: E170000: URL not found at r{{rev_num}}\\n")
        sys.exit(1)
    sync_tree(src_dir, dst)
    sys.exit(0)

if sub == "revert":
    target = rest[0] if rest else os.getcwd()
    wc_root = find_wc_root(target)
    if wc_root:
        meta = load_wc_meta(wc_root)
        cur_src = rev_dir(meta["rev"]) if meta["rev"] > 0 else ""
        sync_versioned_tree(cur_src, cur_src, wc_root)
        meta["added"] = []
        meta["deleted"] = []
        save_wc_meta(wc_root, meta)
    sys.exit(0)

if sub == "update":
    target = rest[0] if rest else os.getcwd()
    wc_root = find_wc_root(target)
    if not wc_root:
        sys.stderr.write("not a working copy\\n")
        sys.exit(1)
    meta = load_wc_meta(wc_root)
    old_src = rev_dir(meta["rev"]) if meta["rev"] > 0 else ""
    head = st["head"]
    new_src = rev_dir(head) if head > 0 else ""
    sync_versioned_tree(old_src, new_src, wc_root)
    meta["rev"] = head
    meta["added"] = []
    meta["deleted"] = []
    save_wc_meta(wc_root, meta)
    print(f"Updated to revision {{head}}.")
    sys.exit(0)

if sub == "add":
    for t in rest:
        wc_root = find_wc_root(t)
        if not wc_root:
            sys.stderr.write("not a working copy\\n")
            sys.exit(1)
        meta = load_wc_meta(wc_root)
        rel = os.path.relpath(os.path.abspath(t), wc_root).replace("\\\\", "/")
        if rel not in meta["added"]:
            meta["added"].append(rel)
        if rel in meta.get("deleted", []):
            meta["deleted"].remove(rel)
        save_wc_meta(wc_root, meta)
    sys.exit(0)

if sub == "delete":
    for t in rest:
        wc_root = find_wc_root(t)
        if not wc_root:
            sys.stderr.write("not a working copy\\n")
            sys.exit(1)
        meta = load_wc_meta(wc_root)
        rel = os.path.relpath(os.path.abspath(t), wc_root).replace("\\\\", "/")
        dels = meta.setdefault("deleted", [])
        if rel not in dels:
            dels.append(rel)
        if rel in meta.get("added", []):
            meta["added"].remove(rel)
        abs_t = os.path.abspath(t)
        if os.path.isfile(abs_t):
            os.remove(abs_t)
        save_wc_meta(wc_root, meta)
    sys.exit(0)

if sub == "status":
    target = rest[0] if rest else os.getcwd()
    wc_root = find_wc_root(target)
    if not wc_root:
        sys.stderr.write("not a working copy\\n")
        sys.exit(1)
    meta = load_wc_meta(wc_root)
    base_dir = rev_dir(meta["rev"]) if meta["rev"] > 0 else ""
    entries = []
    if os.path.isfile(target):
        # 还原真实 SVN 1.8+ 行为：对未纳管子目录中的文件运行 svn status --xml 会输出 W155007 并返回退出码 0 + 空 target
        rel_t = os.path.relpath(os.path.abspath(target), wc_root).replace("\\\\", "/")
        parent_rel = os.path.dirname(rel_t)
        base_parent = os.path.join(base_dir, *parent_rel.split("/")) if (base_dir and parent_rel) else ""
        if parent_rel and not (base_parent and os.path.isdir(base_parent)) and rel_t not in meta.get("added", []):
            sys.stderr.write(f"svn: warning: W155007: '{{target}}' is not a working copy\\n")
            print('<?xml version="1.0" encoding="UTF-8"?><status><target path="."></target></status>')
            sys.exit(0)
        check_files = [os.path.abspath(target)]
    else:
        check_files = []
        for root, dirs, files in os.walk(wc_root):
            dirs[:] = [d for d in dirs if d != ".svn"]
            for fn in files:
                check_files.append(os.path.join(root, fn))
    for fp in sorted(check_files):
        rel = os.path.relpath(fp, wc_root).replace("\\\\", "/")
        base_fp = os.path.join(base_dir, *rel.split("/")) if base_dir else ""
        if base_fp and os.path.isfile(base_fp):
            with open(fp, "rb") as f1, open(base_fp, "rb") as f2:
                if f1.read() != f2.read():
                    entries.append(f'<entry path="{{sx.escape(fp)}}"><wc-status item="modified"/></entry>')
        else:
            item = "added" if rel in meta.get("added", []) else "unversioned"
            entries.append(f'<entry path="{{sx.escape(fp)}}"><wc-status item="{{item}}"/></entry>')
    for drel in sorted(meta.get("deleted", [])):
        dfp = os.path.join(wc_root, *drel.split("/"))
        entries.append(f'<entry path="{{sx.escape(dfp)}}"><wc-status item="deleted"/></entry>')
    print('<?xml version="1.0" encoding="UTF-8"?><status><target path=".">' + "".join(entries) + "</target></status>")
    sys.exit(0)

if sub == "commit":
    if not opts["msg_file"]:
        sys.stderr.write("Expected commit message via -F <file> instead of -m\\n")
        sys.exit(1)
    if opts["encoding"].upper() != "UTF-8":
        sys.stderr.write(f"Expected --encoding UTF-8 for commit, got '{{opts['encoding']}}'\\n")
        sys.exit(1)
    if not os.path.isfile(opts["msg_file"]):
        sys.stderr.write(f"Commit message file not found: {{opts['msg_file']}}\\n")
        sys.exit(1)
    with open(opts["msg_file"], "rb") as mfh:
        opts["message"] = mfh.read().decode("utf-8")
    commit_paths = list(rest)
    if opts["targets_file"]:
        with open(opts["targets_file"], "rb") as tfh:
            raw_tb = tfh.read()
        try:
            targets_txt = raw_tb.decode("utf-8")
        except UnicodeDecodeError:
            import locale as _loc
            targets_txt = raw_tb.decode(_loc.getpreferredencoding(False) or "utf-8", errors="replace")
        for line in targets_txt.splitlines():
            s = line.strip()
            if s:
                commit_paths.append(s[:-1] if (s.endswith("@") and "://" not in s) else s)
    st["last_msg_file"] = opts["msg_file"]
    st["last_encoding"] = opts["encoding"]
    save_state(st)
    wc_root = find_wc_root(commit_paths[0] if commit_paths else os.getcwd())
    if not wc_root:
        sys.stderr.write("not a working copy\\n")
        sys.exit(1)
    meta = load_wc_meta(wc_root)
    if meta["rev"] < st["head"]:
        sys.stderr.write("svn: E155011: File is out of date\\n")
        sys.exit(1)
    new_rev = st["head"] + 1
    dst_r = rev_dir(new_rev)
    if st["head"] > 0 and os.path.isdir(rev_dir(st["head"])):
        shutil.copytree(rev_dir(st["head"]), dst_r)
    else:
        os.makedirs(dst_r, exist_ok=True)
    changed_rels = []
    deleted_set = set(meta.get("deleted", []))
    for t in commit_paths:
        abs_t = os.path.abspath(t)
        rel = os.path.relpath(abs_t, wc_root).replace("\\\\", "/")
        if rel in deleted_set:
            dp = os.path.join(dst_r, *rel.split("/"))
            if os.path.isfile(dp):
                os.remove(dp)
            changed_rels.append(rel)
        elif os.path.isfile(abs_t):
            dp = os.path.join(dst_r, *rel.split("/"))
            os.makedirs(os.path.dirname(dp), exist_ok=True)
            shutil.copy2(abs_t, dp)
            changed_rels.append(rel)
    ts_iso = (datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(seconds=new_rev)).strftime("%Y-%m-%dT%H:%M:%S.000000Z")
    st["head"] = new_rev
    st["revisions"].append({{
        "rev": new_rev,
        "author": opts["username"] or "svnuser",
        "date": ts_iso,
        "msg": opts["message"],
        "files": changed_rels,
        "_repo_url": meta["url"],
    }})
    save_state(st)
    meta["rev"] = new_rev
    meta["added"] = []
    meta["deleted"] = []
    save_wc_meta(wc_root, meta)
    print(f"Committed revision {{new_rev}}.")
    sys.exit(0)

if sub == "log":
    target = rest[0] if rest else os.getcwd()
    wc_root = find_wc_root(target)
    rel = ""
    if wc_root and os.path.exists(target):
        r = os.path.relpath(os.path.abspath(target), wc_root).replace("\\\\", "/")
        rel = "" if r == "." else r
    elif "://" in target:
        base_url = st["revisions"][0].get("_repo_url", "") if st["revisions"] else ""
        if base_url and target.startswith(base_url.rstrip("/") + "/"):
            rel = target[len(base_url.rstrip("/")) + 1:]
    matched = []
    for entry in reversed(st["revisions"]):
        efiles = entry.get("files", [])
        if not rel or rel in efiles or any(f.startswith(rel + "/") for f in efiles):
            matched.append(entry)
    matched = matched[: opts["limit"]]
    xml_items = [
        f'<logentry revision="{{e["rev"]}}"><author>{{sx.escape(e["author"])}}</author><date>{{e["date"]}}</date><msg>{{sx.escape(e["msg"])}}</msg></logentry>'
        for e in matched
    ]
    print('<?xml version="1.0" encoding="UTF-8"?><log>' + "".join(xml_items) + "</log>")
    sys.exit(0)

if sub == "cat":
    target = rest[0]
    rev_num = opts["rev"] or st["head"]
    wc_root = find_wc_root(target)
    if wc_root:
        rel = os.path.relpath(os.path.abspath(target), wc_root).replace("\\\\", "/")
    else:
        url_part = target.split("@")[0]
        base_url = st["revisions"][0].get("_repo_url", "") if st["revisions"] else ""
        if base_url and url_part.startswith(base_url.rstrip("/") + "/"):
            rel = url_part[len(base_url.rstrip("/")) + 1:]
        else:
            rel = url_part.rsplit("/", 1)[-1]
    fp = os.path.join(rev_dir(rev_num), *rel.split("/"))
    if not os.path.isfile(fp):
        sys.stderr.write(f"svn: E160013: File not found at r{{rev_num}}\\n")
        sys.exit(1)
    with open(fp, "rb") as fh:
        sys.stdout.buffer.write(fh.read())
    sys.exit(0)

sys.stderr.write(f"unknown subcommand: {{sub}}\\n")
sys.exit(1)
'''
    shim_path = os.path.join(tmp_dir, "fake_svn_cli.py")
    with open(shim_path, "w", encoding="utf-8") as fh:
        fh.write(shim_code)
    os.chmod(
        shim_path,
        stat.S_IRUSR | stat.S_IWUSR | stat.S_IXUSR | stat.S_IRGRP | stat.S_IXGRP,
    )
    return shim_path


class TestVcsSyncGitAndSvn(unittest.TestCase):
    def test_git_e2e_multi_client_auto_discover_zero_secret_and_force_commit(self) -> None:
        """端到端真实 Git：Client A 零密钥初始化提交 -> Client B 自动发现最新工作区并匹配个人凭据 -> 手动强制提交与拉取."""
        if not shutil.which("git"):
            self.skipTest("git CLI 不可用")

        with tempfile.TemporaryDirectory() as tmp:
            bare_repo = _init_bare_git_repo(os.path.join(tmp, "team_repo.git"))

            # --- Client A: 含敏感个人凭据 + 业务数据 ---
            priv_a = os.path.join(tmp, "vault_a")
            app_a = create_app(private_root=priv_a)
            ctx_a: PlatformContext = app_a.state.platform_ctx
            _activate_ctx(ctx_a)
            cli_a = TestClient(app_a)

            try:
                ctx_a.llm_hub.save_provider(
                    {
                        "provider_id": "deepseek",
                        "enabled": True,
                        "api_key": "sk-client-a-ultra-secret-88888",
                        "default_model": "deepseek-chat",
                    }
                )
                ctx_a.connection_hub.save_profile(
                    {
                        "connection_id": "conn-team-dws",
                        "name": "团队DWS数仓",
                        "db_type": "DWS",
                        "host": "10.88.1.20",
                        "port": 8000,
                        "dbname": "dw_prod",
                        "user": "alice_user",
                        "password": "AliceSecretDbPassword!2026",
                    }
                )
                ctx_a.standard_catalog.upsert_item(
                    {
                        "std_code": "STD_CUST_NO",
                        "cn_name": "客户号",
                        "en_abbr": "cust_no",
                        "type_dws": "VARCHAR(32)",
                    }
                )
                ctx_a.standard_catalog.upsert_field_bindings(
                    "conn-team-dws",
                    [
                        {
                            "schema_name": "dwd",
                            "table_name": "t_cust",
                            "column_name": "cust_no",
                            "std_code": "STD_CUST_NO",
                        }
                    ],
                )

                # 1. 测试连通性（空仓库探测）
                t_resp = cli_a.post(
                    "/api/platform/vcs/test",
                    json={"provider": "git", "repo_url": bare_repo},
                )
                self.assertEqual(t_resp.status_code, 200, t_resp.text)
                t_body = t_resp.json()
                self.assertTrue(t_body["ok"])
                self.assertTrue(t_body["reachable"])
                self.assertTrue(t_body["empty_repo"])

                # 2. 保存配置并启用（默认 15 分钟）+ 立即初始化推送
                save_resp = cli_a.put(
                    "/api/platform/vcs/config",
                    json={
                        "enabled": True,
                        "provider": "git",
                        "repo_url": bare_repo,
                        "auto_sync_enabled": True,
                        "sync_immediately": True,
                    },
                )
                self.assertEqual(save_resp.status_code, 200, save_resp.text)
                save_body = save_resp.json()
                self.assertEqual(save_body["config"]["auto_commit_interval_minutes"], 15)
                self.assertEqual(save_body["state"]["status"], "synced")
                self.assertFalse(save_body["state"]["has_local_changes"])
                rev1 = save_body["state"]["current_revision"]
                self.assertTrue(len(rev1) >= 7)
                tracked_rel = save_body["state"]["tracked_rel_path"]
                self.assertEqual(tracked_rel, "main/main.dataog.json")

                # 3. 物理校验远端裸仓中的分支分片绝对零密码/零密钥/零私有路径
                tree_files = _git_cmd(["ls-tree", "-r", "--name-only", "main"], cwd=bare_repo).stdout.splitlines()
                self.assertIn("main/main.dataog.json", tree_files)
                for tf_rel in tree_files:
                    blob_proc = subprocess.run(
                        ["git", "show", f"main:{tf_rel}"],
                        cwd=bare_repo,
                        capture_output=True,
                        check=True,
                    )
                    raw_blob = blob_proc.stdout
                    for secret in (
                        b"sk-client-a-ultra-secret-88888",
                        b"AliceSecretDbPassword!2026",
                        b"alice_user",
                        b"DOG1-",
                    ):
                        self.assertNotIn(secret, raw_blob)

                # 状态响应中严禁泄露私有保险箱路径或 rt_vcs
                st_text = cli_a.get("/api/platform/vcs/status").text
                self.assertNotIn(priv_a, st_text)
                self.assertNotIn("rt_vcs", st_text)

                # --- Client B: 全新客户端仅配置同一 Git 仓库（留空分支与路径），自动发现并加载最新工作区 ---
                priv_b = os.path.join(tmp, "vault_b")
                app_b = create_app(private_root=priv_b)
                ctx_b: PlatformContext = app_b.state.platform_ctx
                _activate_ctx(ctx_b)
                cli_b = TestClient(app_b)

                try:
                    # Client B 在私有凭据库已有自己的同一端点密码（创建后移除工作区拓扑，凭据自动留存于 Layer 2 私有库）
                    ctx_b.connection_hub.save_profile(
                        {
                            "connection_id": "local-b-conn",
                            "name": "B本地DWS",
                            "db_type": "DWS",
                            "host": "10.88.1.20",
                            "port": 8000,
                            "dbname": "dw_prod",
                            "user": "bob_personal",
                            "password": "BobPersonalPassword!99",
                        }
                    )
                    ctx_b.connection_hub.delete_profile("local-b-conn")

                    b_save = cli_b.put(
                        "/api/platform/vcs/config",
                        json={
                            "enabled": True,
                            "provider": "git",
                            "repo_url": bare_repo,
                            "sync_immediately": True,
                        },
                    )
                    self.assertEqual(b_save.status_code, 200, b_save.text)
                    b_body = b_save.json()
                    self.assertEqual(b_body["sync_result"]["action"], "pulled")
                    self.assertEqual(b_body["state"]["current_revision"], rev1)
                    self.assertFalse(b_body["state"]["has_local_changes"])
                    self.assertIn("bootstrap", b_body)

                    # 验证业务数据已同步且 Client B 自动匹配自身个人凭据（零泄露 Client A 凭据）
                    std_b = ctx_b.standard_catalog.get_item("STD_CUST_NO")
                    self.assertIsNotNone(std_b)
                    self.assertEqual(std_b["cn_name"], "客户号")
                    conn_b = ctx_b.connection_hub.require_profile("conn-team-dws")
                    self.assertEqual(conn_b.user, "bob_personal")
                    self.assertEqual(conn_b.password, "BobPersonalPassword!99")

                    # Client B 修改数据 -> 状态立即变为 dirty -> 手动强制提交
                    ctx_b.standard_catalog.upsert_item(
                        {
                            "std_code": "STD_ORD_ID",
                            "cn_name": "订单编号",
                            "en_abbr": "ord_id",
                            "type_dws": "VARCHAR(64)",
                        }
                    )
                    dirty_st = cli_b.get("/api/platform/vcs/status").json()
                    self.assertTrue(dirty_st["state"]["has_local_changes"])
                    self.assertEqual(dirty_st["state"]["status"], "dirty")

                    c_resp = cli_b.post(
                        "/api/platform/vcs/commit",
                        json={"message": "新增订单编号标准", "force": True},
                    )
                    self.assertEqual(c_resp.status_code, 200, c_resp.text)
                    c_body = c_resp.json()
                    rev2 = c_body["state"]["current_revision"]
                    self.assertNotEqual(rev2, rev1)
                    self.assertFalse(c_body["state"]["has_local_changes"])

                    # 无改动时再次手动强制提交 -> 仍创建明确的新快照版本 rev3，且出现在版本历史首位
                    f_resp = cli_b.post(
                        "/api/platform/vcs/commit",
                        json={"message": "强制检查点快照", "force": True},
                    )
                    self.assertEqual(f_resp.status_code, 200, f_resp.text)
                    rev3 = f_resp.json()["state"]["current_revision"]
                    self.assertNotEqual(rev3, rev2)
                    b_hist = cli_b.get("/api/platform/vcs/history?limit=10").json()
                    self.assertEqual(b_hist["revisions"][0]["revision"], rev3)
                    self.assertTrue(b_hist["revisions"][0]["is_current"])

                    # Client A 执行同步 -> 自动拉取 rev3 并看到 STD_ORD_ID
                    a_sync = cli_a.post("/api/platform/vcs/sync")
                    self.assertEqual(a_sync.status_code, 200, a_sync.text)
                    self.assertEqual(a_sync.json()["sync_result"]["action"], "pulled")
                    self.assertEqual(a_sync.json()["state"]["current_revision"], rev3)
                    self.assertIsNotNone(ctx_a.standard_catalog.get_item("STD_ORD_ID"))
                finally:
                    ctx_b.close()
            finally:
                ctx_a.close()

    def test_git_master_branch_auto_detect_pinned_file_and_conflict_strategies(self) -> None:
        """边界验证：远端默认分支为 master 时自动探测、固定文件路径 remote_path、local_wins 与 remote_wins 策略."""
        if not shutil.which("git"):
            self.skipTest("git CLI 不可用")

        with tempfile.TemporaryDirectory() as tmp:
            master_bare = os.path.join(tmp, "master_repo.git")
            os.makedirs(master_bare, exist_ok=True)
            _git_cmd(["init", "--bare", "--initial-branch=master"], cwd=master_bare)

            app_a = create_app(private_root=os.path.join(tmp, "va_m"))
            app_b = create_app(private_root=os.path.join(tmp, "vb_m"))
            ctx_a: PlatformContext = app_a.state.platform_ctx
            ctx_b: PlatformContext = app_b.state.platform_ctx
            _activate_ctx(ctx_a)
            _activate_ctx(ctx_b)
            cli_a, cli_b = TestClient(app_a), TestClient(app_b)

            try:
                # 1. A 固定写入 custom/retail.dataog.db，留空 branch -> 自动采用 master 分支
                ctx_a.standard_catalog.upsert_item(
                    {"std_code": "STD_M1", "cn_name": "初始标准", "en_abbr": "m1"}
                )
                r_a = cli_a.put(
                    "/api/platform/vcs/config",
                    json={
                        "enabled": True,
                        "provider": "git",
                        "repo_url": master_bare,
                        "branch": "",
                        "remote_path": "custom/retail.dataog.db",
                        "sync_immediately": True,
                    },
                )
                self.assertEqual(r_a.status_code, 200, r_a.text)
                self.assertEqual(r_a.json()["state"]["effective_branch"], "master")
                self.assertEqual(r_a.json()["state"]["tracked_rel_path"], "custom/retail.dataog.db")

                # 2. B 留空 branch 与 remote_path -> 自动发现 master 分支与 custom/retail.dataog.db
                t_b = cli_b.post("/api/platform/vcs/test", json={"provider": "git", "repo_url": master_bare}).json()
                self.assertEqual(t_b["default_branch"], "master")

                r_b = cli_b.put(
                    "/api/platform/vcs/config",
                    json={
                        "enabled": True,
                        "provider": "git",
                        "repo_url": master_bare,
                        "remote_path": "custom/retail.dataog.db",
                        "conflict_strategy": "remote_wins",
                        "sync_immediately": True,
                    },
                )
                self.assertEqual(r_b.status_code, 200, r_b.text)
                self.assertEqual(r_b.json()["state"]["effective_branch"], "master")
                self.assertIsNotNone(ctx_b.standard_catalog.get_item("STD_M1"))

                # 3. 验证 remote_wins：A 更新 STD_M1 并提交，B 同时本地改 STD_M1 -> B 同步后以远端为准
                ctx_a.standard_catalog.upsert_item(
                    {"std_code": "STD_M1", "cn_name": "远端胜出名", "en_abbr": "m1"}
                )
                cli_a.post("/api/platform/vcs/commit", json={"message": "A 更新", "force": True})

                ctx_b.standard_catalog.upsert_item(
                    {"std_code": "STD_M1", "cn_name": "本地待覆盖名", "en_abbr": "m1"}
                )
                b_rw = cli_b.post("/api/platform/vcs/sync")
                self.assertEqual(b_rw.status_code, 200, b_rw.text)
                self.assertEqual(b_rw.json()["sync_result"]["action"], "pulled")
                self.assertEqual(ctx_b.standard_catalog.get_item("STD_M1")["cn_name"], "远端胜出名")

                # 4. 验证 local_wins：切换 B 策略为 local_wins，A 与 B 同时改 -> B 覆盖远端
                cli_b.put(
                    "/api/platform/vcs/config",
                    json={"conflict_strategy": "local_wins"},
                )
                ctx_a.standard_catalog.upsert_item(
                    {"std_code": "STD_M1", "cn_name": "A再次修改", "en_abbr": "m1"}
                )
                cli_a.post("/api/platform/vcs/commit", json={"message": "A 再次修改", "force": True})

                ctx_b.standard_catalog.upsert_item(
                    {"std_code": "STD_M1", "cn_name": "B本地胜出", "en_abbr": "m1"}
                )
                b_lw = cli_b.post("/api/platform/vcs/sync")
                self.assertEqual(b_lw.status_code, 200, b_lw.text)
                cli_a.post("/api/platform/vcs/sync")
                self.assertEqual(ctx_a.standard_catalog.get_item("STD_M1")["cn_name"], "B本地胜出")
            finally:
                ctx_a.close()
                ctx_b.close()

    def test_git_auto_discover_newest_multiple_files_and_preserve_local_workspace(self) -> None:
        """验证仓库存在多个 .dataog.db 时自动锁定最新提交版本，且不破坏客户端已有非空本地工作区与仓库无关文件."""
        if not shutil.which("git"):
            self.skipTest("git CLI 不可用")

        with tempfile.TemporaryDirectory() as tmp:
            bare_repo = _init_bare_git_repo(os.path.join(tmp, "multi_ws.git"))

            # 生成两份合法 .dataog.db（旧版含 STD_OLD，新版含 STD_NEWEST）
            seed_ctx = PlatformContext(private_root=os.path.join(tmp, "seed_vault"))
            try:
                seed_ctx.standard_catalog.upsert_item(
                    {"std_code": "STD_OLD", "cn_name": "旧标准", "en_abbr": "old_col"}
                )
                old_bytes, _ = seed_ctx.workspace_hub.export_workspace_bytes()
                seed_ctx.standard_catalog.upsert_item(
                    {"std_code": "STD_NEWEST", "cn_name": "最新标准", "en_abbr": "new_col"}
                )
                new_bytes, _ = seed_ctx.workspace_hub.export_workspace_bytes()
            finally:
                seed_ctx.close()

            # 依次提交至仓库 team/ 目录，同时放置无关文档 team/README.md
            seed_wc = os.path.join(tmp, "seed_wc")
            _git_cmd(["clone", bare_repo, seed_wc], cwd=tmp)
            _git_cmd(["checkout", "-B", "main"], cwd=seed_wc)
            os.makedirs(os.path.join(seed_wc, "team"), exist_ok=True)
            with open(os.path.join(seed_wc, "team", "README.md"), "w", encoding="utf-8") as fh:
                fh.write("# Team Docs\n")
            with open(os.path.join(seed_wc, "team", "a_old.dataog.db"), "wb") as fh:
                fh.write(old_bytes)
            _git_cmd(["add", "."], cwd=seed_wc)
            _git_cmd(
                ["-c", "user.name=Seed", "-c", "user.email=seed@local", "commit", "-m", "commit old"],
                cwd=seed_wc,
            )
            with open(os.path.join(seed_wc, "team", "b_latest.dataog.db"), "wb") as fh:
                fh.write(new_bytes)
            _git_cmd(["add", "team/b_latest.dataog.db"], cwd=seed_wc)
            _git_cmd(
                ["-c", "user.name=Seed", "-c", "user.email=seed@local", "commit", "-m", "commit newest"],
                cwd=seed_wc,
            )
            _git_cmd(["push", "-u", "origin", "main"], cwd=seed_wc)

            # Client C 已有本机非空工作区（STD_LOCAL_KEEP），配置 remote_path="team"
            app_c = create_app(private_root=os.path.join(tmp, "vault_c"))
            ctx_c: PlatformContext = app_c.state.platform_ctx
            _activate_ctx(ctx_c)
            cli_c = TestClient(app_c)
            try:
                ctx_c.standard_catalog.upsert_item(
                    {"std_code": "STD_LOCAL_KEEP", "cn_name": "本地保留标准", "en_abbr": "local_keep"}
                )
                orig_ws_id = ctx_c.workspace_hub.get_active_workspace_summary()["workspace_id"]

                res = cli_c.put(
                    "/api/platform/vcs/config",
                    json={
                        "enabled": True,
                        "provider": "git",
                        "repo_url": bare_repo,
                        "remote_path": "team",
                        "sync_immediately": True,
                    },
                )
                self.assertEqual(res.status_code, 200, res.text)
                body = res.json()
                self.assertEqual(body["state"]["tracked_rel_path"], "team/b_latest.dataog.db")
                self.assertEqual(len(body["state"]["discovered_workspaces"]), 2)
                self.assertEqual(body["state"]["discovered_workspaces"][0]["rel_path"], "team/b_latest.dataog.db")
                # 活动工作区已切至最新远端工作区，含 STD_NEWEST
                self.assertIsNotNone(ctx_c.standard_catalog.get_item("STD_NEWEST"))
                # 本机原有工作区完整保留未丢失
                all_ws = ctx_c.workspace_hub.list_workspaces()
                self.assertEqual(len(all_ws), 2)
                self.assertTrue(any(w["workspace_id"] == orig_ws_id for w in all_ws))

                # 修改并提交后，team/README.md 依然完整存在
                ctx_c.standard_catalog.upsert_item(
                    {"std_code": "STD_C_EDIT", "cn_name": "C编辑", "en_abbr": "c_edit"}
                )
                c_res = cli_c.post("/api/platform/vcs/commit", json={"message": "C 提交", "force": True})
                self.assertEqual(c_res.status_code, 200, c_res.text)
                readme_check = _git_cmd(["show", "main:team/README.md"], cwd=bare_repo).stdout
                self.assertIn("# Team Docs", readme_check)
            finally:
                ctx_c.close()

    def test_git_concurrent_edits_auto_merge_and_rollback_modes(self) -> None:
        """验证双客户端并发修改自动表级合并（零二进制冲突），以及本地回退与团队同步回退双模式."""
        if not shutil.which("git"):
            self.skipTest("git CLI 不可用")

        with tempfile.TemporaryDirectory() as tmp:
            bare_repo = _init_bare_git_repo(os.path.join(tmp, "collab.git"))
            app_a = create_app(private_root=os.path.join(tmp, "va"))
            app_b = create_app(private_root=os.path.join(tmp, "vb"))
            ctx_a: PlatformContext = app_a.state.platform_ctx
            ctx_b: PlatformContext = app_b.state.platform_ctx
            _activate_ctx(ctx_a)
            _activate_ctx(ctx_b)
            cli_a, cli_b = TestClient(app_a), TestClient(app_b)

            try:
                # V1: Client A 初始化 STD_BASE
                ctx_a.standard_catalog.upsert_item(
                    {"std_code": "STD_BASE", "cn_name": "基础标准", "en_abbr": "base_col"}
                )
                r1_res = cli_a.put(
                    "/api/platform/vcs/config",
                    json={"enabled": True, "provider": "git", "repo_url": bare_repo, "sync_immediately": True},
                ).json()
                rev_v1 = r1_res["state"]["current_revision"]

                # Client B 拉取 V1
                cli_b.put(
                    "/api/platform/vcs/config",
                    json={"enabled": True, "provider": "git", "repo_url": bare_repo, "sync_immediately": True},
                )

                # 并发编辑：A 提交 STD_A -> V2；B 同时未拉取便编辑 STD_B 后触发同步 -> 自动合并为 V3
                ctx_a.standard_catalog.upsert_item(
                    {"std_code": "STD_A", "cn_name": "甲标准", "en_abbr": "col_a"}
                )
                rev_v2 = cli_a.post(
                    "/api/platform/vcs/commit",
                    json={"message": "A 添加甲标准", "force": True},
                ).json()["state"]["current_revision"]

                ctx_b.standard_catalog.upsert_item(
                    {"std_code": "STD_B", "cn_name": "乙标准", "en_abbr": "col_b"}
                )
                merge_sync = cli_b.post("/api/platform/vcs/sync")
                self.assertEqual(merge_sync.status_code, 200, merge_sync.text)
                m_body = merge_sync.json()
                self.assertEqual(m_body["sync_result"]["action"], "merged_and_committed")
                rev_v3 = m_body["state"]["current_revision"]
                self.assertNotIn(rev_v3, (rev_v1, rev_v2))

                # B 本地拥有三项标准
                for code in ("STD_BASE", "STD_A", "STD_B"):
                    self.assertIsNotNone(ctx_b.standard_catalog.get_item(code))

                # A 同步至 V3，也拥有三项标准
                cli_a.post("/api/platform/vcs/sync")
                for code in ("STD_BASE", "STD_A", "STD_B"):
                    self.assertIsNotNone(ctx_a.standard_catalog.get_item(code))

                # 查看版本历史（应至少 3 条，最新 V3 为 current）
                hist = cli_a.get("/api/platform/vcs/history?limit=10").json()
                self.assertTrue(hist["ok"])
                self.assertEqual(len(hist["revisions"]), 3)
                self.assertEqual(hist["revisions"][0]["revision"], rev_v3)
                self.assertTrue(hist["revisions"][0]["is_current"])

                # 1) 仅本地回退至 V1（push_as_new_commit=False）：仅含 STD_BASE、历史准确标记 V1 为 current，且自动同步不会误覆盖远端！
                rb_local = cli_a.post(
                    "/api/platform/vcs/rollback",
                    json={"revision": rev_v1, "push_as_new_commit": False},
                )
                self.assertEqual(rb_local.status_code, 200, rb_local.text)
                self.assertIsNotNone(ctx_a.standard_catalog.get_item("STD_BASE"))
                self.assertIsNone(ctx_a.standard_catalog.get_item("STD_A"))
                self.assertIsNone(ctx_a.standard_catalog.get_item("STD_B"))
                self.assertTrue(rb_local.json()["state"]["has_local_changes"])
                self.assertEqual(rb_local.json()["state"]["local_rollback_revision"], rev_v1)

                # 版本历史必须标记 V1 为当前本地版本而非 V3
                hist_after_rb = cli_a.get("/api/platform/vcs/history?limit=10").json()
                cur_marked = [r["revision"] for r in hist_after_rb["revisions"] if r["is_current"]]
                self.assertEqual(cur_marked, [rev_v1])

                # 后台 15 分钟自动保存触发时严禁把本地回退误推送覆盖远端 V3，也严禁冲掉本地回退现场
                auto_hold = ctx_a.vcs_sync_hub.sync_now(trigger="auto")
                self.assertEqual(auto_hold["action"], "paused_local_rollback")
                self.assertFalse(auto_hold["pushed"])
                self.assertEqual(
                    int(_git_cmd(["rev-list", "--count", "main"], cwd=bare_repo).stdout.strip()),
                    3,
                )
                self.assertIsNone(ctx_a.standard_catalog.get_item("STD_A"))

                # 手动点击「立即同步」可清晰恢复至远端最新 V3 并解除本地回退暂停态
                resume_res = cli_a.post("/api/platform/vcs/sync")
                self.assertEqual(resume_res.status_code, 200, resume_res.text)
                self.assertEqual(resume_res.json()["sync_result"]["action"], "pulled")
                self.assertEqual(resume_res.json()["state"]["local_rollback_revision"], "")
                self.assertIsNotNone(ctx_a.standard_catalog.get_item("STD_A"))
                self.assertIsNotNone(ctx_a.standard_catalog.get_item("STD_B"))

                # 2) 团队同步回退至 V2（push_as_new_commit=True）：产生新版本 V4（含 STD_BASE + STD_A，不含 STD_B）
                rb_push = cli_a.post(
                    "/api/platform/vcs/rollback",
                    json={"revision": rev_v2, "push_as_new_commit": True, "message": "回退到 V2 稳定版"},
                )
                self.assertEqual(rb_push.status_code, 200, rb_push.text)
                self.assertEqual(rb_push.json()["state"]["local_rollback_revision"], "")
                rev_v4 = rb_push.json()["state"]["current_revision"]
                self.assertNotIn(rev_v4, (rev_v1, rev_v2, rev_v3))
                self.assertIsNotNone(ctx_a.standard_catalog.get_item("STD_BASE"))
                self.assertIsNotNone(ctx_a.standard_catalog.get_item("STD_A"))
                self.assertIsNone(ctx_a.standard_catalog.get_item("STD_B"))

                # Client B 同步后自动收敛到 V4（同样仅含 STD_BASE + STD_A）
                b_after = cli_b.post("/api/platform/vcs/sync")
                self.assertEqual(b_after.status_code, 200, b_after.text)
                self.assertEqual(b_after.json()["state"]["current_revision"], rev_v4)
                self.assertIsNotNone(ctx_b.standard_catalog.get_item("STD_BASE"))
                self.assertIsNotNone(ctx_b.standard_catalog.get_item("STD_A"))
                self.assertIsNone(ctx_b.standard_catalog.get_item("STD_B"))
            finally:
                ctx_a.close()
                ctx_b.close()

    def test_background_auto_save_scheduler_and_startup_auto_pull(self) -> None:
        """验证后台自动保存定时器：无改动不产生噪声提交、有改动自动提交推送、重启新客户端启动自动拉取."""
        if not shutil.which("git"):
            self.skipTest("git CLI 不可用")

        with tempfile.TemporaryDirectory() as tmp:
            bare_repo = _init_bare_git_repo(os.path.join(tmp, "auto_sched.git"))
            ctx_a = PlatformContext(private_root=os.path.join(tmp, "vault_sched_a"))
            try:
                # 设置加速周期覆盖（业务持久化仍默认 15 分钟）
                ctx_a.vcs_sync_hub._interval_seconds_override = 0.25
                ctx_a.vcs_sync_hub._poll_sleep_sec = 0.05

                ctx_a.vcs_sync_hub.save_config(
                    {
                        "enabled": True,
                        "provider": "git",
                        "repo_url": bare_repo,
                        "auto_sync_enabled": True,
                        "auto_commit_interval_minutes": 15,
                    },
                    sync_immediately=True,
                )
                init_count = int(_git_cmd(["rev-list", "--count", "main"], cwd=bare_repo).stdout.strip())
                self.assertEqual(init_count, 1)

                # 无改动时等待多个调度周期 -> 必须保持 1 次提交（零噪声提交）
                time.sleep(0.75)
                idle_count = int(_git_cmd(["rev-list", "--count", "main"], cwd=bare_repo).stdout.strip())
                self.assertEqual(idle_count, 1)

                # 产生业务改动 -> 后台定时器自动保存并提交推送
                ctx_a.standard_catalog.upsert_item(
                    {"std_code": "STD_AUTO_BG", "cn_name": "自动保存标准", "en_abbr": "auto_bg"}
                )
                deadline = time.monotonic() + 5.0
                committed_count = 1
                while time.monotonic() < deadline:
                    committed_count = int(_git_cmd(["rev-list", "--count", "main"], cwd=bare_repo).stdout.strip())
                    if committed_count >= 2:
                        break
                    time.sleep(0.1)
                self.assertGreaterEqual(committed_count, 2, "后台定时自动保存未按预期提交至 Git")
            finally:
                ctx_a.close()

            # 模拟客户端重启后启动自动拉取（在私有库预置已启用配置，重新初始化 PlatformContext）
            vault_b = os.path.join(tmp, "vault_startup_b")
            ctx_b1 = PlatformContext(private_root=vault_b)
            try:
                ctx_b1.vcs_sync_hub.save_config(
                    {
                        "enabled": True,
                        "provider": "git",
                        "repo_url": bare_repo,
                        "auto_pull_on_startup": True,
                        "auto_sync_enabled": True,
                    },
                    sync_immediately=False,
                )
            finally:
                ctx_b1.close()

            ctx_b2 = PlatformContext(private_root=vault_b)
            try:
                deadline = time.monotonic() + 5.0
                found_std = None
                while time.monotonic() < deadline:
                    found_std = ctx_b2.standard_catalog.get_item("STD_AUTO_BG")
                    if found_std is not None:
                        break
                    time.sleep(0.1)
                self.assertIsNotNone(found_std, "客户端重启时未能自动从 Git 拉取最新工作区")
            finally:
                ctx_b2.close()

    def test_svn_full_lifecycle_via_real_subprocess_shim(self) -> None:
        """端到端 SVN 真实子进程链路：连通测试、自动发现、同步拉取、密码脱敏、手动强制提交、历史与回退."""
        with tempfile.TemporaryDirectory() as tmp:
            svn_repo_store = os.path.join(tmp, "svn_server_store")
            os.makedirs(svn_repo_store, exist_ok=True)
            svn_shim = _create_svn_shim_executable(tmp, svn_repo_store)
            svn_url = "https://svn.corp.local/svn/dataog/team"

            app_a = create_app(private_root=os.path.join(tmp, "svn_va"))
            app_b = create_app(private_root=os.path.join(tmp, "svn_vb"))
            ctx_a: PlatformContext = app_a.state.platform_ctx
            ctx_b: PlatformContext = app_b.state.platform_ctx
            _activate_ctx(ctx_a)
            _activate_ctx(ctx_b)
            cli_a, cli_b = TestClient(app_a), TestClient(app_b)

            try:
                # 1. 错误凭据触发失败时，密码与私有路径必须彻底脱敏
                bad_test = cli_a.post(
                    "/api/platform/vcs/test",
                    json={
                        "provider": "svn",
                        "repo_url": svn_url,
                        "auth_mode": "password",
                        "username": "baduser",
                        "password": "SvnTopSecretPassword#999",
                        "cli_path": svn_shim,
                    },
                )
                self.assertEqual(bad_test.status_code, 400)
                self.assertNotIn("SvnTopSecretPassword#999", bad_test.text)
                self.assertNotIn("rt_vcs", bad_test.text)

                # 2. 正常测试连通性 & Client A 初始化提交 r1
                ok_test = cli_a.post(
                    "/api/platform/vcs/test",
                    json={
                        "provider": "svn",
                        "repo_url": svn_url,
                        "auth_mode": "password",
                        "username": "alice_svn",
                        "password": "ValidSvnPassword!88",
                        "cli_path": svn_shim,
                    },
                )
                self.assertEqual(ok_test.status_code, 200, ok_test.text)
                self.assertTrue(ok_test.json()["reachable"])

                ctx_a.standard_catalog.upsert_item(
                    {"std_code": "STD_SVN_1", "cn_name": "SVN标准一", "en_abbr": "svn_c1"}
                )
                a_init = cli_a.put(
                    "/api/platform/vcs/config",
                    json={
                        "enabled": True,
                        "provider": "svn",
                        "repo_url": svn_url,
                        "remote_path": "team/sub/ws.dataog.db",
                        "auth_mode": "password",
                        "username": "alice_svn",
                        "password": "ValidSvnPassword!88",
                        "ssl_verify": False,
                        "cli_path": svn_shim,
                        "sync_immediately": True,
                    },
                )
                self.assertEqual(a_init.status_code, 200, a_init.text)
                a_init_body = a_init.json()
                self.assertEqual(a_init_body["state"]["current_revision"], "1")
                self.assertEqual(a_init_body["state"]["current_short_revision"], "r1")
                self.assertEqual(a_init_body["state"]["tracked_rel_path"], "team/sub/ws.dataog.db")
                self.assertTrue(a_init_body["config"]["has_password"])
                self.assertNotIn("ValidSvnPassword!88", a_init.text)

                # 3. Client A 新增 STD_SVN_2 并强制提交 r2
                ctx_a.standard_catalog.upsert_item(
                    {"std_code": "STD_SVN_2", "cn_name": "SVN标准二", "en_abbr": "svn_c2"}
                )
                c2 = cli_a.post(
                    "/api/platform/vcs/commit",
                    json={"message": "SVN 手动提交第二版", "force": True},
                )
                self.assertEqual(c2.status_code, 200, c2.text)
                self.assertEqual(c2.json()["state"]["current_short_revision"], "r2")

                # 4. Client B 配置同一 SVN 仓库 -> 自动发现最新工作区 r2
                b_init = cli_b.put(
                    "/api/platform/vcs/config",
                    json={
                        "enabled": True,
                        "provider": "svn",
                        "repo_url": svn_url,
                        "auth_mode": "password",
                        "username": "bob_svn",
                        "password": "BobSvnPassword!77",
                        "cli_path": svn_shim,
                        "sync_immediately": True,
                    },
                )
                self.assertEqual(b_init.status_code, 200, b_init.text)
                self.assertEqual(b_init.json()["state"]["current_short_revision"], "r2")
                self.assertIsNotNone(ctx_b.standard_catalog.get_item("STD_SVN_1"))
                self.assertIsNotNone(ctx_b.standard_catalog.get_item("STD_SVN_2"))

                # 5. 查看 SVN 版本历史并执行回退至 r1 -> 生成 r3 并同步至 Client B
                hist = cli_a.get("/api/platform/vcs/history").json()
                self.assertTrue(hist["ok"])
                self.assertEqual([r["short_revision"] for r in hist["revisions"]], ["r2", "r1"])

                rb = cli_a.post(
                    "/api/platform/vcs/rollback",
                    json={"revision": "r1", "push_as_new_commit": True},
                )
                self.assertEqual(rb.status_code, 200, rb.text)
                self.assertEqual(rb.json()["state"]["current_short_revision"], "r3")
                self.assertIsNotNone(ctx_a.standard_catalog.get_item("STD_SVN_1"))
                self.assertIsNone(ctx_a.standard_catalog.get_item("STD_SVN_2"))

                b_sync = cli_b.post("/api/platform/vcs/sync")
                self.assertEqual(b_sync.status_code, 200, b_sync.text)
                self.assertEqual(b_sync.json()["state"]["current_short_revision"], "r3")
                self.assertIsNone(ctx_b.standard_catalog.get_item("STD_SVN_2"))
            finally:
                ctx_a.close()
                ctx_b.close()

    def test_security_validation_disconnect_and_route_type_hints(self) -> None:
        """验证参数防注入校验、非法路径/版本号拦截、停用清理及路由类型注解完整性."""
        for _fn_name, fn in inspect.getmembers(vcs_routes, inspect.isfunction):
            if getattr(fn, "__module__", None) == vcs_routes.__name__:
                typing.get_type_hints(fn, include_extras=True)

        with tempfile.TemporaryDirectory() as tmp:
            app = create_app(private_root=os.path.join(tmp, "sec_vault"))
            ctx: PlatformContext = app.state.platform_ctx
            _activate_ctx(ctx)
            cli = TestClient(app)
            try:
                bad_payloads = [
                    {"provider": "hg", "repo_url": "https://example.com/repo.git", "enabled": True},
                    {"provider": "git", "repo_url": "--upload-pack=evil", "enabled": True},
                    {"provider": "git", "repo_url": "https://example.com/r.git", "branch": "-bad", "enabled": True},
                    {"provider": "git", "repo_url": "https://example.com/r.git", "remote_path": "../escape.dataog.db", "enabled": True},
                    {"provider": "git", "repo_url": "https://example.com/r.git", "remote_path": ".git/config", "enabled": True},
                    {"provider": "svn", "repo_url": "https://svn.example.com/repo", "auth_mode": "ssh", "enabled": True},
                    {"provider": "svn", "repo_url": "git://example.com/r.git", "enabled": True},
                    {"provider": "git", "repo_url": "https://alice:PlainSecret@example.com/r.git", "enabled": True},
                    {"provider": "svn", "repo_url": "https://bob:PlainSecret@svn.example.com/repo", "enabled": True},
                    {"provider": "git", "repo_url": "https://example.com/r.git", "auth_mode": "password", "username": "u\npassword=evil", "enabled": True},
                ]
                for payload in bad_payloads:
                    r = cli.put("/api/platform/vcs/config", json=payload)
                    self.assertEqual(r.status_code, 400, f"应拒绝非法配置 {payload}: {r.text}")

                # 非法版本号注入拦截
                for bad_rev in ("--all", "abc;rm -rf /", "../head"):
                    r = cli.post("/api/platform/vcs/rollback", json={"revision": bad_rev})
                    self.assertIn(r.status_code, (400, 422), f"应拒绝非法版本号 {bad_rev}")

                # 停用并清理凭据
                cli.put(
                    "/api/platform/vcs/config",
                    json={
                        "enabled": False,
                        "provider": "git",
                        "repo_url": "https://example.com/team.git",
                        "auth_mode": "password",
                        "username": "u1",
                        "password": "TempSecretPassword123",
                    },
                )
                disc = cli.post(
                    "/api/platform/vcs/disconnect",
                    json={"clear_credentials": True, "clear_cache": True},
                )
                self.assertEqual(disc.status_code, 200, disc.text)
                self.assertFalse(disc.json()["config"]["enabled"])
                self.assertFalse(disc.json()["config"]["has_password"])
            finally:
                ctx.close()

    def test_security_credential_origin_isolation_redaction_nul_msg_and_svn_target_scope(self) -> None:
        """深度安全与边界回归：跨主机/跨协议防密码错发、URL/编码/草稿密码脱敏、NUL 提交消息、保存清启动竞态及 SVN 目标范围判定."""
        from unittest import mock
        from core.platform.vcs_sync.backends import SvnBackend

        with tempfile.TemporaryDirectory() as tmp:
            app = create_app(db_path=os.path.join(tmp, "sec_hardening.db"))
            ctx: PlatformContext = app.state.platform_ctx
            try:
                _activate_ctx(ctx)
                cli = TestClient(app)

                # 1. 跨主机 / 跨协议 / 切换 Git<->SVN 严禁隐式继承旧仓库已保存密码
                ctx.vcs_sync_hub.save_config(
                    {
                        "enabled": False,
                        "provider": "git",
                        "repo_url": "https://git.corp-a.local/team/ws1.git",
                        "auth_mode": "password",
                        "username": "alice",
                        "password": "CorpA_Secret!Token#99",
                    },
                    sync_immediately=False,
                )
                # 同主机同协议换仓库路径：允许复用已保存密码
                same_origin = ctx.vcs_sync_hub._merge_config_payload(
                    {
                        "provider": "git",
                        "repo_url": "https://git.corp-a.local/team/ws2.git",
                        "auth_mode": "password",
                        "username": "alice",
                    },
                    require_repo=True,
                )
                self.assertEqual(same_origin["password"], "CorpA_Secret!Token#99")

                # 换主机、换协议、换端口、或切换 Git -> SVN：一律禁止继承旧密码
                for bad_draft in (
                    {"provider": "git", "repo_url": "https://git.other.example/team/ws.git", "auth_mode": "password"},
                    {"provider": "git", "repo_url": "http://git.corp-a.local/team/ws1.git", "auth_mode": "password"},
                    {"provider": "git", "repo_url": "https://git.corp-a.local:8443/team/ws1.git", "auth_mode": "password"},
                    {"provider": "svn", "repo_url": "https://git.corp-a.local/svn/ws", "auth_mode": "password"},
                ):
                    merged = ctx.vcs_sync_hub._merge_config_payload(bad_draft, require_repo=True)
                    self.assertEqual(
                        merged["password"],
                        "",
                        f"跨凭据作用域草稿绝不可继承旧密码: {bad_draft}",
                    )

                # 2. _redact 必须脱敏内嵌 URL 凭据、URL 编码密码以及 /vcs/test 与 /vcs/config 路由层未落盘草稿密码
                red_inline = ctx.vcs_sync_hub._redact(
                    "fatal: https://alice:InlineSecret88@git.corp/repo.git authentication failed"
                )
                self.assertNotIn("InlineSecret88", red_inline)
                self.assertIn("******", red_inline)

                red_enc = ctx.vcs_sync_hub._redact(
                    "encoded leak CorpA_Secret%21Token%2399 inside stderr"
                )
                self.assertNotIn("CorpA_Secret%21Token%2399", red_enc)
                self.assertIn("******", red_enc)

                draft_pwd = "UnsavedDraftP@ss#77"
                with mock.patch.object(
                    ctx.vcs_sync_hub,
                    "test_connection",
                    side_effect=RuntimeError(f"boom {draft_pwd} encoded UnsavedDraftP%40ss%2377"),
                ):
                    r_test = cli.post(
                        "/api/platform/vcs/test",
                        json={
                            "provider": "git",
                            "repo_url": "https://git.corp-a.local/team/ws1.git",
                            "auth_mode": "password",
                            "username": "alice",
                            "password": draft_pwd,
                        },
                    )
                self.assertEqual(r_test.status_code, 400)
                self.assertNotIn(draft_pwd, r_test.text)
                self.assertNotIn("UnsavedDraftP%40ss%2377", r_test.text)

                with mock.patch.object(
                    ctx.vcs_sync_hub,
                    "save_config",
                    side_effect=RuntimeError(f"save boom {draft_pwd}"),
                ):
                    r_cfg = cli.put(
                        "/api/platform/vcs/config",
                        json={
                            "enabled": True,
                            "provider": "git",
                            "repo_url": "https://git.corp-a.local/team/ws1.git",
                            "auth_mode": "password",
                            "username": "alice",
                            "password": draft_pwd,
                        },
                    )
                self.assertEqual(r_cfg.status_code, 400)
                self.assertNotIn(draft_pwd, r_cfg.text)

                # 3. Git 提交说明含 NUL 字节安全净化 + save_config(sync_immediately=True) 清除 _startup_sync_pending 避免重复同步
                if shutil.which("git"):
                    bare = _init_bare_git_repo(os.path.join(tmp, "nul_and_race.git"))
                    ctx.vcs_sync_hub._startup_sync_pending = True
                    save_res = ctx.vcs_sync_hub.save_config(
                        {
                            "enabled": True,
                            "provider": "git",
                            "repo_url": bare,
                            "auth_mode": "none",
                            "auto_pull_on_startup": True,
                        },
                        sync_immediately=True,
                    )
                    self.assertFalse(save_res["status"]["state"]["startup_sync_pending"])
                    fc = ctx.vcs_sync_hub.force_commit(message="含空字符\x00测试提交", force=True)
                    self.assertTrue(fc["pushed"])
                    self.assertNotIn("\x00", fc["receipt"]["message"])

                # 4. SvnBackend.commit_and_push 忽略目标范围之外的无关修改文件，目标未改动时严格返回 committed=False
                svn_store = os.path.join(tmp, "svn_scope_store")
                os.makedirs(svn_store, exist_ok=True)
                svn_shim = _create_svn_shim_executable(tmp, svn_store)
                svn_wt = os.path.join(tmp, "svn_scope_wc")
                svn_be = SvnBackend(
                    repo_url="https://svn.corp.local/svn/dataog/scope",
                    worktree_dir=svn_wt,
                    auth_mode="password",
                    username="alice",
                    password="SvnScopePassword!1",
                    cli_path=svn_shim,
                )
                svn_be.ensure_synced_worktree()
                ws_f = os.path.join(svn_wt, "team.dataog.db")
                with open(ws_f, "wb") as fh:
                    fh.write(b"SQLite format 3\x00" + b"\x00" * 128)
                first_c = svn_be.commit_and_push(["team.dataog.db"], "init target")
                self.assertTrue(first_c["committed"])
                # 在工作副本中篡改无关文件，目标文件保持不变
                unrelated = os.path.join(svn_wt, "README.md")
                with open(unrelated, "w", encoding="utf-8") as fh:
                    fh.write("unrelated change\n")
                svn_be._run_svn(["add", unrelated], cwd=svn_wt, network=False)
                noop_c = svn_be.commit_and_push(["team.dataog.db"], "should be noop")
                self.assertFalse(noop_c["committed"])
                self.assertEqual(noop_c["revision"], first_c["revision"])
            finally:
                ctx.close()

    def test_git_real_http_basic_auth_special_chars_pat_and_secret_redaction(self) -> None:
        """端到端真实 HTTP Basic Auth（git-http-backend）：特殊字符密码、空用户名 PAT 与失败脱敏."""
        if not shutil.which("git"):
            self.skipTest("git CLI 不可用")
        exec_path = _git_cmd(["--exec-path"], cwd=os.getcwd()).stdout.strip()
        http_backend = os.path.join(exec_path, "git-http-backend")
        if not os.path.isfile(http_backend):
            self.skipTest("git-http-backend 不可用")

        from core.platform.vcs_sync.backends import GitBackend, VcsBackendError

        def _start_git_http_server(expected_user: str, expected_pass: str, repo_dir: str):
            class _Handler(http.server.BaseHTTPRequestHandler):
                def log_message(self, _fmt, *_args):
                    pass

                def _handle(self):
                    auth = self.headers.get("Authorization", "")
                    ok = False
                    if auth.startswith("Basic "):
                        try:
                            u, p = base64.b64decode(auth[6:]).decode("utf-8").split(":", 1)
                            ok = (u == expected_user and p == expected_pass)
                        except Exception:
                            ok = False
                    if not ok:
                        self.send_response(401)
                        self.send_header("WWW-Authenticate", 'Basic realm="DataOG"')
                        self.end_headers()
                        return
                    path_part, _, qs = self.path.partition("?")
                    env = dict(os.environ)
                    env.update(
                        {
                            "GIT_PROJECT_ROOT": os.path.dirname(repo_dir),
                            "GIT_HTTP_EXPORT_ALL": "1",
                            "PATH_INFO": path_part,
                            "QUERY_STRING": qs,
                            "REQUEST_METHOD": self.command,
                            "CONTENT_TYPE": self.headers.get("Content-Type", ""),
                            "REMOTE_USER": expected_user or "oauth2",
                        }
                    )
                    clen = int(self.headers.get("Content-Length") or "0")
                    body = self.rfile.read(clen) if clen > 0 else b""
                    if clen > 0:
                        env["CONTENT_LENGTH"] = str(clen)
                    proc = subprocess.run([http_backend], input=body, env=env, capture_output=True, timeout=30)
                    head, _, payload = proc.stdout.partition(b"\r\n\r\n")
                    if not payload and b"\n\n" in proc.stdout:
                        head, _, payload = proc.stdout.partition(b"\n\n")
                    status = 200
                    hdrs = []
                    for line in head.decode("utf-8", errors="replace").splitlines():
                        if line.lower().startswith("status:"):
                            status = int(line.split(":", 1)[1].strip().split()[0])
                        elif ":" in line:
                            k, v = line.split(":", 1)
                            hdrs.append((k.strip(), v.strip()))
                    self.send_response(status)
                    for k, v in hdrs:
                        self.send_header(k, v)
                    self.send_header("Content-Length", str(len(payload)))
                    self.end_headers()
                    self.wfile.write(payload)

                do_GET = _handle
                do_POST = _handle

            srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
            port = srv.server_address[1]
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            return srv, f"http://127.0.0.1:{port}/{os.path.basename(repo_dir)}"

        with tempfile.TemporaryDirectory() as tmp:
            bare = _init_bare_git_repo(os.path.join(tmp, "http_team.git"))
            _git_cmd(["config", "http.receivepack", "true"], cwd=bare)

            # 1. 含特殊 Shell/printf 元字符的复杂密码全链路认证 + 推送
            special_pwd = "P@ss%s$HOME'\"`&;!#\\word"
            srv, url = _start_git_http_server("alice", special_pwd, bare)
            try:
                ctx = PlatformContext(private_root=os.path.join(tmp, "v_http"))
                try:
                    ctx.standard_catalog.upsert_item({"std_code": "STD_HTTP", "cn_name": "HTTP标准", "en_abbr": "http_c"})
                    res = ctx.vcs_sync_hub.save_config(
                        {
                            "enabled": True,
                            "provider": "git",
                            "repo_url": url,
                            "auth_mode": "password",
                            "username": "alice",
                            "password": special_pwd,
                        },
                        sync_immediately=True,
                    )
                    self.assertEqual(res["sync_result"]["action"], "initialized")
                    self.assertTrue(res["sync_result"]["pushed"])

                    # 错误密码时必须脱敏，不得泄露明文
                    gb_bad = GitBackend(
                        repo_url=url,
                        worktree_dir=os.path.join(tmp, "wt_bad"),
                        auth_mode="password",
                        username="alice",
                        password="SuperSecretWrongPassword!77",
                    )
                    with self.assertRaises(VcsBackendError) as err_ctx:
                        gb_bad.test_connection()
                    self.assertNotIn("SuperSecretWrongPassword!77", str(err_ctx.exception))
                finally:
                    ctx.close()
            finally:
                srv.shutdown()
                srv.server_close()

            # 2. 空用户名 + PAT Token（自动补全 oauth2）
            srv2, url2 = _start_git_http_server("oauth2", "ghp_MyPatOnlyToken999", bare)
            try:
                gb_pat = GitBackend(
                    repo_url=url2,
                    worktree_dir=os.path.join(tmp, "wt_pat"),
                    auth_mode="password",
                    username="",
                    password="ghp_MyPatOnlyToken999",
                )
                t_res = gb_pat.test_connection()
                self.assertTrue(t_res["ok"])
                self.assertTrue(t_res["reachable"])
            finally:
                srv2.shutdown()
                srv2.server_close()

    def test_regressions_ssh_tilde_config_state_clock_skew_corrupt_db_and_rollback_retry(self) -> None:
        """深度回归验证：SSH ~ 路径展开、保存同分支不重复建区、时钟偏移发现、跳过损坏库、远端删库自愈、回退冲突重试及不劫持非绑定工作区."""
        if not shutil.which("git"):
            self.skipTest("git CLI 不可用")

        from core.platform.vcs_sync.backends import GitBackend, VcsPushConflictError

        with tempfile.TemporaryDirectory() as tmp:
            # 1. SSH 私钥支持 ~ 波浪号展开，并屏蔽继承的 GIT_ASKPASS
            fake_home = os.path.join(tmp, "fake_home")
            os.makedirs(os.path.join(fake_home, ".ssh"), exist_ok=True)
            key_path = os.path.join(fake_home, ".ssh", "id_ed25519_test")
            with open(key_path, "w", encoding="utf-8") as fh:
                fh.write("dummy-key")
            old_home = os.environ.get("HOME")
            old_askpass = os.environ.get("GIT_ASKPASS")
            os.environ["HOME"] = fake_home
            os.environ["GIT_ASKPASS"] = "/usr/bin/false"
            try:
                gb_ssh = GitBackend(
                    repo_url="git@example.com:team/dw.git",
                    worktree_dir=os.path.join(tmp, "wt_ssh"),
                    auth_mode="ssh",
                    ssh_key_path="~/.ssh/id_ed25519_test",
                )
                _cmd, env = gb_ssh._build_env_and_prefix()
                self.assertIn(key_path, env.get("GIT_SSH_COMMAND", ""))
                self.assertNotIn("GIT_ASKPASS", env)
            finally:
                if old_home is None:
                    os.environ.pop("HOME", None)
                else:
                    os.environ["HOME"] = old_home
                if old_askpass is None:
                    os.environ.pop("GIT_ASKPASS", None)
                else:
                    os.environ["GIT_ASKPASS"] = old_askpass

            # 2. save_config 从 branch="" 变为 branch="main"（或固定当前已追踪文件）绝不清空同步状态或重复导入工作区
            bare_cfg = _init_bare_git_repo(os.path.join(tmp, "cfg_keep.git"))
            ctx_cfg = PlatformContext(private_root=os.path.join(tmp, "v_cfg"))
            try:
                ctx_cfg.standard_catalog.upsert_item({"std_code": "S_INIT", "cn_name": "初始", "en_abbr": "si"})
                r0 = ctx_cfg.vcs_sync_hub.save_config(
                    {"enabled": True, "provider": "git", "repo_url": bare_cfg, "branch": ""},
                    sync_immediately=True,
                )
                tracked0 = r0["status"]["state"]["tracked_rel_path"]
                ctx_cfg.standard_catalog.upsert_item({"std_code": "S_LOCAL_EDIT", "cn_name": "未提交编辑", "en_abbr": "sle"})
                ws_count_before = len(ctx_cfg.workspace_hub.list_workspaces())

                r1 = ctx_cfg.vcs_sync_hub.save_config(
                    {
                        "enabled": True,
                        "provider": "git",
                        "repo_url": bare_cfg,
                        "branch": "main",
                        "remote_path": tracked0,
                        "auto_commit_interval_minutes": 30,
                    },
                    sync_immediately=True,
                )
                self.assertEqual(len(ctx_cfg.workspace_hub.list_workspaces()), ws_count_before)
                self.assertIsNotNone(ctx_cfg.standard_catalog.get_item("S_LOCAL_EDIT"))
                self.assertEqual(r1["sync_result"]["action"], "auto_committed")
                self.assertTrue(r1["sync_result"]["pushed"])

                # 3. 远端被外部误删工作区文件后，sync_now 自动检测缺失并重新提交保护本地工作区
                wc_ext = os.path.join(tmp, "wc_ext_del")
                _git_cmd(["clone", bare_cfg, wc_ext], cwd=tmp)
                _git_cmd(["rm", tracked0], cwd=wc_ext)
                _git_cmd(["-c", "user.name=Ext", "-c", "user.email=ext@local", "commit", "-m", "del"], cwd=wc_ext)
                _git_cmd(["push", "origin", "main"], cwd=wc_ext)
                rec_res = ctx_cfg.vcs_sync_hub.sync_now(trigger="manual")
                self.assertEqual(rec_res["action"], "restored_remote")
                self.assertTrue(rec_res["pushed"])

                # 4. 后台 auto 同步拉取更新时，若用户切到了其他个人工作区，绝不强行切走用户的活动工作区
                personal_ws = ctx_cfg.workspace_hub.create_workspace(
                    name="个人草稿工作区", switch_immediately=True
                )
                personal_id = personal_ws["workspace_id"]
                ctx_cfg.standard_catalog.upsert_item({"std_code": "S_PERSONAL", "cn_name": "个人", "en_abbr": "sp"})
                # 另一个客户端推送远端更新
                ctx_peer = PlatformContext(private_root=os.path.join(tmp, "v_peer"))
                try:
                    ctx_peer.vcs_sync_hub.save_config(
                        {"enabled": True, "provider": "git", "repo_url": bare_cfg},
                        sync_immediately=True,
                    )
                    ctx_peer.standard_catalog.upsert_item({"std_code": "S_PEER", "cn_name": "同事更新", "en_abbr": "s_peer"})
                    ctx_peer.vcs_sync_hub.force_commit(message="peer update", force=True)
                finally:
                    ctx_peer.close()
                bg_pull = ctx_cfg.vcs_sync_hub.sync_now(trigger="auto")
                self.assertEqual(bg_pull["action"], "pulled")
                self.assertFalse(bg_pull["workspace_changed"])
                self.assertEqual(
                    ctx_cfg.workspace_hub.get_active_workspace_summary()["workspace_id"],
                    personal_id,
                )
            finally:
                ctx_cfg.close()

            # 5. 客户端时钟偏移 + 较新文件损坏：拓扑提交序优先于墙钟，且自动跳过损坏 .dataog.db 加载最新有效工作区
            bare_skew = _init_bare_git_repo(os.path.join(tmp, "skew_corrupt.git"))
            seed_ctx = PlatformContext(private_root=os.path.join(tmp, "seed_skew"))
            try:
                seed_ctx.standard_catalog.upsert_item({"std_code": "S_OLD", "cn_name": "旧", "en_abbr": "so"})
                old_b, _ = seed_ctx.workspace_hub.export_workspace_bytes()
                seed_ctx.standard_catalog.upsert_item({"std_code": "S_NEW", "cn_name": "新", "en_abbr": "sn"})
                new_b, _ = seed_ctx.workspace_hub.export_workspace_bytes()
            finally:
                seed_ctx.close()

            wc_skew = os.path.join(tmp, "wc_skew")
            _git_cmd(["clone", bare_skew, wc_skew], cwd=tmp)
            _git_cmd(["checkout", "-B", "main"], cwd=wc_skew)
            with open(os.path.join(wc_skew, "old.dataog.db"), "wb") as fh:
                fh.write(old_b)
            _git_cmd(["add", "old.dataog.db"], cwd=wc_skew)
            env_fast = dict(os.environ, GIT_COMMITTER_DATE="2026-12-04T12:30:00Z", GIT_AUTHOR_DATE="2026-12-04T12:30:00Z")
            subprocess.run(
                ["git", "-c", "user.name=A", "-c", "user.email=a@local", "commit", "-m", "old fast clock"],
                cwd=wc_skew, env=env_fast, check=True, capture_output=True,
            )
            with open(os.path.join(wc_skew, "new.dataog.db"), "wb") as fh:
                fh.write(new_b)
            _git_cmd(["add", "new.dataog.db"], cwd=wc_skew)
            env_real = dict(os.environ, GIT_COMMITTER_DATE="2026-12-04T12:01:00Z", GIT_AUTHOR_DATE="2026-12-04T12:01:00Z")
            subprocess.run(
                ["git", "-c", "user.name=B", "-c", "user.email=b@local", "commit", "-m", "new accurate clock"],
                cwd=wc_skew, env=env_real, check=True, capture_output=True,
            )
            with open(os.path.join(wc_skew, "corrupt.dataog.db"), "wb") as fh:
                fh.write(b"SQLite format 3\x00" + b"\xff" * 4096)
            _git_cmd(["add", "corrupt.dataog.db"], cwd=wc_skew)
            _git_cmd(["-c", "user.name=C", "-c", "user.email=c@local", "commit", "-m", "corrupt"], cwd=wc_skew)
            _git_cmd(["push", "-u", "origin", "main"], cwd=wc_skew)

            ctx_skew = PlatformContext(private_root=os.path.join(tmp, "v_skew"))
            try:
                res_skew = ctx_skew.vcs_sync_hub.save_config(
                    {"enabled": True, "provider": "git", "repo_url": bare_skew},
                    sync_immediately=True,
                )
                self.assertEqual(res_skew["status"]["state"]["tracked_rel_path"], "new.dataog.db")
                self.assertIsNotNone(ctx_skew.standard_catalog.get_item("S_NEW"))

                # 6. rollback_to_revision(push_as_new_commit=True) 遇并发推送冲突时自动重试成功（先从旧单文件升级至分支分片基准）
                c_v1 = ctx_skew.vcs_sync_hub.force_commit(message="v1 sharded baseline", force=True)
                self.assertEqual(c_v1["tracked_rel_path"], "main/main.dataog.json")
                ctx_skew.standard_catalog.upsert_item({"std_code": "S_V2", "cn_name": "二版", "en_abbr": "sv2"})
                c_v2 = ctx_skew.vcs_sync_hub.force_commit(message="v2", force=True)
                hist_skew = ctx_skew.vcs_sync_hub.list_history(limit=10)
                target_rev = hist_skew["revisions"][-1]["revision"]
                self.assertEqual(target_rev, c_v1["revision"])
                self.assertNotEqual(target_rev, c_v2["revision"])

                orig_build = ctx_skew.vcs_sync_hub._build_backend
                fail_once = {"done": False}

                def _patched_build(cfg):
                    be = orig_build(cfg)
                    orig_push = be.commit_and_push

                    def _flaky_push(*args, **kwargs):
                        if not fail_once["done"]:
                            fail_once["done"] = True
                            raise VcsPushConflictError("simulated concurrent remote push")
                        return orig_push(*args, **kwargs)

                    be.commit_and_push = _flaky_push  # type: ignore[method-assign]
                    return be

                ctx_skew.vcs_sync_hub._build_backend = _patched_build  # type: ignore[method-assign]
                try:
                    rb_retry = ctx_skew.vcs_sync_hub.rollback_to_revision(target_rev, push_as_new_commit=True)
                    self.assertTrue(rb_retry["pushed"])
                    self.assertTrue(fail_once["done"])
                    self.assertIsNone(ctx_skew.standard_catalog.get_item("S_V2"))
                finally:
                    ctx_skew.vcs_sync_hub._build_backend = orig_build  # type: ignore[method-assign]
            finally:
                ctx_skew.close()

    def test_frontend_vcs_sync_view_dom_and_zero_xss_via_node(self) -> None:
        """通过 Node.js 真实执行 ES Modules 验证 SettingsView(vcs_sync) 与 VcsSyncView 完整交互与零 XSS."""
        if getattr(sys, "frozen", False) or not shutil.which("node"):
            self.skipTest("Node.js 不可用或处于冻结态")

        project_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        view_path = os.path.join(project_root, "static", "js", "views", "vcs_sync_view.js")
        with open(view_path, "r", encoding="utf-8") as fh:
            view_src = fh.read()
        for forbidden in ("innerHTML", "outerHTML", "insertAdjacentHTML", "window.alert", "window.confirm", "window.prompt"):
            self.assertNotIn(forbidden, view_src, f"vcs_sync_view.js 严禁出现 {forbidden}")

        css_path = os.path.join(project_root, "static", "css", "workbench.css")
        with open(css_path, "r", encoding="utf-8") as fh:
            css_src = fh.read()
        self.assertIn(".vcs-advanced-toggle-btn", css_src)
        self.assertIn(".vcs-disclosure-chev", css_src)
        self.assertIn("-moz-appearance: none;", css_src)
        self.assertIn("select.mac-input::picker-icon", css_src)

        node_script = r"""
import path from "node:path";
import { pathToFileURL } from "node:url";

class MockNode {
  constructor(tag) {
    this.tagName = String(tag || "div").toUpperCase();
    this.children = [];
    this.attributes = new Map();
    this.listeners = new Map();
    this.dataset = {};
    this.style = {};
    this.className = "";
    this.id = "";
    this.value = "";
    this.checked = false;
    this.disabled = false;
    this.open = false;
    this._text = "";
  }
  get textContent() {
    if (this.children.length === 0) return this._text;
    return this._text + this.children.map((c) => c.textContent || "").join("");
  }
  set textContent(v) { this._text = String(v ?? ""); this.children = []; }
  appendChild(c) { this.children.push(c); return c; }
  replaceChildren(...ns) { this.children = []; this._text = ""; for (const n of ns) if (n) this.children.push(n); }
  contains(target) {
    if (this === target) return true;
    return this.children.some((c) => typeof c.contains === "function" && c.contains(target));
  }
  setAttribute(k, v) { this.attributes.set(k, String(v)); if (k === "id") this.id = String(v); }
  getAttribute(k) { return this.attributes.get(k) ?? null; }
  addEventListener(ev, fn) { if (!this.listeners.has(ev)) this.listeners.set(ev, []); this.listeners.get(ev).push(fn); }
  removeEventListener() {}
  dispatch(ev, extra = {}) {
    for (const fn of (this.listeners.get(ev) || [])) fn({ target: this, currentTarget: this, preventDefault() {}, ...extra });
  }
  showModal() { this.open = true; }
  close(v = "") { this.open = false; this.returnValue = v; this.dispatch("close"); }
  focus() {}
  click() { if (!this.disabled) this.dispatch("click"); }
}

const byId = new Map();
for (const id of ["global-modal", "global-modal-title", "global-modal-body", "global-modal-footer", "global-modal-close", "toast-root"]) {
  const n = new MockNode(id === "global-modal" ? "dialog" : "div");
  n.id = id;
  byId.set(id, n);
}

globalThis.Node = MockNode;
globalThis.HTMLDialogElement = class HTMLDialogElement {};
const winListeners = new Map();
globalThis.window = {
  dispatchEvent() {},
  addEventListener(ev, fn) { if (!winListeners.has(ev)) winListeners.set(ev, []); winListeners.get(ev).push(fn); },
  removeEventListener(ev, fn) { const arr = winListeners.get(ev); if (arr) winListeners.set(ev, arr.filter((x) => x !== fn)); },
  dispatch(ev) { for (const fn of (winListeners.get(ev) || [])) fn({}); },
};
globalThis.CustomEvent = class CustomEvent { constructor(t, d) { this.type = t; this.detail = d?.detail; } };
globalThis.document = {
  body: new MockNode("body"),
  createElement: (t) => new MockNode(t),
  createElementNS: (_ns, t) => new MockNode(t),
  createTextNode: (t) => Object.assign(new MockNode("#text"), { _text: String(t) }),
  getElementById: (id) => byId.get(id) || null,
};

const calls = [];
const statusQueue = [];
let failNextStatus = false;
let failNextConfig = false;
const mockStatus = {
  ok: true,
  config: {
    enabled: true, provider: "git", repo_url: "https://git.corp.local/team/dw.git",
    branch: "main", remote_path: "", auth_mode: "none", username: "", has_password: false,
    password_masked: "", ssh_key_path: "", author_name: "", author_email: "",
    auto_sync_enabled: true, auto_commit_interval_minutes: 15, auto_pull_on_startup: true,
    include_metadata_cache: true, conflict_strategy: "merge_newer", ssl_verify: true, cli_path: "",
  },
  state: {
    status: "dirty", busy: false, startup_sync_pending: false, bound_workspace_id: "ws-default", bound_workspace_name: "默认工作区",
    active_workspace_id: "ws-default", active_matches_bound: true, tracked_rel_path: "workspace.dataog.db",
    effective_branch: "main", current_revision: "abcdef123456", current_short_revision: "abcdef1",
    remote_revision: "abcdef123456", remote_short_revision: "abcdef1", has_local_changes: true,
    last_sync_at: "2026-12-04 10:00:00", last_commit_at: "2026-12-04 09:45:00", last_pull_at: "",
    last_message: "已从 GIT 拉取最新工作区（team/prod_standards.dataog.db · abcdef1）", last_error: "",
    next_auto_sync_at: "2026-12-04 10:15:00", next_auto_sync_in_sec: 840,
    discovered_workspaces: [],
  },
  tools: { git: { available: true, version: "git 2.50" }, svn: { available: false, version: "" } },
  recent_events: [{ ts: "2026-12-04 10:00:00", action: "auto_committed", status: "ok", short_revision: "abcdef1", message: "自动保存完成" }],
};

globalThis.fetch = async (url, opts = {}) => {
  calls.push({ url, method: opts.method || "GET", body: opts.body });
  if (url.startsWith("/api/platform/vcs/status")) {
    if (failNextStatus) {
      failNextStatus = false;
      throw new Error("simulated transient status error");
    }
    const nextPayload = statusQueue.length > 0 ? statusQueue.shift() : mockStatus;
    return { ok: true, status: 200, headers: { get: () => "application/json" }, json: async () => nextPayload };
  }
  if (url === "/api/platform/vcs/config") {
    if (failNextConfig) {
      failNextConfig = false;
      return { ok: false, status: 400, headers: { get: () => "application/json" }, json: async () => ({ detail: "simulated save error" }) };
    }
    return { ok: true, status: 200, headers: { get: () => "application/json" }, json: async () => ({ ...mockStatus, message: "已保存配置" }) };
  }
  if (url === "/api/platform/vcs/test") {
    return { ok: true, status: 200, headers: { get: () => "application/json" }, json: async () => ({ ok: true, reachable: true, provider: "svn", message: "SVN 仓库连通正常" }) };
  }
  if (url === "/api/platform/vcs/commit") {
    const parsed = JSON.parse(opts.body || "{}");
    if (!parsed.force) throw new Error("Expected force=true on manual commit");
    return { ok: true, status: 200, headers: { get: () => "application/json" }, json: async () => ({ ...mockStatus, state: { ...mockStatus.state, status: "synced", has_local_changes: false, current_short_revision: "fedcba9" }, message: "已强制提交" }) };
  }
  if (url.startsWith("/api/platform/vcs/history")) {
    return {
      ok: true, status: 200, headers: { get: () => "application/json" },
      json: async () => ({
        ok: true, provider: "git", tracked_rel_path: "workspace.dataog.db", current_revision: "fedcba9",
        revisions: [
          { revision: "fedcba900000", short_revision: "fedcba9", author: "Alice", committed_at: "2026-12-04 10:05:00", message: "最新提交", is_current: true },
          { revision: "111222300000", short_revision: "1112223", author: "Bob", committed_at: "2026-12-04 09:30:00", message: "稳定快照", is_current: false },
        ],
      }),
    };
  }
  if (url === "/api/platform/vcs/rollback") {
    const parsed = JSON.parse(opts.body || "{}");
    if (parsed.revision !== "111222300000" || parsed.push_as_new_commit !== true) {
      throw new Error("Unexpected rollback payload: " + opts.body);
    }
    return {
      ok: true, status: 200, headers: { get: () => "application/json" },
      json: async () => ({
        ...mockStatus,
        bootstrap: { brand_name: "Data.O.G", connections: [], catalog_trees: {}, drivers: [], driver_templates: [], llm_providers: [], llm_models: [], logs: [], workspaces: [{ workspace_id: "ws-default", name: "默认工作区", is_active: true }], active_workspace: { workspace_id: "ws-default", name: "默认工作区", is_active: true } },
        message: "已回退至 1112223",
      }),
    };
  }
  if (url === "/api/platform/vcs/disconnect") {
    return {
      ok: true, status: 200, headers: { get: () => "application/json" },
      json: async () => ({
        ...mockStatus,
        config: { ...mockStatus.config, enabled: false },
        state: { ...mockStatus.state, status: "disabled", next_auto_sync_in_sec: null },
        message: "已停用版本同步",
      }),
    };
  }
  return { ok: true, status: 200, headers: { get: () => "application/json" }, json: async () => ({ ok: true }) };
};

const root = process.argv[1];
const imp = (rel) => import(pathToFileURL(path.join(root, rel)).href);
const { SettingsView } = await imp("static/js/views/settings_view.js");
const { store } = await imp("static/js/core/state.js");

function findNodes(node, pred, acc = []) {
  if (!node) return acc;
  if (pred(node)) acc.push(node);
  for (const c of node.children || []) findNodes(c, pred, acc);
  return acc;
}

const sv = new SettingsView();
const host = new MockNode("div");
sv.mount(host, { section: "vcs_sync" });
await new Promise((r) => setTimeout(r, 30));

if (!calls.some((c) => c.url.startsWith("/api/platform/vcs/status"))) {
  throw new Error("Mounting SettingsView(vcs_sync) should fetch /api/platform/vcs/status");
}
if (!sv.vcsSyncPane.root.textContent.includes("每 15 分") || !sv.vcsSyncPane.root.textContent.includes("立即强制提交")) {
  throw new Error("Expected 15-min interval and force commit button in VcsSyncView");
}

// 1. 切换至 SVN 并测试连接
const svnBtn = findNodes(sv.vcsSyncPane.root, (n) => n.tagName === "BUTTON" && n.textContent === "SVN")[0];
svnBtn.click();
if (sv.vcsSyncPane.root.textContent.includes("SSH 密钥")) {
  throw new Error("SVN mode should not show SSH key auth option");
}
const testBtn = findNodes(sv.vcsSyncPane.root, (n) => n.tagName === "BUTTON" && n.textContent === "测试连接")[0];
testBtn.click();
await new Promise((r) => setTimeout(r, 20));
if (!calls.some((c) => c.url === "/api/platform/vcs/test")) {
  throw new Error("Expected /api/platform/vcs/test call");
}
if (!sv.vcsSyncPane.lastTestResult?.ok || !findNodes(sv.vcsSyncPane.root, (n) => String(n.className).includes("vcs-inline-feedback")).length) {
  throw new Error("Expected connection test feedback pill after 测试连接");
}

// 1b. 验证高级选项折叠按钮具备 disclosure 箭头与 aria-expanded，且展开后并发冲突策略下拉框采用统一 mac-input 样式
const advBtnCollapsed = findNodes(sv.vcsSyncPane.root, (n) => n.tagName === "BUTTON" && String(n.className).includes("vcs-advanced-toggle-btn"))[0];
if (!advBtnCollapsed || advBtnCollapsed.getAttribute("aria-expanded") !== "false" || !findNodes(advBtnCollapsed, (n) => String(n.className).includes("vcs-disclosure-chev")).length) {
  throw new Error("Expected collapsed 高级选项 button with .vcs-disclosure-chev and aria-expanded=false");
}
advBtnCollapsed.click();
const advBtnOpen = findNodes(sv.vcsSyncPane.root, (n) => n.tagName === "BUTTON" && String(n.className).includes("vcs-advanced-toggle-btn"))[0];
if (!advBtnOpen || advBtnOpen.getAttribute("aria-expanded") !== "true" || !String(advBtnOpen.className).includes("is-open") || !advBtnOpen.textContent.includes("收起高级选项")) {
  throw new Error("Expected expanded 收起高级选项 button with is-open and aria-expanded=true");
}
const conflictSelect = findNodes(sv.vcsSyncPane.root, (n) => n.tagName === "SELECT" && n.getAttribute("aria-label") === "并发冲突策略")[0];
if (!conflictSelect || conflictSelect.className !== "mac-input") {
  throw new Error("Expected 并发冲突策略 <select> to use standard mac-input class, got " + conflictSelect?.className);
}
advBtnOpen.click();

// 1c. 验证编辑连接参数或保存并同步（无论成功或失败）均立即清空过期的连接测试反馈 (lastTestResult === null)
const repoInp = findNodes(sv.vcsSyncPane.root, (n) => n.tagName === "INPUT")[0];
repoInp.value = "https://git.corp.local/team/dw2.git";
repoInp.dispatch("input");
if (sv.vcsSyncPane.lastTestResult !== null) {
  throw new Error("Expected editing repo_url to clear stale lastTestResult immediately");
}
// 再次测试连接后模拟保存失败：同样必须清除旧的绿色连通反馈，避免与失败提示矛盾
const testBtnFailSave = findNodes(sv.vcsSyncPane.root, (n) => n.tagName === "BUTTON" && n.textContent === "测试连接")[0];
testBtnFailSave.click();
await new Promise((r) => setTimeout(r, 20));
if (!sv.vcsSyncPane.lastTestResult?.ok) {
  throw new Error("Expected connection test before failed save to populate lastTestResult");
}
failNextConfig = true;
const saveSyncFailBtn = findNodes(sv.vcsSyncPane.root, (n) => n.tagName === "BUTTON" && n.textContent === "保存并同步")[0];
saveSyncFailBtn.click();
await new Promise((r) => setTimeout(r, 25));
if (sv.vcsSyncPane.lastTestResult !== null || findNodes(sv.vcsSyncPane.root, (n) => String(n.className).includes("vcs-inline-feedback")).length !== 0) {
  throw new Error("Expected failed handleSaveAndSync to clear stale lastTestResult feedback");
}
// 再次测试连接后保存成功也清除 lastTestResult
const testBtnOkSave = findNodes(sv.vcsSyncPane.root, (n) => n.tagName === "BUTTON" && n.textContent === "测试连接")[0];
testBtnOkSave.click();
await new Promise((r) => setTimeout(r, 20));
const saveSyncBtn = findNodes(sv.vcsSyncPane.root, (n) => n.tagName === "BUTTON" && n.textContent === "保存并同步")[0];
saveSyncBtn.click();
await new Promise((r) => setTimeout(r, 20));
if (sv.vcsSyncPane.lastTestResult !== null || findNodes(sv.vcsSyncPane.root, (n) => String(n.className).includes("vcs-inline-feedback")).length !== 0) {
  throw new Error("Expected handleSaveAndSync success to clear stale lastTestResult feedback");
}
// 验证切换 Git -> SVN 不沿用 Git 的 has_password 占位提示，切回 Git 时恢复
sv.vcsSyncPane.statusData.config.has_password = true;
sv.vcsSyncPane.statusData.config.password_masked = "******";
sv.vcsSyncPane.draft.has_password = true;
sv.vcsSyncPane.draft.password_masked = "******";
const svnSwitchBtn = findNodes(sv.vcsSyncPane.root, (n) => n.tagName === "BUTTON" && n.textContent === "SVN")[0];
svnSwitchBtn.click();
if (sv.vcsSyncPane.draft.has_password !== false) {
  throw new Error("Switching provider Git -> SVN should clear draft.has_password");
}
const gitSwitchBtn = findNodes(sv.vcsSyncPane.root, (n) => n.tagName === "BUTTON" && n.textContent === "Git")[0];
gitSwitchBtn.click();
if (sv.vcsSyncPane.draft.has_password !== true) {
  throw new Error("Switching back to saved Git provider should restore draft.has_password");
}
sv.vcsSyncPane.statusData.config.has_password = false;
sv.vcsSyncPane.statusData.config.password_masked = "";
sv.vcsSyncPane.draft.has_password = false;
sv.vcsSyncPane.draft.password_masked = "";

// 1d. 验证再次测试连接后执行「停用」确认也清空过期连接测试反馈，随后恢复 mockStatus 继续后续场景
const testBtn2 = findNodes(sv.vcsSyncPane.root, (n) => n.tagName === "BUTTON" && n.textContent === "测试连接")[0];
testBtn2.click();
await new Promise((r) => setTimeout(r, 20));
if (!sv.vcsSyncPane.lastTestResult?.ok) {
  throw new Error("Expected second connection test to populate lastTestResult");
}
const discBtn = findNodes(sv.vcsSyncPane.root, (n) => n.tagName === "BUTTON" && n.textContent === "停用")[0];
discBtn.click();
const discConfirm = findNodes(byId.get("global-modal-footer"), (n) => n.tagName === "BUTTON" && n.textContent === "停用")[0];
discConfirm.click();
await new Promise((r) => setTimeout(r, 20));
if (!calls.some((c) => c.url === "/api/platform/vcs/disconnect")) {
  throw new Error("Expected /api/platform/vcs/disconnect call");
}
if (sv.vcsSyncPane.lastTestResult !== null || findNodes(sv.vcsSyncPane.root, (n) => String(n.className).includes("vcs-inline-feedback")).length !== 0) {
  throw new Error("Expected handleDisconnect success to clear stale lastTestResult feedback");
}
await sv.vcsSyncPane.refreshFromServer({ forceDraft: true });

// 2. 点击「立即强制提交」打开弹窗并确认提交
const forceBtn = findNodes(sv.vcsSyncPane.root, (n) => n.tagName === "BUTTON" && n.textContent.includes("立即强制提交"))[0];
forceBtn.click();
const modalFooter = byId.get("global-modal-footer");
const commitConfirm = findNodes(modalFooter, (n) => n.tagName === "BUTTON" && n.textContent === "强制提交")[0];
commitConfirm.click();
await new Promise((r) => setTimeout(r, 20));
if (!calls.some((c) => c.url === "/api/platform/vcs/commit")) {
  throw new Error("Expected /api/platform/vcs/commit call");
}

// 3. 切换至「版本历史」并验证本地有未提交更改时当前版本可「恢复此版本」，再执行历史版本回退
const histTab = findNodes(sv.vcsSyncPane.root, (n) => n.tagName === "BUTTON" && n.textContent === "版本历史")[0];
histTab.click();
await new Promise((r) => setTimeout(r, 20));
if (!sv.vcsSyncPane.root.textContent.includes("1112223") || !sv.vcsSyncPane.root.textContent.includes("稳定快照")) {
  throw new Error("Expected revision 1112223 in history view");
}
// 模拟本地有未提交更改时当前已同步版本允许「恢复此版本」
sv.vcsSyncPane.statusData.state.has_local_changes = true;
sv.vcsSyncPane.render();
const restoreCurBtn = findNodes(sv.vcsSyncPane.root, (n) => n.tagName === "BUTTON" && n.textContent === "恢复此版本")[0];
if (!restoreCurBtn || restoreCurBtn.disabled) {
  throw new Error("Expected enabled '恢复此版本' button when current revision has local uncommitted changes");
}
const rbBtn = findNodes(sv.vcsSyncPane.root, (n) => n.tagName === "BUTTON" && n.textContent === "回退至此版本")[0];
rbBtn.click();
const rbConfirm = findNodes(byId.get("global-modal-footer"), (n) => n.tagName === "BUTTON" && n.textContent === "确认回退")[0];
rbConfirm.click();
await new Promise((r) => setTimeout(r, 20));
if (!calls.some((c) => c.url === "/api/platform/vcs/rollback")) {
  throw new Error("Expected /api/platform/vcs/rollback call");
}

// 4. 验证在输入框聚焦键入期间后台 vcs_sync 状态刷新绝不销毁 DOM 焦点，且本地回退提示条正确渲染
sv.vcsSyncPane.activeTab = "overview";
sv.vcsSyncPane.statusData.state.local_rollback_revision = "111222300000";
sv.vcsSyncPane.statusData.state.local_rollback_short_revision = "1112223";
sv.vcsSyncPane.render();
if (!sv.vcsSyncPane.root.textContent.includes("本地已回退至 1112223")) {
  throw new Error("Expected local rollback pause notice pill in overview");
}
const repoInput = findNodes(sv.vcsSyncPane.root, (n) => n.tagName === "INPUT")[0];
globalThis.document.activeElement = repoInput;
store.updateVcsSync({ ...store.state.vcsSync, local_rollback_revision: "111222300000", status: "dirty", has_local_changes: true });
const repoInputAfter = findNodes(sv.vcsSyncPane.root, (n) => n.tagName === "INPUT")[0];
if (repoInputAfter !== repoInput) {
  throw new Error("SettingsView destroyed active INPUT node during background vcs_sync update!");
}
globalThis.document.activeElement = null;

// 5. 验证 KPI #1 使用完整文本 + title 提示（依赖 CSS 省略而非 slice(0, 26)）
sv.vcsSyncPane.statusData.state.local_rollback_revision = "";
sv.vcsSyncPane.statusData.state.local_rollback_short_revision = "";
const longMsg = "已从 GIT 拉取最新工作区（team/prod_standards.dataog.db · abcdef1）";
sv.vcsSyncPane.statusData.state.last_message = longMsg;
sv.vcsSyncPane.render();
const kpiSubNodes = findNodes(sv.vcsSyncPane.root, (n) => n.className === "vcs-kpi-sub");
const kpi1Sub = kpiSubNodes[0];
if (!kpi1Sub || kpi1Sub.textContent !== longMsg || kpi1Sub.getAttribute("title") !== longMsg) {
  throw new Error(`KPI #1 should keep full text and title tooltip, got text=${kpi1Sub?.textContent} title=${kpi1Sub?.getAttribute("title")}`);
}

// 6. 验证自定义分钟输入框 .vcs-interval-input 实时原地同步 5/15/30/60 分胶囊 .is-active 状态且不重建输入框
const intervalInput = findNodes(sv.vcsSyncPane.root, (n) => String(n.className).includes("vcs-interval-input"))[0];
const pillBtns = () => findNodes(sv.vcsSyncPane.root, (n) => n.tagName === "BUTTON" && String(n.className).includes("filter-pill"));
const activePillTexts = () => pillBtns().filter((b) => String(b.className).includes("is-active")).map((b) => b.textContent);
if (JSON.stringify(activePillTexts()) !== JSON.stringify(["15 分"])) {
  throw new Error("Expected initial active interval pill to be 15 分, got " + JSON.stringify(activePillTexts()));
}
intervalInput.value = "22";
intervalInput.dispatch("input");
if (activePillTexts().length !== 0) {
  throw new Error("Custom interval 22 should clear active preset pills, got " + JSON.stringify(activePillTexts()));
}
intervalInput.value = "30";
intervalInput.dispatch("input");
if (JSON.stringify(activePillTexts()) !== JSON.stringify(["30 分"])) {
  throw new Error("Typing preset value 30 should highlight 30 分 pill in place, got " + JSON.stringify(activePillTexts()));
}
const intervalInputSame = findNodes(sv.vcsSyncPane.root, (n) => String(n.className).includes("vcs-interval-input"))[0];
if (intervalInputSame !== intervalInput) {
  throw new Error("Typing into .vcs-interval-input should update pills in place without re-rendering input");
}
intervalInput.value = "";
intervalInput.dispatch("input");
if (activePillTexts().length !== 0) {
  throw new Error("Clearing interval input should clear preset pill highlight");
}

// 7. 验证倒计时归零触发静默刷新时：编辑中绝不破坏输入框焦点，且后端 busy / next_auto_sync_in_sec===0 时继续后续轮询直至同步完成
const origSetTimeout = globalThis.setTimeout;
const origClearTimeout = globalThis.clearTimeout;
const capturedDelays = [];
globalThis.setTimeout = (fn, ms, ...args) => {
  capturedDelays.push(ms);
  return origSetTimeout(fn, Math.min(Number(ms || 0), 25), ...args);
};
globalThis.clearTimeout = (id) => origClearTimeout(id);
try {
  // 7a. 聚焦输入框期间触发倒计时归零静默刷新：不销毁输入节点，失焦后自动补渲染
  const editInput = findNodes(sv.vcsSyncPane.root, (n) => n.tagName === "INPUT")[0];
  globalThis.document.activeElement = editInput;
  statusQueue.push({
    ...mockStatus,
    state: {
      ...mockStatus.state,
      busy: false,
      status: "synced",
      current_revision: "777888999000",
      current_short_revision: "7778889",
      has_local_changes: false,
      next_auto_sync_in_sec: 900,
    },
  });
  sv.vcsSyncPane._countdownSec = 0;
  sv.vcsSyncPane._startCountdownTicker();
  await new Promise((r) => origSetTimeout(r, 60));
  const editInputAfter = findNodes(sv.vcsSyncPane.root, (n) => n.tagName === "INPUT")[0];
  if (editInputAfter !== editInput) {
    throw new Error("Countdown-zero refresh destroyed active INPUT focus inside VcsSyncView!");
  }
  if (!sv.vcsSyncPane._countdownEl.textContent.includes("15:00 后")) {
    throw new Error("Expected countdown text to update in place while editing, got " + sv.vcsSyncPane._countdownEl.textContent);
  }
  // 离开输入框后补渲染更新界面版本
  globalThis.document.activeElement = null;
  sv.vcsSyncPane.root.dispatch("focusout");
  await new Promise((r) => origSetTimeout(r, 40));
  if (!sv.vcsSyncPane.root.textContent.includes("7778889")) {
    throw new Error("Expected deferred render after focusout to show revision 7778889");
  }

  // 7b. 后端返回 busy=true (next_auto_sync_in_sec=0) -> 不卡死在「即将同步...」，继续短轮询直至完成后恢复新倒计时
  statusQueue.push(
    {
      ...mockStatus,
      state: {
        ...mockStatus.state,
        busy: true,
        status: "syncing",
        current_op: "正在同步工作区...",
        next_auto_sync_in_sec: 0,
      },
    },
    {
      ...mockStatus,
      state: {
        ...mockStatus.state,
        busy: false,
        status: "synced",
        current_revision: "aaa999888777",
        current_short_revision: "aaa9998",
        has_local_changes: false,
        next_auto_sync_in_sec: 895,
      },
    }
  );
  sv.vcsSyncPane._countdownSec = 0;
  sv.vcsSyncPane._startCountdownTicker();
  await new Promise((r) => origSetTimeout(r, 120));
  if (!sv.vcsSyncPane.root.textContent.includes("aaa9998")) {
    throw new Error("Expected busy follow-up polling to recover and render new revision aaa9998");
  }
  if (sv.vcsSyncPane._countdownSec <= 0 || !sv.vcsSyncPane._countdownEl.textContent.includes("后")) {
    throw new Error("Expected countdown to resume after busy follow-up finished, got " + sv.vcsSyncPane._countdownEl.textContent);
  }

  // 7c. 点击保存按钮期间（mousedown -> focusout -> 释放 -> click）绝不因延迟渲染销毁按钮吞掉点击
  const editInput2 = findNodes(sv.vcsSyncPane.root, (n) => n.tagName === "INPUT")[0];
  const saveBtnBefore = findNodes(sv.vcsSyncPane.root, (n) => n.tagName === "BUTTON" && n.textContent === "保存并同步")[0];
  globalThis.document.activeElement = editInput2;
  statusQueue.push({ ...mockStatus, state: { ...mockStatus.state, current_revision: "ccc111222333", current_short_revision: "ccc1112", next_auto_sync_in_sec: 880 } });
  await sv.vcsSyncPane.refreshFromServer({ forceDraft: false, silent: true });
  sv.vcsSyncPane.root.dispatch("mousedown", { target: saveBtnBefore });
  globalThis.document.activeElement = saveBtnBefore;
  sv.vcsSyncPane.root.dispatch("focusout", { target: editInput2, relatedTarget: saveBtnBefore });
  await new Promise((r) => origSetTimeout(r, 40));
  if (!sv.vcsSyncPane.root.contains(saveBtnBefore)) {
    throw new Error("Deferred focusout render destroyed save button between mousedown and mouseup!");
  }
  const cfgCallsBefore = calls.filter((c) => c.url === "/api/platform/vcs/config").length;
  globalThis.window.dispatch("mouseup");
  saveBtnBefore.click();
  await new Promise((r) => origSetTimeout(r, 40));
  const cfgCallsAfter = calls.filter((c) => c.url === "/api/platform/vcs/config").length;
  if (cfgCallsAfter !== cfgCallsBefore + 1) {
    throw new Error("Click on 保存并同步 was swallowed after mousedown->focusout!");
  }

  // 7d. 倒计时归零静默刷新遇瞬时网络异常时自动安排后续重试，不永久卡死在「即将同步...」
  globalThis.document.activeElement = null;
  sv.vcsSyncPane._countdownSec = 0;
  failNextStatus = true;
  statusQueue.push({
    ...mockStatus,
    state: { ...mockStatus.state, busy: false, status: "synced", current_revision: "ddd444555666", current_short_revision: "ddd4445", next_auto_sync_in_sec: 870 },
  });
  await sv.vcsSyncPane.refreshFromServer({ forceDraft: false, silent: true });
  if (!sv.vcsSyncPane._zeroRefreshTimer) {
    throw new Error("Expected bounded retry timer after transient silent refresh failure at countdown=0");
  }
  await new Promise((r) => origSetTimeout(r, 80));
  if (!sv.vcsSyncPane.root.textContent.includes("ddd4445")) {
    throw new Error("Expected retry after transient silent error to recover revision ddd4445");
  }

  // 8. 切换至「AI 模型」等其他设置分区时：停用 vcsSyncPane 后台定时器，且外部 vcs_sync 更新绝不破坏 AI 密钥输入框焦点
  store.updateLlmState([{ provider_id: "deepseek", name: "DeepSeek", enabled: true, base_url: "https://api.deepseek.com", default_model: "deepseek-chat", models: ["deepseek-chat"], is_default: true }], []);
  const llmNavBtn = findNodes(sv.root, (n) => n.tagName === "BUTTON" && n.textContent.includes("AI 模型"))[0];
  llmNavBtn.click();
  if (sv.vcsSyncPane._ticker !== null) {
    throw new Error("Switching away from vcs_sync section should deactivate VcsSyncView countdown ticker");
  }
  const llmKeyInput = findNodes(sv.root, (n) => n.tagName === "INPUT" && n.getAttribute("type") === "password")[0];
  globalThis.document.activeElement = llmKeyInput;
  await sv.vcsSyncPane.refreshFromServer({ forceDraft: false, silent: true });
  store.updateVcsSync({ ...store.state.vcsSync, status: "dirty", has_local_changes: true });
  const llmKeyInputAfter = findNodes(sv.root, (n) => n.tagName === "INPUT" && n.getAttribute("type") === "password")[0];
  if (llmKeyInputAfter !== llmKeyInput) {
    throw new Error("Background vcs_sync activity destroyed active INPUT inside AI 模型 tab!");
  }
  globalThis.document.activeElement = null;
} finally {
  globalThis.setTimeout = origSetTimeout;
  globalThis.clearTimeout = origClearTimeout;
}

sv.destroy();
console.log("NODE_VCS_SYNC_UI_OK");
"""
        proc = subprocess.run(
            ["node", "--input-type=module", "-e", node_script, project_root],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=25,
        )
        self.assertEqual(
            proc.returncode,
            0,
            f"Node.js VcsSyncView 验证失败:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}",
        )
        self.assertIn("NODE_VCS_SYNC_UI_OK", proc.stdout)

    def test_svn_utf8_commit_file_locale_git_stale_lock_and_rt_vcs_dir(self) -> None:
        """专项回归：SVN UTF-8 临时文件提交/清理与 locale 保护、Git 过期锁自愈、StorageLayout 创建隐藏 rt_vcs 目录."""
        from unittest import mock
        from core.platform.storage_paths import resolve_private_storage_layout
        from core.platform.vcs_sync.backends import GitBackend, SvnBackend, VcsPushConflictError

        with tempfile.TemporaryDirectory() as tmp:
            # 1. StorageLayout.ensure_directories() 必须创建 rt_vcs 并应用 0o700 私有权限（Windows 应用隐藏属性）
            priv_root = os.path.join(tmp, "vault_dirs")
            layout = resolve_private_storage_layout(priv_root, create_dirs=True)
            self.assertTrue(os.path.isdir(layout.vcs_dir), "ensure_directories() 未创建 rt_vcs 目录")
            self.assertEqual(os.path.basename(layout.vcs_dir), "rt_vcs")
            if os.name != "nt":
                mode = stat.S_IMODE(os.stat(layout.vcs_dir).st_mode)
                self.assertEqual(mode, 0o700, f"rt_vcs 权限应为 0o700，实际 {oct(mode)}")

            # 2. SvnBackend._build_svn_env() 绝不设置 LC_ALL=C，统一设置 LC_MESSAGES=C/LANGUAGE=C 且保留 UTF-8 LC_CTYPE
            with mock.patch.dict(os.environ, {"LC_ALL": "C", "LANG": "zh_CN.UTF-8"}, clear=True):
                svn_env = SvnBackend._build_svn_env()
                self.assertNotIn("LC_ALL", svn_env)
                self.assertEqual(svn_env.get("LC_MESSAGES"), "C")
                self.assertEqual(svn_env.get("LANGUAGE"), "C")
                self.assertEqual(svn_env.get("LC_CTYPE"), "zh_CN.UTF-8")

            with mock.patch.dict(os.environ, {"LC_ALL": "en_US.UTF-8"}, clear=True):
                svn_env2 = SvnBackend._build_svn_env()
                self.assertNotIn("LC_ALL", svn_env2)
                self.assertEqual(svn_env2.get("LC_CTYPE"), "en_US.UTF-8")
                self.assertEqual(svn_env2.get("LC_MESSAGES"), "C")
                self.assertEqual(svn_env2.get("LANGUAGE"), "C")

            with mock.patch("sys.platform", "linux"), mock.patch("os.path.exists", return_value=False):
                with mock.patch.dict(os.environ, {"LC_CTYPE": "C", "LANG": "C"}, clear=True):
                    svn_env3 = SvnBackend._build_svn_env()
                    self.assertNotIn("LC_CTYPE", svn_env3)
                    self.assertEqual(svn_env3.get("LC_MESSAGES"), "C")
                    self.assertEqual(svn_env3.get("LANGUAGE"), "C")
                with mock.patch.dict(os.environ, {"LC_CTYPE": "ISO-8859-1", "LANG": "zh_CN.UTF-8"}, clear=True):
                    svn_env4 = SvnBackend._build_svn_env()
                    self.assertEqual(svn_env4.get("LC_CTYPE"), "zh_CN.UTF-8")

            # 3. SVN 真实子进程提交中文说明（含前导 '-' 与换行），校验 -F/--encoding UTF-8 与成功/失败路径临时文件彻底清理
            svn_store = os.path.join(tmp, "svn_utf8_store")
            os.makedirs(svn_store, exist_ok=True)
            svn_shim = _create_svn_shim_executable(tmp, svn_store)
            svn_wt = os.path.join(tmp, "svn_utf8_wc")
            svn_be = SvnBackend(
                repo_url="https://svn.corp.local/svn/dataog/utf8",
                worktree_dir=svn_wt,
                auth_mode="password",
                username="alice_svn",
                password="SvnPassword!88",
                cli_path=svn_shim,
            )
            svn_be.ensure_synced_worktree()
            os.makedirs(os.path.join(svn_wt, "team"), exist_ok=True)
            ws_file = os.path.join(svn_wt, "team", "demo.dataog.db")
            with open(ws_file, "wb") as fh:
                fh.write(b"SQLite format 3\x00" + b"\x00" * 128)
            cn_msg = "[Data.O.G Auto] 保存工作区「研发数据标准」- 中文说明"
            c_res = svn_be.commit_and_push(["team/demo.dataog.db"], cn_msg)
            self.assertTrue(c_res["committed"])
            self.assertEqual(c_res["revision"], "1")
            state_path = os.path.join(svn_store, "repo_state.json")
            with open(state_path, "r", encoding="utf-8") as sfh:
                repo_st = json.load(sfh)
            self.assertEqual(repo_st["last_encoding"], "UTF-8")
            self.assertEqual(repo_st["revisions"][-1]["msg"], cn_msg)
            self.assertTrue(repo_st["last_msg_file"])
            self.assertFalse(
                os.path.exists(repo_st["last_msg_file"]),
                "svn commit 成功后必须清理临时提交说明文件",
            )

            # 模拟冲突导致 svn commit 失败（meta["rev"] < st["head"]），验证 finally 同样清理临时提交说明文件
            with open(ws_file, "wb") as fh:
                fh.write(b"SQLite format 3\x00" + b"\x01" * 128)
            wc_meta_path = os.path.join(svn_wt, ".svn", "meta.json")
            with open(wc_meta_path, "r", encoding="utf-8") as mfh:
                wc_meta = json.load(mfh)
            wc_meta["rev"] = 0
            with open(wc_meta_path, "w", encoding="utf-8") as mfh:
                json.dump(wc_meta, mfh)
            with self.assertRaises(VcsPushConflictError):
                svn_be.commit_and_push(["team/demo.dataog.db"], "冲突失败中文说明")
            with open(state_path, "r", encoding="utf-8") as sfh:
                repo_st_err = json.load(sfh)
            self.assertFalse(
                os.path.exists(repo_st_err["last_msg_file"]),
                "svn commit 失败后 finally 仍必须清理临时提交说明文件",
            )

            # 4. GitBackend.ensure_synced_worktree() 自动清理异常崩溃遗留的 .git/index.lock 与 .git/HEAD.lock
            if shutil.which("git"):
                bare = _init_bare_git_repo(os.path.join(tmp, "lock_test.git"))
                wt = os.path.join(tmp, "lock_wt")
                gb = GitBackend(repo_url=bare, worktree_dir=wt)
                gb.ensure_synced_worktree()
                with open(os.path.join(wt, "a.txt"), "w", encoding="utf-8") as fh:
                    fh.write("v1\n")
                r1 = gb.commit_and_push(["a.txt"], "init v1")["revision"]

                # 另一工作副本推进远端至 v2
                peer_wt = os.path.join(tmp, "lock_peer")
                _git_cmd(["clone", bare, peer_wt], cwd=tmp)
                with open(os.path.join(peer_wt, "a.txt"), "w", encoding="utf-8") as fh:
                    fh.write("v2\n")
                _git_cmd(["add", "a.txt"], cwd=peer_wt)
                _git_cmd(["-c", "user.name=P", "-c", "user.email=p@local", "commit", "-m", "v2"], cwd=peer_wt)
                _git_cmd(["push", "origin", "main"], cwd=peer_wt)
                r2 = _git_cmd(["rev-parse", "HEAD"], cwd=peer_wt).stdout.strip()
                self.assertNotEqual(r1, r2)

                # 在私有工作副本中植入崩溃遗留的 .git/index.lock、.git/HEAD.lock 及 refs/*.lock
                idx_lock = os.path.join(wt, ".git", "index.lock")
                head_lock = os.path.join(wt, ".git", "HEAD.lock")
                remote_ref_lock = os.path.join(wt, ".git", "refs", "remotes", "origin", "main.lock")
                head_ref_lock = os.path.join(wt, ".git", "refs", "heads", "main.lock")
                for lp in (idx_lock, head_lock, remote_ref_lock, head_ref_lock):
                    os.makedirs(os.path.dirname(lp), exist_ok=True)
                    with open(lp, "wb") as lfh:
                        lfh.write(b"stale-lock")

                sync_info = gb.ensure_synced_worktree()
                self.assertEqual(sync_info["remote_revision"], r2)
                self.assertFalse(os.path.exists(idx_lock), ".git/index.lock 应被自动清理")
                self.assertFalse(os.path.exists(head_lock), ".git/HEAD.lock 应被自动清理")
                self.assertFalse(os.path.exists(remote_ref_lock), ".git/refs/remotes/origin/main.lock 应被自动清理")
                self.assertFalse(os.path.exists(head_ref_lock), ".git/refs/heads/main.lock 应被自动清理")
                with open(os.path.join(wt, "a.txt"), "r", encoding="utf-8") as fh:
                    self.assertEqual(fh.read().strip(), "v2")

                # 5. disconnect(clear_cache=True) 清理后重新启用仍保留 rt_vcs 0o700 权限且清除 startup_sync_pending
                ctx_priv = PlatformContext(private_root=os.path.join(tmp, "vault_disc_perm"))
                try:
                    ctx_priv.vcs_sync_hub._startup_sync_pending = True
                    ctx_priv.vcs_sync_hub.disconnect(clear_cache=True)
                    self.assertFalse(ctx_priv.vcs_sync_hub.get_bootstrap_summary()["startup_sync_pending"])
                    self.assertTrue(os.path.isdir(ctx_priv.vcs_sync_hub.vcs_dir))
                    if os.name != "nt":
                        self.assertEqual(stat.S_IMODE(os.stat(ctx_priv.vcs_sync_hub.vcs_dir).st_mode), 0o700)
                    ctx_priv.vcs_sync_hub.save_config(
                        {"enabled": True, "provider": "git", "repo_url": bare},
                        sync_immediately=True,
                    )
                    if os.name != "nt":
                        self.assertEqual(stat.S_IMODE(os.stat(ctx_priv.vcs_sync_hub.vcs_dir).st_mode), 0o700)
                finally:
                    ctx_priv.close()

    def test_frontend_main_startup_catchup_poll_via_node(self) -> None:
        """通过 Node.js 验证 main.js 在启动自动拉取 (vcs.busy / startup) 期间采用短周期补拉并在拉取完成后立即刷新桌面工作区."""
        if getattr(sys, "frozen", False) or not shutil.which("node"):
            self.skipTest("Node.js 不可用或处于冻结态")

        project_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        node_script = r"""
import path from "node:path";
import { pathToFileURL } from "node:url";

class MockClassList {
  constructor() { this._set = new Set(); }
  add(...ks) { ks.forEach((k) => this._set.add(k)); }
  remove(...ks) { ks.forEach((k) => this._set.delete(k)); }
  toggle(k, force) {
    if (force === undefined) {
      if (this._set.has(k)) this._set.delete(k); else this._set.add(k);
    } else if (force) this._set.add(k); else this._set.delete(k);
  }
  contains(k) { return this._set.has(k); }
}

class MockNode {
  constructor(tag) {
    this.tagName = String(tag || "div").toUpperCase();
    this.children = [];
    this.attributes = new Map();
    this.listeners = new Map();
    this.dataset = {};
    this.style = {};
    this.classList = new MockClassList();
    this.className = "";
    this.id = "";
    this.hidden = false;
    this.disabled = false;
    this.open = false;
    this.value = "";
    this._text = "";
  }
  get textContent() { return this._text; }
  set textContent(v) { this._text = String(v ?? ""); this.children = []; }
  appendChild(c) { this.children.push(c); return c; }
  replaceChildren(...ns) { this.children = []; this._text = ""; for (const n of ns) if (n) this.children.push(n); }
  contains(target) { return this === target || this.children.some((c) => typeof c.contains === "function" && c.contains(target)); }
  setAttribute(k, v) { this.attributes.set(k, String(v)); if (k === "id") this.id = String(v); }
  getAttribute(k) { return this.attributes.get(k) ?? null; }
  addEventListener(ev, fn) { if (!this.listeners.has(ev)) this.listeners.set(ev, []); this.listeners.get(ev).push(fn); }
  removeEventListener() {}
  showModal() { this.open = true; }
  close() { this.open = false; }
  focus() {}
  select() {}
}

const byId = new Map();
for (const id of [
  "os-root", "os-dock", "dock-hover-zone", "window-host", "os-login-gate",
  "menubar-theme-label", "menubar-clock", "dynamic-favicon", "menubar-brand-icon",
  "menubar-active-app", "btn-menubar-workspace", "menubar-workspace-label",
  "btn-menubar-license", "menubar-license-dot", "menubar-license-label",
  "menubar-ai-dot", "menubar-ai-label", "menubar-log-badge", "btn-menubar-home",
  "menubar-apple-menu", "btn-menubar-reload", "toast-root",
  "global-modal", "global-modal-title", "global-modal-body", "global-modal-footer", "global-modal-close",
]) {
  const n = new MockNode(id.includes("modal") ? "dialog" : "div");
  n.id = id;
  byId.set(id, n);
}

const colorSchemeMeta = new MockNode("meta");
colorSchemeMeta.setAttribute("content", "light dark");

globalThis.Node = MockNode;
globalThis.HTMLDialogElement = class HTMLDialogElement {};
globalThis.CustomEvent = class CustomEvent { constructor(t, d) { this.type = t; this.detail = d?.detail; } };
globalThis.localStorage = { getItem: () => null, setItem() {} };
globalThis.window = {
  location: { href: "http://127.0.0.1:18080/", replace() {} },
  history: { replaceState() {} },
  addEventListener() {},
  dispatchEvent() {},
};
globalThis.document = {
  body: new MockNode("body"),
  createElement: (t) => new MockNode(t),
  createElementNS: (_ns, t) => new MockNode(t),
  createTextNode: (t) => Object.assign(new MockNode("#text"), { _text: String(t) }),
  getElementById: (id) => byId.get(id) || null,
  querySelector: (sel) => (sel.includes("color-scheme") ? colorSchemeMeta : null),
  addEventListener() {},
};

const origSetTimeout = globalThis.setTimeout;
const origClearTimeout = globalThis.clearTimeout;
const origSetInterval = globalThis.setInterval;
const scheduledVcsDelays = [];
globalThis.setInterval = (fn, ms, ...args) => {
  const id = origSetInterval(fn, ms, ...args);
  id.unref?.();
  return id;
};
globalThis.setTimeout = (fn, ms, ...args) => {
  const numMs = Number(ms || 0);
  if (numMs === 2000 || numMs === 30000) {
    scheduledVcsDelays.push(numMs);
    const fastDelay = numMs === 2000 ? 15 : 60000;
    const id = origSetTimeout(fn, fastDelay, ...args);
    id.unref?.();
    return id;
  }
  const id = origSetTimeout(fn, numMs, ...args);
  id.unref?.();
  return id;
};
globalThis.clearTimeout = (id) => origClearTimeout(id);

let bootstrapCalls = 0;
let vcsStatusCalls = 0;
let failSecondBootstrapOnce = true;
const makeBoot = (wsName, rev, busy) => ({
  brand_name: "Data.O.G",
  version: "4.5.1",
  storage_mode: "SEPARATED",
  connections: [],
  catalog_trees: {},
  drivers: [],
  driver_templates: [],
  llm_providers: [],
  llm_models: [],
  logs: [],
  plugins: [],
  modules: [],
  workspaces: [{ workspace_id: "ws-team", name: wsName, is_active: true }],
  active_workspace: { workspace_id: "ws-team", name: wsName, is_active: true },
  vcs_sync: {
    enabled: true,
    provider: "git",
    status: busy ? "syncing" : "synced",
    busy,
    startup_sync_pending: false,
    auto_pull_on_startup: true,
    current_revision: rev,
    current_short_revision: rev.slice(0, 7),
    last_sync_at: busy ? "2026-12-03 18:00:00" : "2026-12-04 10:00:02",
    last_pull_at: busy ? "2026-12-03 18:00:00" : "2026-12-04 10:00:02",
  },
});

globalThis.fetch = async (url) => {
  if (url.startsWith("/api/platform/auth/status")) {
    return {
      ok: true, status: 200, headers: { get: () => "application/json" },
      json: async () => ({ authorized: true, license: { authorized: true, days_remaining: 90 } }),
    };
  }
  if (url.startsWith("/api/platform/bootstrap")) {
    bootstrapCalls += 1;
    if (bootstrapCalls === 2 && failSecondBootstrapOnce) {
      failSecondBootstrapOnce = false;
      throw new Error("transient bootstrap refresh error");
    }
    const payload = bootstrapCalls === 1
      ? makeBoot("本地旧工作区", "111111100000", true)
      : makeBoot("团队拉取新工作区", "222222200000", false);
    return { ok: true, status: 200, headers: { get: () => "application/json" }, json: async () => payload };
  }
  if (url.startsWith("/api/platform/vcs/status")) {
    vcsStatusCalls += 1;
    const stillBusy = vcsStatusCalls === 1;
    // 第 3 次轮询模拟拉取完成后又经过一次 noop（last_action 变为 "noop"，但 last_pull_at 仍较旧基准前进）
    const actionName = stillBusy ? "" : (vcsStatusCalls >= 3 ? "noop" : "pulled");
    return {
      ok: true, status: 200, headers: { get: () => "application/json" },
      json: async () => ({
        ok: true,
        config: {
          enabled: true, provider: "git", repo_url: "https://git.corp.local/team/dw.git",
          branch: "main", auto_sync_enabled: true, auto_pull_on_startup: true, auto_commit_interval_minutes: 15,
        },
        state: {
          status: stillBusy ? "syncing" : "synced",
          busy: stillBusy,
          startup_sync_pending: false,
          active_matches_bound: true,
          bound_workspace_id: "ws-team",
          bound_workspace_name: stillBusy ? "本地旧工作区" : "团队拉取新工作区",
          current_revision: stillBusy ? "111111100000" : "222222200000",
          current_short_revision: stillBusy ? "1111111" : "2222222",
          last_action: actionName,
          last_sync_at: stillBusy ? "2026-12-03 18:00:00" : "2026-12-04 10:00:02",
          last_pull_at: stillBusy ? "2026-12-03 18:00:00" : "2026-12-04 10:00:02",
          has_local_changes: false,
          next_auto_sync_in_sec: stillBusy ? 0 : 900,
        },
      }),
    };
  }
  return { ok: true, status: 200, headers: { get: () => "application/json" }, json: async () => ({ ok: true }) };
};

const root = process.argv[1];
const imp = (rel) => import(pathToFileURL(path.join(root, rel)).href);
const { store } = await imp("static/js/core/state.js");
await imp("static/js/main.js");

await new Promise((r) => origSetTimeout(r, 180));

if (vcsStatusCalls < 3) {
  throw new Error(`Expected catch-up polling + bootstrap failure retry to run >=3 short polls, got vcsStatusCalls=${vcsStatusCalls}`);
}
if (!scheduledVcsDelays.includes(2000) || scheduledVcsDelays[scheduledVcsDelays.length - 1] !== 30000) {
  throw new Error(`Expected 2000ms catch-up polls transitioning to 30000ms normal poll, got ${JSON.stringify(scheduledVcsDelays)}`);
}
if (bootstrapCalls < 3) {
  throw new Error(`Expected /api/platform/bootstrap retry after transient error (1 init + 1 fail + 1 success), got bootstrapCalls=${bootstrapCalls}`);
}
if (store.state.activeWorkspace?.name !== "团队拉取新工作区") {
  throw new Error(`Expected desktop activeWorkspace to update to pulled workspace, got ${store.state.activeWorkspace?.name}`);
}
if (byId.get("menubar-workspace-label").textContent !== "团队拉取新工作区") {
  throw new Error(`Expected menubar workspace label to reflect pulled workspace, got ${byId.get("menubar-workspace-label").textContent}`);
}

console.log("NODE_MAIN_STARTUP_CATCHUP_OK");
process.exit(0);
"""
        proc = subprocess.run(
            ["node", "--input-type=module", "-e", node_script, project_root],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=25,
        )
        self.assertEqual(
            proc.returncode,
            0,
            f"Node.js main.js 启动补拉轮询验证失败:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}",
        )
        self.assertIn("NODE_MAIN_STARTUP_CATCHUP_OK", proc.stdout)

    def test_cli_path_directory_quotes_tortoisesvn_and_detect_tool_api(self) -> None:
        """验证 CLI 路径解析兼容 bin 目录、安装根目录、带引号路径、TortoiseProc 误选诊断及 /vcs/detect-tool 接口."""
        from core.platform.vcs_sync.backends import _resolve_cli_executable_detailed

        with tempfile.TemporaryDirectory(prefix="dataog_vcs_cli_path_") as td:
            home = os.path.join(td, "home")
            svn_store = os.path.join(td, "svn_store")
            os.makedirs(svn_store, exist_ok=True)

            # 1. 构造含 bin/svn 的模拟安装根目录与 TortoiseProc.exe
            inst_root = os.path.join(td, "TortoiseSVN")
            bin_dir = os.path.join(inst_root, "bin")
            os.makedirs(bin_dir, exist_ok=True)
            shim_src = _create_svn_shim_executable(td, svn_store)
            svn_bin = os.path.join(bin_dir, "svn")
            shutil.copy2(shim_src, svn_bin)
            os.chmod(svn_bin, 0o755)
            tortoise_gui_with_cli = os.path.join(bin_dir, "TortoiseProc.exe")
            with open(tortoise_gui_with_cli, "wb") as fh:
                fh.write(b"MZ_FAKE_GUI")

            # 2. 构造仅含 TortoiseProc.exe、缺失 svn.exe 的 TortoiseSVN 默认安装目录
            gui_only_root = os.path.join(td, "TortoiseSVN_NoCli")
            gui_only_bin = os.path.join(gui_only_root, "bin")
            os.makedirs(gui_only_bin, exist_ok=True)
            tortoise_gui_only = os.path.join(gui_only_bin, "TortoiseProc.exe")
            with open(tortoise_gui_only, "wb") as fh:
                fh.write(b"MZ_FAKE_GUI")

            # 3. 构造纯空 bin 目录
            empty_bin = os.path.join(td, "empty_bin")
            os.makedirs(empty_bin, exist_ok=True)

            # (a) 直接填 bin 目录 -> 自动定位 bin/svn
            exe1, err1 = _resolve_cli_executable_detailed("svn", bin_dir)
            self.assertEqual(exe1, os.path.abspath(svn_bin))
            self.assertEqual(err1, "")

            # (b) 填安装根目录 -> 自动定位 bin/svn
            exe2, err2 = _resolve_cli_executable_detailed("svn", inst_root)
            self.assertEqual(exe2, os.path.abspath(svn_bin))
            self.assertEqual(err2, "")

            # (c) 带 Windows 复制文件地址的双引号路径 -> 自动去引号定位
            exe3, err3 = _resolve_cli_executable_detailed("svn", f'"{bin_dir}"')
            self.assertEqual(exe3, os.path.abspath(svn_bin))
            self.assertEqual(err3, "")

            # (d) 误选 TortoiseProc.exe 但同目录存在 svn -> 自动定位到同目录 svn
            exe4, err4 = _resolve_cli_executable_detailed("svn", tortoise_gui_with_cli)
            self.assertEqual(exe4, os.path.abspath(svn_bin))
            self.assertEqual(err4, "")

            # (e) 仅含 TortoiseProc.exe 的 bin 目录 -> 给出 TortoiseSVN command line client tools 精准诊断
            exe5, err5 = _resolve_cli_executable_detailed("svn", gui_only_bin)
            self.assertIsNone(exe5)
            self.assertIn("command line client tools", err5)
            self.assertIn("TortoiseSVN", err5)

            # (f) 直接选缺少同级 svn.exe 的 TortoiseProc.exe -> 给出精准诊断
            exe6, err6 = _resolve_cli_executable_detailed("svn", tortoise_gui_only)
            self.assertIsNone(exe6)
            self.assertIn("command line client tools", err6)

            # (g) 空目录 -> 提示目录中未找到 svn 可执行文件
            exe7, err7 = _resolve_cli_executable_detailed("svn", empty_bin)
            self.assertIsNone(exe7)
            self.assertIn("指定目录中未找到", err7)

            # (h) 端到端 API 验证：/api/platform/vcs/detect-tool 与使用 bin 目录执行 /api/platform/vcs/test
            ctx = PlatformContext(private_root=home)
            try:
                _activate_ctx(ctx)
                cli = TestClient(create_app(ctx=ctx))

                r_ok = cli.post(
                    "/api/platform/vcs/detect-tool",
                    json={"provider": "svn", "cli_path": f'"{bin_dir}"'},
                )
                self.assertEqual(r_ok.status_code, 200)
                body_ok = r_ok.json()
                self.assertTrue(body_ok["ok"])
                self.assertTrue(body_ok["tool"]["available"])
                self.assertIn("1.14", body_ok["tool"]["version"])

                r_miss = cli.post(
                    "/api/platform/vcs/detect-tool",
                    json={"provider": "svn", "cli_path": gui_only_bin},
                )
                self.assertEqual(r_miss.status_code, 200)
                body_miss = r_miss.json()
                self.assertFalse(body_miss["tool"]["available"])
                self.assertIn("command line client tools", body_miss["tool"]["message"])

                # 用 bin 目录作为 cli_path 直接测试连接与保存（确保全链路生效，且保存自动去引号）
                r_test = cli.post(
                    "/api/platform/vcs/test",
                    json={
                        "provider": "svn",
                        "repo_url": "https://svn.company.local/svn/dataog",
                        "cli_path": f'"{bin_dir}"',
                    },
                )
                self.assertEqual(r_test.status_code, 200, r_test.text)
                self.assertTrue(r_test.json()["ok"])
                self.assertTrue(r_test.json()["tools"]["svn"]["available"])

                r_save = cli.put(
                    "/api/platform/vcs/config",
                    json={
                        "enabled": True,
                        "provider": "svn",
                        "repo_url": "https://svn.company.local/svn/dataog",
                        "cli_path": f'"{bin_dir}"',
                        "sync_immediately": True,
                    },
                )
                self.assertEqual(r_save.status_code, 200, r_save.text)
                self.assertEqual(r_save.json()["config"]["cli_path"], bin_dir)
                self.assertTrue(r_save.json()["tools"]["svn"]["available"])
            finally:
                ctx.close()

    def test_branch_named_sharded_git_incremental_commit_and_rollback(self) -> None:
        """Git 分支同名多小文件分片同步：消除本地工作区命名冲突、仅提交变动分片、关闭元数据缓存删除陈旧分片及版本回退."""
        if not shutil.which("git"):
            self.skipTest("git CLI 不可用")

        with tempfile.TemporaryDirectory() as tmp:
            bare_repo = _init_bare_git_repo(os.path.join(tmp, "sharded_git.git"))
            app_a = create_app(private_root=os.path.join(tmp, "sg_va"))
            app_b = create_app(private_root=os.path.join(tmp, "sg_vb"))
            ctx_a: PlatformContext = app_a.state.platform_ctx
            ctx_b: PlatformContext = app_b.state.platform_ctx
            _activate_ctx(ctx_a)
            _activate_ctx(ctx_b)
            cli_a, cli_b = TestClient(app_a), TestClient(app_b)

            try:
                # 1. 本地工作区故意使用易冲突的中文个人名，同时写入多标准分桶、多 Schema 绑标、元信息缓存与个人密钥
                ctx_a.workspace_hub.update_workspace("ws-default", name="张三的冲突工作区")
                ctx_a.llm_hub.save_provider(
                    {
                        "provider_id": "deepseek",
                        "enabled": True,
                        "api_key": "sk-git-sharded-top-secret-555",
                        "default_model": "deepseek-chat",
                    }
                )
                ctx_a.connection_hub.save_profile(
                    {
                        "connection_id": "conn-prod-dws",
                        "name": "生产DWS",
                        "db_type": "DWS",
                        "host": "10.10.8.8",
                        "port": 8000,
                        "dbname": "dw",
                        "user": "zhangsan_u",
                        "password": "ZhangSanDbPassword!99",
                    }
                )
                for idx in range(1, 18):
                    ctx_a.standard_catalog.upsert_item(
                        {
                            "std_code": f"STD_SHARD_{idx:02d}",
                            "cn_name": f"初始标准{idx:02d}",
                            "en_abbr": f"shard_{idx:02d}",
                            "type_dws": "VARCHAR(64)",
                        }
                    )
                ctx_a.standard_catalog.upsert_field_bindings(
                    "conn-prod-dws",
                    [
                        {"schema_name": "dwd", "table_name": "t_ord", "column_name": "c1", "std_code": "STD_SHARD_01"},
                        {"schema_name": "ads", "table_name": "t_kpi", "column_name": "c2", "std_code": "STD_SHARD_02"},
                    ],
                )
                with ctx_a.store.module_db("workspace") as wconn:
                    wconn.execute(
                        "INSERT OR REPLACE INTO meta_schemas (connection_id, schema_name, table_count, view_count, refreshed_at) VALUES (?, ?, 1, 0, '2026-12-04 10:00:00')",
                        ("conn-prod-dws", "dwd"),
                    )
                    wconn.execute(
                        "INSERT OR REPLACE INTO meta_tables (connection_id, schema_name, table_name, object_type, table_comment, columns_cached, refreshed_at) VALUES (?, ?, ?, 'TABLE', '订单表', 1, '2026-12-04 10:00:00')",
                        ("conn-prod-dws", "dwd", "t_ord"),
                    )
                    wconn.execute(
                        "INSERT OR REPLACE INTO meta_columns (connection_id, schema_name, table_name, ordinal_position, column_name, data_type, column_comment, refreshed_at) VALUES (?, ?, ?, 1, 'c1', 'VARCHAR(64)', '初始注释', '2026-12-04 10:00:00')",
                        ("conn-prod-dws", "dwd", "t_ord"),
                    )

                # 2. 在 release/q4 分支首次同步：在线路径强制命名为 release_q4/release_q4.dataog.json
                r1 = cli_a.put(
                    "/api/platform/vcs/config",
                    json={
                        "enabled": True,
                        "provider": "git",
                        "repo_url": bare_repo,
                        "branch": "release/q4",
                        "include_metadata_cache": True,
                        "sync_immediately": True,
                    },
                )
                self.assertEqual(r1.status_code, 200, r1.text)
                b1 = r1.json()
                self.assertEqual(b1["state"]["tracked_rel_path"], "release_q4/release_q4.dataog.json")
                self.assertEqual(b1["state"]["bundle_dir"], "release_q4")
                self.assertEqual(b1["state"]["bundle_name"], "release_q4")
                rev1 = b1["state"]["current_revision"]
                self.assertGreater(b1["sync_result"]["diff_summary"]["total_files"], 6)

                ls_proc = _git_cmd(["ls-tree", "-r", "--name-only", rev1], cwd=bare_repo)
                tree_files_1 = [ln.strip() for ln in (ls_proc.stdout or "").splitlines() if ln.strip()]
                self.assertIn("release_q4/release_q4.dataog.json", tree_files_1)
                self.assertTrue(any(p.startswith("release_q4/standards/") for p in tree_files_1))
                self.assertTrue(any(p.startswith("release_q4/bindings/") for p in tree_files_1))
                self.assertTrue(any(p.startswith("release_q4/metadata/") for p in tree_files_1))
                self.assertFalse(any("张三" in p or p.endswith(".dataog.db") for p in tree_files_1))

                # 验证仓库树零密钥泄漏
                for tf in tree_files_1:
                    blob = _git_cmd(["show", f"{rev1}:{tf}"], cwd=bare_repo).stdout or ""
                    self.assertNotIn("sk-git-sharded-top-secret-555", blob)
                    self.assertNotIn("ZhangSanDbPassword!99", blob)

                # 3. 仅修改 1 条标准并提交 -> 仅改动对应的 1 个 std_*.jsonl 与清单（共 2 个文件）
                ctx_a.standard_catalog.upsert_item(
                    {
                        "std_code": "STD_SHARD_01",
                        "cn_name": "增量修改后的标准01",
                        "en_abbr": "shard_01",
                        "type_dws": "VARCHAR(128)",
                    }
                )
                r2 = cli_a.post("/api/platform/vcs/sync", json={})
                self.assertEqual(r2.status_code, 200, r2.text)
                b2 = r2.json()
                sr2 = b2["sync_result"]
                rev2 = sr2["revision"]
                self.assertEqual(sr2["diff_summary"]["changed_count"], 2)
                self.assertGreater(sr2["diff_summary"]["unchanged_count"], 4)
                self.assertLess(sr2["diff_summary"]["transfer_bytes"], sr2["diff_summary"]["total_bytes"])

                touched_proc = _git_cmd(["show", "--name-only", "--format=", rev2], cwd=bare_repo)
                touched_files = sorted(ln.strip() for ln in (touched_proc.stdout or "").splitlines() if ln.strip())
                self.assertEqual(len(touched_files), 2)
                self.assertIn("release_q4/release_q4.dataog.json", touched_files)
                self.assertTrue(any(p.startswith("release_q4/standards/std_") and p.endswith(".jsonl") for p in touched_files))

                # 4. 关闭 include_metadata_cache -> git rm 清理陈旧 metadata/ 分片
                r3 = cli_a.put(
                    "/api/platform/vcs/config",
                    json={"include_metadata_cache": False, "sync_immediately": True},
                )
                self.assertEqual(r3.status_code, 200, r3.text)
                b3 = r3.json()
                rev3 = b3["state"]["current_revision"]
                self.assertGreaterEqual(b3["sync_result"]["diff_summary"]["deleted_count"], 2)
                tree_files_3 = [
                    ln.strip()
                    for ln in (_git_cmd(["ls-tree", "-r", "--name-only", rev3], cwd=bare_repo).stdout or "").splitlines()
                    if ln.strip()
                ]
                self.assertFalse(any(p.startswith("release_q4/metadata/") for p in tree_files_3))

                # 5. Client B 使用完全不同的本地工作区名拉取同一分支 -> 无损一致
                ctx_b.workspace_hub.update_workspace("ws-default", name="李四的工作区")
                ctx_b.standard_catalog.upsert_item({"std_code": "STD_LOCAL_B", "cn_name": "本地B", "en_abbr": "sb"})
                rb = cli_b.put(
                    "/api/platform/vcs/config",
                    json={
                        "enabled": True,
                        "provider": "git",
                        "repo_url": bare_repo,
                        "branch": "release/q4",
                        "include_metadata_cache": False,
                        "sync_immediately": True,
                    },
                )
                self.assertEqual(rb.status_code, 200, rb.text)
                self.assertEqual(rb.json()["state"]["tracked_rel_path"], "release_q4/release_q4.dataog.json")
                self.assertEqual(ctx_b.standard_catalog.get_item("STD_SHARD_01")["cn_name"], "增量修改后的标准01")
                dwd_b = ctx_b.standard_catalog.get_table_field_bindings("conn-prod-dws", "dwd", "t_ord")
                ads_b = ctx_b.standard_catalog.get_table_field_bindings("conn-prod-dws", "ads", "t_kpi")
                self.assertEqual(dwd_b.get("c1", {}).get("std_code"), "STD_SHARD_01")
                self.assertEqual(ads_b.get("c2", {}).get("std_code"), "STD_SHARD_02")

                # 6. 回退至 rev1 -> 恢复初始标准值与当时提交的元数据缓存分片
                hist = cli_a.get("/api/platform/vcs/history?limit=10").json()
                self.assertGreaterEqual(len(hist["revisions"]), 3)
                rb_res = cli_a.post(
                    "/api/platform/vcs/rollback",
                    json={"revision": rev1, "push_as_new_commit": True, "message": "回退到初始分片版"},
                )
                self.assertEqual(rb_res.status_code, 200, rb_res.text)
                self.assertEqual(ctx_a.standard_catalog.get_item("STD_SHARD_01")["cn_name"], "初始标准01")
                cached_tbl = ctx_a.store.get_cached_table_meta("conn-prod-dws", "dwd", "t_ord")
                self.assertIsNotNone(cached_tbl)
                self.assertEqual(cached_tbl.table_comment, "订单表")
            finally:
                ctx_a.close()
                ctx_b.close()

    def test_branch_named_sharded_svn_incremental_delete_and_rollback(self) -> None:
        """SVN 分支同名分片增量同步：分支名推导、单绑标增量提交、svn delete 清理废弃分片及 svn export -r 回退."""
        with tempfile.TemporaryDirectory() as tmp:
            svn_store = os.path.join(tmp, "svn_sharded_store")
            os.makedirs(svn_store, exist_ok=True)
            svn_shim = _create_svn_shim_executable(tmp, svn_store)
            svn_url = "https://svn.company.local/svn/dataog/branches/std-2026"

            app_a = create_app(private_root=os.path.join(tmp, "svns_va"))
            ctx_a: PlatformContext = app_a.state.platform_ctx
            _activate_ctx(ctx_a)
            cli_a = TestClient(app_a)

            try:
                ctx_a.workspace_hub.update_workspace("ws-default", name="冲突本地名")
                ctx_a.connection_hub.save_profile(
                    {
                        "connection_id": "conn-svn-dw",
                        "name": "数仓SVN",
                        "db_type": "DWS",
                        "host": "10.2.3.4",
                        "port": 8000,
                        "dbname": "dw",
                        "user": "u1",
                        "password": "SvnSecretShardPass!22",
                    }
                )
                ctx_a.standard_catalog.upsert_item({"std_code": "STD_S1", "cn_name": "标准A", "en_abbr": "sa"})
                ctx_a.standard_catalog.upsert_item({"std_code": "STD_S2", "cn_name": "标准B", "en_abbr": "sb"})
                ctx_a.standard_catalog.upsert_field_bindings(
                    "conn-svn-dw",
                    [
                        {"schema_name": "ods", "table_name": "t1", "column_name": "c1", "std_code": "STD_S1"},
                        {"schema_name": "dwd", "table_name": "t2", "column_name": "c2", "std_code": "STD_S2"},
                    ],
                )
                with ctx_a.store.module_db("workspace") as wconn:
                    wconn.execute(
                        "INSERT OR REPLACE INTO meta_schemas (connection_id, schema_name, table_count, view_count, refreshed_at) VALUES (?, ?, 1, 0, '2026-12-04 10:00:00')",
                        ("conn-svn-dw", "ods"),
                    )
                    wconn.execute(
                        "INSERT OR REPLACE INTO meta_tables (connection_id, schema_name, table_name, object_type, table_comment, columns_cached, refreshed_at) VALUES (?, ?, ?, 'TABLE', 'ODS表', 1, '2026-12-04 10:00:00')",
                        ("conn-svn-dw", "ods", "t1"),
                    )
                    wconn.execute(
                        "INSERT OR REPLACE INTO meta_columns (connection_id, schema_name, table_name, ordinal_position, column_name, data_type, column_comment, refreshed_at) VALUES (?, ?, ?, 1, 'c1', 'VARCHAR(32)', '主列', '2026-12-04 10:00:00')",
                        ("conn-svn-dw", "ods", "t1"),
                    )

                # 1. 初始化推送 r1：自动从 branches/std-2026 推导 std-2026/std-2026.dataog.json
                r1 = cli_a.put(
                    "/api/platform/vcs/config",
                    json={
                        "enabled": True,
                        "provider": "svn",
                        "repo_url": svn_url,
                        "auth_mode": "password",
                        "username": "alice_svn",
                        "password": "AliceSvnPassword!88",
                        "cli_path": svn_shim,
                        "include_metadata_cache": True,
                        "sync_immediately": True,
                    },
                )
                self.assertEqual(r1.status_code, 200, r1.text)
                b1 = r1.json()
                self.assertEqual(b1["state"]["effective_branch"], "std-2026")
                self.assertEqual(b1["state"]["tracked_rel_path"], "std-2026/std-2026.dataog.json")
                self.assertEqual(b1["state"]["current_revision"], "1")

                # 2. 仅修改 ods schema 下绑标 -> r2 仅改动 1 个 bindings/ 分片 + 清单（共 2 个文件，dwd 分片零改动）
                ctx_a.standard_catalog.upsert_field_bindings(
                    "conn-svn-dw",
                    [
                        {"schema_name": "ods", "table_name": "t1", "column_name": "c1", "std_code": "STD_S2"},
                    ],
                )
                r2 = cli_a.post("/api/platform/vcs/sync", json={})
                self.assertEqual(r2.status_code, 200, r2.text)
                b2 = r2.json()
                sr2 = b2["sync_result"]
                self.assertEqual(sr2["revision"], "2")
                self.assertEqual(sr2["diff_summary"]["changed_count"], 2)
                self.assertGreater(sr2["diff_summary"]["unchanged_count"], 0)

                # 3. 关闭元数据缓存 -> r3 使用 svn delete 清理 metadata/ 分片
                r3 = cli_a.put(
                    "/api/platform/vcs/config",
                    json={"include_metadata_cache": False, "sync_immediately": True},
                )
                self.assertEqual(r3.status_code, 200, r3.text)
                b3 = r3.json()
                self.assertEqual(b3["state"]["current_revision"], "3")
                self.assertGreaterEqual(b3["sync_result"]["diff_summary"]["deleted_count"], 2)

                # 验证 svn_store/revs/r3 中确实不存在 metadata 下的 jsonl 文件与本地中文工作区名
                r3_dir = os.path.join(svn_store, "revs", "r3", "std-2026")
                self.assertTrue(os.path.isfile(os.path.join(r3_dir, "std-2026.dataog.json")))
                meta_dir_r3 = os.path.join(r3_dir, "metadata")
                meta_files_r3 = (
                    [f for _, _, fns in os.walk(meta_dir_r3) for f in fns]
                    if os.path.isdir(meta_dir_r3)
                    else []
                )
                self.assertEqual(meta_files_r3, [])

                # 4. 回退到 r1 -> 通过 svn export -r 1 无损恢复初始绑标与元数据缓存
                rb = cli_a.post(
                    "/api/platform/vcs/rollback",
                    json={"revision": "1", "push_as_new_commit": True},
                )
                self.assertEqual(rb.status_code, 200, rb.text)
                ods_bindings = ctx_a.standard_catalog.get_table_field_bindings("conn-svn-dw", "ods", "t1")
                self.assertEqual(ods_bindings.get("c1", {}).get("std_code"), "STD_S1")
                cached_svn_tbl = ctx_a.store.get_cached_table_meta("conn-svn-dw", "ods", "t1")
                self.assertIsNotNone(cached_svn_tbl)
                self.assertEqual(cached_svn_tbl.table_comment, "ODS表")
            finally:
                ctx_a.close()

    def test_live_progress_endpoint_and_frontend_progress_card_via_node(self) -> None:
        """验证 /api/platform/vcs/progress 接口结构与前端 VcsSyncView 分支预览、实时环形进度卡片渲染与零 XSS."""
        if getattr(sys, "frozen", False) or not shutil.which("node"):
            self.skipTest("Node.js 不可用或处于冻结态")

        with tempfile.TemporaryDirectory() as tmp:
            app = create_app(private_root=os.path.join(tmp, "prog_v"))
            ctx: PlatformContext = app.state.platform_ctx
            _activate_ctx(ctx)
            cli = TestClient(app)
            try:
                p_resp = cli.get("/api/platform/vcs/progress")
                self.assertEqual(p_resp.status_code, 200, p_resp.text)
                p_body = p_resp.json()
                self.assertTrue(p_body["ok"])
                self.assertFalse(p_body["active"])
                self.assertEqual(p_body["stage"], "idle")
                self.assertIsInstance(p_body["steps"], list)
                self.assertEqual(len(p_body["steps"]), 5)
            finally:
                ctx.close()

        project_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        node_script = r"""
import path from "node:path";
import { pathToFileURL } from "node:url";

class MockNode {
  constructor(tag) {
    this.tagName = String(tag || "div").toUpperCase();
    this.children = [];
    this.attributes = new Map();
    this.listeners = new Map();
    this.dataset = {};
    this.style = {};
    this.className = "";
    this.id = "";
    this.value = "";
    this.checked = false;
    this.disabled = false;
    this.open = false;
    this._text = "";
  }
  get textContent() {
    if (this.children.length === 0) return this._text;
    return this._text + this.children.map((c) => c.textContent || "").join("");
  }
  set textContent(v) { this._text = String(v ?? ""); this.children = []; }
  appendChild(c) { this.children.push(c); return c; }
  replaceChildren(...ns) { this.children = []; this._text = ""; for (const n of ns) if (n) this.children.push(n); }
  contains(t) { return this === t || this.children.some((c) => typeof c.contains === "function" && c.contains(t)); }
  setAttribute(k, v) {
    this.attributes.set(k, String(v));
    if (k === "id") this.id = String(v);
    if (k === "class") this.className = String(v);
  }
  getAttribute(k) {
    if (k === "class") return this.className || this.attributes.get("class") || null;
    return this.attributes.get(k) ?? null;
  }
  addEventListener(ev, fn) { if (!this.listeners.has(ev)) this.listeners.set(ev, []); this.listeners.get(ev).push(fn); }
  removeEventListener() {}
  dispatch(ev, extra = {}) {
    for (const fn of (this.listeners.get(ev) || [])) fn({ target: this, currentTarget: this, preventDefault() {}, ...extra });
  }
  focus() {}
  click() { if (!this.disabled) this.dispatch("click"); }
}

const byId = new Map();
for (const id of ["global-modal", "global-modal-title", "global-modal-body", "global-modal-footer", "global-modal-close", "toast-root"]) {
  const n = new MockNode(id === "global-modal" ? "dialog" : "div");
  n.id = id;
  byId.set(id, n);
}

globalThis.Node = MockNode;
globalThis.HTMLDialogElement = class HTMLDialogElement {};
globalThis.window = { dispatchEvent() {}, addEventListener() {}, removeEventListener() {} };
globalThis.CustomEvent = class CustomEvent { constructor(t, d) { this.type = t; this.detail = d?.detail; } };
globalThis.document = {
  body: new MockNode("body"),
  createElement: (t) => new MockNode(t),
  createElementNS: (_ns, t) => new MockNode(t),
  createTextNode: (t) => Object.assign(new MockNode("#text"), { _text: String(t) }),
  getElementById: (id) => byId.get(id) || null,
  activeElement: null,
};

let progressPayload = {
  ok: true,
  active: true,
  op: "sync",
  title: "正在同步分支分片...",
  stage: "shard",
  percent: 62,
  detail: "仅写入 2/19 个变动分片...",
  bundle_dir: "release_q4",
  elapsed_ms: 820,
  steps: [
    { id: "remote", label: "连接远端", status: "done" },
    { id: "shard", label: "比对分片", status: "active" },
    { id: "merge", label: "增量合并", status: "pending" },
    { id: "commit", label: "提交变动", status: "pending" },
    { id: "finish", label: "完成同步", status: "pending" },
  ],
  diff_summary: {
    added_count: 0, modified_count: 2, deleted_count: 0,
    unchanged_count: 17, changed_count: 2, total_files: 19,
    transfer_bytes: 2048, total_bytes: 51200,
  },
};

globalThis.fetch = async (url) => {
  if (url === "/api/platform/vcs/progress") {
    return { ok: true, status: 200, headers: { get: () => "application/json" }, json: async () => progressPayload };
  }
  return { ok: true, status: 200, headers: { get: () => "application/json" }, json: async () => ({ ok: true }) };
};

function findNodes(node, pred, out = []) {
  if (!node || typeof node !== "object") return out;
  if (pred(node)) out.push(node);
  if (Array.isArray(node.children)) for (const c of node.children) findNodes(c, pred, out);
  return out;
}

const root = process.argv[1];
const { VcsSyncView } = await import(pathToFileURL(path.join(root, "static/js/views/vcs_sync_view.js")).href);

const view = new VcsSyncView();
view.statusData = {
  config: {
    enabled: false, provider: "git", repo_url: "https://git.corp/team/dw.git",
    branch: "release/q4", remote_path: "", auth_mode: "none",
    auto_sync_enabled: true, auto_commit_interval_minutes: 15, auto_pull_on_startup: true,
    include_metadata_cache: true, conflict_strategy: "merge_newer", ssl_verify: true,
  },
  state: {
    status: "disabled", busy: false, tracked_rel_path: "", effective_branch: "release/q4",
    discovered_workspaces: [],
  },
  tools: { git: { available: true, version: "git 2.50" }, svn: { available: true, version: "svn 1.14" } },
  recent_events: [],
};
view._syncDraftFromStatus(view.statusData, { force: true });
view.render();

const previewEl = findNodes(view.root, (n) => (n.className || "").includes("vcs-branch-preview"))[0];
if (!previewEl || !previewEl.textContent.includes("release_q4/release_q4.dataog.json")) {
  throw new Error("Expected Git branch preview release_q4/release_q4.dataog.json, got: " + previewEl?.textContent);
}

// 切换至 SVN 并验证分支推导与输入不丢焦点
const branchInputs = findNodes(view.root, (n) => n.tagName === "INPUT" && String(n.getAttribute("placeholder") || "").includes("默认分支"));
if (branchInputs.length < 1) {
  throw new Error("Expected branch input in overview form");
}
view.draft.provider = "svn";
view.draft.repo_url = "https://svn.corp/repo/branches/feat-x";
view.draft.branch = "";
view.render();
const svnPreview = findNodes(view.root, (n) => (n.className || "").includes("vcs-branch-preview"))[0];
if (!svnPreview || !svnPreview.textContent.includes("feat-x/feat-x.dataog.json")) {
  throw new Error("Expected SVN derived branch preview feat-x/feat-x.dataog.json, got: " + svnPreview?.textContent);
}

const bInp = findNodes(
  view.root,
  (n) =>
    n.tagName === "INPUT" &&
    String(n.getAttribute("placeholder") || "").includes("留空") &&
    String(n.getAttribute("placeholder") || "").includes("trunk")
)[0];
globalThis.document.activeElement = bInp;
bInp.value = "team-2026";
bInp.dispatch("input");
if (!svnPreview.textContent.includes("team-2026/team-2026.dataog.json") || globalThis.document.activeElement !== bInp) {
  throw new Error("Branch input did not update preview in-place cleanly");
}
// 兼容旧单文件模式预览文案
view.draft.remote_path = "legacy/custom.dataog.db";
view._updateBranchPreviewInPlace();
if (!svnPreview.textContent.includes("legacy/custom.dataog.db")) {
  throw new Error("Expected legacy pinned file preview, got: " + svnPreview.textContent);
}
view.draft.remote_path = "";
globalThis.document.activeElement = null;

// 验证进度轮询与 SVG 环形进度卡片渲染及停止清理（含 stale token 防复现）
view._startProgressPoller("同步测试");
await new Promise((r) => setTimeout(r, 420));
const cards = findNodes(view.root, (n) => (n.className || "").includes("vcs-progress-card"));
const svgs = findNodes(view.root, (n) => n.tagName === "SVG" && (n.getAttribute("class") || "").includes("vcs-progress-svg"));
if (cards.length !== 1 || svgs.length !== 1) {
  throw new Error(`Expected 1 progress card and 1 SVG ring, got cards=${cards.length}, svgs=${svgs.length}`);
}
if (!cards[0].textContent.includes("62%") || !cards[0].textContent.includes("2/19") || !cards[0].textContent.includes("跳过 17 未改动")) {
  throw new Error("Unexpected progress card content: " + cards[0].textContent);
}
view._stopProgressPoller();
await new Promise((r) => setTimeout(r, 420));
if (view.liveProgress !== null || findNodes(view.root, (n) => (n.className || "").includes("vcs-progress-card")).length !== 0) {
  throw new Error("Progress card was not cleared cleanly on stop");
}

view.destroy();
console.log("NODE_PROGRESS_CARD_OK");
"""
        proc = subprocess.run(
            ["node", "--input-type=module", "-e", node_script, project_root],
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(proc.returncode, 0, f"Node UI check failed:\nSTDOUT:{proc.stdout}\nSTDERR:{proc.stderr}")
        self.assertIn("NODE_PROGRESS_CARD_OK", proc.stdout)

    def test_git_concurrent_sync_merges_migration_change_logs_and_checkpoints(self) -> None:
        """真实 Git 双客户端并发同步：自动合并双方落标变更日志、Checkpoint 还原点及回滚状态并双向收敛."""
        if not shutil.which("git"):
            self.skipTest("git CLI 不可用")

        with tempfile.TemporaryDirectory() as tmp:
            bare_repo = _init_bare_git_repo(os.path.join(tmp, "collab_logs.git"))
            app_a = create_app(private_root=os.path.join(tmp, "git_logs_va"))
            app_b = create_app(private_root=os.path.join(tmp, "git_logs_vb"))
            ctx_a: PlatformContext = app_a.state.platform_ctx
            ctx_b: PlatformContext = app_b.state.platform_ctx
            _activate_ctx(ctx_a)
            _activate_ctx(ctx_b)
            cli_a, cli_b = TestClient(app_a), TestClient(app_b)

            try:
                # 1. Client A 初始化基础变更日志与还原点并推送
                ctx_a.connection_hub.save_profile(
                    {
                        "connection_id": "conn-git-dws",
                        "name": "Git共享DWS",
                        "db_type": "DWS",
                        "host": "10.88.2.10",
                        "port": 8000,
                        "dbname": "dw_logs",
                        "user": "u1",
                        "password": "GitSecretPassword!",
                    }
                )
                with ctx_a.store.module_db("workspace") as wa:
                    wa.execute(
                        """
                        INSERT INTO migration_change_logs (
                            id, change_uid, batch_id, event_type, status,
                            connection_id, connection_name, db_type, schema_name, table_name,
                            before_col_name, before_col_type, after_col_name, after_col_type,
                            risk_level, risk_rank, strategy, created_at
                        ) VALUES (
                            1, 'chg_base_1', 'b0', 'MIGRATION', 'APPLIED',
                            'conn-git-dws', 'Git共享DWS', 'DWS', 'dwd', 't_base',
                            'c0', 'varchar(16)', 'c1', 'varchar(32)',
                            'L1', 1, 'DIRECT_ALTER', '2026-12-07 09:00:00'
                        )
                        """
                    )
                    wa.execute(
                        """
                        INSERT INTO migration_checkpoints (
                            id, checkpoint_uid, name, description, connection_id, connection_name,
                            anchor_log_id, auto_created, created_at
                        ) VALUES (
                            1, 'cp_base_1', '初始基准点', '', 'conn-git-dws', 'Git共享DWS',
                            1, 0, '2026-12-07 09:01:00'
                        )
                        """
                    )
                r_init = cli_a.put(
                    "/api/platform/vcs/config",
                    json={"enabled": True, "provider": "git", "repo_url": bare_repo, "sync_immediately": True},
                )
                self.assertEqual(r_init.status_code, 200, r_init.text)

                # 2. Client B 拉取初始版本
                r_pull = cli_b.put(
                    "/api/platform/vcs/config",
                    json={"enabled": True, "provider": "git", "repo_url": bare_repo, "sync_immediately": True},
                )
                self.assertEqual(r_pull.status_code, 200, r_pull.text)

                # 3. 并发演进：A 回滚 chg_base_1 并新增 chg_a_2 + cp_a；B 本地新增 chg_b_2 + cp_b
                with ctx_a.store.module_db("workspace") as wa:
                    wa.execute(
                        """
                        INSERT INTO migration_change_logs (
                            id, change_uid, batch_id, event_type, status,
                            connection_id, connection_name, db_type, schema_name, table_name,
                            before_col_name, before_col_type, after_col_name, after_col_type,
                            risk_level, risk_rank, strategy, rollback_of_change_id, note, created_at
                        ) VALUES (
                            2, 'chg_base_rb_a', '', 'ROLLBACK', 'APPLIED',
                            'conn-git-dws', 'Git共享DWS', 'DWS', 'dwd', 't_base',
                            'c1', 'varchar(32)', 'c0', 'varchar(16)',
                            'L4', 4, 'REVERSE_ALTER', 1, 'A 回滚基准', '2026-12-07 10:00:00'
                        )
                        """
                    )
                    wa.execute(
                        """
                        UPDATE migration_change_logs
                        SET status = 'ROLLED_BACK', rolled_back_by_id = 2, rolled_back_at = '2026-12-07 10:00:00'
                        WHERE id = 1
                        """
                    )
                    wa.execute(
                        """
                        INSERT INTO migration_change_logs (
                            id, change_uid, batch_id, event_type, status,
                            connection_id, connection_name, db_type, schema_name, table_name,
                            before_col_name, before_col_type, after_col_name, after_col_type,
                            risk_level, risk_rank, strategy, created_at
                        ) VALUES (
                            3, 'chg_a_2', 'ba', 'MIGRATION', 'APPLIED',
                            'conn-git-dws', 'Git共享DWS', 'DWS', 'dwd', 't_a',
                            'a_old', 'varchar(10)', 'a_new', 'varchar(20)',
                            'L1', 1, 'DIRECT_ALTER', '2026-12-07 10:02:00'
                        )
                        """
                    )
                    wa.execute(
                        """
                        INSERT INTO migration_checkpoints (
                            id, checkpoint_uid, name, description, connection_id, connection_name,
                            anchor_log_id, auto_created, created_at
                        ) VALUES (
                            2, 'cp_a', 'A还原点', '', 'conn-git-dws', 'Git共享DWS',
                            3, 0, '2026-12-07 10:03:00'
                        )
                        """
                    )
                r_ca = cli_a.post("/api/platform/vcs/commit", json={"message": "A 回滚并新增日志", "force": True})
                self.assertEqual(r_ca.status_code, 200, r_ca.text)

                with ctx_b.store.module_db("workspace") as wb:
                    wb.execute(
                        """
                        INSERT INTO migration_change_logs (
                            id, change_uid, batch_id, event_type, status,
                            connection_id, connection_name, db_type, schema_name, table_name,
                            before_col_name, before_col_type, after_col_name, after_col_type,
                            risk_level, risk_rank, strategy, created_at
                        ) VALUES (
                            2, 'chg_b_2', 'bb', 'MIGRATION', 'APPLIED',
                            'conn-git-dws', 'Git共享DWS', 'DWS', 'dwd', 't_b',
                            'b_old', 'varchar(10)', 'b_new', 'varchar(20)',
                            'L1', 1, 'DIRECT_ALTER', '2026-12-07 10:05:00'
                        )
                        """
                    )
                    wb.execute(
                        """
                        INSERT INTO migration_checkpoints (
                            id, checkpoint_uid, name, description, connection_id, connection_name,
                            anchor_log_id, auto_created, created_at
                        ) VALUES (
                            2, 'cp_b', 'B还原点', '', 'conn-git-dws', 'Git共享DWS',
                            2, 0, '2026-12-07 10:06:00'
                        )
                        """
                    )

                # 4. B 执行同步 -> merged_and_committed；A 再同步拉取收敛
                r_sb = cli_b.post("/api/platform/vcs/sync")
                self.assertEqual(r_sb.status_code, 200, r_sb.text)
                b_sync = r_sb.json()["sync_result"]
                self.assertEqual(b_sync["action"], "merged_and_committed")

                r_sa = cli_a.post("/api/platform/vcs/sync")
                self.assertEqual(r_sa.status_code, 200, r_sa.text)
                self.assertEqual(r_sa.json()["sync_result"]["action"], "pulled")

                for ctx_chk in (ctx_a, ctx_b):
                    with ctx_chk.store.module_db("workspace") as wc:
                        logs = {
                            r["change_uid"]: dict(r)
                            for r in wc.execute("SELECT * FROM migration_change_logs").fetchall()
                        }
                        cps = {
                            r["checkpoint_uid"]: dict(r)
                            for r in wc.execute("SELECT * FROM migration_checkpoints").fetchall()
                        }
                    self.assertEqual(set(logs.keys()), {"chg_base_1", "chg_base_rb_a", "chg_a_2", "chg_b_2"})
                    self.assertEqual(set(cps.keys()), {"cp_base_1", "cp_a", "cp_b"})
                    self.assertEqual(logs["chg_base_1"]["status"], "ROLLED_BACK")
                    self.assertEqual(logs["chg_base_1"]["rolled_back_by_id"], logs["chg_base_rb_a"]["id"])
                    self.assertEqual(logs["chg_base_rb_a"]["rollback_of_change_id"], logs["chg_base_1"]["id"])
                    self.assertEqual(cps["cp_base_1"]["anchor_log_id"], logs["chg_base_1"]["id"])
                    self.assertEqual(cps["cp_a"]["anchor_log_id"], logs["chg_a_2"]["id"])
                    self.assertEqual(cps["cp_b"]["anchor_log_id"], logs["chg_b_2"]["id"])
            finally:
                ctx_a.close()
                ctx_b.close()

    def test_svn_concurrent_sync_merges_migration_change_logs_and_checkpoints(self) -> None:
        """SVN 分支同名分片并发同步：完整合并双方落标变更日志与 Checkpoint 并双向收敛."""
        with tempfile.TemporaryDirectory() as tmp:
            svn_store = os.path.join(tmp, "svn_logs_store")
            os.makedirs(svn_store, exist_ok=True)
            svn_shim = _create_svn_shim_executable(tmp, svn_store)
            svn_url = "https://svn.company.local/svn/dataog/branches/logs-collab"

            app_a = create_app(private_root=os.path.join(tmp, "svn_logs_va"))
            app_b = create_app(private_root=os.path.join(tmp, "svn_logs_vb"))
            ctx_a: PlatformContext = app_a.state.platform_ctx
            ctx_b: PlatformContext = app_b.state.platform_ctx
            _activate_ctx(ctx_a)
            _activate_ctx(ctx_b)
            cli_a, cli_b = TestClient(app_a), TestClient(app_b)

            try:
                ctx_a.connection_hub.save_profile(
                    {
                        "connection_id": "conn-svn-logs",
                        "name": "SVN共享DWS",
                        "db_type": "DWS",
                        "host": "10.88.3.10",
                        "port": 8000,
                        "dbname": "dw_svn_logs",
                        "user": "u1",
                        "password": "SvnSecretPassword!",
                    }
                )
                with ctx_a.store.module_db("workspace") as wa:
                    wa.execute(
                        """
                        INSERT INTO migration_change_logs (
                            id, change_uid, batch_id, event_type, status,
                            connection_id, connection_name, db_type, schema_name, table_name,
                            before_col_name, before_col_type, after_col_name, after_col_type,
                            risk_level, risk_rank, strategy, created_at
                        ) VALUES (
                            1, 'chg_svn_base', 'sb0', 'MIGRATION', 'APPLIED',
                            'conn-svn-logs', 'SVN共享DWS', 'DWS', 'dwd', 't_svn',
                            's0', 'varchar(16)', 's1', 'varchar(32)',
                            'L1', 1, 'DIRECT_ALTER', '2026-12-07 09:00:00'
                        )
                        """
                    )
                r1 = cli_a.put(
                    "/api/platform/vcs/config",
                    json={
                        "enabled": True,
                        "provider": "svn",
                        "repo_url": svn_url,
                        "auth_mode": "password",
                        "username": "u_a",
                        "password": "PassA!123",
                        "cli_path": svn_shim,
                        "sync_immediately": True,
                    },
                )
                self.assertEqual(r1.status_code, 200, r1.text)

                r2 = cli_b.put(
                    "/api/platform/vcs/config",
                    json={
                        "enabled": True,
                        "provider": "svn",
                        "repo_url": svn_url,
                        "auth_mode": "password",
                        "username": "u_b",
                        "password": "PassB!123",
                        "cli_path": svn_shim,
                        "sync_immediately": True,
                    },
                )
                self.assertEqual(r2.status_code, 200, r2.text)

                # A 新增日志 + Checkpoint 并提交；B 本地并发新增日志 + Checkpoint
                with ctx_a.store.module_db("workspace") as wa:
                    wa.execute(
                        """
                        INSERT INTO migration_change_logs (
                            id, change_uid, batch_id, event_type, status,
                            connection_id, connection_name, db_type, schema_name, table_name,
                            before_col_name, before_col_type, after_col_name, after_col_type,
                            risk_level, risk_rank, strategy, created_at
                        ) VALUES (
                            2, 'chg_svn_a', 'sa', 'MIGRATION', 'APPLIED',
                            'conn-svn-logs', 'SVN共享DWS', 'DWS', 'dwd', 't_svn_a',
                            'sa0', 'varchar(10)', 'sa1', 'varchar(20)',
                            'L1', 1, 'DIRECT_ALTER', '2026-12-07 10:00:00'
                        )
                        """
                    )
                    wa.execute(
                        """
                        INSERT INTO migration_checkpoints (
                            id, checkpoint_uid, name, description, connection_id, connection_name,
                            anchor_log_id, auto_created, created_at
                        ) VALUES (
                            1, 'cp_svn_a', 'SVN_A点', '', 'conn-svn-logs', 'SVN共享DWS',
                            2, 0, '2026-12-07 10:01:00'
                        )
                        """
                    )
                r_ca = cli_a.post("/api/platform/vcs/commit", json={"message": "SVN A 提交日志", "force": True})
                self.assertEqual(r_ca.status_code, 200, r_ca.text)

                with ctx_b.store.module_db("workspace") as wb:
                    wb.execute(
                        """
                        INSERT INTO migration_change_logs (
                            id, change_uid, batch_id, event_type, status,
                            connection_id, connection_name, db_type, schema_name, table_name,
                            before_col_name, before_col_type, after_col_name, after_col_type,
                            risk_level, risk_rank, strategy, created_at
                        ) VALUES (
                            2, 'chg_svn_b', 'sb', 'MIGRATION', 'APPLIED',
                            'conn-svn-logs', 'SVN共享DWS', 'DWS', 'dwd', 't_svn_b',
                            'sb0', 'varchar(10)', 'sb1', 'varchar(20)',
                            'L1', 1, 'DIRECT_ALTER', '2026-12-07 10:05:00'
                        )
                        """
                    )
                    wb.execute(
                        """
                        INSERT INTO migration_checkpoints (
                            id, checkpoint_uid, name, description, connection_id, connection_name,
                            anchor_log_id, auto_created, created_at
                        ) VALUES (
                            1, 'cp_svn_b', 'SVN_B点', '', 'conn-svn-logs', 'SVN共享DWS',
                            2, 0, '2026-12-07 10:06:00'
                        )
                        """
                    )

                r_sb = cli_b.post("/api/platform/vcs/sync")
                self.assertEqual(r_sb.status_code, 200, r_sb.text)
                self.assertEqual(r_sb.json()["sync_result"]["action"], "merged_and_committed")

                r_sa = cli_a.post("/api/platform/vcs/sync")
                self.assertEqual(r_sa.status_code, 200, r_sa.text)
                self.assertEqual(r_sa.json()["sync_result"]["action"], "pulled")

                for ctx_chk in (ctx_a, ctx_b):
                    with ctx_chk.store.module_db("workspace") as wc:
                        logs = {
                            r["change_uid"]: dict(r)
                            for r in wc.execute("SELECT * FROM migration_change_logs").fetchall()
                        }
                        cps = {
                            r["checkpoint_uid"]: dict(r)
                            for r in wc.execute("SELECT * FROM migration_checkpoints").fetchall()
                        }
                    self.assertEqual(set(logs.keys()), {"chg_svn_base", "chg_svn_a", "chg_svn_b"})
                    self.assertEqual(set(cps.keys()), {"cp_svn_a", "cp_svn_b"})
                    self.assertEqual(cps["cp_svn_a"]["anchor_log_id"], logs["chg_svn_a"]["id"])
                    self.assertEqual(cps["cp_svn_b"]["anchor_log_id"], logs["chg_svn_b"]["id"])
            finally:
                ctx_a.close()
                ctx_b.close()

    def test_svn_unversioned_leftover_recovery_crlf_tolerance_and_force_repair(self) -> None:
        """SVN 未纳管残留自动清理、防漏交提升、Windows CRLF 行尾兼容及残缺远端强制修复回归验证."""
        from core.platform.vcs_sync.sharded_bundle import (
            diff_and_apply_bundle_to_worktree,
            load_sharded_bundle_from_directory,
            reconstruct_workspace_bytes_from_shards,
        )

        with tempfile.TemporaryDirectory() as tmp:
            svn_store = os.path.join(tmp, "svn_repair_store")
            os.makedirs(svn_store, exist_ok=True)
            svn_shim = _create_svn_shim_executable(tmp, svn_store)
            svn_url = "https://svn.company.local/svn/project/team_sync"

            app_a = create_app(private_root=os.path.join(tmp, "svn_rep_va"))
            app_b = create_app(private_root=os.path.join(tmp, "svn_rep_vb"))
            app_c = create_app(private_root=os.path.join(tmp, "svn_rep_vc"))
            ctx_a: PlatformContext = app_a.state.platform_ctx
            ctx_b: PlatformContext = app_b.state.platform_ctx
            ctx_c: PlatformContext = app_c.state.platform_ctx
            _activate_ctx(ctx_a)
            _activate_ctx(ctx_b)
            _activate_ctx(ctx_c)
            cli_a, cli_b, cli_c = TestClient(app_a), TestClient(app_b), TestClient(app_c)

            try:
                # 1. Client A 首次推送 r1（仅 1 条标准）
                ctx_a.standard_catalog.upsert_item(
                    {"std_code": "STD_BASE_1", "cn_name": "基础标准", "en_abbr": "base1"}
                )
                r1 = cli_a.put(
                    "/api/platform/vcs/config",
                    json={
                        "enabled": True,
                        "provider": "svn",
                        "repo_url": svn_url,
                        "auth_mode": "password",
                        "username": "alice_svn",
                        "password": "AlicePass!1",
                        "cli_path": svn_shim,
                        "sync_immediately": True,
                    },
                )
                self.assertEqual(r1.status_code, 200, r1.text)
                self.assertEqual(r1.json()["state"]["tracked_rel_path"], "trunk/trunk.dataog.json")

                # 2. Client A 新增多条不同分桶标准 + 绑标（产生全新分片文件），并故意制造一次过时工作副本引发 VcsPushConflictError 自动重试
                ctx_a.connection_hub.save_profile(
                    {
                        "connection_id": "conn-rep-dws",
                        "name": "测试库",
                        "db_type": "DWS",
                        "host": "10.0.0.1",
                        "port": 8000,
                        "dbname": "dw",
                    }
                )
                for i in range(1, 22):
                    ctx_a.standard_catalog.upsert_item(
                        {"std_code": f"STD_NEW_{i:02d}", "cn_name": f"新增标准{i}", "en_abbr": f"n{i}"}
                    )
                ctx_a.standard_catalog.upsert_field_bindings(
                    "conn-rep-dws",
                    [{"schema_name": "dwd", "table_name": "t_new", "column_name": "c1", "std_code": "STD_NEW_01"}],
                )

                # 在 A 的工作副本中先手工落入一个未纳管残片，并模拟上次提交失败留下的未纳管目录 + 旧版本号冲突
                cfg_a = ctx_a.vcs_sync_hub._load_config()
                be_a = ctx_a.vcs_sync_hub._build_backend(cfg_a)
                # 先在工作副本写入新分片但不提交（模拟提交中途崩溃或冲突回退后留在磁盘的 unversioned 分片）
                ctx_a.vcs_sync_hub._write_sharded_bundle_to_worktree(
                    be_a,
                    workspace_id="ws-default",
                    bundle_name="trunk",
                    bundle_dir="trunk",
                    branch_name="trunk",
                    include_metadata_cache=True,
                    content_digest="dummy",
                    force_commit=True,
                )
                # 验证：即使直接调用 _write_sharded_bundle_to_worktree，未纳管分片也会被 list_untracked_rel_paths 提升为 added
                diff_untracked, _ = ctx_a.vcs_sync_hub._write_sharded_bundle_to_worktree(
                    be_a,
                    workspace_id="ws-default",
                    bundle_name="trunk",
                    bundle_dir="trunk",
                    branch_name="trunk",
                    include_metadata_cache=True,
                    content_digest="dummy",
                    force_commit=False,
                )
                self.assertTrue(
                    any(p.startswith("trunk/bindings/") for p in diff_untracked.added),
                    f"未纳管分片应被强制提升至 added，避免漏交: {diff_untracked}",
                )

                # 现在执行完整同步：ensure_synced_worktree 清理未纳管残留 -> 完整提交全部新分片（含 >20 个目标走 --targets）
                r2 = cli_a.post("/api/platform/vcs/sync")
                self.assertEqual(r2.status_code, 200, r2.text)

                # 3. 全新客户端 B 从同一 SVN 同步：所有新分片齐全，100% 无损同步
                rb = cli_b.put(
                    "/api/platform/vcs/config",
                    json={
                        "enabled": True,
                        "provider": "svn",
                        "repo_url": svn_url,
                        "auth_mode": "password",
                        "username": "bob_svn",
                        "password": "BobPass!2",
                        "cli_path": svn_shim,
                        "sync_immediately": True,
                    },
                )
                self.assertEqual(rb.status_code, 200, rb.text)
                self.assertIsNotNone(ctx_b.standard_catalog.get_item("STD_NEW_21"))
                b_bind = ctx_b.standard_catalog.get_table_field_bindings("conn-rep-dws", "dwd", "t_new")
                self.assertEqual(b_bind.get("c1", {}).get("std_code"), "STD_NEW_01")

                # 4. 模拟 Windows svn:eol-style=native / Git autocrlf 将分片全部转为 CRLF -> 仍通过 SHA-256 校验且无虚报改动
                crlf_dir = os.path.join(tmp, "crlf_bundle")
                shutil.copytree(os.path.join(svn_store, "revs", "r2", "trunk"), crlf_dir)
                for cur_r, _ds, fns in os.walk(crlf_dir):
                    for fn in fns:
                        fp = os.path.join(cur_r, fn)
                        with open(fp, "rb") as fh:
                            raw_b = fh.read()
                        with open(fp, "wb") as fh:
                            fh.write(raw_b.replace(b"\n", b"\r\n"))
                fmap, man = load_sharded_bundle_from_directory(crlf_dir, "trunk.dataog.json")
                rebuilt = reconstruct_workspace_bytes_from_shards(fmap, man, tmp_dir=tmp)
                self.assertTrue(rebuilt.startswith(b"SQLite format 3\x00"))
                # 验证 diff_and_apply_bundle_to_worktree 对比 CRLF 磁盘文件时零虚报改动
                crlf_wt = os.path.join(tmp, "crlf_wt")
                shutil.copytree(crlf_dir, os.path.join(crlf_wt, "trunk"))
                # fmap 已归一化为 LF，用原始 LF 清单替换
                fmap["trunk.dataog.json"] = fmap["trunk.dataog.json"].replace(b"\r\n", b"\n")
                crlf_diff = diff_and_apply_bundle_to_worktree(crlf_wt, "trunk", fmap, write_changes=False)
                self.assertFalse(crlf_diff.has_changes, f"CRLF 行尾不应触发虚报改动: {crlf_diff}")

                # 5. 模拟历史旧版导致远端 SVN 缺少一个分片文件 -> 普通同步报具体根因 + 修复提示；上传者强制提交一键修复 -> 客户端 C 正常同步
                r2_bindings_dir = os.path.join(svn_store, "revs", "r2", "trunk", "bindings")
                binding_files = [f for f in os.listdir(r2_bindings_dir) if f.endswith(".jsonl")]
                self.assertTrue(binding_files)
                os.remove(os.path.join(r2_bindings_dir, binding_files[0]))

                rc_fail = cli_c.put(
                    "/api/platform/vcs/config",
                    json={
                        "enabled": True,
                        "provider": "svn",
                        "repo_url": svn_url,
                        "auth_mode": "password",
                        "username": "carol_svn",
                        "password": "CarolPass!3",
                        "cli_path": svn_shim,
                        "sync_immediately": True,
                    },
                )
                self.assertEqual(rc_fail.status_code, 400)
                self.assertIn("分片文件缺失", rc_fail.text)
                self.assertIn("立即强制提交", rc_fail.text)

                # 上传者 A 执行强制提交自动补全远端缺失分片
                ra_repair = cli_a.post(
                    "/api/platform/vcs/commit",
                    json={"message": "补全修复远端分片", "force": True},
                )
                self.assertEqual(ra_repair.status_code, 200, ra_repair.text)

                # 客户端 C 再次同步立即恢复成功
                rc_ok = cli_c.post("/api/platform/vcs/sync")
                self.assertEqual(rc_ok.status_code, 200, rc_ok.text)
                self.assertIsNotNone(ctx_c.standard_catalog.get_item("STD_NEW_21"))
                c_bind = ctx_c.standard_catalog.get_table_field_bindings("conn-rep-dws", "dwd", "t_new")
                self.assertEqual(c_bind.get("c1", {}).get("std_code"), "STD_NEW_01")
            finally:
                ctx_a.close()
                ctx_b.close()
                ctx_c.close()

    def test_svn_default_branch_avoids_duplicate_folder_and_frontend_preview_via_node(self) -> None:
        """SVN 普通同步目录 URL 默认使用 trunk 分支名（绝不套娃创建同名子目录），且支持自定义分支名与前端实时预览一致."""
        from core.platform.vcs_sync.sharded_bundle import (
            derive_svn_branch_name,
            resolve_branch_bundle_layout,
        )

        # 1. 后端纯函数验证
        self.assertEqual(derive_svn_branch_name("https://svn.company.local/svn/project/my_sync_dir"), "trunk")
        self.assertEqual(derive_svn_branch_name("https://svn.company.local/svn/project/数据落标同步"), "trunk")
        self.assertEqual(derive_svn_branch_name("https://svn.company.local/svn/project/trunk"), "trunk")
        self.assertEqual(derive_svn_branch_name("https://svn.company.local/svn/project/branches/std-2026"), "std-2026")
        self.assertEqual(derive_svn_branch_name("https://svn.company.local/svn/project/tags/v1.0"), "v1.0")

        self.assertEqual(
            resolve_branch_bundle_layout(
                provider="svn",
                repo_url="https://svn.company.local/svn/project/my_sync_dir",
                effective_branch="",
                remote_path="",
            ),
            ("trunk", "trunk", "trunk/trunk.dataog.json"),
        )
        self.assertEqual(
            resolve_branch_bundle_layout(
                provider="svn",
                repo_url="https://svn.company.local/svn/project/my_sync_dir",
                effective_branch="master",
                remote_path="",
            ),
            ("master", "master", "master/master.dataog.json"),
        )

        # 2. 端到端 SVN 测试连接与同步：普通目录 URL 不再自动回填目录名，且同步路径为 trunk/trunk.dataog.json
        with tempfile.TemporaryDirectory() as tmp:
            svn_store = os.path.join(tmp, "svn_branch_store")
            os.makedirs(svn_store, exist_ok=True)
            svn_shim = _create_svn_shim_executable(tmp, svn_store)
            svn_url = "https://svn.company.local/svn/project/my_sync_dir"

            app_a = create_app(private_root=os.path.join(tmp, "svn_br_va"))
            ctx_a: PlatformContext = app_a.state.platform_ctx
            _activate_ctx(ctx_a)
            cli_a = TestClient(app_a)
            try:
                t_res = cli_a.post(
                    "/api/platform/vcs/test",
                    json={
                        "provider": "svn",
                        "repo_url": svn_url,
                        "cli_path": svn_shim,
                    },
                )
                self.assertEqual(t_res.status_code, 200, t_res.text)
                self.assertEqual(t_res.json()["default_branch"], "trunk")
                self.assertEqual(t_res.json()["effective_branch"], "trunk")

                ctx_a.standard_catalog.upsert_item({"std_code": "STD_BR_1", "cn_name": "分支标准", "en_abbr": "b1"})
                s_res = cli_a.put(
                    "/api/platform/vcs/config",
                    json={
                        "enabled": True,
                        "provider": "svn",
                        "repo_url": svn_url,
                        "cli_path": svn_shim,
                        "sync_immediately": True,
                    },
                )
                self.assertEqual(s_res.status_code, 200, s_res.text)
                st = s_res.json()["state"]
                self.assertEqual(st["effective_branch"], "trunk")
                self.assertEqual(st["bundle_dir"], "trunk")
                self.assertEqual(st["tracked_rel_path"], "trunk/trunk.dataog.json")
                self.assertFalse(os.path.exists(os.path.join(svn_store, "revs", "r1", "my_sync_dir")))
                self.assertTrue(os.path.isfile(os.path.join(svn_store, "revs", "r1", "trunk", "trunk.dataog.json")))
            finally:
                ctx_a.close()

        # 3. Node.js 前端实时预览一致性验证
        if not shutil.which("node"):
            return
        project_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        node_script = r"""
import path from "node:path";
import { pathToFileURL } from "node:url";

class FakeNode {
  constructor() { this.parentNode = null; }
}
class FakeText extends FakeNode {
  constructor(t) { super(); this.textContent = String(t ?? ""); }
}
class FakeEl extends FakeNode {
  constructor(tag) {
    super();
    this.tagName = String(tag || "div").toUpperCase();
    this.children = [];
    this.attrs = {};
    this.style = {};
    this.className = "";
    this._text = "";
    this.listeners = {};
    this.value = "";
    this.disabled = false;
  }
  setAttribute(k, v) { this.attrs[k] = String(v); if (k === "class") this.className = String(v); }
  getAttribute(k) { return this.attrs[k]; }
  appendChild(c) { this.children.push(c); c.parentNode = this; return c; }
  replaceChildren(...kids) { this.children = []; for (const k of kids) this.appendChild(k); }
  addEventListener(ev, fn) { (this.listeners[ev] ||= []).push(fn); }
  removeEventListener() {}
  contains(node) { return node === this || this.children.some((c) => c.contains?.(node)); }
  set textContent(v) { this._text = String(v ?? ""); this.children = []; }
  get textContent() { return this.children.length ? this.children.map((c) => c.textContent).join("") : this._text; }
}
globalThis.Node = FakeNode;
globalThis.document = {
  createElement: (t) => new FakeEl(t),
  createElementNS: (_ns, t) => new FakeEl(t),
  createTextNode: (t) => new FakeText(t),
  activeElement: null,
};
globalThis.window = { addEventListener() {}, removeEventListener() {} };
globalThis.localStorage = { getItem: () => null, setItem: () => {} };

function findNodes(node, pred, out = []) {
  if (!node || typeof node !== "object") return out;
  if (pred(node)) out.push(node);
  if (Array.isArray(node.children)) for (const c of node.children) findNodes(c, pred, out);
  return out;
}

const root = process.argv[1];
const { VcsSyncView } = await import(pathToFileURL(path.join(root, "static/js/views/vcs_sync_view.js")).href);
const view = new VcsSyncView();
view.draft.provider = "svn";
view.draft.repo_url = "https://svn.corp/project/my_sync_dir";
view.draft.branch = "";
view.draft.remote_path = "";
view.render();

const prev = findNodes(view.root, (n) => (n.className || "").includes("vcs-branch-preview"))[0];
if (!prev || !prev.textContent.includes("trunk/trunk.dataog.json") || prev.textContent.includes("my_sync_dir")) {
  throw new Error("Expected trunk/trunk.dataog.json without duplicate dir name, got: " + prev?.textContent);
}
view.draft.branch = "master";
view._updateBranchPreviewInPlace();
if (!prev.textContent.includes("master/master.dataog.json")) {
  throw new Error("Expected master/master.dataog.json when custom branch is set, got: " + prev.textContent);
}
view.destroy();
console.log("NODE_SVN_BRANCH_PREVIEW_OK");
"""
        proc = subprocess.run(
            ["node", "--input-type=module", "-e", node_script, project_root],
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(proc.returncode, 0, f"Node UI check failed:\nSTDOUT:{proc.stdout}\nSTDERR:{proc.stderr}")
        self.assertIn("NODE_SVN_BRANCH_PREVIEW_OK", proc.stdout)

    def test_bundled_svn_fallback_priority_redaction_and_end_to_end_sync(self) -> None:
        """验证内置 SVN 探测（DATAOG_BUNDLED_SVN_DIR / 冻结态 _MEIPASS）、系统优先兜底、自定义路径优先级、脱敏与端到端同步."""
        from unittest import mock

        from core.platform.vcs_sync import backends as vcs_backends
        from core.platform.vcs_sync.backends import (
            BUNDLED_SVN_ENV_OVERRIDE,
            _resolve_cli_executable_with_source,
            detect_vcs_tools,
            find_bundled_cli_executable,
        )

        with tempfile.TemporaryDirectory(prefix="dataog_bundled_svn_") as td:
            home = os.path.join(td, "home")
            svn_store = os.path.join(td, "svn_store")
            os.makedirs(svn_store, exist_ok=True)

            # 1. 构造内置 SVN 目录、系统 SVN 目录、自定义 SVN 目录与仅含 TortoiseProc.exe 的图形版目录
            bundled_dir = os.path.join(td, "meipass_root", "vcs_bin", "svn")
            system_dir = os.path.join(td, "sys_bin")
            custom_dir = os.path.join(td, "custom_bin")
            gui_only_dir = os.path.join(td, "TortoiseSVN", "bin")
            for d in (bundled_dir, system_dir, custom_dir, gui_only_dir):
                os.makedirs(d, exist_ok=True)

            shim_src = _create_svn_shim_executable(td, svn_store)
            bundled_svn = os.path.join(bundled_dir, "svn")
            system_svn = os.path.join(system_dir, "svn")
            custom_svn = os.path.join(custom_dir, "svn")
            for dst in (bundled_svn, system_svn, custom_svn):
                shutil.copy2(shim_src, dst)
                os.chmod(dst, 0o755)
            with open(os.path.join(gui_only_dir, "TortoiseProc.exe"), "wb") as fh:
                fh.write(b"MZ_FAKE_GUI")

            # 2. 验证冻结态 sys._MEIPASS/vcs_bin/svn 自动发现
            with mock.patch.dict(os.environ, {BUNDLED_SVN_ENV_OVERRIDE: ""}, clear=False), \
                 mock.patch.object(sys, "frozen", True, create=True), \
                 mock.patch.object(sys, "_MEIPASS", os.path.join(td, "meipass_root"), create=True):
                found_frozen = find_bundled_cli_executable("svn")
                self.assertEqual(found_frozen, os.path.abspath(bundled_svn))
                self.assertIsNone(find_bundled_cli_executable("git"))

            # 3. 验证 DATAOG_BUNDLED_SVN_DIR 覆写 + 无系统 SVN（模拟仅安装 TortoiseSVN 图形版）自动兜底内置 SVN
            real_isfile = os.path.isfile
            sys_paths = {
                "/opt/homebrew/bin/svn",
                "/usr/local/bin/svn",
                "/usr/bin/svn",
                "/opt/local/bin/svn",
            }

            def _fake_isfile_no_sys_svn(p: str) -> bool:
                if str(p) in sys_paths:
                    return False
                return real_isfile(p)

            with mock.patch.dict(os.environ, {BUNDLED_SVN_ENV_OVERRIDE: bundled_dir}, clear=False):
                # (a) 无系统 SVN -> 自动兜底内置 SVN
                with mock.patch.object(vcs_backends.shutil, "which", return_value=None), \
                     mock.patch.object(vcs_backends.os.path, "isfile", side_effect=_fake_isfile_no_sys_svn):
                    exe_b, src_b, err_b = _resolve_cli_executable_with_source("svn", "")
                    self.assertEqual(exe_b, os.path.abspath(bundled_svn))
                    self.assertEqual(src_b, "bundled")
                    self.assertEqual(err_b, "")

                    # 显式传入无效 TortoiseSVN GUI 目录时绝不静默降级，同时保留原诊断关键词并给出清空使用内置提示
                    exe_bad, src_bad, err_bad = _resolve_cli_executable_with_source("svn", gui_only_dir)
                    self.assertIsNone(exe_bad)
                    self.assertEqual(src_bad, "")
                    self.assertIn("command line client tools", err_bad)
                    self.assertIn("TortoiseSVN", err_bad)
                    self.assertIn("程序内置 SVN", err_bad)

                    # detect_vcs_tools 返回 source="bundled", bundled=True，且严禁暴露物理路径
                    tools = detect_vcs_tools(force_refresh=True)
                    svn_info = tools["svn"]
                    self.assertTrue(svn_info["available"])
                    self.assertEqual(svn_info["source"], "bundled")
                    self.assertTrue(svn_info["bundled"])
                    self.assertIn("内置", svn_info["message"])
                    self.assertNotIn(td, svn_info["message"])
                    self.assertNotIn("vcs_bin", svn_info["message"])

                    # 端到端 VcsSyncHub 闭环：留空 cli_path 自动通过内置 SVN 完成 detect-tool / test / save_config / force_commit
                    ctx = PlatformContext(private_root=home)
                    try:
                        _activate_ctx(ctx)
                        cli = TestClient(create_app(ctx=ctx))
                        r_det = cli.post("/api/platform/vcs/detect-tool", json={"provider": "svn", "cli_path": ""})
                        self.assertEqual(r_det.status_code, 200)
                        det_tool = r_det.json()["tool"]
                        self.assertTrue(det_tool["available"])
                        self.assertEqual(det_tool["source"], "bundled")
                        self.assertTrue(det_tool["bundled"])
                        self.assertNotIn(td, det_tool["message"])

                        r_test = cli.post(
                            "/api/platform/vcs/test",
                            json={"provider": "svn", "repo_url": "https://svn.company.local/svn/dataog", "cli_path": ""},
                        )
                        self.assertEqual(r_test.status_code, 200, r_test.text)
                        self.assertTrue(r_test.json()["ok"])

                        r_save = cli.put(
                            "/api/platform/vcs/config",
                            json={
                                "enabled": True,
                                "provider": "svn",
                                "repo_url": "https://svn.company.local/svn/dataog",
                                "cli_path": "",
                                "sync_immediately": True,
                            },
                        )
                        self.assertEqual(r_save.status_code, 200, r_save.text)
                        self.assertTrue(r_save.json()["tools"]["svn"]["bundled"])

                        r_commit = cli.post(
                            "/api/platform/vcs/commit",
                            json={"message": "使用内置 SVN 兜底提交", "force": True},
                        )
                        self.assertEqual(r_commit.status_code, 200, r_commit.text)
                        self.assertTrue(r_commit.json()["ok"])
                    finally:
                        ctx.close()

                # (b) 优先级：system 优先于 bundled，custom 优先于 system
                with mock.patch.object(vcs_backends.shutil, "which", return_value=system_svn):
                    exe_sys, src_sys, _ = _resolve_cli_executable_with_source("svn", "")
                    self.assertEqual(exe_sys, system_svn)
                    self.assertEqual(src_sys, "system")

                    exe_cus, src_cus, _ = _resolve_cli_executable_with_source("svn", custom_dir)
                    self.assertEqual(exe_cus, os.path.abspath(custom_svn))
                    self.assertEqual(src_cus, "custom")

            # 4. Node.js 前端渲染校验：tools.svn.bundled=true 时显示「SVN 内置已就绪」与 handleDetectTool 文案
            if shutil.which("node"):
                project_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
                node_script = r"""
import path from "node:path";
import { pathToFileURL } from "node:url";

class FakeNode {}
class FakeText extends FakeNode {
  constructor(t) { super(); this.textContent = String(t ?? ""); }
}
class FakeEl extends FakeNode {
  constructor(tag) {
    super();
    this.tagName = String(tag || "div").toUpperCase();
    this.children = [];
    this.attrs = {};
    this.style = {};
    this.className = "";
    this._text = "";
    this.listeners = {};
    this.value = "";
    this.disabled = false;
  }
  setAttribute(k, v) { this.attrs[k] = String(v); if (k === "class") this.className = String(v); }
  getAttribute(k) { return this.attrs[k]; }
  appendChild(c) { this.children.push(c); c.parentNode = this; return c; }
  replaceChildren(...kids) { this.children = []; for (const k of kids) this.appendChild(k); }
  addEventListener(ev, fn) { (this.listeners[ev] ||= []).push(fn); }
  removeEventListener() {}
  contains(node) { return node === this || this.children.some((c) => c.contains?.(node)); }
  set textContent(v) { this._text = String(v ?? ""); this.children = []; }
  get textContent() { return this.children.length ? this.children.map((c) => c.textContent).join("") : this._text; }
}
globalThis.Node = FakeNode;
globalThis.document = {
  createElement: (t) => new FakeEl(t),
  createElementNS: (_ns, t) => new FakeEl(t),
  createTextNode: (t) => new FakeText(t),
  activeElement: null,
};
globalThis.window = { addEventListener() {}, removeEventListener() {} };
globalThis.localStorage = { getItem: () => null, setItem: () => {} };

const root = process.argv[1];
const { VcsSyncView } = await import(pathToFileURL(path.join(root, "static/js/views/vcs_sync_view.js")).href);
const view = new VcsSyncView();
view.draft.provider = "svn";
view.statusData = {
  config: { ...view.draft },
  state: { status: "disabled" },
  tools: {
    git: { available: true, version: "git 2.45", source: "system", bundled: false, message: "git 2.45" },
    svn: { available: true, version: "1.15.0", source: "bundled", bundled: true, message: "程序内置 SVN 1.15.0（免额外安装命令行工具）" },
  },
  recent_events: [],
};
view.render();
const allText = view.root.textContent;
if (!allText.includes("SVN 内置已就绪")) {
  throw new Error("Expected 'SVN 内置已就绪' in rendered VcsSyncView, got: " + allText.slice(0, 300));
}
view.destroy();
console.log("NODE_BUNDLED_SVN_UI_OK");
"""
                proc = subprocess.run(
                    ["node", "--input-type=module", "-e", node_script, project_root],
                    capture_output=True,
                    text=True,
                    timeout=30,
                )
                self.assertEqual(proc.returncode, 0, f"Node UI check failed:\nSTDOUT:{proc.stdout}\nSTDERR:{proc.stderr}")
                self.assertIn("NODE_BUNDLED_SVN_UI_OK", proc.stdout)

    def test_build_exe_bundled_svn_extraction_pruning_and_verification(self) -> None:
        """验证 build_exe 内置 SVN 的 SHA-256 强校验、18 文件白名单裁剪、Zip-Slip 拦截与完整性核验."""
        import hashlib
        import io
        import zipfile

        import build_exe

        def _make_svn_zip(
            *,
            skip_binary: str = "",
            include_licenses: bool = True,
            extra_entries: dict[str, bytes] | None = None,
        ) -> bytes:
            buf = io.BytesIO()
            with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
                for fname in sorted(build_exe.BUNDLED_SVN_REQUIRED_BINARIES):
                    if fname == skip_binary:
                        continue
                    zf.writestr(f"bin/{fname}", f"MZ_FAKE_{fname}".encode("utf-8"))
                # 应被裁剪剔除的无关服务端 exe 与未引用 C++ DLL
                for prunable in ("svnadmin.exe", "svnserve.exe", "msvcp140.dll", "concrt140.dll"):
                    zf.writestr(f"bin/{prunable}", b"PRUNE_ME")
                if include_licenses:
                    zf.writestr("Licenses/Apache Subversion License.txt", b"Apache License 2.0")
                    zf.writestr("Licenses/Apache Subversion Notice.txt", b"Apache Subversion Notice")
                for k, v in (extra_entries or {}).items():
                    zf.writestr(k, v)
            return buf.getvalue()

        with tempfile.TemporaryDirectory(prefix="dataog_svn_pkg_") as td:
            # 1. 正常提取与白名单裁剪 + Zip-Slip 忽略
            good_zip = _make_svn_zip(extra_entries={"../escape.exe": b"EVIL", "bin/../evil.dll": b"EVIL"})
            good_sha = hashlib.sha256(good_zip).hexdigest()
            dest = os.path.join(td, "staged_svn")
            res = build_exe.extract_minimal_svn_from_zip_bytes(
                good_zip, dest, expected_sha256=good_sha
            )
            self.assertEqual(res["binary_count"], len(build_exe.BUNDLED_SVN_REQUIRED_BINARIES))
            self.assertEqual(res["license_count"], 2)
            self.assertTrue(os.path.isfile(os.path.join(dest, "svn.exe")))
            self.assertTrue(os.path.isfile(os.path.join(dest, "Licenses", "Apache Subversion License.txt")))
            # 无关文件与 Zip-Slip 绝不落盘
            for pruned in ("svnadmin.exe", "svnserve.exe", "msvcp140.dll", "concrt140.dll"):
                self.assertFalse(os.path.exists(os.path.join(dest, pruned)))
            self.assertFalse(os.path.exists(os.path.join(td, "escape.exe")))
            self.assertFalse(os.path.exists(os.path.join(td, "evil.dll")))

            # verify_bundled_svn_dir (run_exe_probe=False) 应通过
            ver = build_exe.verify_bundled_svn_dir(dest, run_exe_probe=False)
            self.assertTrue(ver["ok"])
            self.assertEqual(ver["binary_count"], 18)

            # 删除一个必需 DLL -> verify_bundled_svn_dir 报错
            os.remove(os.path.join(dest, "libsvn_ra_serf-1.dll"))
            with self.assertRaises(RuntimeError):
                build_exe.verify_bundled_svn_dir(dest, run_exe_probe=False)

            # 2. SHA-256 不匹配必须拒绝
            with self.assertRaises(ValueError):
                build_exe.extract_minimal_svn_from_zip_bytes(
                    good_zip, os.path.join(td, "bad_sha"), expected_sha256="0" * 64
                )

            # 3. 归档缺失必需 DLL 必须拒绝
            missing_zip = _make_svn_zip(skip_binary="libsvn_wc-1.dll")
            with self.assertRaises(RuntimeError):
                build_exe.extract_minimal_svn_from_zip_bytes(
                    missing_zip, os.path.join(td, "missing_dll"), expected_sha256=None
                )


if __name__ == "__main__":
    unittest.main()
