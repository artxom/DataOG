"""将 10 支串讲视频清单、16 章步骤微视频清单与国发银行实操文案编织生成 wiki/assets/js/wiki_data.js."""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any, Dict, List, Optional

from tools.wiki_studio.paths import MANIFESTS_DIR, WIKI_DIR


def _load_video_manifests() -> Dict[str, Dict[str, Any]]:
    by_id: Dict[str, Dict[str, Any]] = {}
    p = MANIFESTS_DIR / "manifest_videos.json"
    if p.is_file():
        for item in json.loads(p.read_text(encoding="utf-8")):
            vid = item.get("video_id") or item.get("chapter_id")
            if vid:
                by_id[vid] = item
    return by_id


def _load_clip_manifests() -> Dict[str, Dict[str, Any]]:
    by_clip: Dict[str, Dict[str, Any]] = {}
    for name in (
        "manifest_clips_part1.json",
        "manifest_clips_part2.json",
        "manifest_clips_part3.json",
        "manifest_clips_part4.json",
    ):
        p = MANIFESTS_DIR / name
        if p.is_file():
            for ch in json.loads(p.read_text(encoding="utf-8")):
                for cl in ch.get("clips") or []:
                    cid = cl.get("clip_id")
                    if cid:
                        by_clip[cid] = cl
    return by_clip


def _clip_obj(clip_map: Dict[str, Dict[str, Any]], clip_id: str) -> Optional[Dict[str, Any]]:
    rel_mp4 = f"media/clips/{clip_id}.mp4"
    rel_webp = f"media/clips/{clip_id}.webp"
    if not (WIKI_DIR / rel_mp4).is_file():
        return None
    m = clip_map.get(clip_id) or {}
    return {
        "id": clip_id,
        "src": rel_mp4,
        "poster": rel_webp if (WIKI_DIR / rel_webp).is_file() else "",
        "duration": float(m.get("duration") or 0),
        "sizeBytes": int(m.get("size_bytes") or (WIKI_DIR / rel_mp4).stat().st_size),
    }


def _video_entry(
    vid_map: Dict[str, Dict[str, Any]],
    *,
    video_id: str,
    category: str,
    badge: str,
    short_title: str,
    title: str,
    desc: str,
    first_chapter_id: Optional[str],
) -> Optional[Dict[str, Any]]:
    v_rel = f"media/videos/{video_id}.mp4"
    p_rel = f"media/posters/{video_id}.webp"
    if not (WIKI_DIR / v_rel).is_file():
        return None
    m = vid_map.get(video_id) or {}
    return {
        "id": video_id,
        "category": category,
        "badge": badge,
        "shortTitle": short_title,
        "title": title,
        "desc": desc,
        "firstChapterId": first_chapter_id,
        "src": v_rel,
        "poster": p_rel if (WIKI_DIR / p_rel).is_file() else "",
        "duration": float(m.get("duration") or 0),
        "sizeBytes": int(m.get("size_bytes") or (WIKI_DIR / v_rel).stat().st_size),
        "chapters": m.get("chapters") or [],
        "cues": m.get("cues") or [],
    }


