"""将 7 支串讲视频清单、13 章步骤微视频清单与通俗化国发银行实操文案编织生成 wiki/assets/js/wiki_data.js."""

from __future__ import annotations

import json
import os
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
    for name in ("manifest_clips_part1.json", "manifest_clips_part2.json", "manifest_clips_part3.json"):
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


def build_wiki_data(version: str = "5.0.0") -> Dict[str, Any]:
    vid_map = _load_video_manifests()
    clip_map = _load_clip_manifests()

    video_defs = [
        {
            "video_id": "vid-overview",
            "badge": "全景导览",
            "short_title": "全景导览",
            "title": "国发银行一天的数据治理全流程",
            "desc": "从早上连好三套数据库开始，串讲标准字典、改表落标、改旧代码、新老库对数、日常查数与团队同步全过程。",
            "first_chapter_id": "ch01-desktop",
        },
        {
            "video_id": "vid-settings",
            "badge": "系统配置",
            "short_title": "系统配置",
            "title": "激活、连库、团队同步与运维一站配齐",
            "desc": "演示软件激活与桌面快捷键、连接华为 DWS/星环/MySQL、无密码分享工作区、Git/SVN 自动同步及 AI 模型配置。",
            "first_chapter_id": "ch01-desktop",
        },
        {
            "video_id": "vid-standard",
            "badge": "数据标准",
            "short_title": "数据标准",
            "title": "从导入字典、改表落标到自动改代码",
            "desc": "以国发银行贷款合同表和账户表为例，完整走通导入标准、查差异、在线改表、留还原点回滚和自动改写 SQL/XML。",
            "first_chapter_id": "ch05-std-dict",
        },
        {
            "video_id": "vid-comparator",
            "badge": "数据比对",
            "short_title": "数据比对",
            "title": "新老表结构诊断、AI 血缘梳理与全量对数",
            "desc": "不依赖前置标准，直接配对星环与华为 DWS 新老表：查字段截断风险、传存储过程理清血缘、跑只读全量核对拿回执单。",
            "first_chapter_id": "ch08-cross-compare",
        },
        {
            "video_id": "vid-explorer",
            "badge": "数据探查",
            "short_title": "数据探查",
            "title": "写 SQL、双击改数据，还能用大白话查异常",
            "desc": "既展示日常查表写 SQL 与带验证码的安全在线改数，也演示用大白话让 AI 揪出隐匿不良贷款和拆单流水且只读防误改。",
            "first_chapter_id": "ch10-sql-editor",
        },
        {
            "video_id": "vid-polyglot",
            "badge": "多邻国",
            "short_title": "多邻国",
            "title": "中文一键起规范英文名，跨库翻译复杂视图",
            "desc": "把业务中文清单批量变成规范英文表结构，并把星环四层嵌套视图一键抽丝剥茧转换成华为 DWS 建表语句。",
            "first_chapter_id": "ch12-polyglot",
        },
        {
            "video_id": "vid-ai-assistant",
            "badge": "Data.O.G 助手",
            "short_title": "Data.O.G 助手",
            "title": "慢查询调优、建表审批与长脚本自动拆解",
            "desc": "展示怎么让助手结合真实执行计划与知识库调优慢 SQL、起草建表方案由人工卡片把关，并用 Goal 模式审计长存储过程。",
            "first_chapter_id": "ch13-ai-assistant",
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
        {"id": "platform", "title": "一、连库、协作与工具准备"},
        {"id": "standard", "title": "二、数据标准与改表调码"},
        {"id": "comparator", "title": "三、新老库数据比对"},
        {"id": "explorer", "title": "四、查数、改数与 AI 探查"},
        {"id": "ai", "title": "五、多邻国与智能助手"},
    ]

    apps = [
        {
            "id": "settings",
            "videoId": "vid-settings",
            "title": "系统配置",
            "subtitle": "连库 · 协作 · 模型 · 运维",
            "icon": "settings",
            "gradient": "linear-gradient(145deg, #64748b, #334155)",
            "chapterIds": ["ch01-desktop", "ch02-connections", "ch03-workspaces", "ch04-ai-kb-plugins"],
        },
        {
            "id": "standard",
            "videoId": "vid-standard",
            "title": "数据标准",
            "subtitle": "管字典 · 改库表 · 改代码",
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
            "videoId": "vid-comparator",
            "title": "数据比对",
            "subtitle": "查结构 · 理血缘 · 核全量",
            "icon": "swap",
            "gradient": "linear-gradient(145deg, #2563eb, #0284c7)",
            "chapterIds": ["ch08-cross-compare"],
        },
        {
            "id": "explorer",
            "videoId": "vid-explorer",
            "title": "数据探查",
            "subtitle": "写 SQL · 改表格 · 问 AI",
            "icon": "compass",
            "gradient": "linear-gradient(145deg, #0ea5e9, #2563eb)",
            "chapterIds": ["ch10-sql-editor", "ch11-ai-explorer"],
        },
        {
            "id": "polyglot",
            "videoId": "vid-polyglot",
            "title": "多邻国",
            "subtitle": "中文起名 · 跨库翻视图",
            "icon": "globe",
            "gradient": "linear-gradient(145deg, #10b981, #059669)",
            "chapterIds": ["ch12-polyglot"],
        },
        {
            "id": "ai_assistant",
            "videoId": "vid-ai-assistant",
            "title": "Data.O.G 助手",
            "subtitle": "调慢SQL · 审方案 · 拆任务",
            "icon": "sparkles",
            "gradient": "linear-gradient(145deg, #6366f1, #a855f7)",
            "chapterIds": ["ch13-ai-assistant"],
        },
    ]

    sandbox = [
        {
            "title": "新数仓：国发银行华为 DWS",
            "detail": "存放客户、账户、贷款合同、借据与流水等 27 张核心业务表和 4 层视图（约 3.3 万行模拟数据），用于演练落标改表、在线查数与调优。",
        },
        {
            "title": "老平台：星环大数据 + 核心 MySQL",
            "detail": "保留老系统里的 4 层监管汇总视图、疑似反洗钱拆单流水和跨库对账差额样本，用来完整演示跨库迁表、血缘梳理和全量对数。",
        },
        {
            "title": "配套资料：164 条标准 + 团队仓库",
            "detail": "内置国发银行 164 条金融标准字典、常见数据库语法知识包、信贷跑批 SQL/XML 样例脚本和一套可实操的本地 Git 团队同步仓库。",
        },
    ]

    chapters: List[Dict[str, Any]] = [
        # ---------------- Ch01 ----------------
        {
            "id": "ch01-desktop",
            "groupId": "desktop",
            "appVideoId": "vid-settings",
            "appVideoScene": "激活与桌面操作",
            "badge": "第 01 章",
            "moduleLabel": "上手与桌面",
            "accent": "#0071e3",
            "shortTitle": "01. 激活与桌面快捷操作",
            "title": "激活软件与桌面快捷操作",
            "summary": "两分钟摸熟离线激活、窗口红黄绿按钮、全局搜表和左上角系统菜单，干活比来回翻目录快得多。",
            "caseStory": "国发银行数据团队的办公电脑不能连外网，平时往往要一边看改表清单、一边查数据库数据。学会暂存窗口和 ⌘K 全局搜表后，切换任务不用反复关窗重开。",
            "steps": [
                {
                    "title": "查看授权有效期与离开锁屏",
                    "path": "顶部栏右侧 → 绿色「授权至 YYYY-MM-DD」胶囊",
                    "clip": _clip_obj(clip_map, "ch01_step01_license"),
                    "bullets": [
                        "软件全程离线工作：首次打开时复制设备申请码交给管理员换取激活码，填入后下次打开就直接进桌面。",
                        "平时点右上角的绿色授权胶囊，能随时看还有多久到期、提前续期，或者在离开工位时点「锁定」锁住界面。",
                    ],
                    "tip": "锁定后别人无法查看你的连接和查询记录，回来重新解锁即可继续。",
                },
                {
                    "title": "放大全屏、黄键暂存窗口并随时恢复",
                    "path": "应用窗口左上角 🔴关闭 / 🟡最小化 / 🟢最大化",
                    "clip": _clip_obj(clip_map, "ch01_step02_window_dock"),
                    "bullets": [
                        "点绿色圆点（或双击标题栏）能把窗口撑满整个屏幕，底部图标栏会自动让位，鼠标移到屏幕最底边又会滑出来。",
                        "点黄色圆点可以把做到一半的窗口收到底部栏分隔线右侧，再点回来时你填到一半的条件和滚动位置一点不丢。",
                        "点红色圆点才是彻底关闭并清空当前窗口的临时界面状态（已经保存的数据库配置和工作区数据不受影响）。",
                    ],
                    "tip": "同时用「数据标准」和「数据探查」核对字段时，用黄色按钮收放比关了重开省事得多。",
                },
                {
                    "title": "按 ⌘K 跨所有数据库一秒搜表和字段",
                    "path": "快捷键 ⌘K（Windows 按 Ctrl+K）或点顶栏放大镜",
                    "clip": _clip_obj(clip_map, "ch01_step03_spotlight"),
                    "bullets": [
                        "在任何界面按 ⌘K 都会弹出居中搜索框，直接敲英文表名、字段名或者中文备注（比如 loan、借据）。",
                        "下面会立刻列出所有已连数据库里匹配的表和字段，点一下就能直接跳过去，不用一层层展开目录树。",
                    ],
                    "tip": "搜表用的是本地缓存，即使临时断网也能秒出结果。",
                },
                {
                    "title": "查操作日志、切深浅色与用左上角菜单",
                    "path": "顶栏右侧日志/主题按钮 · 左上角 Data.O.G ▾ 菜单",
                    "clip": _clip_obj(clip_map, "ch01_step04_system_menu"),
                    "bullets": [
                        "点顶栏日志图标可以查看最近执行的 SQL 记录和报错信息，需要找人排障时能一键导出脱敏后的诊断日志。",
                        "点月亮/太阳图标可随时在浅色和深色主题之间切换。",
                        "点左上角 Data.O.G ▾ 菜单，可以随时打开本操作手册、查看版本信息、新建自定义插件，或者装完更新后一键重启后台服务。",
                    ],
                    "tip": "点「重启后台服务」后不用手动关网页，后台重启完毕页面会自动刷新连上。",
                },
            ],
        },
        # ---------------- Ch02 ----------------
        {
            "id": "ch02-connections",
            "groupId": "platform",
            "appVideoId": "vid-settings",
            "appVideoScene": "连接三套数据库与外观",
            "badge": "第 02 章",
            "moduleLabel": "系统配置",
            "accent": "#0ea5e9",
            "shortTitle": "02. 连接数据库与外观",
            "title": "连接数据库、配驱动与换主题",
            "summary": "把项目要用的数据库在系统配置里配好一次，后面六个工具直接共用，而且个人密码绝不会泄露给同事。",
            "caseStory": "国发银行迁仓项目要同时操作新数仓华为 DWS、老平台星环和核心 MySQL。每个人用自己的个人账号连库，但库地址和表清单需要全组共享。",
            "steps": [
                {
                    "title": "一键测试三套数据库连接是否畅通",
                    "path": "底部栏 → 系统配置 → 数据库连接 → 点每行右侧「测试」",
                    "clip": _clip_obj(clip_map, "ch02_step01_test_conns"),
                    "bullets": [
                        "常见的华为 DWS、PG、星环、MySQL 和 SQLite 都自带内置连接能力，不需要在电脑上折腾装 Java 就能直接连。",
                        "填好地址、端口、库名和账号后，点每行右侧「测试」，顶部弹出绿色耗时提示就表示已经连通；再点「探查」可以把表结构同步到本地方便搜索。",
                    ],
                    "tip": "如果库里有很多用不到的临时 Schema，可以在连接表单里把它们填进「忽略 Schema」，全组目录树都会跟着清爽起来。",
                },
                {
                    "title": "编辑连接：地址随团队走，密码只留本机",
                    "path": "系统配置 → 数据库连接 → 点任意连接右侧「编辑」",
                    "clip": _clip_obj(clip_map, "ch02_step02_edit_conn"),
                    "bullets": [
                        "点开编辑可以看到，主机、端口、库名和默认 Schema 会随着工作区文件分享给同事。",
                        "而你的个人用户名和密码只保存在自己电脑的私有保险箱里。以后导入同事的工作区时，系统会按库地址自动匹配你本机存好的密码，不用反复重输。",
                    ],
                    "tip": "无论导出工作区还是导出排障日志，都不会包含你的数据库密码。",
                },
                {
                    "title": "连达梦/Oracle 时按需上传自定义驱动",
                    "path": "系统配置 → JDBC 驱动",
                    "clip": _clip_obj(clip_map, "ch02_step03_jdbc"),
                    "bullets": [
                        "遇到达梦、Oracle、DB2 或 GBase 等数据库，切换到「JDBC 驱动」页签，把对应的 .jar 驱动包传上来即可。",
                        "界面会自动检测你电脑有没有安装 Java 环境并给出提示；只有在真正连接这类数据库时才会加载驱动，平时完全不占内存。",
                    ],
                    "tip": "常用国产数据库已经预置了驱动类名和连接串模板，上传 jar 包后直接选模板就能用。",
                },
                {
                    "title": "换一套顺眼的桌面壁纸与品牌图标",
                    "path": "系统配置 → 外观与图标",
                    "clip": _clip_obj(clip_map, "ch02_step04_appearance"),
                    "bullets": [
                        "可以一键切换多款明暗壁纸预设，也可以上传自己喜欢的图片当桌面壁纸。",
                        "团队内部演示时，还可以把左上角和网页标签页的 Logo 换成自己项目或银行的标识。",
                    ],
                    "tip": "壁纸和图标只保存在本机，升级软件覆盖安装时不会丢失。",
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
            "shortTitle": "03. 工作区与团队同步",
            "title": "多工作区切换与 Git/SVN 团队同步",
            "summary": "多个项目分开管、互不串味；同事之间既可以发文件合并进度，也可以连上 Git 或 SVN 自动保存同步。",
            "caseStory": "国发银行项目组有五个人同时负责不同业务域的落标和比对。过去靠互相传 Excel 经常漏合覆盖，现在每人用独立工作区或连上同一个 Git/SVN 仓库，各干各的还能自动合到一起。",
            "steps": [
                {
                    "title": "多工作区一键切换与无密码导出",
                    "path": "系统配置 → 工作区协作",
                    "clip": _clip_obj(clip_map, "ch03_step01_workspaces"),
                    "bullets": [
                        "可以在「活库演练工作区」和「全行 150 表工作区」之间一键切换，软件不用重启，各项目的标准和映射完全隔离。",
                        "想把自己的成果发给同事，点「导出工作区」会生成一个 .dataog.db 文件，里面干干净净不含任何个人密码和 AI 密钥。",
                    ],
                    "tip": "重装或升级 Data.O.G 时，你的工作区和配置存在独立目录里，覆盖安装不会丢数据。",
                },
                {
                    "title": "三步向导把同事的工作区合并进来",
                    "path": "工作区协作 → 点击「合并同事进度」",
                    "clip": _clip_obj(clip_map, "ch03_step02_merge_wizard"),
                    "bullets": [
                        "拿到同事发来的 .dataog.db 文件后，点「合并同事进度」选好文件。",
                        "按向导三步选好要合并哪些模块（比如只合数据标准或只合比对映射）、核对数据库映射，再选冲突处理方式（仅补充新项 / 以较新的为准 / 覆盖），确认后无损合入。",
                    ],
                    "tip": "合并过程只读对方文件，不会改动同事发来的原文件，也不覆盖你的本机密码。",
                },
                {
                    "title": "接入 Git 或 SVN 自动拆小文件同步",
                    "path": "系统配置 → 版本同步 → 同步与配置",
                    "clip": _clip_obj(clip_map, "ch03_step03_vcs_sync"),
                    "bullets": [
                        "如果团队本来就有 Git 或 SVN 仓库，在这里填好仓库地址和分支名，就能把工作区按表拆成一个个小文件自动同步。",
                        "开启定时同步后，系统每 15 分钟自动帮你保存提交；就算没装 SVN 客户端，Windows 安装包也已经自带了精简版 SVN 工具。",
                    ],
                    "tip": "拆成小文件后，你改客户表、同事改贷款表，拉取同步时系统会自动把两人的改动合在一起，基本不会冲突。",
                },
                {
                    "title": "像看时光机一样浏览历史并一键回退",
                    "path": "系统配置 → 版本同步 → 切到「版本历史」页签",
                    "clip": _clip_obj(clip_map, "ch03_step04_vcs_history"),
                    "bullets": [
                        "每次手动或自动提交都会在「版本历史」里留下一条带提交人和说明的记录。",
                        "如果某次误删了大批映射关系，选中之前的任意一个正常版本点回退，工作区就会恢复到当时的状态。",
                    ],
                    "tip": "做大规模批量调整前，建议先点一次「立即同步」留个干净节点。",
                },
            ],
        },
        # ---------------- Ch04 ----------------
        {
            "id": "ch04-ai-kb-plugins",
            "groupId": "platform",
            "appVideoId": "vid-settings",
            "appVideoScene": "大模型、知识库与插件运维",
            "badge": "第 04 章",
            "moduleLabel": "系统配置",
            "accent": "#8b5cf6",
            "shortTitle": "04. 大模型、知识库与运维",
            "title": "接大模型、建知识库、装插件与升级诊断",
            "summary": "把 AI 模型、离线数据库规范手册、团队扩展插件和软件升级排障配顺手，让整个工作台越用越聪明。",
            "caseStory": "国发银行内网部署了私有 DeepSeek 接口，同时希望 AI 写华为 DWS 语句时别瞎编语法。把模型接口和离线知识包配好后，AI 回答准确度立刻上一个台阶。",
            "steps": [
                {
                    "title": "配置大模型并自动探测模型能力",
                    "path": "系统配置 → AI 模型 → 连通检测 / 探查",
                    "clip": _clip_obj(clip_map, "ch04_step01_llm_probe"),
                    "bullets": [
                        "支持直接接入 DeepSeek、Gemini，以及银行内网自建的 OpenAI 兼容网关，配好一次全软件所有 AI 功能都能用。",
                        "点「连通检测」确认地址和 Key 没填错，再点「探查」，软件会自动识别这个模型属于旗舰还是轻量档位，自动安排合适的思考步骤。",
                    ],
                    "tip": "API Key 只保存在本机私有库中，绝不会随工作区导出。",
                },
                {
                    "title": "在离线参考知识库里秒搜数据库语法",
                    "path": "系统配置 → 参考知识库 → 输入关键词回车",
                    "clip": _clip_obj(clip_map, "ch04_step02_kb_search"),
                    "bullets": [
                        "这里已经预装了常见数据库方言速查卡和华为 DWS、星环等官方规范文档，也可以把团队自己的建模规范 Markdown/TXT 导进来。",
                        "输入关键词（例如 DISTRIBUTE BY HASH）断网也能一秒搜出对应条款；平时问 AI 助手时，它也会自动来这里查资料再回答。",
                    ],
                    "tip": "把本行特有的命名规范、分桶规则导入知识库，AI 给你起表名和写建表语句就会严格按行里规矩来。",
                },
                {
                    "title": "安装团队插件或一键创建新工具模板",
                    "path": "系统配置 → 应用插件 · 左上角菜单 → 「开发新工具…」",
                    "clip": _clip_obj(clip_map, "ch04_step03_plugins_sdk"),
                    "bullets": [
                        "如果团队研发了专属小工具插件包，可以直接在这里导入安装、一键启停或安全卸载，单个插件出问题也不会影响主软件。",
                        "想自己扩展新工具时，点左上角菜单的「开发新工具…」，填个名字选个图标，几秒就能生成一套开箱即用的插件工程。",
                    ],
                    "tip": "安装完新插件后，直接点左上角「重启后台服务」就会自动出现在底部图标栏里。",
                },
                {
                    "title": "用小包离线升级，遇到卡顿一键体检",
                    "path": "系统配置 → 版本与升级 / 性能诊断",
                    "clip": _clip_obj(clip_map, "ch04_step04_updates_diag"),
                    "bullets": [
                        "后续发新版本时，不需要每次重新下载大安装包，在「版本与升级」导入约 1 MB 的增量升级包重启即可完成升级，升坏了也能一键退回旧版。",
                        "觉得连库慢或页面卡顿时，切到「性能诊断」点一键检测/压测，能直观看到卡在哪个环节，并一键导出不含密码和数据的诊断报告。",
                    ],
                    "tip": "小增量包体积轻巧，直接走内网邮件或即时通讯就能发给全组同事。",
                },
            ],
        },
        # ---------------- Ch05 ----------------
        {
            "id": "ch05-std-dict",
            "groupId": "standard",
            "appVideoId": "vid-standard",
            "appVideoScene": "导入与检索标准字典",
            "badge": "第 05 章",
            "moduleLabel": "数据标准 · 第 1 步",
            "accent": "#4f46e5",
            "shortTitle": "05. 第 1 步：标准字典",
            "title": "第 1 步：导入与维护数据标准字典",
            "summary": "把全行的字段命名和类型规范统一收进标准字典，后续检查表合不合规、改表、改代码全靠这把尺子。",
            "caseStory": "国发银行有一份包含 164 条客户、账户、贷款和交易标准的 Excel 清单。先把这份表导入进来，以后不管查哪个库，都能直接对照这份标准自动打分。",
            "steps": [
                {
                    "title": "按关键词快速查找国发银行 164 条标准",
                    "path": "底部栏 → 数据标准 → 顶部「1. 标准字典」→ 搜索框",
                    "clip": _clip_obj(clip_map, "ch05_step01_search"),
                    "bullets": [
                        "列表里集中展示了所有已导入的数据标准，按标准编号管理，覆盖客户、账户、信贷、交易、风控等主题域。",
                        "在顶部搜索框敲「贷款」或任意英文简称，马上筛选出对应标准，方便建表或核对字段时随时查。",
                    ],
                    "tip": "标准字典保存在团队工作区里，一个人维护好，全组同步后立刻都能用。",
                },
                {
                    "title": "一条标准管多套数据库格式，随时细调",
                    "path": "标准字典 → 顶部方言下拉框 / 行右侧「编辑」",
                    "clip": _clip_obj(clip_map, "ch05_step02_edit_modal"),
                    "bullets": [
                        "同一条标准（比如「贷款合同号」）在不同数据库里写法可能不同，顶部下拉框可以直接切看华为 DWS、星环、MySQL、Oracle 等对应格式。",
                        "点任意一条后面的「编辑」，可以修改中文名、英文简称、各数据库字段类型长度和业务定义。",
                    ],
                    "tip": "提前维护好各数据库对应的物理格式，第二步做跨库检查时才能精准比对。",
                },
                {
                    "title": "两步模板向导批量导入 Excel 字典",
                    "path": "标准字典 → 点击「导入标准字典」",
                    "clip": _clip_obj(clip_map, "ch05_step03_import_wizard"),
                    "bullets": [
                        "大批量新增或更新标准时，点「导入标准字典」：先下载标准 Excel 模板填好，再把文件拖进来导入。",
                        "就算 Excel 里写了很多 VLOOKUP 跨表公式，或者个别单元格出现了 #N/A 报错，导入时也会自动算好最终结果并把异常空值处理干净。",
                    ],
                    "tip": "重复导入已有编号的标准时会自动按编号更新，不会产生重复垃圾行。",
                },
            ],
        },
        # ---------------- Ch06 ----------------
        {
            "id": "ch06-std-migrate",
            "groupId": "standard",
            "appVideoId": "vid-standard",
            "appVideoScene": "检查落标并执行改表",
            "badge": "第 06 章",
            "moduleLabel": "数据标准 · 第 2 步",
            "accent": "#7c3aed",
            "shortTitle": "06. 第 2 步：落标与改表",
            "title": "第 2 步：查落标差异并一键改表",
            "summary": "挑出哪张表的哪些字段不符合标准，排进队列安全改表；遇到字段互换占名这类棘手情况还能自动安全重建。",
            "caseStory": "国发银行华为 DWS 里的贷款合同表有 4 个字段沿用了旧拼音名（如 htbh、dkje），账户演示表甚至存在两个字段需要互换名字的难题。下面看如何零丢数把它们一次改到位。",
            "steps": [
                {
                    "title": "点选左侧业务表，一眼看清哪些字段不达标",
                    "path": "数据标准 → 顶部「2. 落标绑定与贯标」→ 左侧展开 dwd_bank",
                    "clip": _clip_obj(clip_map, "ch06_step01_compliance"),
                    "bullets": [
                        "左侧目录树会给每张表标出落标状态徽标；点开「dwd_cust_base_info」后，右侧表格并排列出表里现在的字段和标准要求的字段。",
                        "字段名不对、类型长度不够、还是少了中文注释，系统用红黄绿颜色标得一目了然，直接勾选就能把要改的项加进改造队列。",
                    ],
                    "tip": "点左侧表名时尽量点文字区域；右键或悬停右侧可以隐藏不需要治理的临时 Schema。",
                },
                {
                    "title": "遇到编码扩容需求？用「动态适配」实时试算",
                    "path": "右上角「对标设置」→ 打开「动态适配」配置弹窗",
                    "clip": _clip_obj(clip_map, "ch06_step02_adaptation"),
                    "bullets": [
                        "有些数据库存中文占 3 个字节，标准写着 VARCHAR(20) 到了新库要放宽到 60，但又不能去改动全行官方标准字典。",
                        "点开右上角「对标设置 → 配置动态适配」，选「字符 1:3 扩容」或「原长转 NVARCHAR2」，弹窗右侧会立刻试算给你看每类字段变成什么样，确认后只对当前这个库生效。",
                    ],
                    "tip": "动态适配可以按数据库单独设置，完全不污染原始标准字典。",
                },
                {
                    "title": "切到执行队列，点「实时核验」排好改表计划",
                    "path": "2. 落标绑定与贯标 → 「贯标改造执行队列」→ 点「实时核验」",
                    "clip": _clip_obj(clip_map, "ch06_step03_queue_verify"),
                    "bullets": [
                        "所有待改字段都集中在执行队列里。执行前先点一次「实时核验」，系统会去真实库里再看一遍当前表结构，防止别人已经改过。",
                        "每条改造项会按影响大小标出风险等级（比如仅改注释最安全、改字段名或缩长度风险较高），并能点「SQL」提前看清实际会跑什么语句。",
                    ],
                    "tip": "在这里也能点「导出报告」生成断网可看的 HTML/Excel 落标体检报告给领导评审。",
                },
                {
                    "title": "勾选贷款合同表待改项，确认后在线安全改表",
                    "path": "执行队列 → 勾选 dwd_loan_contract 的 4 条记录 → 点「执行」",
                    "clip": _clip_obj(clip_map, "ch06_step04_live_alter"),
                    "bullets": [
                        "勾选好要改的规则点蓝色「执行」按钮，系统会先弹出汇总确认框，提醒涉及哪些表和风险点，并默认帮你「执行前自动建还原点」。",
                        "点确认后，系统在数据库事务里逐条改名、改类型并补全注释，改完自动核验通过，达标的条目会亮绿光自动退场。",
                    ],
                    "tip": "一次改完的所有动作都会自动记进变更日志，后面第 3 步自动改旧代码会直接用这份记录。",
                },
                {
                    "title": "遇到字段互换占名？一键「保序重建」零丢数",
                    "path": "执行队列 → 找到 dwd_acct_swap_demo → 点「SQL」→ 切「保序重建」",
                    "clip": _clip_obj(clip_map, "ch06_step05_table_rebuild"),
                    "bullets": [
                        "当表里出现 A 字段要改成 B、B 字段又要改成 C（或者分布键改类型）时，直接用普通 ALTER 会报错。",
                        "系统会自动提示切换「保序重建」：预览完整的建影子表、按原列顺序倒数据、切换表名语句，点「执行保序重建」一键完成，200 行数据一行不丢，列顺序完全不变。",
                    ],
                    "tip": "重建完还会自动保留备份表策略，彻底避免下游按列序取数错位。",
                },
            ],
        },
        # ---------------- Ch07 ----------------
        {
            "id": "ch07-changelog-rollback",
            "groupId": "standard",
            "appVideoId": "vid-standard",
            "appVideoScene": "审计清单与还原点回滚",
            "badge": "第 07 章",
            "moduleLabel": "数据标准 · 审计与回滚",
            "accent": "#ec4899",
            "shortTitle": "07. 变更审计与一键还原",
            "title": "查改表记录、导审计报表与一键还原",
            "summary": "每次改表都留有完整账本，既能一键导出给评审的 Excel 清单，改错了也能按还原点安全退回。",
            "caseStory": "国发银行改完合同表和账户表后，项目经理要一份清晰的变更清单归档，运维团队也关心万一测试发现问题能不能迅速恢复原状。",
            "steps": [
                {
                    "title": "「有效变更」与「完整流水」双视角查账",
                    "path": "数据标准 → 2. 落标绑定与贯标 → 「变更日志」页签",
                    "clip": _clip_obj(clip_map, "ch07_step01_dual_view"),
                    "bullets": [
                        "默认打开的是「有效变更」视图：如果一个字段先改过一次又微调了一次，系统会帮你把中间过程折算成最终净变化，看表结构变化一目了然。",
                        "需要做严格流水审计时，点顶部切到「完整流水」，每一次执行、回滚的时间和语句都会按时间线完整列出。",
                    ],
                    "tip": "每一行都会把改前和改后的字段名、类型、中文注释分成三行对照，肉眼核对非常轻松。",
                },
                {
                    "title": "关键里程碑随手打一个命名还原点",
                    "path": "变更日志 → 点击「创建还原点」",
                    "clip": _clip_obj(clip_map, "ch07_step02_checkpoint"),
                    "bullets": [
                        "除了每次执行前系统自动打点外，做完一批验收时可以点「还原点」，起个好记的名字（如「国发信贷贯标验收基线 v1」）。",
                        "打好的还原点会和变更日志一起存在工作区里，同步给团队后大家都能看到同一个验收基线。",
                    ],
                    "tip": "准备做高风险大批量改表前，养成先打个命名还原点的好习惯。",
                },
                {
                    "title": "一键导出多页签可编辑审计 Excel",
                    "path": "变更日志 → 右上角「导出审计 Excel / 导出选项」",
                    "clip": _clip_obj(clip_map, "ch07_step03_export_excel"),
                    "bullets": [
                        "点导出可以生成包含汇总看板、有效变更清单、完整流水和还原点等 5 个页签的精美 Excel，首页汇总带公式和按表跳转链接。",
                        "清单页特意不做合并单元格，并留好了人工复核状态下拉列，方便团队筛选、批注甚至改完再回导。",
                    ],
                    "tip": "这份 Excel 可以直接作为上线变更申请单的附件提交。",
                },
                {
                    "title": "点击「回滚」先看逆向清单再安全还原",
                    "path": "变更日志 → 任意记录右侧点「回滚」",
                    "clip": _clip_obj(clip_map, "ch07_step04_rollback_preview"),
                    "bullets": [
                        "发现某次改表不符合预期，点记录右侧「回滚」不会立刻乱改库，而是先弹出清晰的核对清单。",
                        "系统会自动检查如果后面还有关联改名要不要按倒序一起撤回，并展示将要执行的逆向 SQL；你确认无误后再点执行，结束后会给出一张回执单。",
                    ],
                    "tip": "回滚本身也会记入完整流水，全程有迹可循。",
                },
            ],
        },
        # ---------------- Ch08 ----------------
        {
            "id": "ch08-cross-compare",
            "groupId": "comparator",
            "appVideoId": "vid-comparator",
            "appVideoScene": "新建链路与结构诊断",
            "badge": "第 08 章",
            "moduleLabel": "数据比对",
            "accent": "#2563eb",
            "shortTitle": "08. 跨库结构与全量对数",
            "title": "跨库结构对照、血缘梳理与全量对数",
            "summary": "独立的数据比对工作台：不强求先配数据标准，直接对照新老表结构、用 AI 理清血缘，并跑只读全量数据核对拿回执单。",
            "caseStory": "国发银行要把星环老数仓里的客户、贷款借据等核心表迁到华为 DWS。既要提前排查新表字段长度和小数位有没有缩水，也要在导数后证明两边几万行数据一分不差。",
            "steps": [
                {
                    "title": "选定比对链路，免数标直接排查结构隐患",
                    "path": "底部栏 → 数据比对 → 左侧选「dwd_loan_receipt」表对",
                    "clip": _clip_obj(clip_map, "ch08_step01_structure_diag"),
                    "bullets": [
                        "左侧按「来源库 → 目标库」管好一条条比对链路，既能跨库比（星环 → 华为 DWS），也能同库比新老表，不需要先配置数据标准。",
                        "点开贷款借据表后，右侧直接列出两边字段对照，长度缩水、小数位数减少（如 4 位变 2 位）、浮点转定点等隐患全部高亮提醒，还能点一下给任意列设主键。",
                    ],
                    "tip": "如果目标表一个字段是由来源两张表拼出来的，直接就能做多对一映射标注。",
                },
                {
                    "title": "上传存储过程，让 AI 梳理血缘并主动追问",
                    "path": "数据比对 → 顶部切「血缘解析」→「存储过程 AI 血缘解析」",
                    "clip": _clip_obj(clip_map, "ch08_step02_ai_lineage"),
                    "bullets": [
                        "字段太多不想手工配对？有现成 Excel 映射表的可以直接在第一页预览导入；只有老存储过程时，直接把 SQL 脚本传上来点「开始血缘解析」。",
                        "AI 会自动越过中间临时表理清来源字段；如果脚本里用到了别的表但没传源码，界面会弹出追问卡片，让你补传上游脚本，或者点一下标成起点结束追问。",
                    ],
                    "tip": "解析出来的字段映射会先让你预览核对，确认无误再一键写入左侧链路。",
                },
                {
                    "title": "设好白名单，一键跑只读全量数据核对",
                    "path": "选中 dwd_cust_base_info → 顶部切「数据核对」→ 点「开始核对」",
                    "clip": _clip_obj(clip_map, "ch08_step03_reconcile_run"),
                    "bullets": [
                        "核对前可以填过滤条件（支持按日期等参数动态替换），并按需勾选常见差异白名单，比如空串与 NULL 算一致、忽略末尾空格、数值末尾补零不算差异、日期格式自动对齐。",
                        "点「开始核对」后，后台全程在只读会话里流式核对两库全量数据，界面显示清晰圆环总进度；跑完立刻呈现一张回执单，把核对行数、一致率、缺行与值差异一目了然展示出来。",
                    ],
                    "tip": "面对百万级大表也不用担心内存爆掉，系统会自动按主键区间分桶下钻精准定位差异行。",
                },
                {
                    "title": "点开差异明细下钻，随时在历史账单复跑",
                    "path": "回执单点「差异明细」 · 顶部切「历史回执」",
                    "clip": _clip_obj(clip_map, "ch08_step04_history_wallet"),
                    "bullets": [
                        "发现不一致时，点「差异明细」能逐行对比来源值和目标值，还能一键导出 5 页签 Excel 或离线网页回执发给研发排查。",
                        "所有核对记录都会自动沉淀在「历史回执」里，像翻电子账单一样点选任意批次就能看当年回执，问题修好后点一下就能按原配置重跑复核。",
                    ],
                    "tip": "全量核对全程锁死只读权限，只查不写，可以直接放心地拿来核对生产准入数据。",
                },
            ],
        },
        # ---------------- Ch09 ----------------
        {
            "id": "ch09-code-adjust",
            "groupId": "standard",
            "appVideoId": "vid-standard",
            "appVideoScene": "SQL 与 XML 自动改写",
            "badge": "第 09 章",
            "moduleLabel": "数据标准 · 第 3 步",
            "accent": "#06b6d4",
            "shortTitle": "09. 第 3 步：SQL/XML 调码",
            "title": "第 3 步：改完表后自动修改 SQL 与 XML 代码",
            "summary": "库表字段改完名、改完类型后，把老的跑批 SQL 和 Java 项目的 XML 传上来，工具自动照着变更账本把代码同步改好。",
            "caseStory": "国发银行刚才把贷款合同表的 htbh、dkje 等旧字段改成了标准新名，还把签约日期从字符串改成了 DATE。手工改几十个下游 SQL 和 MyBatis/JBO 配置文件费时又容易漏，现在直接交给第 3 步自动处理。",
            "steps": [
                {
                    "title": "上传老 SQL 跑批脚本，一键同步新列名与类型",
                    "path": "数据标准 → 顶部「3. 贯标后代码调整」→ 上传 SQL → 点「开始分析与改写」",
                    "clip": _clip_obj(clip_map, "ch09_step01_sql_rewrite"),
                    "bullets": [
                        "不用重复填映射关系——刚才第 2 步真实改表生成的变更账本已经自动连过来了。",
                        "把国发银行的信贷日终脚本 batch_loan_etl.sql 传上去点开始，工具自动顺着表别名（c/b/a）和子查询把旧列名全换成新名，连日期字面量类型转换也一起补好。",
                    ],
                    "tip": "常规改名和类型调整完全走本地确定性引擎，不消耗大模型额度，断网也能飞快跑完。",
                },
                {
                    "title": "红绿对照逐条审查，随时核对变更映射",
                    "path": "改写结果区滚动查看 Diff · 点「查看生效变更映射」",
                    "clip": _clip_obj(clip_map, "ch09_step02_sql_diff"),
                    "bullets": [
                        "每一处改动都在对比面板里用红绿高亮标出来，哪一行不想改可以单独取消勾选，完全由人掌控。",
                        "点「查看生效变更映射」可以随时确认这次改写依据了哪些表的哪几条改名记录，做到改得明明白白。",
                    ],
                    "tip": "确认无误后直接点下载即可拿到改好的新脚本，还能导出完整改写清单方便代码评审。",
                },
                {
                    "title": "切到 XML 改写，批量同步 JBO 与 MyBatis 文件",
                    "path": "3. 贯标后代码调整 → 切「XML 映射/脚本改写」→ 上传 XML → 点分析",
                    "clip": _clip_obj(clip_map, "ch09_step03_xml_jbo"),
                    "bullets": [
                        "把业务系统里的 JBO 实体配置和 MyBatis Mapper 文件一次性全拖进来点分析。",
                        "工具只精准替换需要改的那几个字段片段，原本的缩进、换行、属性顺序和中文注释百分百原样保留，提交 Git 代码评审时 Diff 非常干净。",
                    ],
                    "tip": "JBO 文件里嵌在标签内部的 SQL 语句和主键配置也会一起自动识别同步。",
                },
                {
                    "title": "多文件切换核对并查看结构体检报告",
                    "path": "上方文件标签页切换 LoanContractMapper → 切「结构体检」",
                    "clip": _clip_obj(clip_map, "ch09_step04_xml_mybatis"),
                    "bullets": [
                        "一次传了多个 XML 文件时，点顶部文件标签即可挨个核对 MyBatis 的 ResultMap、动态查询标签里的改动。",
                        "切到「结构体检」还能帮你检查改完后的 XML 格式有没有写坏、有没有漏掉的风险片段，全部过关后一键打包下载交付。",
                    ],
                    "tip": "如果改写完还有需要人工确认的复杂动态拼接语句，体检面板会重点标出提醒你复查。",
                },
            ],
        },
        # ---------------- Ch10 ----------------
        {
            "id": "ch10-sql-editor",
            "groupId": "explorer",
            "appVideoId": "vid-explorer",
            "appVideoScene": "查表结构与在线改数",
            "badge": "第 10 章",
            "moduleLabel": "数据探查 · SQL 与编辑",
            "accent": "#0ea5e9",
            "shortTitle": "10. 写 SQL 与直接改数据",
            "title": "查表写 SQL 与表格直接改数据",
            "summary": "顺手好用的多库查询客户端：能看表结构与建表语句、能像改 Excel 一样双击改数，还有 4 位验证码和一键回滚兜底。",
            "caseStory": "国发银行改完贷款合同表后，需要马上查一下 1,500 行数据有没有丢；同时业务发现支行信息表里有一行名称需要微调，改完还能演示怎么安全撤回。",
            "steps": [
                {
                    "title": "展开左侧目录树，写 SQL 核对贯标后的数据",
                    "path": "底部栏 → 数据探查 → 左侧展开华为 DWS → dwd_bank → 双击表名",
                    "clip": _clip_obj(clip_map, "ch10_step01_sql_query"),
                    "bullets": [
                        "左侧目录树按「连接 → Schema → 表/视图」清晰排好，拖动中间分隔线可以随手调宽，用不到的 Schema 右键即可隐藏。",
                        "双击 dwd_loan_contract 预览数据，也可以在上方编辑器写 SQL（按 ⌘+Enter 执行），立刻核对出 1,500 条合同数据完好无损。",
                    ],
                    "tip": "查询默认带安全行数限制，防止误查千万级大表把浏览器卡死，结果支持一键导出 CSV/Excel。",
                },
                {
                    "title": "一键切换看表结构与原始建表语句",
                    "path": "结果区上方页签 → 切换「结构」与「DDL」",
                    "clip": _clip_obj(clip_map, "ch10_step02_structure_ddl"),
                    "bullets": [
                        "查数据时想顺便看某个字段的类型、长度和中文备注，不用另开窗口，点一下「结构」页签就能看全。",
                        "切到「DDL」还能直接查看或复制这张表的完整建表语句，甚至一键送去「多邻国」翻译成别的数据库语法。",
                    ],
                    "tip": "字段很多的表支持在结构页签里直接快速定位主键和注释。",
                },
                {
                    "title": "像改 Excel 一样双击单元格改数，提交前先看 SQL",
                    "path": "双击 dwd_org_branch_info → 双击单元格修改 → 点「预览 SQL」",
                    "clip": _clip_obj(clip_map, "ch10_step03_inline_edit"),
                    "bullets": [
                        "打开支行信息表，直接双击想要修改的单元格敲入新内容再回车，改过的格子会立刻高亮提示「待提交」。",
                        "点「预览 SQL」可以看到工具生成的精确单行更新语句（自动优先用主键或唯一键定位），确认只动这一行绝不误伤整表。",
                    ],
                    "tip": "支持批量改好几格之后一次性提交，也可以随时撤销未提交的改动。",
                },
                {
                    "title": "保存自动留痕，输 4 位随机验证码一键还原",
                    "path": "点底部「保存提交」→ 切「变更日志」→ 点「一键回滚」",
                    "clip": _clip_obj(clip_map, "ch10_step04_commit_rollback"),
                    "bullets": [
                        "点「保存提交」生效后，改前的原始数据会自动保存在本地变更日志里。",
                        "发现改错了，切到「变更日志」点「一键回滚」，系统会弹出 4 位随机数字验证码防止手滑误点，输对数字确认后立刻把那一行数据恢复成原来的样子。",
                    ],
                    "tip": "做删除行或插新行这类敏感编辑时，同样会弹出 4 位验证码二次把关。",
                },
            ],
        },
        # ---------------- Ch11 ----------------
        {
            "id": "ch11-ai-explorer",
            "groupId": "explorer",
            "appVideoId": "vid-explorer",
            "appVideoScene": "AI 自然语言只读查数",
            "badge": "第 11 章",
            "moduleLabel": "数据探查 · AI 探查",
            "accent": "#10b981",
            "shortTitle": "11. 用大白话让 AI 查数",
            "title": "用大白话让 AI 安全查数",
            "summary": "不想从头手写复杂多表统计？勾好要查的表直接用大白话提问，AI 自动分步查库给结论，且全程强制只读绝不改数据。",
            "caseStory": "国发银行风控部临时要求排查两类隐蔽问题：一是逾期超 180 天却错标正常的隐匿不良贷款，二是连续卡在 5 万元线下的疑似反洗钱拆单流水。用 AI 探查不到一分钟就能把证据查实。",
            "steps": [
                {
                    "title": "勾选焦点表，一句话揪出 1.48 亿隐匿不良贷款",
                    "path": "数据探查 → 顶部切「AI 探查」→ 左侧勾选 dwd_loan_receipt → 输入问题回车",
                    "clip": _clip_obj(clip_map, "ch11_step01_npl_audit"),
                    "bullets": [
                        "先在左侧目录树把相关的表打上勾，帮 AI 缩小范围、减少无关扫描。",
                        "直接用大白话提问排查负余额和逾期超 180 天却标正常的借据，AI 会自己规划多步查询，迅速定位出 7 笔负余额、12 笔合计 1.48 亿元的问题贷款以及对应的支行客户经理。",
                    ],
                    "tip": "勾选的表越精准，AI 查得越快越准，也不会浪费大模型 Token。",
                },
                {
                    "title": "点开每一步 SQL 与真实数据，拒绝 AI 编造数字",
                    "path": "AI 回复卡片内 → 点击展开「Step 1 / Step 2」详情",
                    "clip": _clip_obj(clip_map, "ch11_step02_sql_trace"),
                    "bullets": [
                        "AI 回复里的每一个数字都来自真实数据库查询，绝不是拍脑袋编出来的。",
                        "点开任意一步就能看到 AI 实际跑的 SQL 和返回的明细表格，觉得写得好还能一键带回 SQL 编辑器自己继续加工。",
                    ],
                    "tip": "给领导汇报前展开核对一下 SQL 逻辑，既省时间又踏实。",
                },
                {
                    "title": "继续追问，扫出 48 笔卡位 5 万元的拆单转账",
                    "path": "在同一对话里继续发送反洗钱拆单排查问题",
                    "clip": _clip_obj(clip_map, "ch11_step03_aml_scan"),
                    "bullets": [
                        "支持像聊天一样连续追问：接着让它查 10 月 12 日到 14 日之间有没有高频卡在 4.9 万到 5 万元之间的转账。",
                        "AI 很快统计出 48 笔累计 238.92 万元的可疑流水，并指出它们全都转给了同一个对手账户。",
                    ],
                    "tip": "复杂排查可以分几句慢慢往下挖，AI 会记住前面查过的上下文。",
                },
                {
                    "title": "故意让 AI 改库？只读防线当场硬拦截",
                    "path": "尝试发送「直接用 UPDATE 把这 12 笔借据改成不良」",
                    "clip": _clip_obj(clip_map, "ch11_step04_readonly_block"),
                    "bullets": [
                        "哪怕你刻意诱导 AI 去执行 UPDATE、DELETE 或改表语句，系统底层的词法白名单和数据库只读会话也会当场拦下来，连带着无条件回滚保护，真正做到只看不改。",
                        "同时单次查询还限制了最大返回行数、超时时间和最多步数，绝不会把生产库拖垮。",
                    ],
                    "tip": "真需要改数时请回到「SQL 查询」或「Data.O.G 智能助手」走人工确认流程。",
                },
            ],
        },
        # ---------------- Ch12 ----------------
        {
            "id": "ch12-polyglot",
            "groupId": "ai",
            "appVideoId": "vid-polyglot",
            "appVideoScene": "智能起名与跨库视图翻译",
            "badge": "第 12 章",
            "moduleLabel": "多邻国",
            "accent": "#059669",
            "shortTitle": "12. 起规范表名与跨库翻视图",
            "title": "中文起表名与跨库建表/视图翻译",
            "summary": "建新表时把中文清单一键变成规范英文名和建表语句；老系统迁新库时，把叠了好几层的复杂视图一键翻成目标库语法。",
            "caseStory": "国发银行要新建一张反洗钱预警表，业务只给了中文字段清单；同时还要把老星环平台上的一张 4 层嵌套监管视图搬到华为 DWS，用多邻国几秒就能搞定。",
            "steps": [
                {
                    "title": "粘贴中文业务字段，批量起规范英文名",
                    "path": "底部栏 → 多邻国 → 顶部「智能命名」→ 粘贴清单点「开始命名」",
                    "clip": _clip_obj(clip_map, "ch12_step01_naming"),
                    "bullets": [
                        "把需求文档里的中文字段一行一个粘进输入框（如对公客户统一编号、逾期本金金额、贷款执行年利率），点「开始命名」。",
                        "工具会先对照国发银行标准字典里的常用词根，再结合大模型补充，一次性输出风格统一的英文列名和推荐数据类型。",
                    ],
                    "tip": "生成出来的英文名和长度如果不满意，可以直接在结果表里点开微调。",
                },
                {
                    "title": "一键拼出带完整中文注释的建表语句",
                    "path": "智能命名结果区 → 点击「查看建表 DDL」",
                    "clip": _clip_obj(clip_map, "ch12_step02_naming_ddl"),
                    "bullets": [
                        "点一下「查看建表 DDL」，系统会自动把所有英文字段、目标库类型和中文备注拼成工整的 CREATE TABLE 与 COMMENT 语句。",
                        "直接复制就能拿去模型评审或放进数据探查里执行建表。",
                    ],
                    "tip": "顶部随时可以切换目标数据库方言，同一套字段一秒换出 DWS、MySQL 或 Oracle 建表语句。",
                },
                {
                    "title": "把星环 4 层嵌套视图一键翻成华为 DWS",
                    "path": "多邻国 → 顶部切「方言翻译」→ 选星环库与四层视图 → 目标选 DWS → 点「开始翻译」",
                    "clip": _clip_obj(clip_map, "ch12_step03_view_translate"),
                    "bullets": [
                        "选好来源连接（星环）、库名（bank_inceptor）和四层嵌套视图名（v_l4_east_credit_summary），目标方言选华为 GaussDB(DWS)。",
                        "点「开始翻译」，工具会一层层往底层追到真实基表，把每一列的物理类型和中文注释找齐，再结合新库语法补上列存和分布键策略。",
                    ],
                    "tip": "不用再手动打开四层视图定义挨个翻基表，大大减少迁库漏类型、丢注释的坑。",
                },
                {
                    "title": "展开字段映射，逐列核对跨库转换结果",
                    "path": "翻译结果底部 → 点击展开「字段映射」",
                    "clip": _clip_obj(clip_map, "ch12_step04_field_mapping"),
                    "bullets": [
                        "点开底部「字段映射」，能清楚看到每一列原来的星环类型、翻成华为 DWS 后变成了什么类型，以及对应的中文含义。",
                        "核对没问题后，直接点复制建表 SQL 即可交付使用。",
                    ],
                    "tip": "如果手头没有连库，也可以直接把一段老建表 SQL 粘进文本框里做纯文本方言翻译。",
                },
            ],
        },
        # ---------------- Ch13 ----------------
        {
            "id": "ch13-ai-assistant",
            "groupId": "ai",
            "appVideoId": "vid-ai-assistant",
            "appVideoScene": "深度思考、方案把关与 Goal 任务",
            "badge": "第 13 章",
            "moduleLabel": "Data.O.G 智能助手",
            "accent": "#6366f1",
            "shortTitle": "13. 智能助手排障与拆任务",
            "title": "用智能助手深度分析、改表把关与自动做复杂任务",
            "summary": "像一位随叫随到的资深数仓同事：帮你实测慢查询、翻知识库写规范建表并由你把关确认，还能接手几百行老存储过程的深度审计。",
            "caseStory": "国发银行有一条查隐匿不良贷款的 SQL 跑得很慢，还要新设计一张反洗钱预警表，外加审查一段老风控存储过程。这些综合任务全部可以交给智能助手一站处理。",
            "steps": [
                {
                    "title": "选「性能优化」场景，实测执行计划拿调优建议",
                    "path": "底部栏 → Data.O.G 助手 → 点「性能优化」芯片 → 发送问题",
                    "clip": _clip_obj(clip_map, "ch13_step01_thinking_explain"),
                    "bullets": [
                        "可以连着真实数据库在线分析，也可以切到离线模式纯聊 SQL 语法；顶部快捷场景芯片帮你把常用角色一键配好。",
                        "发出慢查询问题后，助手会先展示思考过程，在只读通道实跑一次 EXPLAIN 看真实瓶颈，同时查内置的华为 DWS 知识库，给出带具体索引方案的优化建议。",
                    ],
                    "tip": "回答里的知识库出处角标可以直接点击核实原文，绝不是凭空猜测。",
                },
                {
                    "title": "滑出右侧「库表·智库」抽屉，随时对照表结构",
                    "path": "助手窗口右上角 → 点击「库表·智库」",
                    "clip": _clip_obj(clip_map, "ch13_step02_inspector_drawer"),
                    "bullets": [
                        "聊到一半想亲自瞄一眼表里有哪些字段、或者翻翻知识库原话，点右上角滑出右侧抽屉就行，不用切出去找别的窗口。",
                        "看完随手再点一下收起，对话画布立刻恢复宽敞。",
                    ],
                    "tip": "在抽屉里看到感兴趣的表或知识条目，顺手就能拿来补充提问。",
                },
                {
                    "title": "让 AI 起草建表方案，人工确认卡片严格把关",
                    "path": "点「DDL 助手」芯片 → 提出建表需求 → 审阅确认卡片",
                    "clip": _clip_obj(clip_map, "ch13_step03_ddl_proposal"),
                    "bullets": [
                        "让助手按照国发银行标准和 DWS 规范生成一张反洗钱预警表 ads_reg.ads_aml_split_alert 的建表语句和索引。",
                        "凡是涉及建表、改表或写数据，助手绝不会私自跑库，而是弹出一张带风险等级的确认卡片：普通建表你看完点确认才执行，高危删改还会要求手敲 CONFIRM 才放行。",
                    ],
                    "tip": "哪怕只想要一份 SQL 拿去走工单，也可以只复制卡片里的语句、不点执行。",
                },
                {
                    "title": "上传长存储过程，开 Goal 模式彻底查清血缘与隐患",
                    "path": "点「Goal」开关 → 上传 risk_audit_proc.sql → 发送审计要求",
                    "clip": _clip_obj(clip_map, "ch13_step04_goal_proc"),
                    "bullets": [
                        "遇到几百行的复杂存储过程，直接把脚本文件拖进来，系统先本地静态扫出所有涉及的上下游表关系和高危性能雷区。",
                        "打开「Goal」模式发问后，助手会自动把大任务拆成几个有序步骤逐一做完并自我核对，最后交出一份覆盖全面的血缘与隐患体检结论。",
                    ],
                    "tip": "需要做多步跨表排查、或者一次性审计长脚本时，打开 Goal 模式比普通单轮对话彻底得多。",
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


def write_wiki_data_js(version: str = "5.0.0") -> Path:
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
        import re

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

    clip_cnt = sum(
        sum(1 for s in ch.get("steps", []) if s.get("clip"))
        for ch in data["chapters"]
    )
    print(
        f"[OK] 已生成 {out_js} ({os.path.getsize(out_js)/1024:.1f} KB, "
        f"v{version}, {len(data['videos'])} 支串讲视频, {len(data['chapters'])} 章, {clip_cnt} 段步骤微视频)",
        flush=True,
    )
    return out_js


if __name__ == "__main__":
    write_wiki_data_js()
