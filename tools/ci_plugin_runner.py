"""Data.O.G 官方外置插件统一校验、测试、签名打包与本地隔离工作区工具 (tools/ci_plugin_runner.py).

支持场景：
1. GitHub Actions 多插件矩阵 CI 与独立命名空间 Tag (`plugin/<plugin_id>/v<semver>`) 发布；
2. 零漂移 SDK 派生：无需将 `.dataog_sdk/` 提交到 Git，CI 与本地随时从主仓 `core/platform/plugin_sdk_exporter.py` 实时导出；
3. 本地上下文物理隔离：支持直接用 Antigravity 打开 `plugins/<id>/`，或通过 `setup-worktree`
   创建 `git worktree + sparse-checkout` 独立目录，彻底隔绝 DataOG 主仓代码上下文。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from typing import Any, Dict, List, Optional

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_PLUGINS_ROOT = os.path.join(_REPO_ROOT, "plugins")
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

_TAG_RE = re.compile(r"^plugin/([a-z][a-z0-9_]{1,47})/v(\d+\.\d+\.\d+)$")


def discover_plugins(plugins_root: str = _PLUGINS_ROOT) -> List[Dict[str, Any]]:
    """扫描 plugins/*/plugin.json 返回有序插件清单."""
    if not os.path.isdir(plugins_root):
        return []
    items: List[Dict[str, Any]] = []
    for entry in sorted(os.listdir(plugins_root)):
        pdir = os.path.join(plugins_root, entry)
        manifest_path = os.path.join(pdir, "plugin.json")
        if not os.path.isdir(pdir) or not os.path.isfile(manifest_path):
            continue
        with open(manifest_path, "r", encoding="utf-8") as fh:
            manifest = json.load(fh)
        pid = str(manifest.get("plugin_id") or "").strip()
        if pid != entry:
            raise ValueError(f"目录名 '{entry}' 与 plugin.json 中 plugin_id '{pid}' 不一致")
        items.append(
            {
                "plugin_id": pid,
                "name": str(manifest.get("name") or pid),
                "version": str(manifest.get("version") or "1.0.0"),
                "dir": pdir,
                "rel_dir": os.path.relpath(pdir, _REPO_ROOT).replace(os.sep, "/"),
            }
        )
    return items


def _find_plugin(plugin_id: str, plugins_root: str = _PLUGINS_ROOT) -> Dict[str, Any]:
    for item in discover_plugins(plugins_root):
        if item["plugin_id"] == plugin_id:
            return item
    raise SystemExit(f"[ERROR] 未找到官方插件 '{plugin_id}'（目录: {plugins_root}）")


def _export_temp_sdk(tmp_root: str, plugin_info: Dict[str, Any]) -> str:
    """调用主仓 plugin_sdk_exporter 实时导出最新 .dataog_sdk/ 至临时目录."""
    from core.platform.plugin_sdk_exporter import export_plugin_sdk

    stage = os.path.join(tmp_root, "sdk_stage")
    export_plugin_sdk(
        out_dir=stage,
        plugin_id=plugin_info["plugin_id"],
        plugin_name=plugin_info["name"],
        version=plugin_info["version"],
    )
    sdk_dir = os.path.join(stage, ".dataog_sdk")
    if not os.path.isdir(sdk_dir):
        raise RuntimeError(f"导出临时 SDK 失败：缺少 {sdk_dir}")
    return sdk_dir


def _run_cmd(cmd: List[str], *, cwd: Optional[str] = None, env: Optional[Dict[str, str]] = None) -> None:
    print(f"[RUN] {' '.join(cmd)}")
    proc = subprocess.run(cmd, cwd=cwd, env=env)
    if proc.returncode != 0:
        raise SystemExit(proc.returncode)


def _git_changed_files(base_sha: str, head_sha: str) -> List[str]:
    if not base_sha or base_sha == "0000000000000000000000000000000000000000":
        cmd = ["git", "-C", _REPO_ROOT, "diff-tree", "--no-commit-id", "--name-only", "-r", head_sha or "HEAD"]
    else:
        cmd = ["git", "-C", _REPO_ROOT, "diff", "--name-only", f"{base_sha}...{head_sha or 'HEAD'}"]
    proc = subprocess.run(cmd, capture_output=True, text=True)
    if proc.returncode != 0:
        # 回退到双点 diff
        proc = subprocess.run(
            ["git", "-C", _REPO_ROOT, "diff", "--name-only", base_sha, head_sha or "HEAD"],
            capture_output=True,
            text=True,
        )
    if proc.returncode != 0:
        return []
    return [line.strip() for line in proc.stdout.splitlines() if line.strip()]


def cmd_list(_args: argparse.Namespace) -> None:
    print(json.dumps(discover_plugins(), ensure_ascii=False, indent=2))


def cmd_detect(args: argparse.Namespace) -> None:
    all_plugins = discover_plugins()
    all_ids = [p["plugin_id"] for p in all_plugins]
    selected: List[str] = []

    if args.ref_type == "tag" and args.ref_name:
        m = _TAG_RE.match(args.ref_name.strip())
        if not m:
            raise SystemExit(f"[ERROR] 非法插件发布标签格式: {args.ref_name!r}，期望 plugin/<plugin_id>/v<semver>")
        pid, ver = m.group(1), m.group(2)
        info = _find_plugin(pid)
        if info["version"] != ver:
            raise SystemExit(
                f"[ERROR] 标签版本 v{ver} 与 plugins/{pid}/plugin.json 中的 v{info['version']} 不一致"
            )
        selected = [pid]
    elif args.event == "workflow_dispatch":
        req = (args.input_plugin or "all").strip()
        if req.lower() == "all" or not req:
            selected = all_ids
        else:
            _find_plugin(req)
            selected = [req]
    else:
        changed = _git_changed_files(args.base_sha or "", args.head_sha or "HEAD")
        if not changed:
            selected = all_ids
        else:
            touch_core = any(
                f.startswith("core/platform/")
                or f in ("tools/ci_plugin_runner.py", ".github/workflows/plugins-release.yml")
                for f in changed
            )
            if touch_core:
                selected = all_ids
            else:
                hit = set()
                for f in changed:
                    if f.startswith("plugins/"):
                        parts = f.split("/")
                        if len(parts) >= 2 and parts[1] in all_ids:
                            hit.add(parts[1])
                selected = [pid for pid in all_ids if pid in hit]

    payload_json = json.dumps(selected, ensure_ascii=False)
    has_plugins = "true" if selected else "false"
    print(f"[DETECT] plugins={payload_json}")
    if args.github_output:
        with open(args.github_output, "a", encoding="utf-8") as fh:
            fh.write(f"plugins_json={payload_json}\n")
            fh.write(f"has_plugins={has_plugins}\n")


def cmd_sync_sdk(args: argparse.Namespace) -> None:
    root = os.path.abspath(args.plugins_root) if args.plugins_root else _PLUGINS_ROOT
    targets = discover_plugins(root) if args.all else [_find_plugin(args.plugin_id, root)]
    for info in targets:
        with tempfile.TemporaryDirectory(prefix="dataog_sync_sdk_") as tmp:
            sdk_src = _export_temp_sdk(tmp, info)
            stage_root = os.path.dirname(sdk_src)
            for rel in (".dataog_sdk", ".agents"):
                src = os.path.join(stage_root, rel)
                dst = os.path.join(info["dir"], rel)
                if not os.path.isdir(src):
                    continue
                if os.path.exists(dst):
                    shutil.rmtree(dst)
                shutil.copytree(src, dst)
        print(f"[SYNC-SDK] OK | plugin_id={info['plugin_id']} -> {info['dir']}/.dataog_sdk")


def cmd_verify(args: argparse.Namespace) -> None:
    info = _find_plugin(args.plugin_id)
    pdir = info["dir"]
    if args.expect_tag:
        expected = f"plugin/{info['plugin_id']}/v{info['version']}"
        if args.expect_tag.strip() != expected:
            raise SystemExit(f"[ERROR] Tag 不匹配：收到 {args.expect_tag!r}，期望 {expected!r}")

    # 1. Python 语法编译检查
    py_files: List[str] = []
    for sub in ("backend", "tests"):
        sub_dir = os.path.join(pdir, sub)
        if not os.path.isdir(sub_dir):
            continue
        for r, ds, fs in os.walk(sub_dir):
            ds[:] = [d for d in ds if d != "__pycache__"]
            for f in sorted(fs):
                if f.endswith(".py"):
                    py_files.append(os.path.join(r, f))
    if py_files:
        _run_cmd([sys.executable, "-m", "py_compile", *py_files])

    # 2. 前端 JS 语法检查（若运行环境安装了 node）
    node_bin = shutil.which("node")
    if node_bin:
        fe_dir = os.path.join(pdir, "frontend")
        for r, _ds, fs in os.walk(fe_dir):
            for f in sorted(fs):
                if f.endswith((".js", ".mjs")):
                    _run_cmd([node_bin, "--check", os.path.join(r, f)])

    # 3. 实时导出临时 SDK 执行强合约校验、单元测试与打包预检
    with tempfile.TemporaryDirectory(prefix="dataog_ci_verify_") as tmp:
        sdk_dir = _export_temp_sdk(tmp, info)
        env = os.environ.copy()
        env["DATAOG_SDK_DIR"] = sdk_dir
        _run_cmd([sys.executable, os.path.join(sdk_dir, "validate_plugin.py"), pdir], env=env)
        _run_cmd(
            [sys.executable, "-m", "unittest", "discover", "-s", os.path.join(pdir, "tests"), "-p", "test_*.py", "-v"],
            cwd=pdir,
            env=env,
        )
        _run_cmd(
            [sys.executable, os.path.join(sdk_dir, "pack_plugin.py"), "--plugin-dir", pdir, "--check-only"],
            env=env,
        )
    print(f"[VERIFY] ALL OK | plugin_id={info['plugin_id']} | version=v{info['version']}")


def cmd_pack(args: argparse.Namespace) -> None:
    info = _find_plugin(args.plugin_id)
    pdir = info["dir"]
    if not args.skip_verify:
        v_ns = argparse.Namespace(plugin_id=args.plugin_id, expect_tag=args.expect_tag or "")
        cmd_verify(v_ns)

    out_dir = os.path.abspath(args.output_dir)
    os.makedirs(out_dir, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="dataog_ci_pack_") as tmp:
        sdk_dir = _export_temp_sdk(tmp, info)
        cmd = [
            sys.executable,
            os.path.join(sdk_dir, "pack_plugin.py"),
            "--plugin-dir",
            pdir,
            "--output-dir",
            out_dir,
        ]
        if args.sign_key:
            cmd.extend(["--sign-key", args.sign_key])
        _run_cmd(cmd)

    pid = info["plugin_id"]
    ver = info["version"]
    zip_name = f"DataOG-Plugin-{pid}-v{ver}.zip"
    dogapp_name = f"DataOG-Plugin-{pid}-v{ver}.dogapp"
    sum_lines: List[str] = []
    for fname in (zip_name, dogapp_name):
        fpath = os.path.join(out_dir, fname)
        if not os.path.isfile(fpath):
            raise SystemExit(f"[ERROR] 未找到预期打包产物: {fpath}")
        h = hashlib.sha256()
        with open(fpath, "rb") as fh:
            for chunk in iter(lambda: fh.read(65536), b""):
                h.update(chunk)
        sum_lines.append(f"{h.hexdigest()}  {fname}")

    sum_path = os.path.join(out_dir, "SHA256SUMS.txt")
    with open(sum_path, "w", encoding="utf-8") as fh:
        fh.write("\n".join(sum_lines) + "\n")
    print(f"[PACK-RUNNER] OK | plugin_id={pid} | version=v{ver} | out={out_dir}")


def cmd_setup_worktree(args: argparse.Namespace) -> None:
    """创建仅检出单一插件目录的物理隔离 git worktree + sparse-checkout，并注入本地 .dataog_sdk."""
    info = _find_plugin(args.plugin_id)
    dest = os.path.abspath(args.dest)
    if os.path.exists(dest):
        raise SystemExit(f"[ERROR] 目标目录已存在: {dest}")
    branch = (args.branch or f"feat/plugin-{info['plugin_id']}").strip()

    # 检查分支是否已存在
    chk = subprocess.run(
        ["git", "-C", _REPO_ROOT, "show-ref", "--verify", "--quiet", f"refs/heads/{branch}"]
    )
    if chk.returncode == 0:
        _run_cmd(["git", "-C", _REPO_ROOT, "worktree", "add", "--no-checkout", dest, branch])
    else:
        _run_cmd(["git", "-C", _REPO_ROOT, "worktree", "add", "--no-checkout", "-b", branch, dest, "HEAD"])

    _run_cmd(["git", "-C", dest, "sparse-checkout", "init", "--cone"])
    _run_cmd(["git", "-C", dest, "sparse-checkout", "set", info["rel_dir"]])
    _run_cmd(["git", "-C", dest, "checkout"])

    # 在隔离 worktree 内注入最新 .dataog_sdk
    wt_plugins_root = os.path.join(dest, "plugins")
    sync_ns = argparse.Namespace(plugin_id=info["plugin_id"], all=False, plugins_root=wt_plugins_root)
    cmd_sync_sdk(sync_ns)
    print(
        f"\n[WORKTREE READY] 请在 Antigravity 中直接打开以下隔离目录进行插件开发（零主仓上下文）：\n"
        f"  {os.path.join(dest, info['rel_dir'])}\n"
    )


def main() -> None:
    parser = argparse.ArgumentParser(description="Data.O.G 官方插件统一 CI / 打包 / 本地隔离工具")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("list", help="列出所有官方插件")

    p_det = sub.add_parser("detect", help="按 Git 事件计算需要执行的插件矩阵")
    p_det.add_argument("--event", default="")
    p_det.add_argument("--ref-type", default="")
    p_det.add_argument("--ref-name", default="")
    p_det.add_argument("--base-sha", default="")
    p_det.add_argument("--head-sha", default="HEAD")
    p_det.add_argument("--input-plugin", default="all")
    p_det.add_argument("--github-output", default="")

    p_sync = sub.add_parser("sync-sdk", help="从主仓刷新本地 gitignored .dataog_sdk/")
    p_sync.add_argument("plugin_id", nargs="?", default="")
    p_sync.add_argument("--all", action="store_true")
    p_sync.add_argument("--plugins-root", default="")

    p_ver = sub.add_parser("verify", help="零漂移临时 SDK 合约校验 + 单测 + 打包预检")
    p_ver.add_argument("plugin_id")
    p_ver.add_argument("--expect-tag", default="")

    p_pack = sub.add_parser("pack", help="校验并执行 Ed25519 加密签名打包")
    p_pack.add_argument("plugin_id")
    p_pack.add_argument("--output-dir", required=True)
    p_pack.add_argument("--sign-key", default="")
    p_pack.add_argument("--expect-tag", default="")
    p_pack.add_argument("--skip-verify", action="store_true")

    p_wt = sub.add_parser("setup-worktree", help="创建仅含单个插件的物理隔离 git worktree")
    p_wt.add_argument("plugin_id")
    p_wt.add_argument("--dest", required=True)
    p_wt.add_argument("--branch", default="")

    args = parser.parse_args()
    if args.command == "list":
        cmd_list(args)
    elif args.command == "detect":
        cmd_detect(args)
    elif args.command == "sync-sdk":
        if not args.all and not args.plugin_id:
            raise SystemExit("请指定 plugin_id 或 --all")
        cmd_sync_sdk(args)
    elif args.command == "verify":
        cmd_verify(args)
    elif args.command == "pack":
        cmd_pack(args)
    elif args.command == "setup-worktree":
        cmd_setup_worktree(args)


if __name__ == "__main__":
    main()