def build_wiki_data(version: str = "5.1.2") -> Dict[str, Any]:
    vid_map = _load_video_manifests()
    clip_map = _load_clip_manifests()

    video_defs = [
        {
            "video_id": "vid-overview",
            "category": "overview",
            "badge": "全景导览",
            "short_title": "全景导览",
            "title": "国发银行数据治理全流程与官方插件体系",
            "desc": "串讲多引擎连库、数据标准与落标、代码改写、跨库核对、SQL/AI 探查、多邻国、智能助手及三款官方插件的协同主线。",
            "first_chapter_id": "ch01-desktop",
        },
        {
            "video_id": "vid-settings",
            "category": "core",
            "badge": "系统配置",
            "short_title": "系统配置",
            "title": "离线授权、数据源连接、团队同步与运维工具",
            "desc": "覆盖离线激活与独立窗口运维、华为 DWS/星环/MySQL 原生连接与凭据隔离、无密码工作区合并、Git/SVN 同步及 AI/插件配置。",
            "first_chapter_id": "ch01-desktop",
        },
        {
            "video_id": "vid-standard",
            "category": "core",
            "badge": "数据标准",
            "short_title": "数据标准",
            "title": "标准字典、落标改造、变更回滚与代码改写",
            "desc": "以贷款合同表与账户演示表为例，走通 164 条标准导入、动态适配、在线 ALTER 与保序重建、还原点回滚及 SQL/XML 改写。",
            "first_chapter_id": "ch05-std-dict",
        },
        {
            "video_id": "vid-comparator",
            "category": "core",
            "badge": "数据比对",
            "short_title": "数据比对",
            "title": "库对管理、相似度匹配、血缘解析与全量核对",
            "desc": "演示跨 Tab 库对横幅条、历史未归属收件箱归组、混合相似度匹配、全左对齐 Diff 对照、AI 存储过程血缘与只读全量核对回执。",
            "first_chapter_id": "ch08-cross-compare",
        },
        {
            "video_id": "vid-explorer",
            "category": "core",
            "badge": "数据探查",
            "short_title": "数据探查",
            "title": "SQL 查询、受控编辑、批量粘贴与 AI 只读探查",
            "desc": "覆盖多库 SQL 执行、结构/DDL 查看、行内编辑、Excel/CSV 多行粘贴新增与列映射预览、4 位验证码回滚及只读 AI 探查。",
            "first_chapter_id": "ch10-sql-editor",
        },
        {
            "video_id": "vid-polyglot",
            "category": "core",
            "badge": "多邻国",
            "short_title": "多邻国",
            "title": "智能命名与跨方言建表/视图转换",
            "desc": "基于标准词根批量生成英文列名与建表 DDL，并递归穿透星环四层嵌套视图生成含列存与分布键定义的华为 DWS 建表语句。",
            "first_chapter_id": "ch12-polyglot",
        },
        {
            "video_id": "vid-ai-assistant",
            "category": "core",
            "badge": "Data.O.G 助手",
            "short_title": "Data.O.G 助手",
            "title": "执行计划调优、DDL 审批提案与长脚本审计",
            "desc": "结合只读 EXPLAIN 与本地知识库定位慢查询根因，通过分级确认卡片审批建表 DDL，并使用 Goal 模式审计长存储过程。",
            "first_chapter_id": "ch13-ai-assistant",
        },
        {
            "video_id": "vid-plugin-toolkit",
            "category": "plugin",
            "badge": "插件 · v1.2.0",
            "short_title": "便利工具箱",
            "title": "批量日期复制、表锁清场、结构同步与审计账本",
            "desc": "面向 DWS/PG/星环的可审计数仓运维插件：演示四步批量日期复制、持锁会话扫描终止、跨库 DDL 同步与 SHA-256 审计账本。",
            "first_chapter_id": "ch14-plugin-toolkit",
        },
        {
            "video_id": "vid-plugin-data-migrator",
            "category": "plugin",
            "badge": "插件 · v1.3.0",
            "short_title": "数据迁移",
            "title": "Rust 极速异构迁移、环境写锁与轧差验收",
            "desc": "演示 Rust Sidecar 自检与握手诊断、PROD/UAT 环境写锁、四步异构同步与脱敏映射、跨库轧差验收及无界面 CLI 清单导出。",
            "first_chapter_id": "ch15-plugin-data-migrator",
        },
        {
            "video_id": "vid-plugin-cbhb",
            "category": "plugin",
            "badge": "插件 · v1.0.4",
            "short_title": "渤海银行对接",
            "title": "Schema 融合治理、AI 批量推断与双模板导出",
            "desc": "按 Schema 融合落标绑定与物理元数据，演示批量治理属性配置、词表约束 AI 推断对比采纳、主键/外键校准及 PG/DWS 导出。",
            "first_chapter_id": "ch16-plugin-cbhb",
        },
    ]

    videos: List[Dict[str, Any]] = []
    for vd in video_defs:
        item = _video_entry(vid_map, **vd)
        if item:
            videos.append(item)

    overview_video = next((v for v in videos if v["id"] == "vid-overview"), None)

    groups = [
        {"id": "desktop", "title": "零、上手与桌面操作"},
        {"id": "platform", "title": "一、系统配置与团队协作"},
        {"id": "standard", "title": "二、数据标准与代码改写"},
        {"id": "comparator", "title": "三、跨库数据比对"},
        {"id": "explorer", "title": "四、数据探查与在线编辑"},
        {"id": "ai", "title": "五、多邻国与智能助手"},
        {"id": "plugins", "title": "六、官方扩展插件"},
    ]

    apps = [
        {
            "id": "settings",
            "category": "core",
            "videoId": "vid-settings",
            "title": "系统配置",
            "subtitle": "连接 · 工作区 · 模型 · 运维",
            "icon": "settings",
            "gradient": "linear-gradient(145deg, #64748b, #334155)",
            "chapterIds": ["ch01-desktop", "ch02-connections", "ch03-workspaces", "ch04-ai-kb-plugins"],
        },
        {
            "id": "standard",
            "category": "core",
            "videoId": "vid-standard",
            "title": "数据标准",
            "subtitle": "字典 · 落标 · 审计 · 调码",
            "icon": "layers",
            "gradient": "linear-gradient(145deg, #4f46e5, #7c3aed)",
            "chapterIds": [
                "ch05-std-dict",
                "ch06-std-migrate",
                "ch07-changelog-rollback",
                "ch09-code-adjust",
            ],
        },
        {
            "id": "comparator",
            "category": "core",
            "videoId": "vid-comparator",
            "title": "数据比对",
            "subtitle": "库对 · Diff · 血缘 · 核对",
            "icon": "swap",
            "gradient": "linear-gradient(145deg, #2563eb, #0284c7)",
            "chapterIds": ["ch08-cross-compare"],
        },
        {
            "id": "explorer",
            "category": "core",
            "videoId": "vid-explorer",
            "title": "数据探查",
            "subtitle": "SQL · 编辑粘贴 · AI 只读",
            "icon": "compass",
            "gradient": "linear-gradient(145deg, #0ea5e9, #2563eb)",
            "chapterIds": ["ch10-sql-editor", "ch11-ai-explorer"],
        },
        {
            "id": "polyglot",
            "category": "core",
            "videoId": "vid-polyglot",
            "title": "多邻国",
            "subtitle": "智能命名 · 跨方言 DDL",
            "icon": "globe",
            "gradient": "linear-gradient(145deg, #10b981, #059669)",
            "chapterIds": ["ch12-polyglot"],
        },
        {
            "id": "ai_assistant",
            "category": "core",
            "videoId": "vid-ai-assistant",
            "title": "Data.O.G 助手",
            "subtitle": "EXPLAIN · DDL 提案 · Goal",
            "icon": "sparkles",
            "gradient": "linear-gradient(145deg, #6366f1, #a855f7)",
            "chapterIds": ["ch13-ai-assistant"],
        },
        {
            "id": "toolkit",
            "category": "plugin",
            "pluginVersion": "v1.2.0",
            "videoId": "vid-plugin-toolkit",
            "title": "便利工具箱",
            "subtitle": "日期复制 · 清场 · 结构同步",
            "icon": "wrench",
            "gradient": "linear-gradient(145deg, #f59e0b, #d97706)",
            "chapterIds": ["ch14-plugin-toolkit"],
        },
        {
            "id": "data_migrator",
            "category": "plugin",
            "pluginVersion": "v1.3.0",
            "videoId": "vid-plugin-data-migrator",
            "title": "数据迁移",
            "subtitle": "Rust 同步 · 归档 · 轧差验收",
            "icon": "transfer",
            "gradient": "linear-gradient(145deg, #06b6d4, #0284c7)",
            "chapterIds": ["ch15-plugin-data-migrator"],
        },
        {
            "id": "cbhb",
            "category": "plugin",
            "pluginVersion": "v1.0.4",
            "videoId": "vid-plugin-cbhb",
            "title": "渤海银行行内平台对接",
            "subtitle": "Schema 治理 · AI 推断 · 双模板",
            "icon": "table",
            "gradient": "linear-gradient(145deg, #ec4899, #be185d)",
            "chapterIds": ["ch16-plugin-cbhb"],
        },
    ]

    sandbox = [
        {
            "title": "目标数仓：华为 GaussDB(DWS)",
            "detail": "包含客户、账户、贷款合同、借据与交易流水等 27 张业务表和 4 层视图（约 3.3 万行测试数据），用于演示落标改造、SQL 编辑、批量日期复制与结构同步。",
        },
        {
            "title": "源端环境：星环 Inceptor + 核心 MySQL",
            "detail": "保留星环 4 层嵌套视图与反洗钱拆单样本，以及核心 MySQL 10 张业务源表，用于演示跨库结构 Diff、全量核对、异构数据迁移与跨库轧差。",
        },
        {
            "title": "配套基线：164 条标准 + 本地 Git + 三款插件",
            "detail": "预装 164 条金融数据标准、离线方言知识包、ETL SQL/XML 脚本、本地 Git 分片仓库，以及便利工具箱、数据迁移（含 Rust Sidecar）与渤海银行对接三款插件。",
        },
    ]

    chapters: List[Dict[str, Any]] = [
        # ---------------- Ch01 ----------------
        {
            "id": "ch01-desktop",
            "groupId": "desktop",
            "appVideoId": "vid-settings",
            "appVideoScene": "离线激活与桌面操作",
            "badge": "第 01 章",
            "moduleLabel": "上手与桌面",
            "accent": "#0071e3",
            "shortTitle": "01. 激活与桌面快捷操作",
            "title": "离线激活与桌面快捷操作",
            "summary": "掌握离线授权状态管理、独立窗口与红黄绿三键生命周期、⌘K 跨库对象检索及左上角系统菜单操作。",
            "caseStory": "内网离线开发终端常需在标准清单、数据探查与迁移任务之间并行切换。使用窗口最小化暂存现场与 ⌘K 检索，可减少反复展开目录树和切换窗口的耗时。",
            "steps": [
                {
                    "title": "查看离线授权有效期与手动锁屏",
                    "path": "顶栏右侧 → 绿色「授权至 YYYY-MM-DD」胶囊",
                    "clip": _clip_obj(clip_map, "ch01_step01_license"),
                    "bullets": [
                        "软件采用本地离线非对称授权：首次启动复制设备申请码换取激活码，填入后本机持久化生效。",
                        "点击右上角授权胶囊可查看剩余有效期、提前续期，或在离开工位时点击「锁定」立即锁闭工作台。",
                    ],
                    "tip": "锁定期间所有业务路由会被拦截，重新解锁后即可恢复访问。",
                },
                {
                    "title": "全屏切换、最小化暂存与现场恢复",
                    "path": "应用窗口左上角 🔴关闭 / 🟡最小化 / 🟢最大化",
                    "clip": _clip_obj(clip_map, "ch01_step02_window_dock"),
                    "bullets": [
                        "点击绿色按钮（或双击标题栏）可切换全屏视图，底部 Dock 自动下沉让出画布，光标移至底边自动唤出。",
                        "点击黄色按钮可将当前窗口收纳至 Dock 分隔线右侧，再次点开时筛选条件、草稿与滚动位置完整保留；点击红色按钮则关闭并重置界面临时状态。",
                    ],
                    "tip": "并行核对「数据标准」与「数据探查」时，使用黄色按钮暂存可保持上下文不中断。",
                },
                {
                    "title": "使用 ⌘K 跨库检索表名与字段",
                    "path": "快捷键 ⌘K（Windows 按 Ctrl+K）或点击顶栏搜索图标",
                    "clip": _clip_obj(clip_map, "ch01_step03_spotlight"),
                    "bullets": [
                        "任意界面按 ⌘K 唤出全局检索框，输入英文表名、字段名或中文注释关键词（如 loan、借据）。",
                        "检索基于本地元数据缓存即时返回所有已连数据源的命中对象，点击条目即可直达对应模块。",
                    ],
                    "tip": "离线断网状态下仍可使用 ⌘K 检索已缓存的库表结构。",
                },
                {
                    "title": "执行日志、深浅主题与系统菜单",
                    "path": "顶栏右侧日志/主题按钮 · 左上角 Data.O.G ▾ 菜单",
                    "clip": _clip_obj(clip_map, "ch01_step04_system_menu"),
                    "bullets": [
                        "顶栏日志抽屉记录近期 SQL 执行明细与耗时，支持一键导出脱敏排障日志；主题按钮支持明暗双色即时切换。",
                        "Windows 客户端默认无控制台黑框后台运行，重复双击桌面图标自动复用已有实例；左上角 Data.O.G ▾ 菜单提供操作手册、开发新工具、重启后台服务与「退出 Data.O.G」安全退服。",
                    ],
                    "tip": "安装插件包或增量更新包后，点击「重启后台服务」等待自动重连刷新即可生效。",
                },
            ],
        },
        # ---------------- Ch02 ----------------
        {
            "id": "ch02-connections",
            "groupId": "platform",
            "appVideoId": "vid-settings",
            "appVideoScene": "多引擎数据源连接与凭据隔离",
            "badge": "第 02 章",
            "moduleLabel": "系统配置",
            "accent": "#0ea5e9",
            "shortTitle": "02. 数据源连接与外观",
            "title": "数据源连接、JDBC 驱动与外观配置",
            "summary": "在系统配置中统一维护多引擎数据源连接，实现全模块与插件零重复共享，同时保持个人凭据仅存本机。",
            "caseStory": "国发银行项目需同时访问华为 DWS、星环 Inceptor 与核心 MySQL。团队需要共享库地址和表清单，但各成员的数据库账号和密码必须严格留存本机。",
            "steps": [
                {
                    "title": "连通检测三套国发银行数据源",
                    "path": "底部 Dock → 系统配置 → 数据库连接 → 点击右侧「测试」",
                    "clip": _clip_obj(clip_map, "ch02_step01_test_conns"),
                    "bullets": [
                        "华为 DWS、PG、openGauss、星环、MySQL、Doris、StarRocks 与 SQLite 均内置原生通道，免配置 Java 运行环境。",
                        "填写端点与账号后点击「测试」校验延迟与连通性；点击「探查」即可同步库表字段元数据到本地缓存。",
                    ],
                    "tip": "在连接表单中配置「忽略 Schema」，或直接在目录树右键忽略，可统一过滤临时或系统 Schema。",
                },
                {
                    "title": "编辑连接拓扑与本机凭据隔离",
                    "path": "系统配置 → 数据库连接 → 点击任意连接右侧「编辑」",
                    "clip": _clip_obj(clip_map, "ch02_step02_edit_conn"),
                    "bullets": [
                        "连接拓扑（数据库类型、主机、端口、库名与默认 Schema）存入团队共享工作区，可随 .dataog.db 文件流转。",
                        "个人用户名与密码物理隔离在 Layer 2 本机私有库中；导入同事工作区时系统按端点指纹自动匹配本机已存凭据，无需重新填写密码。",
                    ],
                    "tip": "导出工作区、版本同步或导出诊断报告均物理剔除密码与密钥。",
                },
                {
                    "title": "按需上传达梦/Oracle 自定义 JDBC 驱动",
                    "path": "系统配置 → JDBC 驱动",
                    "clip": _clip_obj(clip_map, "ch02_step03_jdbc"),
                    "bullets": [
                        "接入达梦 DM8、Oracle、DB2 或 GBase 时，在「JDBC 驱动」上传对应 .jar 包并选用预置驱动类与连接串模板。",
                        "JVM 仅在真实连接扩展 JDBC 数据源时按需懒加载，本机未安装 JRE 时不影响原生驱动正常运行。",
                    ],
                    "tip": "驱动上传前会执行大小、魔数头与路径边界安全校验。",
                },
                {
                    "title": "切换壁纸预设与自定义工作台图标",
                    "path": "系统配置 → 外观与图标",
                    "clip": _clip_obj(clip_map, "ch02_step04_appearance"),
                    "bullets": [
                        "支持在多款内置明暗壁纸预设间切换，或上传本地 PNG/JPEG/WebP 图像作为自定义桌面壁纸。",
                        "支持自定义工作台品牌图标并联动浏览器标签页 favicon，便于团队演示或区分多套部署环境。",
                    ],
                    "tip": "壁纸与自定义图标存于本机私有资产目录，覆盖升级程序包不会丢失。",
                },
            ],
        },
        # ---------------- Ch03 ----------------
        {
            "id": "ch03-workspaces",
            "groupId": "platform",
            "appVideoId": "vid-settings",
            "appVideoScene": "团队工作区与版本同步",
            "badge": "第 03 章",
            "moduleLabel": "系统配置",
            "accent": "#6366f1",
            "shortTitle": "03. 工作区与版本同步",
            "title": "多工作区管理与 Git/SVN 团队同步",
            "summary": "按项目隔离工作区元数据，支持导出零密码 .dataog.db 增量合并，或通过 Git/SVN 分片仓库自动同步与回退。",
            "caseStory": "项目组五名成员分别负责不同主题域的落标与比对。通过独立工作区与 Git/SVN 分片同步，各成员并行编辑互不覆盖，成果可按需合并与追溯。",
            "steps": [
                {
                    "title": "多工作区热切换与零密码导出",
                    "path": "系统配置 → 工作区协作",
                    "clip": _clip_obj(clip_map, "ch03_step01_workspaces"),
                    "bullets": [
                        "支持在「活库演练工作区」与「全行 150 表工作区」之间热切换，无需重启后台，各项目标准字典、映射与插件配置相互独立。",
                        "点击「导出工作区」通过 VACUUM 生成紧凑的 .dataog.db 文件，结构上物理剔除数据库密码、API Key 与激活码。",
                    ],
                    "tip": "工作区与程序目录物理分离，重装或覆盖升级程序不会影响已有项目进度。",
                },
                {
                    "title": "三步增量合并同事共享工作区",
                    "path": "工作区协作 → 点击「合并同事进度」",
                    "clip": _clip_obj(clip_map, "ch03_step02_merge_wizard"),
                    "bullets": [
                        "选择同事导出的 .dataog.db 文件，按向导依次选定合并范围（标准字典、落标绑定、比对映射等）、核对端点重映射并选择冲突策略（仅补充 / 以较新为准 / 覆盖）。",
                        "系统以只读不可变模式读取外部工作区文件，预览差异确认后执行增量合入。",
                    ],
                    "tip": "合并过程不会修改源文件，也不会覆盖本机已保存的数据源凭据。",
                },
                {
                    "title": "配置 Git/SVN 分片定时自动同步",
                    "path": "系统配置 → 版本同步 → 同步与配置",
                    "clip": _clip_obj(clip_map, "ch03_step03_vcs_sync"),
                    "bullets": [
                        "填写团队 Git 或 SVN 仓库地址与分支后，系统将工作区拆分为按表命名的多份轻量分片文件，大幅降低多人协作冲突概率。",
                        "支持每 15 分钟自动定时提交与拉取合并；Windows 发行包已内置精简版 Apache Subversion 1.15.0，未安装 SVN 命令行也可直接同步。",
                    ],
                    "tip": "仅当本机工作区存在实际变更时才会触发提交，避免产生空版本。",
                },
                {
                    "title": "查看提交历史并按版本回退",
                    "path": "系统配置 → 版本同步 → 切换「版本历史」页签",
                    "clip": _clip_obj(clip_map, "ch03_step04_vcs_history"),
                    "bullets": [
                        "「版本历史」按时间倒序展示历次自动与手动提交的修订号、提交人与变更摘要。",
                        "若批量调整出现误操作，选中目标历史节点即可将当前工作区准确回退至该版本状态。",
                    ],
                    "tip": "执行大范围批量映射调整前，建议先手动点击「立即同步」留存基线版本。",
                },
            ],
        },
        # ---------------- Ch04 ----------------
        {
            "id": "ch04-ai-kb-plugins",
            "groupId": "platform",
            "appVideoId": "vid-settings",
            "appVideoScene": "AI 模型、知识库与平台运维",
            "badge": "第 04 章",
            "moduleLabel": "系统配置",
            "accent": "#8b5cf6",
            "shortTitle": "04. 模型、知识库与运维",
            "title": "AI 模型、离线知识库、插件与增量诊断",
            "summary": "配置统一大模型网关与本地数据库知识库，管理外置可拼插应用插件，并通过加密增量包完成离线升级与性能诊断。",
            "caseStory": "国发银行在内网部署了私有 DeepSeek 接口，并希望 AI 结合华为 DWS 与星环语法规范输出可靠建议，同时通过内网小包完成团队终端升级。",
            "steps": [
                {
                    "title": "配置大模型连通检测与能力探查",
                    "path": "系统配置 → AI 模型 → 连通检测 / 探查",
                    "clip": _clip_obj(clip_map, "ch04_step01_llm_probe"),
                    "bullets": [
                        "统一管理 DeepSeek、Gemini 及自建 OpenAI 兼容网关，配置一次后数据探查、多邻国、智能助手及扩展插件全部复用。",
                        "点击「连通检测」验证接口可用性，点击「探查」评估结构化输出与推理能力等级，自动匹配合适的推理步数。",
                    ],
                    "tip": "所有大模型 API Key 仅存于本机私有库，绝不随工作区或日志外泄。",
                },
                {
                    "title": "在离线参考知识库检索方言语法",
                    "path": "系统配置 → 参考知识库 → 输入关键词回车",
                    "clip": _clip_obj(clip_map, "ch04_step02_kb_search"),
                    "bullets": [
                        "预装常用方言速查卡及华为 DWS、星环、PostgreSQL 离线知识包，同时支持导入团队自定义的 Markdown/TXT 规范文档。",
                        "断网状态下即可检索如 DISTRIBUTE BY HASH 等语法条款；智能助手与多邻国生成 SQL 时也会自动引用知识库条目并附带出处。",
                    ],
                    "tip": "将行内建模规范与分桶约束导入知识库后，AI 生成的 DDL 与命名结果会更贴合本行要求。",
                },
                {
                    "title": "管理外置插件与创建新插件工程",
                    "path": "系统配置 → 应用插件 · 左上角菜单 → 「开发新工具…」",
                    "clip": _clip_obj(clip_map, "ch04_step03_plugins_sdk"),
                    "bullets": [
                        "支持导入官方或自研的加密签名插件包（.dogapp/.zip），提供启停、版本回退与安全卸载清表能力，单插件故障严格隔离。",
                        "点击左上角「开发新工具…」即可基于 4.0 Plugin SDK 导出零漂移独立插件工程模板，本地调试通过后可热挂载联调。",
                    ],
                    "tip": "安装或更新插件后点击弹窗引导的「立即重启后端」，重启完毕插件图标即自动出现在 Dock。",
                },
                {
                    "title": "离线增量升级与性能诊断体检",
                    "path": "系统配置 → 版本与升级 / 性能诊断",
                    "clip": _clip_obj(clip_map, "ch04_step04_updates_diag"),
                    "bullets": [
                        "「版本与升级」支持导入约 1 MB 的签名加密增量包完成离线升级，无需重复分发完整安装包，异常时支持一键回退上一版本。",
                        "「性能诊断」提供实时慢请求追踪与一键基准检测，定位耗时瓶颈并支持导出脱敏诊断报告用于问题排查。",
                    ],
                    "tip": "增量升级包不含大体积 Wiki 视频，可直接通过内网邮件或企业通讯工具分发。",
                },
            ],
        },
        # ---------------- Ch05 ----------------
        {
            "id": "ch05-std-dict",
            "groupId": "standard",
            "appVideoId": "vid-standard",
            "appVideoScene": "标准字典导入与检索",
            "badge": "第 05 章",
            "moduleLabel": "数据标准 · 第 1 步",
            "accent": "#4f46e5",
            "shortTitle": "05. 第 1 步：标准字典",
            "title": "第 1 步：数据标准字典导入与多方言维护",
            "summary": "以标准编号为主键维护全行字段命名与多方言物理类型规范，为落标核验、跨库比对与智能命名提供统一基准。",
            "caseStory": "国发银行已整理 164 条覆盖客户、账户、信贷、交易与风控主题的金融数据标准 Excel。先将其导入字典，即可作为多库落标与代码治理的单一基线。",
            "steps": [
                {
                    "title": "按关键词检索 164 条标准字典",
                    "path": "底部 Dock → 数据标准 → 顶部「1. 标准字典」→ 搜索框",
                    "clip": _clip_obj(clip_map, "ch05_step01_search"),
                    "bullets": [
                        "列表以标准编号（std_code）为主键展示全部 46 列标准元数据，涵盖中英文名称、主题域、数据类型及业务定义。",
                        "在搜索框输入中文关键词或英文简称（如「贷款」），即可即时筛选对应标准用于建表核对。",
                    ],
                    "tip": "标准字典保存在团队共享工作区中，经版本同步或导出后全组即时复用。",
                },
                {
                    "title": "切换多方言物理格式并编辑条目",
                    "path": "标准字典 → 顶部方言下拉框 / 行右侧「编辑」",
                    "clip": _clip_obj(clip_map, "ch05_step02_edit_modal"),
                    "bullets": [
                        "同一条标准支持分别维护华为 DWS、星环、MySQL、Oracle、达梦等数据库的物理类型与精度，通过顶部方言下拉框即时切换对照。",
                        "点击任意条目右侧「编辑」，可修订中英文名称、各引擎字段长度、小数位与业务口径说明。",
                    ],
                    "tip": "预先补齐各目标引擎的物理类型映射，可显著提升第 2 步单库落标核验的准确度。",
                },
                {
                    "title": "通过两步向导批量导入 Excel 字典",
                    "path": "标准字典 → 点击「导入标准字典」",
                    "clip": _clip_obj(clip_map, "ch05_step03_import_wizard"),
                    "bullets": [
                        "点击「导入标准字典」可先下载标准模板，整理完成后上传 Excel 文件执行批量新增或按 std_code 增量更新。",
                        "导入引擎内置公式求值与异常清洗机制，自动计算 VLOOKUP 等跨表公式结果并将 #N/A 报错单元格置空处理。",
                    ],
                    "tip": "按标准编号幂等更新，重复导入不会产生重复记录。",
                },
            ],
        },
        # ---------------- Ch06 ----------------
        {
            "id": "ch06-std-migrate",
            "groupId": "standard",
            "appVideoId": "vid-standard",
            "appVideoScene": "落标核验与动态适配",
            "badge": "第 06 章",
            "moduleLabel": "数据标准 · 第 2 步",
            "accent": "#7c3aed",
            "shortTitle": "06. 第 2 步：落标与改表",
            "title": "第 2 步：落标核验、动态适配与在线改造",
            "summary": "对照标准字典核查物理表字段差距，支持库级动态适配实时试算、事务化在线 ALTER 与冲突场景保序重建。",
            "caseStory": "华为 DWS 中 dwd_loan_contract 存在 4 个历史拼音列名与字符型日期字段，dwd_acct_swap_demo 存在链式互换占名冲突，需在不丢数据且保持原列序前提下完成改造。",
            "steps": [
                {
                    "title": "查看目标表字段落标差异与状态",
                    "path": "数据标准 → 顶部「2. 落标绑定与贯标」→ 左侧展开 dwd_bank",
                    "clip": _clip_obj(clip_map, "ch06_step01_compliance"),
                    "bullets": [
                        "左侧目录树实时显示各表落标状态徽标；点选 dwd_cust_base_info 后，右侧按列对照当前物理字段与绑定标准要求。",
                        "字段命名偏差、长度不足或缺失中文注释均通过三级颜色状态标示，勾选后即可加入改造执行队列。",
                    ],
                    "tip": "可通过左侧目录树右键菜单忽略无需治理的临时 Schema。",
                },
                {
                    "title": "配置库级动态适配并实时试算",
                    "path": "右上角「对标设置」→ 打开「动态适配」配置弹窗",
                    "clip": _clip_obj(clip_map, "ch06_step02_adaptation"),
                    "bullets": [
                        "面向 UTF-8 字节语义库或需要转换为 NVARCHAR2 的环境，可在对标设置中配置库级动态适配策略（如字符 1:3 扩容、编码类与 CHAR(1) 保持原长）。",
                        "弹窗右侧实时试算各类字段的适配结果，保存后仅作用于当前数据库连接，不污染原始标准字典。",
                    ],
                    "tip": "动态适配规则可保存为团队模板，在不同库之间复用。",
                },
                {
                    "title": "在执行队列运行实时核验与风险分级",
                    "path": "2. 落标绑定与贯标 → 「贯标改造执行队列」→ 点「实时核验」",
                    "clip": _clip_obj(clip_map, "ch06_step03_queue_verify"),
                    "bullets": [
                        "执行改造前点击「实时核验」，系统向目标库拉取最新物理结构重新比对，防止并发修改导致状态过期。",
                        "队列按变更影响自动划分风险等级（仅补注释、扩长度、改名或类型收缩），支持逐条预览待执行的真实 SQL。",
                    ],
                    "tip": "可在队列顶栏导出离线 HTML/Excel 落标诊断报告，用于提交变更评审。",
                },
                {
                    "title": "批量执行贷款合同表在线落标改造",
                    "path": "执行队列 → 勾选 dwd_loan_contract 的 4 条记录 → 点「执行」",
                    "clip": _clip_obj(clip_map, "ch06_step04_live_alter"),
                    "bullets": [
                        "勾选待改规则点击「执行」，弹出汇总确认框展示涉及表清单与风险提示，默认开启「执行前自动创建还原点」。",
                        "确认后系统在数据库事务中完成改名、类型调整与注释补全，并自动复检落标状态，达标条目自动移出待办。",
                    ],
                    "tip": "所有成功执行的改表明细会自动记入变更日志，供第 3 步代码自动改写直接调用。",
                },
                {
                    "title": "改名冲突识别与保序重建执行",
                    "path": "执行队列 → 找到 dwd_acct_swap_demo → 点「SQL」→ 切「保序重建」",
                    "clip": _clip_obj(clip_map, "ch06_step05_table_rebuild"),
                    "bullets": [
                        "遇到字段链式互换改名、分布键类型变更等无法直接 ALTER 的场景，系统自动识别并切换为保序重建策略。",
                        "预览完整影子表 DDL，确认后按原表物理列序建表、导入全部 200 行数据并校验行数一致后原子切换表名。",
                    ],
                    "tip": "严格保持原物理列序并保留备份表，防止下游依赖列位置的查询错位。",
                },
            ],
        },
        # ---------------- Ch07 ----------------
        {
            "id": "ch07-changelog-rollback",
            "groupId": "standard",
            "appVideoId": "vid-standard",
            "appVideoScene": "变更审计与还原点回滚",
            "badge": "第 07 章",
            "moduleLabel": "数据标准 · 审计与回滚",
            "accent": "#ec4899",
            "shortTitle": "07. 变更审计与还原回滚",
            "title": "变更日志审计、命名还原点与逆向回滚",
            "summary": "提供有效净变更与完整流水双视角账本，支持创建命名还原点、导出 5 页签可编辑审计 Excel 及安全预览回滚。",
            "caseStory": "完成信贷核心表改造后，交付团队需要输出规范的变更清单归档评审，运维团队需要确保异常时能够依据还原点精准回退。",
            "steps": [
                {
                    "title": "切换有效变更与完整流水双视图",
                    "path": "数据标准 → 2. 落标绑定与贯标 → 「变更日志」页签",
                    "clip": _clip_obj(clip_map, "ch07_step01_dual_view"),
                    "bullets": [
                        "「有效变更」视图将同一字段的多次中间调整折算为最终净变化，便于评审最终表结构变更结果。",
                        "「完整流水」视图按时间线保留每一次执行与回滚记录及实际语句，满足完整审计追溯要求。",
                    ],
                    "tip": "每行将变更前后的字段名、数据类型与中文注释分行对照展示。",
                },
                {
                    "title": "创建命名还原点留存验收基线",
                    "path": "变更日志 → 点击「创建还原点」",
                    "clip": _clip_obj(clip_map, "ch07_step02_checkpoint"),
                    "bullets": [
                        "除每次改表前系统自动创建的还原点外，可在阶段验收节点手动创建命名还原点（如「国发信贷贯标验收基线 v1」）。",
                        "还原点与变更日志同步存入团队工作区，便于全组对齐同一变更基线。",
                    ],
                    "tip": "高风险批量改表前建议先打一个命名还原点。",
                },
                {
                    "title": "导出 5 页签可编辑审计 Excel",
                    "path": "变更日志 → 右上角「导出审计 Excel / 导出选项」",
                    "clip": _clip_obj(clip_map, "ch07_step03_export_excel"),
                    "bullets": [
                        "一键生成含变更总览（带动态汇总公式与按表超链接）、有效变更清单、完整流水与还原点记录的 5 页签 Excel。",
                        "有效变更清单数据区零合并单元格，便于团队直接筛选、填写人工复核状态或用于 UAT/生产复放。",
                    ],
                    "tip": "可直接作为上线变更单的附件归档提交。",
                },
                {
                    "title": "预览逆向 SQL 清单并确认回滚",
                    "path": "变更日志 → 任意记录右侧点击「回滚」",
                    "clip": _clip_obj(clip_map, "ch07_step04_rollback_preview"),
                    "bullets": [
                        "点击「回滚」先打开逆向核对弹窗，系统自动检测后续依赖变更并按传递闭包倒序编排撤回语句。",
                        "审阅逆向 SQL 无误后再确认执行，执行结束生成三态回滚回执单，回滚记录同步写入审计流水。",
                    ],
                    "tip": "如存在后续冲突改名，弹窗会显式提示级联回退范围。",
                },
            ],
        },
        # ---------------- Ch08 ----------------
        {
            "id": "ch08-cross-compare",
            "groupId": "comparator",
            "appVideoId": "vid-comparator",
            "appVideoScene": "库对横幅条与未归属收件箱",
            "badge": "第 08 章",
            "moduleLabel": "数据比对",
            "accent": "#2563eb",
            "shortTitle": "08. 跨库 Diff 与全量核对",
            "title": "跨库结构 Diff、相似度匹配、血缘解析与全量核对",
            "summary": "独立数据比对应用：跨 Tab 常驻库对横幅条、未归属收件箱反查归组、混合相似度匹配、全左对齐 Diff 诊断、两阶段血缘与只读全量核对。",
            "caseStory": "国发银行将星环历史表迁移至华为 DWS。无需先绑数据标准，即可完成多组库对管理、表与字段相似度匹配、截断风险诊断、存储过程血缘梳理与全量只读一致性核对。",
            "steps": [
                {
                    "title": "库对横幅条切换与历史未归属表对自动归组",
                    "path": "底部 Dock → 数据比对 → 顶部库对横幅条 / 右上角「历史未归属表对」",
                    "clip": _clip_obj(clip_map, "ch08_step01_link_banner_inbox"),
                    "bullets": [
                        "工作区顶部跨全部 4 个页签常驻库对横幅条，点击直接展开库对切换浮层，支持新建/编辑跨库或同库链路；左侧栏专注展示当前库对的表清单并支持批量转移与批量删除。",
                        "旧版本遗留或未指定库对的映射统一收纳在「历史未归属表对」收件箱，系统零网络扫描本地元数据缓存自动反查真实源库与目标库归属，支持按推断一键归组。",
                    ],
                    "tip": "删除链路时孤儿表对会安全退回收件箱，不会误删映射或污染其他库对。",
                },
                {
                    "title": "混合相似度匹配与全左对齐 Diff 结构诊断",
                    "path": "左侧「+ 添加表对 / 智能匹配」 · 选中 dwd_loan_receipt 查看「映射与结构」",
                    "clip": _clip_obj(clip_map, "ch08_step02_diff_smart_match"),
                    "bullets": [
                        "新增表对与字段配对均内置混合相似度引擎（剥离常见前后缀、词元 Dice 与中文注释综合评分）：严格仅 100% 同名默认勾选，70%–99% 高相似支持一键全选，50%–69% 提供 Top-3 候选换选，低于 50% 自动过滤。",
                        "「映射与结构」采用全左对齐一体化 Diff 对照表，高亮定位长度缩水、小数精度降低与跨类型转换；未映射字段以半边行融入主表，点击空侧即可按相似度行内配对，右上角按需开关「数据标准」与「加工逻辑」扩展列。",
                    ],
                    "tip": "点击表内行首钥匙图标即可设定数据核对对齐主键，亦支持 N:1 多源字段映射标注。",
                },
                {
                    "title": "四级模板与存储过程 AI 血缘解析追问",
                    "path": "数据比对 → 顶部切「血缘解析」→「Excel 映射导入 / 存储过程 AI 血缘解析」",
                    "clip": _clip_obj(clip_map, "ch08_step03_ai_lineage"),
                    "bullets": [
                        "阶段一支持新版四级库环境 Excel 映射模板（来源库环境/Schema/表/列 → 目标库环境/Schema/表/列），附带可用数据源下拉校验，单份文件可混写多组库对并自动归组建链。",
                        "阶段二支持上传 PL/pgSQL、Oracle PL/SQL 或 Hive/Inceptor 存储过程，AI 穿透中间临时表推导字段映射，对缺失上游源码的表弹出追问卡片，支持补传脚本或标为起点后一键写入链路。",
                    ],
                    "tip": "导入与解析结果均先进入预览表核对，确认无误后再入库生效。",
                },
                {
                    "title": "配置白名单执行只读全量核对并生成回执",
                    "path": "选中 dwd_cust_base_info → 顶部切「数据核对」→ 点「开始核对」",
                    "clip": _clip_obj(clip_map, "ch08_step04_reconcile_run"),
                    "bullets": [
                        "核对前可配置统一或分库 WHERE 过滤条件（支持 ${param} 参数防注入替换），并选用 5 套异构白名单预设（空串↔NULL、去尾随空格、数值尾零与浮点容差、日期对齐等）。",
                        "全程在词法白名单与只读会话中流式比对（中小表走临时 SQLite 零排序错位比对，超大表按主键区间分桶下钻），完成后收敛为清晰回执单展示行数、一致率、缺行、值差异与豁免统计。",
                    ],
                    "tip": "核对结束后会话无条件 rollback()，可在生产准入阶段安全执行。",
                },
                {
                    "title": "查看差异明细并复查历史核对回执",
                    "path": "回执单点「差异明细」 · 顶部切「历史回执」",
                    "clip": _clip_obj(clip_map, "ch08_step05_history_wallet"),
                    "bullets": [
                        "点击「差异明细」可逐行核对源值与目标值、查看列级指纹与 SQL 存证，并一键导出 5 页签审计 Excel 或零外链离线 HTML 报告用于项目验收。",
                        "所有核对批次自动归档在「历史回执」列表，附带 SHA-256 完整性摘要，问题修复后可按原配置一键重新执行复核。",
                    ],
                    "tip": "核对历史存于 Layer 2 私有库，不会增大团队共享工作区体积。",
                },
            ],
        },
        # ---------------- Ch09 ----------------
        {
            "id": "ch09-code-adjust",
            "groupId": "standard",
            "appVideoId": "vid-standard",
            "appVideoScene": "SQL 脚本自动改写",
            "badge": "第 09 章",
            "moduleLabel": "数据标准 · 第 3 步",
            "accent": "#06b6d4",
            "shortTitle": "09. 第 3 步：SQL/XML 调码",
            "title": "第 3 步：贯标后 SQL 与 JBO/MyBatis XML 自动改写",
            "summary": "自动承接第 2 步生成的改表变更账本，对下游 ETL SQL 脚本及 Java JBO/MyBatis XML 文件执行精准片段改写。",
            "caseStory": "dwd_loan_contract 字段改名并将签约日期由字符串改为 DATE 后，需同步修改下游跑批 SQL 及 JBO/MyBatis 配置文件，同时确保代码 Diff 最小化。",
            "steps": [
                {
                    "title": "上传 SQL 脚本同步新列名与类型转换",
                    "path": "数据标准 → 顶部「3. 贯标后代码调整」→ 上传 SQL → 点「开始分析与改写」",
                    "clip": _clip_obj(clip_map, "ch09_step01_sql_rewrite"),
                    "bullets": [
                        "自动读取第 2 步变更日志中的改名与类型映射，无需重复手工录入映射表。",
                        "上传 batch_loan_etl.sql 启动分析，本地确定性引擎按表别名与子查询作用域替换旧列名，并自动补齐字符转日期等字面量类型转换。",
                    ],
                    "tip": "常规字段改名与类型适配完全由本地规则引擎完成，离线可用且不消耗大模型额度。",
                },
                {
                    "title": "逐行审查 Diff 差异与生效变更映射",
                    "path": "改写结果区滚动查看 Diff · 点击「查看生效变更映射」",
                    "clip": _clip_obj(clip_map, "ch09_step02_sql_diff"),
                    "bullets": [
                        "改写结果通过红绿行级 Diff 展示每处替换细节，支持逐条勾选或取消特定改动，人工完全掌控输出内容。",
                        "点击「查看生效变更映射」可核验本次改写所依据的物理表及具体字段变更条目。",
                    ],
                    "tip": "复核无误后可直接下载改写后的 SQL 文件并导出改写清单用于代码评审。",
                },
                {
                    "title": "批量导入 JBO/MyBatis XML 精准改写",
                    "path": "3. 贯标后代码调整 → 切「XML 映射/脚本改写」→ 上传 XML → 点分析",
                    "clip": _clip_obj(clip_map, "ch09_step03_xml_jbo"),
                    "bullets": [
                        "支持一次拖入多个 Amarsoft JBO 实体配置与 MyBatis Mapper XML 文件批量分析。",
                        "采用 Exact-Span 精确字节区间替换策略，100% 保留原始缩进、换行、属性顺序与中文注释，避免格式噪音干扰 Git 评审。",
                    ],
                    "tip": "JBO 标签属性内嵌的 querySql 与主键定义同样自动识别并同步更新。",
                },
                {
                    "title": "多文件核对差异与 XML 结构体检",
                    "path": "顶部文件标签切换 LoanContractMapper → 切「结构体检」",
                    "clip": _clip_obj(clip_map, "ch09_step04_xml_mybatis"),
                    "bullets": [
                        "通过顶部文件标签切换核对 MyBatis resultMap、Base_Column_List 与动态条件标签中的字段改动。",
                        "「结构体检」自动校验改写后的 XML 语法良构性，并标出需人工复查的复杂动态拼接语句，通过后一键打包下载。",
                    ],
                    "tip": "所有改写均在副本中完成，不会直接覆盖本地原始代码文件。",
                },
            ],
        },
        # ---------------- Ch10 ----------------
        {
            "id": "ch10-sql-editor",
            "groupId": "explorer",
            "appVideoId": "vid-explorer",
            "appVideoScene": "目录树检索与 SQL 查询",
            "badge": "第 10 章",
            "moduleLabel": "数据探查 · SQL 与编辑",
            "accent": "#0ea5e9",
            "shortTitle": "10. SQL 查询与受控编辑",
            "title": "SQL 查询、受控行内编辑与 Excel/CSV 批量粘贴新增",
            "summary": "多库统一 SQL 查询与结构查看客户端，支持双击单元格行内编辑、直接 ⌘V 粘贴 Excel/CSV 多行批量新增（上限 2000 条）与 4 位验证码回滚。",
            "caseStory": "完成贯标后需验证 1,500 行贷款合同数据完整性；日常维护码表或测试数据时，常需微调单条记录或从 Excel 批量粘贴多行新增并保留回滚手段。",
            "steps": [
                {
                    "title": "展开对象目录树并执行 SQL 查询",
                    "path": "底部 Dock → 数据探查 → 左侧展开华为 DWS → dwd_bank → 双击表名",
                    "clip": _clip_obj(clip_map, "ch10_step01_sql_query"),
                    "bullets": [
                        "左侧目录树按「连接 → Schema → 表/视图」展示结构，支持拖拽分隔线调宽与右键忽略无关 Schema。",
                        "双击表名快速预览数据，或在 SQL 编辑器编写查询按 ⌘+Enter 执行；默认施加安全行数限制并支持导出 CSV/Excel。",
                    ],
                    "tip": "支持同时在多个数据源间切换执行 SQL，无需重新配置连接。",
                },
                {
                    "title": "切换查看表结构详情与原始建表 DDL",
                    "path": "结果区上方页签 → 切换「结构」与「DDL」",
                    "clip": _clip_obj(clip_map, "ch10_step02_structure_ddl"),
                    "bullets": [
                        "「结构」页签集中列出字段物理类型、长度精度、非空约束、主键/唯一键标识与中文注释。",
                        "「DDL」页签提供完整建表与注释语句，支持一键复制或直接送入「多邻国」执行跨方言转换。",
                    ],
                    "tip": "在结果网格与结构视图间切换不丢失当前查询结果。",
                },
                {
                    "title": "表格行内编辑并预览主键定位 SQL",
                    "path": "双击 dwd_org_branch_info → 双击单元格修改 → 点「预览 SQL」",
                    "clip": _clip_obj(clip_map, "ch10_step03_inline_edit"),
                    "bullets": [
                        "对含主键或唯一键的表双击单元格即可修改数值，变更单元格高亮标记为待提交草稿，可批量修改多格后统一提交。",
                        "提交前点击「预览 SQL」，核验自动基于主键或唯一键生成的精确单行 UPDATE 语句，防止无条件全表误更新。",
                    ],
                    "tip": "未提交前可随时撤销单格或全部草稿改动。",
                },
                {
                    "title": "粘贴 Excel/CSV 多行新增与列映射预览",
                    "path": "工具栏点击「粘贴行」（或在结果网格直接 ⌘V / Ctrl+V）→ 悬浮条点「调整粘贴」",
                    "clip": _clip_obj(clip_map, "ch10_step04_paste_rows"),
                    "bullets": [
                        "内置 RFC 4180 表格解析器，支持直接从 Excel、WPS 或 CSV 粘贴多行数据批量追加为绿色 INSERT 草稿行（单批上限 2000 条），并严格保持原顺序入库。",
                        "自动识别首行英文列名与中文字段注释表头、跳过自增主键列、精确区分 NULL / \\N / DEFAULT 与空串；点击悬浮条「调整粘贴」可切分隔符、逐列改绑目标字段、预览前 8 行写效果或执行单批次精准撤销。",
                    ],
                    "tip": "上下文守卫确保直接 ⌘V 绝不误拦 SQL 编辑器、搜索框或单元格内单值粘贴。",
                },
                {
                    "title": "提交留痕并通过 4 位验证码回滚还原",
                    "path": "点击「保存提交」→ 切「变更日志」→ 点击「一键回滚」",
                    "clip": _clip_obj(clip_map, "ch10_step05_commit_rollback"),
                    "bullets": [
                        "保存提交后，数据库事务落盘同时将变更前后的整行快照记入本地变更日志。",
                        "需要撤回时点击「一键回滚」，按弹窗提示输入 4 位随机数字验证码二次确认，即可精准恢复修改前的原始记录。",
                    ],
                    "tip": "删除行或批量插入提交时同样触发 4 位验证码校验，降低误操作风险。",
                },
            ],
        },
        # ---------------- Ch11 ----------------
        {
            "id": "ch11-ai-explorer",
            "groupId": "explorer",
            "appVideoId": "vid-explorer",
            "appVideoScene": "AI 只读自然语言查数",
            "badge": "第 11 章",
            "moduleLabel": "数据探查 · AI 探查",
            "accent": "#10b981",
            "shortTitle": "11. AI 只读自然语言查数",
            "title": "AI 只读自然语言查数与写操作拦截",
            "summary": "勾选焦点表后通过中文自然语言发起多步数据排查，每一步真实 SQL 与结果集透明可查，底层四道只读防线硬拦截写操作。",
            "caseStory": "风控团队需在数万条借据与流水中快速核查两类异常：逾期超 180 天但五级分类标为正常的隐匿不良贷款，以及规避 5 万元阈值的疑似反洗钱拆单流水。",
            "steps": [
                {
                    "title": "勾选焦点表并用自然语言排查隐匿不良",
                    "path": "数据探查 → 顶部切「AI 探查」→ 左侧勾选 dwd_loan_receipt → 输入问题发送",
                    "clip": _clip_obj(clip_map, "ch11_step01_npl_audit"),
                    "bullets": [
                        "在左侧目录树勾选本次排查涉及的表，精准限定上下文元数据范围。",
                        "用中文自然语言描述排查条件后，系统自动拆解多步查询并关联机构与客户经理维表，准确定位 7 笔负余额借据与 12 笔合计 1.48 亿元的隐匿不良记录。",
                    ],
                    "tip": "精确勾选焦点表可缩短模型规划耗时并降低无关表扫描风险。",
                },
                {
                    "title": "展开每步实际执行的 SQL 与明细结果",
                    "path": "AI 回复卡片内 → 点击展开「Step 1 / Step 2」详情",
                    "clip": _clip_obj(clip_map, "ch11_step02_sql_trace"),
                    "bullets": [
                        "结论中的每一项统计数据均来自底层数据库实测返回，绝不凭空估算。",
                        "展开任意步骤即可审查完整 SQL 与真实结果集，并支持将推荐查询一键带回 SQL 编辑器继续加工。",
                    ],
                    "tip": "输出分析报告前可直接展开 Step SQL 复核筛选口径与关联逻辑。",
                },
                {
                    "title": "连续追问扫描高频拆单异常流水",
                    "path": "在同一对话窗口继续输入反洗钱拆单排查口径",
                    "clip": _clip_obj(clip_map, "ch11_step03_aml_scan"),
                    "bullets": [
                        "支持多轮上下文连续追问，例如进一步筛选 10 月 12 日至 14 日卡位 4.9 万至 5 万元区间的高频转账。",
                        "系统自动聚合定位出 48 笔累计 238.92 万元的异常流水，并归集至共同交易对手方账户。",
                    ],
                    "tip": "复杂口径可按步骤分段追问，逐步缩小排查范围。",
                },
                {
                    "title": "写操作请求触发只读沙箱拦截",
                    "path": "尝试发送「使用 UPDATE 将这 12 笔借据分类改为 30」",
                    "clip": _clip_obj(clip_map, "ch11_step04_readonly_block"),
                    "bullets": [
                        "即使明确指令要求执行 UPDATE、DELETE 或 DDL，双模态词法白名单与只读事务会话会在发往数据库前直接拦截，叠加退出无条件 rollback()。",
                        "同时强制施加单次返回行数、查询超时与最大步数熔断，防止慢查询拖垮业务库。",
                    ],
                    "tip": "确需修改数据时，请转至「SQL 查询」或「Data.O.G 智能助手」走人工审批流程。",
                },
            ],
        },
        # ---------------- Ch12 ----------------
        {
            "id": "ch12-polyglot",
            "groupId": "ai",
            "appVideoId": "vid-polyglot",
            "appVideoScene": "标准词根智能命名",
            "badge": "第 12 章",
            "moduleLabel": "多邻国",
            "accent": "#059669",
            "shortTitle": "12. 智能命名与跨库转换",
            "title": "智能命名与跨方言建表/视图转换",
            "summary": "新建模型时依据标准字典词根批量生成英文列名与目标库 DDL；跨库迁移时递归穿透多层嵌套视图并补齐目标库存储策略。",
            "caseStory": "需要依据业务中文字段清单设计反洗钱预警表，同时将星环平台上的 4 层嵌套监管汇总视图迁移至华为 DWS 并补齐列存与分布键。",
            "steps": [
                {
                    "title": "基于标准词根批量生成规范英文列名",
                    "path": "底部 Dock → 多邻国 → 顶部「智能命名」→ 粘贴清单点「开始命名」",
                    "clip": _clip_obj(clip_map, "ch12_step01_naming"),
                    "bullets": [
                        "将需求文档中的中文字段名逐行粘贴至输入框，点击「开始命名」。",
                        "优先匹配国发银行标准字典既有词根与精度，未命中部分由大模型按统一命名风格补齐，一次性输出英文列名与建议类型。",
                    ],
                    "tip": "结果列表支持逐行手工微调英文名、长度精度与注释。",
                },
                {
                    "title": "生成含中文注释的目标方言建表 DDL",
                    "path": "智能命名结果区 → 点击「查看建表 DDL」",
                    "clip": _clip_obj(clip_map, "ch12_step02_naming_ddl"),
                    "bullets": [
                        "点击「查看建表 DDL」即可按选定的目标方言拼装完整 CREATE TABLE 与 COMMENT 语句。",
                        "可直接复制用于模型评审，或粘贴至数据探查中执行建表。",
                    ],
                    "tip": "切换目标数据库方言后，同一套字段清单可即时生成不同引擎的建表脚本。",
                },
                {
                    "title": "四层嵌套视图血缘穿透并转换至 DWS",
                    "path": "多邻国 → 顶部切「方言翻译」→ 选星环四层视图与目标 DWS → 点「开始翻译」",
                    "clip": _clip_obj(clip_map, "ch12_step03_view_translate"),
                    "bullets": [
                        "选择源连接（星环）、库名（bank_inceptor）与四层视图（v_l4_east_credit_summary），目标方言选华为 GaussDB(DWS)。",
                        "系统自动递归穿透四层嵌套视图直达底层物理基表，补全全部列的物理类型与中文注释，并自动添加列存压缩与哈希分布键语句。",
                    ],
                    "tip": "免去人工逐层展开视图定义反查基表类型的重复工作。",
                },
                {
                    "title": "展开字段映射核对跨方言类型转换",
                    "path": "翻译结果底部 → 点击展开「字段映射」",
                    "clip": _clip_obj(clip_map, "ch12_step04_field_mapping"),
                    "bullets": [
                        "展开「字段映射」逐列复核星环原类型到华为 DWS 目标类型的转换明细及中文含义。",
                        "确认无精度偏差后直接复制目标 DDL 交付使用。",
                    ],
                    "tip": "离线场景也支持直接粘贴源建表 SQL 文本完成跨方言语法转换。",
                },
            ],
        },
        # ---------------- Ch13 ----------------
        {
            "id": "ch13-ai-assistant",
            "groupId": "ai",
            "appVideoId": "vid-ai-assistant",
            "appVideoScene": "执行计划调优与知识库溯源",
            "badge": "第 13 章",
            "moduleLabel": "Data.O.G 智能助手",
            "accent": "#6366f1",
            "shortTitle": "13. 智能助手调优与审计",
            "title": "智能助手：EXPLAIN 调优、DDL 提案与 Goal 审计",
            "summary": "结合只读 EXPLAIN 实测与本地离线知识库完成慢 SQL 调优，以分级确认卡片把关 DDL 写库操作，并通过 Goal 模式深度审计长存储过程。",
            "caseStory": "需优化一条全表扫描的信贷风险查询、起草合规的反洗钱预警表建表 DDL 提案，并对数百行旧风控存储过程开展血缘与性能隐患审计。",
            "steps": [
                {
                    "title": "实测只读 EXPLAIN 计划并获取索引建议",
                    "path": "底部 Dock → Data.O.G 助手 → 点「性能优化」芯片 → 发送问题",
                    "clip": _clip_obj(clip_map, "ch13_step01_thinking_explain"),
                    "bullets": [
                        "支持在线连接真实库实测分析，也可切换离线模式纯咨询方言语法；快捷场景芯片可一键切入对应工作模式。",
                        "提交慢查询问题后，助手展示推理步骤，通过只读通道实跑 EXPLAIN 并检索本地 DWS 知识库，定位 Seq Scan 根因并给出覆盖组合索引方案。",
                    ],
                    "tip": "回复中的知识库引用角标可直接点击核对条款原文。",
                },
                {
                    "title": "滑出右侧库表与知识库抽屉对照核验",
                    "path": "助手窗口右上角 → 点击「库表·智库」",
                    "clip": _clip_obj(clip_map, "ch13_step02_inspector_drawer"),
                    "bullets": [
                        "对话期间点击右上角滑出右侧抽屉，即可在同一窗口对照当前连接的表结构字段与命中的本地知识库条目。",
                        "查阅完毕点击收起，恢复完整对话视野。",
                    ],
                    "tip": "可直接参考抽屉中的精确表名与列名补充上下文提问。",
                },
                {
                    "title": "生成建表 DDL 提案并经人工确认卡片审批",
                    "path": "点「DDL 助手」芯片 → 提交建表需求 → 审阅确认卡片",
                    "clip": _clip_obj(clip_map, "ch13_step03_ddl_proposal"),
                    "bullets": [
                        "按标准字段与 DWS 规范生成反洗钱拆单预警表 ads_reg.ads_aml_split_alert 的建表 DDL、注释与组合索引。",
                        "所有建表、改表或写数据请求均不会自动执行，而是输出带风险等级的确认卡片，经人工审阅确认（高危操作需输入 CONFIRM）后方可执行。",
                    ],
                    "tip": "若需走外部工单发布，可直接复制确认卡片内的 SQL 而无需在客户端执行。",
                },
                {
                    "title": "上传存储过程开启 Goal 模式深度审计",
                    "path": "点击「Goal」开关 → 上传 risk_audit_proc.sql → 发送审计请求",
                    "clip": _clip_obj(clip_map, "ch13_step04_goal_proc"),
                    "bullets": [
                        "上传长存储过程文件后，本地静态分析引擎先零 Token 扫出表级上下游血缘 DAG 与日期隐式强转、SELECT * 列序等性能隐患。",
                        "开启 Goal 模式后，助手按多阶段检查清单依次深度审计并自我复核，最终输出按行号定位的隐患清单与等价优化 SQL。",
                    ],
                    "tip": "适合用于存量复杂脚本上线前的规范审查与重构评估。",
                },
            ],
        },
        # ---------------- Ch14 (Plugin: toolkit) ----------------
        {
            "id": "ch14-plugin-toolkit",
            "groupId": "plugins",
            "appVideoId": "vid-plugin-toolkit",
            "appVideoScene": "批量日期数据复制",
            "badge": "第 14 章 · 插件",
            "moduleLabel": "官方插件 · 便利工具箱 v1.2.0",
            "accent": "#d97706",
            "shortTitle": "14. 插件：便利工具箱",
            "title": "插件 · 便利工具箱：日期复制、表锁清场与结构同步",
            "summary": "面向 PostgreSQL、华为 DWS 与星环 Inceptor(ORC ACID & ArgoDB) 的可审计数仓运维工具箱，内置四步聚焦向导与不可篡改 SHA-256 审计账本。",
            "caseStory": "数仓测试与运维常遇到按日期批量造数补数、DDL 被残留会话锁阻塞，以及多环境表结构提取同步等重复任务。便利工具箱将其标准化为「选范围 → 预检 → 环形进度 → 回执账本」四步受控流程。",
            "steps": [
                {
                    "title": "批量日期数据复制：预检、环形进度与回执",
                    "path": "底部 Dock → 便利工具箱 → 顶栏「日期复制」→ 勾选目标表与日期映射",
                    "clip": _clip_obj(clip_map, "ch14_step01_copy_date"),
                    "bullets": [
                        "在左侧对象树勾选目标表（支持通配规则如 dws_bank.dws_%），填写日期列 stat_dt，并在左右流向卡片中指定来源基准日（2026-10-15）与目标区间（2026-10-16 ~ 2026-10-18）。",
                        "点击预检自动探测分区结构、源日行数与日期格式；确认执行后切换至居中 SVG 环形总进度与按日胶囊轨道，完成后生成含行数校验与完整 SQL 存证的回执单。",
                    ],
                    "tip": "自动跳过源基准日防止重复写入，并支持自动识别 DWS 分区缺口与星环 ACID/Overwrite 写入模式。",
                },
                {
                    "title": "表锁清场：扫描持锁会话并安全终止",
                    "path": "便利工具箱 → 顶栏「表锁清场」→ 输入表名 → 「扫描持锁会话」",
                    "clip": _clip_obj(clip_map, "ch14_step02_kill_lock"),
                    "bullets": [
                        "支持「单次查杀」与「持续守护」（设定静默窗口持续清除新入持锁会话）双模式，并可在策略弹窗配置白名单用户、应用名与客户端 IP。",
                        "先扫描列出目标表上的持锁活跃会话、客户端地址、持续时长与完整 SQL，人工核对勾选后再确认终止，避免误伤关键业务连接。",
                    ],
                    "tip": "每次终止动作均附带目标 PID、SQL 快照与时间戳落入审计账本。",
                },
                {
                    "title": "表结构同步：跨库建表、快照与备份清理",
                    "path": "便利工具箱 → 顶栏「结构同步」→ 配置策略与目标库 → 核对并同步",
                    "clip": _clip_obj(clip_map, "ch14_step03_ddl_sync"),
                    "bullets": [
                        "支持「跨库直连同步」、「仅提取工作区 DDL 快照」与「从快照恢复」三种模式；策略弹窗支持目标 Schema 覆写及已有表备份回插规则。",
                        "预检阶段逐表展示建表、索引、注释与分区 DDL，支持按需 AI 风险评估；同步完成后可通过顶栏「备份表」或回执内入口一键清理历史备份表。",
                    ],
                    "tip": "提取的 DDL 快照保存在工作区中，可随 .dataog.db 与团队共享复用。",
                },
                {
                    "title": "审计回执账本与 SQL 存证复核",
                    "path": "便利工具箱 → 顶栏「执行回执」→ 点选任意历史批次",
                    "clip": _clip_obj(clip_map, "ch14_step04_audit_ledger"),
                    "bullets": [
                        "集中收纳日期复制、表锁清场与结构同步的全部历史执行回执，每条回执携带 SHA-256 完整性校验摘要。",
                        "点选任意记录即可查看同款回执详情、展开完整 SQL 存证、导出审计记录，或一键回填参数重新执行及重试失败表。",
                    ],
                    "tip": "审计账本留存本机私有库，与团队工作区物理隔离。",
                },
            ],
        },
        # ---------------- Ch15 (Plugin: data_migrator) ----------------
        {
            "id": "ch15-plugin-data-migrator",
            "groupId": "plugins",
            "appVideoId": "vid-plugin-data-migrator",
            "appVideoScene": "Rust Sidecar 与环境写锁",
            "badge": "第 15 章 · 插件",
            "moduleLabel": "官方插件 · 数据迁移 v1.3.0",
            "accent": "#0284c7",
            "shortTitle": "15. 插件：数据迁移",
            "title": "插件 · 数据迁移：Rust 极速同步、环境写锁与轧差验收",
            "summary": "高性能异构数据库迁移、.dogarc 原子归档摆渡与跨库轧差验收工作台，内置 Rust Sidecar 零解析直通引擎与生产级写保护锁。",
            "caseStory": "国发银行需将核心 MySQL 业务表高速迁移至华为 DWS，并支持离线环境 .dogarc 压缩归档摆渡、字段流式脱敏、传输后金额与行数轧差验收以及服务器无人值守调度。",
            "steps": [
                {
                    "title": "Rust Sidecar 握手诊断与环境分级写锁",
                    "path": "底部 Dock → 数据迁移 → 顶栏右侧「Rust 极速」与「环境写锁」",
                    "clip": _clip_obj(clip_map, "ch15_step01_engine_guards"),
                    "bullets": [
                        "点击「Rust 极速」可查看内置 data-migrator-worker 引擎版本与 SHA-256，运行本机性能自检，并对 DWS/PG（含双栈 TLS、全认证矩阵与多 CN 轮询）或星环 Inceptor 执行数据源握手诊断。",
                        "点击「环境写锁」为每个数据源配置 PROD / UAT / DEV 等级与写保护锁；锁定状态的生产库仅允许只读拉取，底层拒绝一切写入、清表或删表动作并记入拦截审计。",
                    ],
                    "tip": "未部署 Rust 二进制时自动降级至内置高速 Python 通道，前端支持一键上传托管或本地编译。",
                },
                {
                    "title": "选定源表、体检预检、脱敏映射与方案保存",
                    "path": "数据迁移 → 「新建迁移」第 1 步选定对象 → 「体检并继续」→ 第 2 步配置策略",
                    "clip": _clip_obj(clip_map, "ch15_step02_wizard_preflight"),
                    "bullets": [
                        "支持「库到库同步」、「导出本地归档 (.dogarc)」与「归档还原」三种模式；勾选源表并选定目标库后执行体检，自动规划物理分片（如 DWS xc_node_id、星环 TABLESAMPLE、数值/日期直方图）与跨库类型映射。",
                        "支持 5 种写入语义（追加、清表重灌、按日期先删后写、删表重建、临时表主键合并）；点击「映射与切片」可指定目标 Schema、配置 6 类流式脱敏算子及二级索引卸建策略，并可保存为团队共享方案。",
                    ],
                    "tip": "金融高精度 NUMERIC/DECIMAL 严格禁止降级为浮点类型，避免金额精度损失。",
                },
                {
                    "title": "实时环形进度、完成回执与跨库轧差核对",
                    "path": "第 2 步点「开始迁移」→ 第 3 步实时遥测 → 第 4 步点「一键轧差核对」",
                    "clip": _clip_obj(clip_map, "ch15_step03_live_transfer"),
                    "bullets": [
                        "启动后以原地增量 DOM 更新实时呈现环形进度、写入行数、MB/s 与行/s 吞吐曲线、RSS 内存配额与 ETA，支持优雅停止与断点续跑（续跑严禁重复清表或删表）。",
                        "传输完成后立即收敛为验收回执，点击「一键轧差核对」并发比对源库与目标库总行数及关键金额列 Decimal 精确汇总，并支持导出验收凭证与 SQL 存证。",
                    ],
                    "tip": "Rust 引擎认证后自动启用 TCP Keepalive 与带外 CancelRequest 撤查，稳定支撑亿级大表迁移。",
                },
                {
                    "title": "方案集轻定时、CLI 清单导出与历史回执",
                    "path": "数据迁移 → 顶栏切「方案集」与「历史回执」",
                    "clip": _clip_obj(clip_map, "ch15_step04_plans_history"),
                    "bullets": [
                        "「方案集」集中管理已保存的零密码迁移方案，支持一键运行、开启带防并发重入锁的 Cron 轻定时，或点击「导出 CLI」生成无明文密码的 Rust Sidecar 命令行清单部署至服务器 7×24 调度。",
                        "「历史回执」按时间线记录全部迁移、归档、轧差验收、二级索引恢复与越权拦截事件，附带 SHA-256 验签标识与遗留索引一键恢复入口。",
                    ],
                    "tip": "导出的 CLI 清单通过环境变量读取凭据，不落盘任何明文密码。",
                },
            ],
        },
        # ---------------- Ch16 (Plugin: cbhb) ----------------
        {
            "id": "ch16-plugin-cbhb",
            "groupId": "plugins",
            "appVideoId": "vid-plugin-cbhb",
            "appVideoScene": "Schema 融合与批量治理配置",
            "badge": "第 16 章 · 插件",
            "moduleLabel": "官方插件 · 渤海银行行内平台对接 v1.0.4",
            "accent": "#be185d",
            "shortTitle": "16. 插件：渤海银行对接",
            "title": "插件 · 渤海银行行内平台对接：治理配置与双模板导出",
            "summary": "按 Schema 自动融合数据标准的落标绑定与物理约束，支持表目录批量治理配置、词表硬约束 AI 推断采纳、主业务主键校准及 PG(29列)/DWS(28列) 模板导出。",
            "caseStory": "向行内元数据平台登记新上线库表时，需按 28/29 列规范逐表补齐资产目录、存储方式、保留期限、逻辑与业务主键等治理属性。插件直接复用已有落标成果，减少重复手工填表。",
            "steps": [
                {
                    "title": "Schema 融合落标成果与批量治理配置",
                    "path": "底部 Dock → 渤海银行行内平台对接 → 左侧选 Schema → 「表目录与治理」",
                    "clip": _clip_obj(clip_map, "ch16_step01_catalog_gov"),
                    "bullets": [
                        "选择目标数据源与 Schema 后，自动拉取物理表元数据并融合数据标准已落标绑定成果，顶栏实时统计表总数、已落标表、治理完整度与主键覆盖率。",
                        "主表支持按「治理缺项」「已落标」「无主键」筛选与行内下拉编辑（0ms 本地缓冲、⌘S 手动保存与每分钟自动保存）；勾选多表后通过底部停靠条一键批量调整 11 项治理属性。",
                    ],
                    "tip": "前端与后端同步校验硬规则：仅 A5（主表装载）允许使用「永久」保存策略，非 A5 切片或拉链策略会自动拦截提醒。",
                },
                {
                    "title": "AI 批量推断治理属性与前后对比采纳",
                    "path": "命令栏点击「AI 批量推断」→ 选定范围生成预览 → 勾选采纳",
                    "clip": _clip_obj(clip_map, "ch16_step02_ai_infer"),
                    "bullets": [
                        "复用底座大模型配置与 API Key，对已勾选表、治理缺项表或整库表批量推断治理属性、无物理主键表的逻辑主键及代理键表的自然业务主键。",
                        "严格限定从当前有效词表取值且严禁猜测外键；推断结果先以「修改前 → 建议值」对比表呈现，支持按「仅补齐空项」或「覆盖」经人工勾选采纳后才写入工作区。",
                    ],
                    "tip": "未采纳前不会修改任何已配置的治理元数据。",
                },
                {
                    "title": "字段逻辑/业务主键校准与外键词表维护",
                    "path": "顶栏依次切换「字段与主业务主键」「外键关系」「词表与导出设置」",
                    "clip": _clip_obj(clip_map, "ch16_step03_columns_relations"),
                    "bullets": [
                        "「字段与主业务主键」展示单表全部字段类型、物理主键及融合的标准中文名，可独立校准逻辑主键与自然业务主键。",
                        "「外键关系」用于显式登记表间参照关系；「词表与导出设置」支持按需扩展候选下拉词表、设置 Schema 默认设计师与存储方式，并切换 PG（29 列）或 DWS（28 列）模板规范。",
                    ],
                    "tip": "治理配置与自定义词表随工作区 .dataog.db 团队共享，本地偏好独立存放。",
                },
                {
                    "title": "历史 DDM 回导与 PG/DWS 双模板合规导出",
                    "path": "命令栏点击「上传现有 DDM」或「导出 DWS/PG 模板 Excel」",
                    "clip": _clip_obj(clip_map, "ch16_step04_export_ddm"),
                    "bullets": [
                        "点击「上传现有 DDM」可将历史已填写的 Model_4_PG 或 Model_4_DWS 工作簿回导至当前 Schema，按覆盖或仅补齐策略继承历史成果。",
                        "点击「导出模板 Excel」前先弹出合规体检弹窗，汇总缺失必填项与存储期限冲突并支持一键跳转定位修复，确认后精确导出可直接上传行内平台的标准 Excel 模板。",
                    ],
                    "tip": "支持按当前 Schema 全量导出，或仅导出主表中已勾选的子集表。",
                },
            ],
        },
    ]

    return {
        "version": version,
        "generatedNote": "Data.O.G 操作手册",
        "groups": groups,
        "apps": apps,
        "sandbox": sandbox,
        "overviewVideo": overview_video,
        "videos": videos,
        "chapters": chapters,
    }


