"""Data.O.G 4.0 Antigravity Init SDK CLI 导出工具 (tools/export_plugin_sdk.py).

核心导出实现已内置于平台底座 `core/platform/plugin_sdk_exporter.py`（同时支撑界面一键导出与 CLI 调用）。
"""

from __future__ import annotations

import argparse
import os
import sys

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from core.platform.plugin_sdk_exporter import (  # noqa: E402
    export_plugin_sdk,
    export_plugin_sdk_zip_bytes,
    get_plugin_sdk_meta,
    validate_plugin_sdk_config,
)


def main() -> None:
    parser = argparse.ArgumentParser(description="导出 Data.O.G 4.0 Antigravity 独立插件开发 Init SDK 工作区")
    parser.add_argument("--out", default="dist/DataOG-Plugin-Init", help="导出工作区目录路径")
    parser.add_argument("--zip", default="", help="可选同步导出 .zip 归档路径")
    parser.add_argument("--plugin-id", default="hello_workbench", help="初始脚手架 plugin_id")
    parser.add_argument("--name", default="示例扩展应用", help="初始脚手架插件中文名称")
    parser.add_argument("--author", default="artxom", help="插件作者")
    args = parser.parse_args()

    res = export_plugin_sdk(
        out_dir=args.out,
        zip_path=args.zip or None,
        plugin_id=args.plugin_id,
        plugin_name=args.name,
        author=args.author,
    )
    print(f"[SDK-EXPORT] OK | out={res['out_dir']} | platform=v{res['platform_version']} | plugin_id={res['plugin_id']}")
    if res["zip_path"]:
        print(f"[SDK-EXPORT] ZIP={res['zip_path']}")


if __name__ == "__main__":
    main()