def write_wiki_data_js(version: str = "5.1.2") -> Path:
    data = build_wiki_data(version=version)
    out_js = WIKI_DIR / "assets" / "js" / "wiki_data.js"
    out_js.parent.mkdir(parents=True, exist_ok=True)
    payload = (
        "/* Auto-generated by tools/wiki_studio/build_wiki_data.py — do not edit manually */\n"
        "(function () {\n"
        '  "use strict";\n'
        "  window.DATAOG_WIKI_DATA = "
        + json.dumps(data, ensure_ascii=False, indent=2)
        + ";\n"
        "})();\n"
    )
    out_js.write_text(payload, encoding="utf-8")

    # 同步刷新 wiki/index.html 中的版本元信息
    index_html = WIKI_DIR / "index.html"
    if index_html.is_file():
        html = index_html.read_text(encoding="utf-8")
        html = re.sub(
            r'(<meta\s+name="dataog-wiki-version"\s+content=")[^"]+(")',
            rf"\g<1>{version}\g<2>",
            html,
        )
        html = re.sub(
            r'(<span\s+class="version-pill">)v[^<]+(</span>)',
            rf"\g<1>v{version}\g<2>",
            html,
        )
        index_html.write_text(html, encoding="utf-8")

    clip_cnt = sum(sum(1 for s in ch.get("steps", []) if s.get("clip")) for ch in data["chapters"])
    print(
        f"[OK] 已生成 {out_js} ({os.path.getsize(out_js)/1024:.1f} KB, "
        f"v{version}, {len(data['videos'])} 支串讲视频, {len(data['chapters'])} 章, {clip_cnt} 段步骤微视频)",
        flush=True,
    )
    return out_js


if __name__ == "__main__":
    write_wiki_data_js()
