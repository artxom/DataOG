/* Data.O.G 功能操作手册与演示中心数据清单 (自动编译生成，兼容 file:// 与 CSP script-src 'self') */
window.DATAOG_WIKI_DATA = {
  "version": "5.0.0",
  "groups": [
    {
      "id": "desktop",
      "title": "零、快速上手与桌面体系"
    },
    {
      "id": "platform",
      "title": "一、平台底座与团队协作"
    },
    {
      "id": "standard",
      "title": "二、数据标准治理三步闭环"
    },
    {
      "id": "comparator",
      "title": "三、独立「数据比对」与全量核对"
    },
    {
      "id": "explorer",
      "title": "四、数据探查与在线编辑"
    },
    {
      "id": "ai",
      "title": "五、多邻国与智能数据助手"
    }
  ],
  "apps": [
    {
      "id": "settings",
      "title": "系统配置",
      "subtitle": "十大底座与协同中枢",
      "icon": "settings",
      "gradient": "linear-gradient(145deg, #64748b, #334155)",
      "chapterIds": [
        "ch01-desktop",
        "ch02-connections",
        "ch03-workspaces",
        "ch04-ai-kb-plugins"
      ]
    },
    {
      "id": "standard",
      "title": "数据标准",
      "subtitle": "字典 · 落标 · 调码",
      "icon": "layers",
      "gradient": "linear-gradient(145deg, #4f46e5, #7c3aed)",
      "chapterIds": [
        "ch05-std-dict",
        "ch06-std-migrate",
        "ch07-changelog-rollback",
        "ch09-code-adjust"
      ]
    },
    {
      "id": "comparator",
      "title": "数据比对",
      "subtitle": "结构诊断 · 血缘解析 · 全量核对",
      "icon": "swap",
      "gradient": "linear-gradient(145deg, #2563eb, #0284c7)",
      "chapterIds": [
        "ch08-cross-compare"
      ]
    },
    {
      "id": "explorer",
      "title": "数据探查",
      "subtitle": "SQL 在线编辑 · AI 探查",
      "icon": "compass",
      "gradient": "linear-gradient(145deg, #0ea5e9, #2563eb)",
      "chapterIds": [
        "ch10-sql-editor",
        "ch11-ai-explorer"
      ]
    },
    {
      "id": "polyglot",
      "title": "多邻国",
      "subtitle": "智能命名 · 视图血缘穿透",
      "icon": "globe",
      "gradient": "linear-gradient(145deg, #10b981, #059669)",
      "chapterIds": [
        "ch12-polyglot"
      ]
    },
    {
      "id": "ai_assistant",
      "title": "Data.O.G 助手",
      "subtitle": "Thinking · EXPLAIN · Goal",
      "icon": "sparkles",
      "gradient": "linear-gradient(145deg, #6366f1, #a855f7)",
      "chapterIds": [
        "ch13-ai-assistant"
      ]
    }
  ],
  "sandbox": [
    {
      "title": "华为 GaussDB(DWS) 仿真活库",
      "detail": "33,044 行金融明细与汇总样本（27 表 + 4 层视图），预置 dwd_loan_contract（1,500 行原地 ALTER 靶表）与 dwd_acct_swap_demo（200 行保序重建靶表）。"
    },
    {
      "title": "星环 Inceptor + 核心 MySQL 活库",
      "detail": "星环 26 对象（含 4 层递归视图 v_l4_east_credit_summary 与 48 笔反洗钱拆单流水）× 核心 MySQL 26,472 行（含 3,650 万元跨库授信对账差额）。"
    },
    {
      "title": "164 条标准 + 150 表大中台 + Git 同步",
      "detail": "覆盖 8 大金融域 46 列多库物理格式；另备 156×162 表（5,890 字段）压测工作区、9 篇离线方言知识包与真实本地 Git 分片仓库。"
    }
  ],
  "overviewVideo": {
    "src": "media/videos/ch00-overview.mp4",
    "poster": "media/posters/ch00-overview.webp",
    "duration": 72.33,
    "sizeBytes": 3752323,
    "chapters": [
      {
        "time": 1.5,
        "label": "macOS 桌面与六大应用坞"
      },
      {
        "time": 15.59,
        "label": "数据标准与单库保序贯标"
      },
      {
        "time": 29.72,
        "label": "独立「数据比对」与全量一致性核对"
      },
      {
        "time": 44.05,
        "label": "数据探查在线编辑与多邻国翻译"
      },
      {
        "time": 56.48,
        "label": "智能数据助手与 Git/SVN 团队同步"
      }
    ],
    "cues": [
      {
        "start": 1.5,
        "end": 4.935,
        "text": "欢迎来到 Data.O.G 5.0",
        "scene": "macOS 桌面与六大应用坞"
      },
      {
        "start": 4.935,
        "end": 8.773,
        "text": "这是一款以 macOS 桌面美学打造的",
        "scene": "macOS 桌面与六大应用坞"
      },
      {
        "start": 8.773,
        "end": 12.006,
        "text": "离线数据工程与信创治理一体化平台",
        "scene": "macOS 桌面与六大应用坞"
      },
      {
        "start": 12.006,
        "end": 15.036,
        "text": "底部应用坞汇聚六大独立核心模块",
        "scene": "macOS 桌面与六大应用坞"
      },
      {
        "start": 15.587,
        "end": 17.172,
        "text": "在数据标准中枢",
        "scene": "数据标准与单库保序贯标"
      },
      {
        "start": 17.172,
        "end": 22.153,
        "text": "我们以启明商业银行一百六十四条金融标准为底座",
        "scene": "数据标准与单库保序贯标"
      },
      {
        "start": 22.153,
        "end": 26.001,
        "text": "自动核验华为 DWS 库表落标状态",
        "scene": "数据标准与单库保序贯标"
      },
      {
        "start": 26.001,
        "end": 29.171,
        "text": "并支持原地改表与保序原子重建",
        "scene": "数据标准与单库保序贯标"
      },
      {
        "start": 29.724,
        "end": 33.993,
        "text": "全新独立的「数据比对」应用支持免数标直连映射",
        "scene": "独立「数据比对」与全量一致性核对"
      },
      {
        "start": 33.993,
        "end": 38.649,
        "text": "存储过程 AI 血缘追问与异构全量数据一致性核对",
        "scene": "独立「数据比对」与全量一致性核对"
      },
      {
        "start": 38.649,
        "end": 43.5,
        "text": "带白名单豁免与 Apple Pay 风格清晰回执单",
        "scene": "独立「数据比对」与全量一致性核对"
      },
      {
        "start": 44.053,
        "end": 47.596,
        "text": "数据探查兼具 DBeaver 级在",
        "scene": "数据探查在线编辑与多邻国翻译"
      },
      {
        "start": 47.596,
        "end": 50.931,
        "text": "线编辑与四道硬件只读 AI 探查",
        "scene": "数据探查在线编辑与多邻国翻译"
      },
      {
        "start": 50.931,
        "end": 55.933,
        "text": "多邻国支持中文智能命名与四层嵌套视图血缘穿透翻译",
        "scene": "数据探查在线编辑与多邻国翻译"
      },
      {
        "start": 56.483,
        "end": 62.02,
        "text": "旗舰智能数据助手融合深度思考流式输出与受控写确认门禁",
        "scene": "智能数据助手与 Git/SVN 团队同步"
      },
      {
        "start": 62.02,
        "end": 66.918,
        "text": "配合三层分离工作区与 Git/SVN 分片同步",
        "scene": "智能数据助手与 Git/SVN 团队同步"
      },
      {
        "start": 66.918,
        "end": 69.899,
        "text": "打造零密钥泄露的团队协作闭环",
        "scene": "智能数据助手与 Git/SVN 团队同步"
      }
    ]
  },
  "chapters": [
    {
      "id": "ch01-desktop",
      "groupId": "desktop",
      "badge": "第 01 章",
      "moduleLabel": "桌面外壳与安全授权",
      "accent": "#0071e3",
      "shortTitle": "01. 离线授权与桌面体系",
      "title": "离线授权、macOS 桌面与全局效率工具",
      "summary": "全面掌握 Ed25519 离线激活门禁、红黄绿窗口控制语义、Dock 无损最小化收纳、⌘K Spotlight 秒搜及左上角苹果风系统菜单。",
      "video": {
        "src": "media/videos/ch01-desktop.mp4",
        "poster": "media/posters/ch01-desktop.webp",
        "duration": 75.33,
        "sizeBytes": 4489106,
        "chapters": [
          {
            "time": 1.5,
            "label": "离线非对称激活码门禁"
          },
          {
            "time": 17.85,
            "label": "红黄绿窗口控制与无损最小化"
          },
          {
            "time": 32.46,
            "label": "⌘K Spotlight 全库表秒级检索"
          },
          {
            "time": 46.26,
            "label": "执行审计日志与深浅主题切换"
          },
          {
            "time": 58.39,
            "label": "左上角苹果风系统菜单"
          }
        ],
        "cues": [
          {
            "start": 1.5,
            "end": 6.306,
            "text": "Data.O.G 默认开启基于非对称加密与",
            "scene": "离线非对称激活码门禁"
          },
          {
            "start": 6.306,
            "end": 8.824,
            "text": "原生护盾的离线激活门禁",
            "scene": "离线非对称激活码门禁"
          },
          {
            "start": 8.824,
            "end": 12.486,
            "text": "未授权或手动锁定时全屏毛玻璃拦截",
            "scene": "离线非对称激活码门禁"
          },
          {
            "start": 12.486,
            "end": 17.292,
            "text": "有效期内直通工作台，顶部胶囊随时核验到期日",
            "scene": "离线非对称激活码门禁"
          },
          {
            "start": 17.845,
            "end": 21.833,
            "text": "每个业务应用遵循 macOS 窗口语义",
            "scene": "红黄绿窗口控制与无损最小化"
          },
          {
            "start": 21.833,
            "end": 25.402,
            "text": "红键关闭销毁状态，绿键切换沉浸全屏",
            "scene": "红黄绿窗口控制与无损最小化"
          },
          {
            "start": 25.402,
            "end": 29.6,
            "text": "黄键将窗口无损收纳至底部 Dock 右侧",
            "scene": "红黄绿窗口控制与无损最小化"
          },
          {
            "start": 29.6,
            "end": 31.909,
            "text": "随时一键回到原工作现场",
            "scene": "红黄绿窗口控制与无损最小化"
          },
          {
            "start": 32.462,
            "end": 37.099,
            "text": "按下 Command K 或点击顶栏放大镜",
            "scene": "⌘K Spotlight 全库表秒级检索"
          },
          {
            "start": 37.099,
            "end": 41.956,
            "text": "即可毫秒级横跨全部数据源缓存检索表名，视图名",
            "scene": "⌘K Spotlight 全库表秒级检索"
          },
          {
            "start": 41.956,
            "end": 45.71,
            "text": "字段名与中文注释，一步直达目标对象",
            "scene": "⌘K Spotlight 全库表秒级检索"
          },
          {
            "start": 46.263,
            "end": 52.17,
            "text": "顶栏右侧集成 SQL 执行审计日志与一键诊断导出",
            "scene": "执行审计日志与深浅主题切换"
          },
          {
            "start": 52.17,
            "end": 57.831,
            "text": "并支持浅色，深色与跟随系统三种外观模式即时切换",
            "scene": "执行审计日志与深浅主题切换"
          },
          {
            "start": 58.387,
            "end": 62.542,
            "text": "点击左上角 Data.O.G 系统菜单",
            "scene": "左上角苹果风系统菜单"
          },
          {
            "start": 62.542,
            "end": 66.698,
            "text": "可查看版本与授权详情，启动插件开发向导",
            "scene": "左上角苹果风系统菜单"
          },
          {
            "start": 66.698,
            "end": 68.01,
            "text": "管理应用插件",
            "scene": "左上角苹果风系统菜单"
          },
          {
            "start": 68.01,
            "end": 71.947,
            "text": "或一键安全重启后台服务自动无缓存重连",
            "scene": "左上角苹果风系统菜单"
          }
        ]
      },
      "highlights": [
        {
          "title": "双层硬件级离线授权",
          "desc": "内嵌拆分 Ed25519 公钥与 C 编译态动态护盾，零联网验证机器码与单调时钟防回拨。"
        },
        {
          "title": "红黄绿三键与无损收纳",
          "desc": "红键关闭销毁状态，绿键沉浸全屏并下沉 Dock，黄键收纳至 Dock 右侧 100% 保留编辑现场。"
        },
        {
          "title": "左上角系统菜单一体化",
          "desc": "整合「关于」「功能演示手册」「开发新工具」「重启后台服务」与自动重连无缓存刷新。"
        }
      ],
      "steps": [
        {
          "title": "离线非对称激活门禁与到期核验",
          "path": "顶栏右侧 → 授权至 YYYY-MM-DD 胶囊 / 登录拦截页",
          "screenshot": "media/screenshots/ch01_login_gate.webp",
          "bullets": [
            "首次启动、授权到期或点击「锁定」后，全屏毛玻璃门禁自动拦截全部业务 API（Gate 1 + Gate 2 双重门禁）。",
            "页面自动采集本机机器码与 IP，点击「复制设备申请码」生成 REQ1 申请码交由管理员签发离线激活码。",
            "激活后顶栏常驻绿色授权胶囊，有效期内重开直达桌面；随时可点击胶囊查看有效期、在线续期或安全锁屏。"
          ],
          "tip": "设备专属激活码绑定机器码与 IP；需跨网段演示或移动办公时，可由管理员签发全局时效码。"
        },
        {
          "title": "红黄绿窗口生命周期与 Dock 右侧收纳",
          "path": "窗口左上角 🔴关闭 / 🟡最小化 / 🟢最大化 · 底部 Dock 栏",
          "screenshot": "media/screenshots/ch01_dock_minimized.webp",
          "bullets": [
            "点击 🟢 最大化（或双击标题栏）进入全屏沉浸工作区，底部 Dock 自动下沉隐藏，鼠标贴近底边瞬时唤出。",
            "点击 🟡 最小化将当前窗口（含全部内置应用与已装外置插件）收纳至 Dock 竖线右侧，完整保留表单输入与滚动位置。",
            "点击 🔴 关闭则返回纯净桌面并重置该工具内存状态（已持久化至 SQLite 的配置与数据不受影响）。"
          ],
          "tip": "多模块协同（例如边看落标差异边在数据探查核数）时，用黄键收纳切换比反复关闭重开快 10 倍。"
        },
        {
          "title": "⌘K Spotlight 跨库表字段毫秒检索",
          "path": "快捷键 ⌘K / Ctrl+K 或顶栏放大镜按钮",
          "screenshot": "media/screenshots/ch01_spotlight_search.webp",
          "bullets": [
            "任意页面按下 ⌘K 即刻呼出居中检索框，横跨全部数据源本地元数据缓存检索表名、视图名、字段名与中文注释。",
            "输入关键词（如 loan、cust_nm、借据）毫秒级呈现命中对象所属连接、Schema 与物理类型。",
            "点击结果项一键跳转至对应模块并定位焦点表，省去在数百张表目录树中层层翻找。"
          ],
          "tip": "MetadataHub 持久化缓存于工作区，断网离线状态下 ⌘K 检索依然全速响应。"
        },
        {
          "title": "运行审计日志与左上角系统菜单",
          "path": "顶栏日志图标 · 左上角 Data.O.G ▾ 系统菜单",
          "screenshot": "media/screenshots/ch01_system_menu.webp",
          "bullets": [
            "顶栏日志弹窗集中审计所有 SQL 执行记录、告警与错误栈，支持按级别过滤并一键导出全量脱敏诊断包。",
            "点击左上角 Data.O.G ▾ 打开系统下拉菜单：查看「关于」、启动平行「功能演示手册 (Wiki)」、打开「开发新工具」向导。",
            "安装插件包或增量更新包后，可直接点击「重启后台服务」，后端原端口安全自重启且前端监测 boot_id 自动无缓存刷新。"
          ],
          "tip": "首次启动 Data.O.G 还会自动在操作系统桌面创建一键启动快捷方式，并以工作区全屏应用窗口打开。"
        }
      ],
      "scenarioFacts": [
        {
          "label": "默认工作区",
          "value": "启明银行 · 活库现场演练工作区"
        },
        {
          "label": "默认端口与绑定",
          "value": "127.0.0.1:18080（严格本机隔离 + CSP 防护）"
        },
        {
          "label": "桌面启动形态",
          "value": "Chromium --app 工作区全屏（保留任务栏 / Dock）"
        },
        {
          "label": "快捷键",
          "value": "⌘K 全局检索 · Esc 关闭弹窗 · ⌘+Enter 执行 SQL"
        }
      ]
    },
    {
      "id": "ch02-connections",
      "groupId": "platform",
      "badge": "第 02 章",
      "moduleLabel": "系统配置 · 数据源与外观",
      "accent": "#0ea5e9",
      "shortTitle": "02. 数据库连接与外观定制",
      "title": "多源数据库连接、JDBC 驱动与外观定制",
      "summary": "一次配置全平台共享数据源：原生免 Java 覆盖 DWS/PG/星环/MySQL，扩展 JDBC 覆盖达梦/Oracle，彻底隔离个人口令与团队拓扑。",
      "video": {
        "src": "media/videos/ch02-connections.mp4",
        "poster": "media/posters/ch02-connections.webp",
        "duration": 69.42,
        "sizeBytes": 1868324,
        "chapters": [
          {
            "time": 1.5,
            "label": "三引擎活库连通秒测"
          },
          {
            "time": 19.79,
            "label": "拓扑共享与个人凭据隔离"
          },
          {
            "time": 35.75,
            "label": "自定义 JDBC 驱动按需懒加载"
          },
          {
            "time": 51.16,
            "label": "桌面壁纸与品牌图标定制"
          }
        ],
        "cues": [
          {
            "start": 1.5,
            "end": 4.278,
            "text": "在系统配置的数据库连接分区",
            "scene": "三引擎活库连通秒测"
          },
          {
            "start": 4.278,
            "end": 6.628,
            "text": "一次配置即可全平台共享",
            "scene": "三引擎活库连通秒测"
          },
          {
            "start": 6.628,
            "end": 10.047,
            "text": "这里依次测试启明银行华为 DWS",
            "scene": "三引擎活库连通秒测"
          },
          {
            "start": 10.047,
            "end": 15.603,
            "text": "星环 Inceptor 与核心 MySQL 三套活库",
            "scene": "三引擎活库连通秒测"
          },
          {
            "start": 15.603,
            "end": 19.236,
            "text": "免 Java 原生通道全部毫秒连通",
            "scene": "三引擎活库连通秒测"
          },
          {
            "start": 19.793,
            "end": 21.781,
            "text": "点击编辑可以看到",
            "scene": "拓扑共享与个人凭据隔离"
          },
          {
            "start": 21.781,
            "end": 26.503,
            "text": "连接的主机端口与库拓扑随团队工作区共享",
            "scene": "拓扑共享与个人凭据隔离"
          },
          {
            "start": 26.503,
            "end": 31.225,
            "text": "而个人账号密码严格保存在本机私有保险箱",
            "scene": "拓扑共享与个人凭据隔离"
          },
          {
            "start": 31.225,
            "end": 35.201,
            "text": "跨工作区通过端点指纹自动安全匹配",
            "scene": "拓扑共享与个人凭据隔离"
          },
          {
            "start": 35.753,
            "end": 40.053,
            "text": "遇到达梦，Oracle 或 DB2 等异构库",
            "scene": "自定义 JDBC 驱动按需懒加载"
          },
          {
            "start": 40.053,
            "end": 44.549,
            "text": "只需在 JDBC 驱动分区上传对应 jar 包",
            "scene": "自定义 JDBC 驱动按需懒加载"
          },
          {
            "start": 44.549,
            "end": 46.7,
            "text": "平台按需懒加载 JVM",
            "scene": "自定义 JDBC 驱动按需懒加载"
          },
          {
            "start": 46.7,
            "end": 50.609,
            "text": "无 Java 环境时绝不影响原生通道运行",
            "scene": "自定义 JDBC 驱动按需懒加载"
          },
          {
            "start": 51.164,
            "end": 55.705,
            "text": "外观与图标分区支持切换多款高质感壁纸预设",
            "scene": "桌面壁纸与品牌图标定制"
          },
          {
            "start": 55.705,
            "end": 58.657,
            "text": "也可上传企业自定义桌面壁纸",
            "scene": "桌面壁纸与品牌图标定制"
          },
          {
            "start": 58.657,
            "end": 62.516,
            "text": "品牌主 Logo 与各模块专属图标",
            "scene": "桌面壁纸与品牌图标定制"
          },
          {
            "start": 62.516,
            "end": 65.468,
            "text": "所有个性化资产安全落盘本机",
            "scene": "桌面壁纸与品牌图标定制"
          }
        ]
      },
      "highlights": [
        {
          "title": "双轨驱动零环境负担",
          "desc": "原生 Python 驱动免 JRE 直连 DWS/PG/星环/MySQL/SQLite；上传 .jar 后按需懒加载 JVM。"
        },
        {
          "title": "端点指纹自动匹配凭据",
          "desc": "连接拓扑随 .dataog.db 团队共享，个人账号密码锁定在本机保险箱，切换工作区自动免密对齐。"
        },
        {
          "title": "品牌视觉全栈持久化",
          "desc": "内置四款明暗壁纸预设，支持自定义壁纸、主 Logo（联动 Favicon）与六大模块图标。"
        }
      ],
      "steps": [
        {
          "title": "三引擎活库接入与毫秒连通检测",
          "path": "系统配置 → 数据库连接 → 已保存连接列表 → 测试",
          "screenshot": "media/screenshots/ch02_connections_tested.webp",
          "bullets": [
            "同时配置华为 GaussDB(DWS)（15432）、星环 Inceptor（11000，纯 Python Thrift 客户端免装驱动）与核心 MySQL（13306）。",
            "点击每条连接右侧「测试」，顶部依次弹出绿色连通延迟胶囊，同时支持「探查」一键拉取全库元数据至本地缓存。",
            "连接表单支持直接填写「忽略 Schema」列表（逗号分隔），屏蔽临时表库并随团队工作区导出共享。"
          ],
          "tip": "原生通道无需安装 JDK/JRE，在受限金融办公机上双击即可直连华为 DWS 与星环大数据平台。"
        },
        {
          "title": "无密码拓扑与本机凭据库自动分离",
          "path": "系统配置 → 数据库连接 → 编辑连接",
          "screenshot": "media/screenshots/ch02_connection_edit.webp",
          "bullets": [
            "编辑任意连接时，主机、端口、库名与默认 Schema 属于 Layer 3 团队共享拓扑，个人账号密码单独写入 Layer 2 私有库。",
            "当同事导入你的 .dataog.db 工作区时，系统按 (db_type, host, port, dbname) 端点指纹自动匹配同事本机保存的个人凭据。",
            "所有日志、错误响应与导出包均执行全链路脱敏，杜绝数据库口令明文泄露。"
          ],
          "tip": "跨环境测试库与生产库只需各保存一次个人账号，后续导入任意同事工作区都能零配置秒连。"
        },
        {
          "title": "自定义 JDBC .jar 驱动扩展管理",
          "path": "系统配置 → JDBC 驱动",
          "screenshot": "media/screenshots/ch02_jdbc_drivers.webp",
          "bullets": [
            "内置达梦 DM8、人大金仓 KingbaseES、Oracle、IBM DB2、GBase 等主流国产与商业库驱动模板。",
            "上传校验后的自定义 .jar 驱动包落盘本机私有目录，仅在连接 JDBC 数据源时按需懒加载 JVM 与 URLClassLoader。",
            "面板实时检测本机 JRE/JDK 状态并给出精准指引，无 Java 运行时也绝不拖慢原生通道。"
          ],
          "tip": "所有上传驱动均执行安全校验与 realpath 路径边界检查，阻断目录穿越风险。"
        },
        {
          "title": "壁纸预设、铺满模式与自定义品牌图标",
          "path": "系统配置 → 外观与图标",
          "screenshot": "media/screenshots/ch02_appearance.webp",
          "bullets": [
            "内置「默认壁纸」「Sonoma」「Sequoia」「极光深海」四款视觉壁纸，并支持上传本地 PNG/JPEG/WebP 桌面壁纸与铺满/适应切换。",
            "上传自定义软件主图标后，顶部菜单栏、登录门禁、关于弹窗与浏览器 Favicon 实时同步生效。",
            "支持为系统配置、数据探查、数据标准、多邻国、智能助手及已装插件单独定制 Dock 图标，随时一键恢复默认。"
          ],
          "tip": "图像上传校验真实光栅魔数头并阻断 SVG 脚本注入，兼顾美观与内网安全。"
        }
      ],
      "scenarioFacts": [
        {
          "label": "华为 DWS 活库",
          "value": "127.0.0.1:15432 / qiming_dws (默认 Schema: dwd_bank)"
        },
        {
          "label": "星环 Inceptor 活库",
          "value": "127.0.0.1:11000 / bank_inceptor (NOSASL 纯 Python Thrift)"
        },
        {
          "label": "核心 MySQL 活库",
          "value": "127.0.0.1:13306 / core_bank_ods"
        },
        {
          "label": "凭据隔离层",
          "value": "Layer 2 本地私有保险箱（零密钥随工作区外泄）"
        }
      ]
    },
    {
      "id": "ch03-workspaces",
      "groupId": "platform",
      "badge": "第 03 章",
      "moduleLabel": "系统配置 · 工作区与版本同步",
      "accent": "#10b981",
      "shortTitle": "03. 工作区协作与 Git/SVN 同步",
      "title": "三层存储、零密钥工作区与 Git/SVN 分片同步",
      "summary": "彻底解决多人并行治理冲突与升级丢数难题：多工作区秒切、三步引导合并同事进度、Git/SVN 分支同名小文件分片增量同步与一键回退。",
      "video": {
        "src": "media/videos/ch03-workspaces.mp4",
        "poster": "media/posters/ch03-workspaces.webp",
        "duration": 66.92,
        "sizeBytes": 2085742,
        "chapters": [
          {
            "time": 1.5,
            "label": "三层分离与多工作区管理"
          },
          {
            "time": 18.95,
            "label": "三步引导式合并同事进度"
          },
          {
            "time": 34.55,
            "label": "Git/SVN 分支同名增量分片同步"
          },
          {
            "time": 50.87,
            "label": "并发智能合并与历史版本回退"
          }
        ],
        "cues": [
          {
            "start": 1.5,
            "end": 5.046,
            "text": "Data.O.G 采用无状态程序包",
            "scene": "三层分离与多工作区管理"
          },
          {
            "start": 5.046,
            "end": 9.427,
            "text": "本机私有保险箱与团队共享工作区三层分离架构",
            "scene": "三层分离与多工作区管理"
          },
          {
            "start": 9.427,
            "end": 12.973,
            "text": "这里可随时新建，克隆，热切换工作区",
            "scene": "三层分离与多工作区管理"
          },
          {
            "start": 12.973,
            "end": 15.684,
            "text": "并导出不含任何密码和密钥的",
            "scene": "三层分离与多工作区管理"
          },
          {
            "start": 15.684,
            "end": 18.396,
            "text": ".dataog.db 文件",
            "scene": "三层分离与多工作区管理"
          },
          {
            "start": 18.948,
            "end": 21.662,
            "text": "拿到同事分享的工作区后",
            "scene": "三步引导式合并同事进度"
          },
          {
            "start": 21.662,
            "end": 25.855,
            "text": "启动合并向导即可按模块勾选合并范围",
            "scene": "三步引导式合并同事进度"
          },
          {
            "start": 25.855,
            "end": 30.542,
            "text": "自动按端点指纹对齐数据源，并提供仅补充",
            "scene": "三步引导式合并同事进度"
          },
          {
            "start": 30.542,
            "end": 33.996,
            "text": "按最新保留与覆盖三种冲突策略",
            "scene": "三步引导式合并同事进度"
          },
          {
            "start": 34.551,
            "end": 36.063,
            "text": "在版本同步中心",
            "scene": "Git/SVN 分支同名增量分片同步"
          },
          {
            "start": 36.063,
            "end": 39.735,
            "text": "工作区会按业务域与库表拆分为确定性",
            "scene": "Git/SVN 分支同名增量分片同步"
          },
          {
            "start": 39.735,
            "end": 43.623,
            "text": "JSON 小分片存入与分支同名的目录",
            "scene": "Git/SVN 分支同名增量分片同步"
          },
          {
            "start": 43.623,
            "end": 45.999,
            "text": "每十五分钟自动增量提交",
            "scene": "Git/SVN 分支同名增量分片同步"
          },
          {
            "start": 45.999,
            "end": 50.319,
            "text": "并内置精简版 SVN 命令行实现无感兜底",
            "scene": "Git/SVN 分支同名增量分片同步"
          },
          {
            "start": 50.873,
            "end": 55.361,
            "text": "多人并发修改时自动执行表级智能合并",
            "scene": "并发智能合并与历史版本回退"
          },
          {
            "start": 55.361,
            "end": 57.737,
            "text": "彻底告别二进制冲突",
            "scene": "并发智能合并与历史版本回退"
          },
          {
            "start": 57.737,
            "end": 61.961,
            "text": "打开版本历史即可随时浏览提交记录",
            "scene": "并发智能合并与历史版本回退"
          },
          {
            "start": 61.961,
            "end": 64.865,
            "text": "一键回退到任意基线快照",
            "scene": "并发智能合并与历史版本回退"
          }
        ]
      },
      "highlights": [
        {
          "title": "三层存储覆盖升级零丢数",
          "desc": "程序目录无状态、私密凭据存本机、业务治理资产存 .dataog.db，覆盖升级绝不丢失进度。"
        },
        {
          "title": "分支同名多小文件分片同步",
          "desc": "工作区按业务域与库表拆分为纯文本 JSON 小分片，仅提交变更文件，双端并发自动表级合并。"
        },
        {
          "title": "内置精简 SVN 1.15 无感兜底",
          "desc": "Windows 发行包自带精简版 Apache Subversion CLI，仅装 TortoiseSVN 也能零配置畅享同步。"
        }
      ],
      "steps": [
        {
          "title": "多工作区管理、热切换与零密钥导出",
          "path": "顶栏工作区胶囊 或 系统配置 → 工作区协作",
          "screenshot": "media/screenshots/ch03_workspaces_board.webp",
          "bullets": [
            "工作区看板一目了然呈现标准字典条数、绑标数、跨环境映射对数与贯标队列进度，支持新建空白/克隆/重命名/热切换。",
            "可在「启明银行 · 活库现场演练工作区」与「全行 150 表信创中台工作区」间一键秒切，不重启服务。",
            "点击「导出工作区」通过 VACUUM 净化生成零密码、零 API Key 的 .dataog.db，可选是否携带元数据缓存直接发给同事。"
          ],
          "tip": "点击顶部菜单栏的工作区胶囊可随时快速跳转工作区协作面板，大屏演示时切换百表快照尤为顺手。"
        },
        {
          "title": "三步引导式「合并同事进度」向导",
          "path": "系统配置 → 工作区协作 → 合并同事进度",
          "screenshot": "media/screenshots/ch03_merge_wizard.webp",
          "bullets": [
            "以只读不可变模式 (mode=ro&immutable=1) 安全挂载同事分享的 .dataog.db，白名单剔除全部私密表。",
            "支持按模块精细勾选合并范围（标准字典、单库绑标、跨环境映射、贯标队列、变更日志与还原点）并自动对齐数据源端点。",
            "提供「仅补充缺失」「按更新时间保留较新」「覆盖冲突项」三大策略，落盘前可预览跨环境表对差异与变更链因果顺序。"
          ],
          "tip": "v4.7.1 起合并同事进度已全面纳入贯标变更日志与 Checkpoint，跨同事改名链与回滚审计严格保序。"
        },
        {
          "title": "Git / SVN 分支同名分片与 15 分钟自动保存",
          "path": "系统配置 → 版本同步 → 同步与配置",
          "screenshot": "media/screenshots/ch03_vcs_sync_overview.webp",
          "bullets": [
            "视觉化桥接卡片清晰展示「本地工作区 ⇄ 远端仓库 (main/main.dataog.json)」实时状态、当前版本哈希、倒计时与传输分片大小。",
            "支持 Git 与 SVN 双引擎（系统默认 / 账号密码 / Token / SSH 密钥），凭据按主机协议作用域严格隔离。",
            "默认每 15 分钟自动检测增量提交，任意客户端启动时自动拉取远端最新分片；支持一键「立即强制提交」与「立即同步」。"
          ],
          "tip": "分片格式每次只上传发生变动的 1–2 个小 JSON 文件（通常仅几 KB），多人同时改不同表零冲突。"
        },
        {
          "title": "完整版本历史审阅与安全版本回退",
          "path": "系统配置 → 版本同步 → 版本历史",
          "screenshot": "media/screenshots/ch03_vcs_history_rollback.webp",
          "bullets": [
            "切至「版本历史」标签浏览完整提交时间线，含提交哈希、提交者、时间戳与中文提交说明。",
            "选中任意历史基线发起回退，可选择「提交为新版本（团队同步回退）」或「仅本地回退并暂停自动同步（本地核验）」。",
            "若遇远端异常残缺分片，点击「立即强制提交」可全量重写洁净分片一键自愈。"
          ],
          "tip": "SVN 路径自动推导 trunk/branches 名称，彻底避免目录套娃；Windows 下缺少系统 svn 时自动启用内置 SVN 1.15。"
        }
      ],
      "scenarioFacts": [
        {
          "label": "演练工作区数",
          "value": "3 个（默认 / 活库现场演练 / 全行 150 表信创中台）"
        },
        {
          "label": "同步协议格式",
          "value": "main/main.dataog.json 多小文件确定性 JSON 分片"
        },
        {
          "label": "自动保存周期",
          "value": "5 / 15 / 30 / 60 分钟快捷胶囊（默认 15 分钟）"
        },
        {
          "label": "内置 SVN 兜底",
          "value": "Apache Subversion 1.15.0 x64 精简白名单裁剪"
        }
      ]
    },
    {
      "id": "ch04-ai-kb-plugins",
      "groupId": "platform",
      "badge": "第 04 章",
      "moduleLabel": "系统配置 · AI / 知识库 / 插件 / 运维",
      "accent": "#8b5cf6",
      "shortTitle": "04. AI 探查、知识库与插件运维",
      "title": "AI 模型探查、离线知识库、插件生态与系统运维",
      "summary": "配置并实测大模型能力档位，管理零依赖 FTS5 离线方言知识库，体验 4.0 插件即插即用与一键开发向导、DGP2 加密增量升级与全栈性能诊断。",
      "video": {
        "src": "media/videos/ch04-ai-kb-plugins.mp4",
        "poster": "media/posters/ch04-ai-kb-plugins.webp",
        "duration": 68.21,
        "sizeBytes": 2211034,
        "chapters": [
          {
            "time": 1.5,
            "label": "AI 模型接入与四级能力探查"
          },
          {
            "time": 18.59,
            "label": "零依赖 FTS5 离线参考知识库"
          },
          {
            "time": 36.42,
            "label": "4.0 外置插件仓与一键开发新工具"
          },
          {
            "time": 52.41,
            "label": "DGP2 加密增量升级与全栈性能诊断"
          }
        ],
        "cues": [
          {
            "start": 1.5,
            "end": 5.74,
            "text": "AI 模型分区原生内置 DeepSeek",
            "scene": "AI 模型接入与四级能力探查"
          },
          {
            "start": 5.74,
            "end": 10.828,
            "text": "Gemini 与自定义网关接入，除一键连通检测外",
            "scene": "AI 模型接入与四级能力探查"
          },
          {
            "start": 10.828,
            "end": 15.704,
            "text": "支持四级能力探查，自动识别旗舰，标准或轻量档位",
            "scene": "AI 模型接入与四级能力探查"
          },
          {
            "start": 15.704,
            "end": 18.036,
            "text": "为助手规划最优推理预算",
            "scene": "AI 模型接入与四级能力探查"
          },
          {
            "start": 18.59,
            "end": 22.172,
            "text": "参考知识库内置主流数据库方言速查卡",
            "scene": "零依赖 FTS5 离线参考知识库"
          },
          {
            "start": 22.172,
            "end": 24.701,
            "text": "并已导入 DWS 九点一",
            "scene": "零依赖 FTS5 离线参考知识库"
          },
          {
            "start": 24.701,
            "end": 28.916,
            "text": "星环与 PostgreSQL 官方离线包",
            "scene": "零依赖 FTS5 离线参考知识库"
          },
          {
            "start": 28.916,
            "end": 32.92,
            "text": "基于 FTS5 引擎实现断网毫秒级检索",
            "scene": "零依赖 FTS5 离线参考知识库"
          },
          {
            "start": 32.92,
            "end": 35.87,
            "text": "精准喂给 AI 消除方言幻觉",
            "scene": "零依赖 FTS5 离线参考知识库"
          },
          {
            "start": 36.423,
            "end": 39.289,
            "text": "应用插件中心支持签名加密的",
            "scene": "4.0 外置插件仓与一键开发新工具"
          },
          {
            "start": 39.289,
            "end": 43.698,
            "text": ".dogapp 插件包即插即用与故障隔离",
            "scene": "4.0 外置插件仓与一键开发新工具"
          },
          {
            "start": 43.698,
            "end": 46.344,
            "text": "通过左上角开发新工具向导",
            "scene": "4.0 外置插件仓与一键开发新工具"
          },
          {
            "start": 46.344,
            "end": 51.855,
            "text": "输入名称与图标即可一键生成开箱即用的插件开发工作区",
            "scene": "4.0 外置插件仓与一键开发新工具"
          },
          {
            "start": 52.407,
            "end": 57.035,
            "text": "版本与升级支持不足一兆的加密混淆增量包",
            "scene": "DGP2 加密增量升级与全栈性能诊断"
          },
          {
            "start": 57.035,
            "end": 59.471,
            "text": "安全通过银行邮件网关",
            "scene": "DGP2 加密增量升级与全栈性能诊断"
          },
          {
            "start": 59.471,
            "end": 64.1,
            "text": "性能诊断则提供零写盘链路追踪与全栈压测",
            "scene": "DGP2 加密增量升级与全栈性能诊断"
          },
          {
            "start": 64.1,
            "end": 67.023,
            "text": "一键导出全量脱敏诊断报告",
            "scene": "DGP2 加密增量升级与全栈性能诊断"
          }
        ]
      },
      "highlights": [
        {
          "title": "四级动态模型能力探查",
          "desc": "实测首字延迟、指令遵循与思考特性，自动标定旗舰/标准/轻量档位并缓存 24 小时。"
        },
        {
          "title": "0 依赖 FTS5 离线知识库",
          "desc": "内置 11 篇方言速查卡 + 9 篇官方离线包，支持 10 种文档上传与 .json.gz 团队分享。"
        },
        {
          "title": "DGP2 加密升级与全栈压测",
          "desc": "~1 MB 零明文加密增量包安全过邮件网关；零写盘性能追踪精准定位慢盘与代理瓶颈。"
        }
      ],
      "steps": [
        {
          "title": "大模型接入配置与四级动态能力探查",
          "path": "系统配置 → AI 模型 → 连通检测 / 能力探查",
          "screenshot": "media/screenshots/ch04_ai_model_probed.webp",
          "bullets": [
            "零额外 SDK 依赖，原生内置 DeepSeek、Google Gemini 与自定义 OpenAI 兼容网关配置，支持拉取远端可用模型清单。",
            "点击「连通检测」核验网关与 HTTPS 根证书连通性（已自动兼容企业内网多级 CA 证书链）。",
            "点击「能力探查」执行 L1–L3 实测并标定有效推理甜蜜区，帮助 AI 助手针对弱模型自动启用分段增幅策略。"
          ],
          "tip": "API Key 严格脱敏落盘本机私有保险箱，绝不进入任何团队工作区导出文件或诊断日志包。"
        },
        {
          "title": "零依赖离线参考知识库 (KnowledgeHub)",
          "path": "系统配置 → 参考知识库",
          "screenshot": "media/screenshots/ch04_knowledge_base.webp",
          "bullets": [
            "内置 11 篇主流数据库语法排障速查卡，并预装 DWS 9.1 / 星环 Inceptor 9.x / PostgreSQL 19 官方初始化知识包。",
            "支持上传 .md / .sql / .txt / .docx / .xlsx / .json / .csv 等本地资料，按方言硬隔离并借助 SQLite FTS5 + BM25 毫秒检索。",
            "支持按方言一键导出或导入轻量 .json.gz 知识包发给团队，亦可选配 Embedding 接口做混合排序。"
          ],
          "tip": "排查 DWS 分布键报错或星环语法差异时，AI 助手会自动引用此处知识库原文并展示可点击出处角标。"
        },
        {
          "title": "4.0 外置插件仓与「开发新工具…」一键向导",
          "path": "系统配置 → 应用插件 · 左上角 Data.O.G ▾ → 开发新工具…",
          "screenshot": "media/screenshots/ch04_plugin_sdk_wizard.webp",
          "bullets": [
            "应用插件中心支持上传 Ed25519 双重验签的 .dogapp 插件包（或放入程序 plugins/ 目录自动吸纳），支持启停、单插件故障隔离与安全卸载清表。",
            "在左上角菜单点击「开发新工具…」，可视化配置工具名称、plugin_id、渐变图标与工作区/私有表骨架。",
            "源码态默认直接创建 plugins/<id>/ 隔离开发目录，冻结客户端自动导出开箱即用的 Antigravity Init SDK .zip 包。"
          ],
          "tip": "安装完新插件或增量更新包后，系统自动弹出 Apple HIG 引导对话框，一键重启后台即可秒级生效。"
        },
        {
          "title": "DGP2 加密增量升级与全栈性能诊断 Benchmark",
          "path": "系统配置 → 版本与升级 / 性能诊断",
          "screenshot": "media/screenshots/ch04_diagnostics_benchmark.webp",
          "bullets": [
            "「版本与升级」支持约 1 MB 的 DGP2 加密混淆累积增量包（无明文脚本/嵌套 ZIP 头，可安全通过银行邮件网关），内置崩溃自愈与一键回退。",
            "「性能诊断」零写盘记录接口链路耗时，并可一键执行环回 RTT、磁盘 4KB fsync、SQLite、DNS 与鉴权全栈基准压测。",
            "自动研判企业代理未豁免 127.0.0.1、EDR 杀软扫描慢盘等隐蔽卡顿根因，并支持导出 100% 脱敏诊断 .json 包。"
          ],
          "tip": "内网客户反馈偶发卡顿时，直接点顶栏日志里的「导出诊断包」即可三分钟定位根因。"
        }
      ],
      "scenarioFacts": [
        {
          "label": "已配置 AI 模型",
          "value": "deepseek-reasoner / deepseek-chat (本地高保真演练网关)"
        },
        {
          "label": "离线知识库规模",
          "value": "11 篇内置速查卡 + 9 篇 DWS/Inceptor/PG 官方知识包 (59 块)"
        },
        {
          "label": "增量包安全封装",
          "value": "DGP2 (BLAKE2b-512-CTR + HMAC-SHA256 + Ed25519)"
        },
        {
          "label": "外置插件契约",
          "value": "Platform ABI v4.0 · 共享工作区表与 Dock 无损最小化"
        }
      ]
    },
    {
      "id": "ch05-std-dict",
      "groupId": "standard",
      "badge": "第 05 章",
      "moduleLabel": "数据标准 · Step 1 标准字典",
      "accent": "#4f46e5",
      "shortTitle": "05. Step 1 全行标准字典中枢",
      "title": "Step 1：全行数据标准字典中枢",
      "summary": "以数据项编号为主键统一维护 46 列多库物理格式金融标准，彻底告别几十兆 Excel 人工翻表，一次入库全平台零延迟复用。",
      "video": {
        "src": "media/videos/ch05-std-dict.mp4",
        "poster": "media/posters/ch05-std-dict.webp",
        "duration": 55.33,
        "sizeBytes": 2581110,
        "chapters": [
          {
            "time": 1.5,
            "label": "164 条金融标准实时检索"
          },
          {
            "time": 20.36,
            "label": "46 列多库物理格式与 AN–AS 对齐"
          },
          {
            "time": 39.73,
            "label": "两步模板导入与公式智能清洗"
          }
        ],
        "cues": [
          {
            "start": 1.5,
            "end": 4.873,
            "text": "进入数据标准第一步，标准字典",
            "scene": "164 条金融标准实时检索"
          },
          {
            "start": 4.873,
            "end": 7.524,
            "text": "这里以数据项编号为主键",
            "scene": "164 条金融标准实时检索"
          },
          {
            "start": 7.524,
            "end": 13.065,
            "text": "统一托管了启明商业银行一百六十四条金融数据标准",
            "scene": "164 条金融标准实时检索"
          },
          {
            "start": 13.065,
            "end": 17.643,
            "text": "涵盖客户，账户，信贷与反洗钱八大主题域",
            "scene": "164 条金融标准实时检索"
          },
          {
            "start": 17.643,
            "end": 19.812,
            "text": "支持毫秒级全文检索",
            "scene": "164 条金融标准实时检索"
          },
          {
            "start": 20.365,
            "end": 24.214,
            "text": "同一条数据标准可同时定义华为 DWS",
            "scene": "46 列多库物理格式与 AN–AS 对齐"
          },
          {
            "start": 24.214,
            "end": 27.421,
            "text": "星环 ArgoDB，MySQL",
            "scene": "46 列多库物理格式与 AN–AS 对齐"
          },
          {
            "start": 27.421,
            "end": 31.056,
            "text": "Oracle 与达梦等十种物理格式",
            "scene": "46 列多库物理格式与 AN–AS 对齐"
          },
          {
            "start": 31.056,
            "end": 36.615,
            "text": "点击编辑可精细维护 AN 至 AS 六列数仓物理定义",
            "scene": "46 列多库物理格式与 AN–AS 对齐"
          },
          {
            "start": 36.615,
            "end": 39.181,
            "text": "全平台后续模块零延迟共享",
            "scene": "46 列多库物理格式与 AN–AS 对齐"
          },
          {
            "start": 39.735,
            "end": 44.607,
            "text": "批量维护字典采用先下模板，再上传解析的两步向导",
            "scene": "两步模板导入与公式智能清洗"
          },
          {
            "start": 44.607,
            "end": 46.725,
            "text": "内置双阶段实时进度条",
            "scene": "两步模板导入与公式智能清洗"
          },
          {
            "start": 46.725,
            "end": 50.962,
            "text": "自动计算跨表 VLOOKUP 公式最终值",
            "scene": "两步模板导入与公式智能清洗"
          },
          {
            "start": 50.962,
            "end": 54.351,
            "text": "并将异常 #N/A 标记优雅置空",
            "scene": "两步模板导入与公式智能清洗"
          }
        ]
      },
      "highlights": [
        {
          "title": "46 列多库物理格式全覆盖",
          "desc": "单条标准同步托管 DWS、ArgoDB、MySQL、Oracle、OceanBase、达梦等 10 种物理定义。"
        },
        {
          "title": "常驻 DOM 毫秒级检索翻页",
          "desc": "千条级字典直走主键索引与 IME 防抖检索，切换物理格式档与搜索零卡顿。"
        },
        {
          "title": "Excel 公式求值与 #N/A 清洗",
          "desc": "先下模板再上传的两步向导，纯 Python 兜底计算 VLOOKUP/XLOOKUP 并将 #N/A 优雅置空。"
        }
      ],
      "steps": [
        {
          "title": "164 条金融数据标准域检索与筛选",
          "path": "数据标准 → 1. 标准字典",
          "screenshot": "media/screenshots/ch05_std_dict_search.webp",
          "bullets": [
            "展示启明商业银行 164 条金融核心数据标准，覆盖客户、账户、信贷、交易、担保、风控、财务、机构 8 大主题域。",
            "顶栏提供监管分类（如 EAST 5.0 / 反洗钱）、数据类别筛选与实时关键字搜索，按编号、中英文名秒级定位。",
            "支持直接点击「下一步：落标绑定 →」无缝衔接单库对标与贯标流程。"
          ],
          "tip": "标准字典以「数据项编号 (std_code)」为主键，后续重复导入新版标准表时按编号智能增量合并更新。"
        },
        {
          "title": "10 种数据库物理格式切换与 AN–AS 在线编辑",
          "path": "数据标准 → 1. 标准字典 → 展示下拉框 / 行内「编辑」",
          "screenshot": "media/screenshots/ch05_std_dict_edit_modal.webp",
          "bullets": [
            "子栏「展示」下拉框可在华为 DWS、星环 ArgoDB、MySQL、Oracle、达梦等 10 种物理格式间即时切换对比。",
            "点击任意行「编辑」或右上角「新增标准」，表单精确对齐企业标准模板 AN–AS 六列数仓物理格式栏位。",
            "在线修改标准定义后，不破坏未展示的历史扩展列，并即时刷新后续单库核验与跨环境比对基准。"
          ],
          "tip": "官方标准字典始终保持 100% 原样，如需针对特定库做 UTF-8 倍率扩容或转 NVARCHAR2，请在 Step 2 配置动态适配策略。"
        },
        {
          "title": "两步模板导入向导与智能公式解析",
          "path": "数据标准 → 1. 标准字典 → 导入标准字典",
          "screenshot": "media/screenshots/ch05_std_dict_import_wizard.webp",
          "bullets": [
            "第一步点击下载最新标准 Excel 模板，第二步拖拽或选择填好的 .xlsx 文件启动双阶段实时进度条上传。",
            "底层自动解析跨表 VLOOKUP / XLOOKUP / INDEX+MATCH 公式最终值，自动清洗 XML 非法控制字符与 #N/A 错误标记。",
            "支持一键「导出字典」生成规范 46 列 Excel 归档交付，支持团队通过 .dataog.db 或 Git 分片共享同一份权威字典。"
          ],
          "tip": "导入过程中如遇公式未缓存计算值，内置纯 Python 公式求值引擎会自动兜底算出精确物理类型。"
        }
      ],
      "scenarioFacts": [
        {
          "label": "标准字典规模",
          "value": "164 条启明商业银行金融数据标准（8 大主题域）"
        },
        {
          "label": "物理格式兼容",
          "value": "46 列完整模板（支持 10 种主流数据库物理格式）"
        },
        {
          "label": "示范数据文件",
          "value": "qiming_bank_data_standards_v2026.xlsx"
        },
        {
          "label": "导入防线",
          "value": "防 XXE / Zip-Slip · 非法控制字符清洗 · #N/A 置空"
        }
      ]
    },
    {
      "id": "ch06-std-migrate",
      "groupId": "standard",
      "badge": "第 06 章",
      "moduleLabel": "数据标准 · Step 2 落标与贯标",
      "accent": "#6366f1",
      "shortTitle": "06. Step 2 落标核验与保序贯标",
      "title": "Step 2：单库落标核验、动态适配与保序贯标",
      "summary": "从左树表级达标全景、库级动态适配试算、库级离线报告，到真实活库原地 ALTER 与 DWS 物理列保序原子重建的完整实操。",
      "video": {
        "src": "media/videos/ch06-std-migrate.mp4",
        "poster": "media/posters/ch06-std-migrate.webp",
        "duration": 104.38,
        "sizeBytes": 4503259,
        "chapters": [
          {
            "time": 1.5,
            "label": "左侧目录树与三维落标核验"
          },
          {
            "time": 17.75,
            "label": "对标设置抽屉与动态适配策略试算"
          },
          {
            "time": 36.78,
            "label": "库级离线报告与全局持久化队列"
          },
          {
            "time": 51.76,
            "label": "真实执行原地 ALTER 贯标"
          },
          {
            "time": 70.77,
            "label": "链式占名冲突与 DWS 物理列保序重建"
          }
        ],
        "cues": [
          {
            "start": 1.5,
            "end": 5.044,
            "text": "第二步聚焦单库落标绑定与贯标",
            "scene": "左侧目录树与三维落标核验"
          },
          {
            "start": 5.044,
            "end": 9.348,
            "text": "左侧四级目录树实时展示全库达标徽标",
            "scene": "左侧目录树与三维落标核验"
          },
          {
            "start": 9.348,
            "end": 12.133,
            "text": "点选客户基础表，字段名",
            "scene": "左侧目录树与三维落标核验"
          },
          {
            "start": 12.133,
            "end": 17.196,
            "text": "归一化类型与中文注释三维差异同屏清晰呈现",
            "scene": "左侧目录树与三维落标核验"
          },
          {
            "start": 17.749,
            "end": 20.29,
            "text": "展开右上角对标设置抽屉",
            "scene": "对标设置抽屉与动态适配策略试算"
          },
          {
            "start": 20.29,
            "end": 24.217,
            "text": "可按库切换标准格式与统计口径双开关",
            "scene": "对标设置抽屉与动态适配策略试算"
          },
          {
            "start": 24.217,
            "end": 26.989,
            "text": "更能配置库级动态适配策略",
            "scene": "对标设置抽屉与动态适配策略试算"
          },
          {
            "start": 26.989,
            "end": 29.992,
            "text": "在官方字典保持原样的前提下",
            "scene": "对标设置抽屉与动态适配策略试算"
          },
          {
            "start": 29.992,
            "end": 33.457,
            "text": "实时试算字符三倍扩容或原长直转",
            "scene": "对标设置抽屉与动态适配策略试算"
          },
          {
            "start": 33.457,
            "end": 36.229,
            "text": "NVARCHAR2 效果",
            "scene": "对标设置抽屉与动态适配策略试算"
          },
          {
            "start": 36.78,
            "end": 40.714,
            "text": "支持按 Schema 范围导出断网可交互的",
            "scene": "库级离线报告与全局持久化队列"
          },
          {
            "start": 40.714,
            "end": 44.46,
            "text": "库级 HTML 与单页 Excel 报告",
            "scene": "库级离线报告与全局持久化队列"
          },
          {
            "start": 44.46,
            "end": 46.334,
            "text": "切至贯标改造执行队列",
            "scene": "库级离线报告与全局持久化队列"
          },
          {
            "start": 46.334,
            "end": 48.769,
            "text": "系统已自动按 L1 改名至",
            "scene": "库级离线报告与全局持久化队列"
          },
          {
            "start": 48.769,
            "end": 51.204,
            "text": "L4 安全四级危险标色排程",
            "scene": "库级离线报告与全局持久化队列"
          },
          {
            "start": 51.757,
            "end": 56.371,
            "text": "勾选贷款合同表的四条待改规则并点击执行",
            "scene": "真实执行原地 ALTER 贯标"
          },
          {
            "start": 56.371,
            "end": 60.256,
            "text": "在执行前汇总确认并自动创建还原点",
            "scene": "真实执行原地 ALTER 贯标"
          },
          {
            "start": 60.256,
            "end": 66.57,
            "text": "系统在真实华为 DWS 活库事务中完成改名与类型转换",
            "scene": "真实执行原地 ALTER 贯标"
          },
          {
            "start": 66.57,
            "end": 70.213,
            "text": "自动核验达标并三秒绿光渐隐退场",
            "scene": "真实执行原地 ALTER 贯标"
          },
          {
            "start": 70.768,
            "end": 74.557,
            "text": "遇到字段互换占名或分布列改类型时",
            "scene": "链式占名冲突与 DWS 物理列保序重建"
          },
          {
            "start": 74.557,
            "end": 77.398,
            "text": "引擎自动切换保序重建策略",
            "scene": "链式占名冲突与 DWS 物理列保序重建"
          },
          {
            "start": 77.398,
            "end": 82.845,
            "text": "预览按原始物理列序生成影子表的完整事务 SQL",
            "scene": "链式占名冲突与 DWS 物理列保序重建"
          },
          {
            "start": 82.845,
            "end": 88.528,
            "text": "一键原子迁移数据，确保行数零丢失，下游查询零错位",
            "scene": "链式占名冲突与 DWS 物理列保序重建"
          }
        ]
      },
      "highlights": [
        {
          "title": "三维分级核验与部分落标识别",
          "desc": "精准区分已落标、仅差注释、部分落标（命中其他档位）、未落标与未绑标五态。"
        },
        {
          "title": "库级动态适配与防缩水保护",
          "desc": "官方字典零污染，支持 UTF-8 1:3/1:4 扩容与 VARCHAR→NVARCHAR2 原长直转实时试算。"
        },
        {
          "title": "原地 ALTER × 物理列保序重建",
          "desc": "自动识别 Kahn 改名拓扑冲突与分布列变更，影子表原子迁移确保列序 100% 不变。"
        }
      ],
      "steps": [
        {
          "title": "四级数据库目录树与单表三维落标核验",
          "path": "数据标准 → 2. 落标绑定与贯标 → 点选 dwd_bank.dwd_cust_base_info",
          "screenshot": "media/screenshots/ch06_migrator_compliance.webp",
          "bullets": [
            "左侧可拖拽调宽目录树实时标注各表落标统计徽标，并支持对非目标 Schema 执行「忽略」或「忽略其他」专注治理。",
            "点选 dwd_cust_base_info 同屏呈现未落标（红）、仅差注释（蓝）与未绑标（灰）差异；点击「智能预匹配」或批量上传映射表快速绑标。",
            "勾选待改字段点击「纳入贯标」原位累积加入全局持久化队列（自动跳过已达标项且保持当前滚动位置）。"
          ],
          "tip": "点击左树「刷新」按钮会强制失效列缓存并重读真实表结构，确保每次核验都与数据库现状严格一致。"
        },
        {
          "title": "可折叠「对标设置」抽屉与动态适配实时试算",
          "path": "右上角「对标设置」抽屉 → 动态适配策略配置",
          "screenshot": "media/screenshots/ch06_adaptation_preview.webp",
          "bullets": [
            "抽屉默认收起释放视野；展开后可按库独立指定落标格式档、开关「忽略部分落标 / 忽略未绑标字段」统计口径，以及「全 Schema 刷新并比对」。",
            "点击配置「动态适配」进入 Apple 双栏试算弹窗：内置原样直通、UTF-8 1:3/1:4 扩容与原长直转 NVARCHAR2 预设及自定义例外规则。",
            "右侧即时试算展示每条标准的原始定义 → 适配后有效类型；偏宽列（如 TEXT/CLOB）受防缩水保护标为「部分落标」绝不误缩窄。"
          ],
          "tip": "同一套官方标准字典即可同时服务字节语义库与字符语义库，适配策略自动随工作区和 Git 分片流转。"
        },
        {
          "title": "库级离线报告与四级危险标色贯标队列",
          "path": "「导出报告」弹窗 · 顶部切至「贯标改造执行队列」",
          "screenshot": "media/screenshots/ch06_migration_queue.webp",
          "bullets": [
            "「导出报告」支持按 Schema 多选并默认收敛至已绑标表范围，免勾表直出库级离线交互 HTML（内置纯 JS 导出 Excel）与单 Sheet Excel。",
            "切至全局持久化「贯标改造执行队列」，所有规则自动按 L1 改名 / L2 转类型 / L3 缩精度 / L4 安全四级危险标色，高危项支持一键移出。",
            "每条规则右侧均可点「SQL」单独预览精准的多方言 DDL（仅注释差异精确识别为 COMMENT ON，绝不误触发整表重建）。"
          ],
          "tip": "跨表、跨库加入的任务都会安全累积在同一全局队列中，不会互相覆盖丢失。"
        },
        {
          "title": "真实活库执行原地 ALTER 贯标与 3 秒绿光退场",
          "path": "勾选 dwd_loan_contract 四条规则 → 执行 (4) → 确认执行",
          "screenshot": "media/screenshots/ch06_exec_confirm_risk.webp",
          "bullets": [
            "勾选贷款合同表的 htbh→loan_contract_no、dkje→loan_amt、zxlv→exec_int_rate 与 sign_dt_str→sign_dt（VARCHAR 转 DATE）规则。",
            "执行前弹出四级风险汇总确认框，默认勾选「执行前自动创建 Checkpoint 还原点」留好安全撤退锚点。",
            "活库事务执行成功后自动迁移旧字段绑定关系、重刷实时元数据，已达标行通过 3 秒绿光扫掠动画平滑清出队列。"
          ],
          "tip": "执行完成后在「数据探查」验证 dwd_loan_contract，1,500 行合同明细零丢失且类型已真实变为 DATE 与 NUMERIC(18,2)。"
        },
        {
          "title": "链式占名冲突与 DWS 物理列保序原子重建",
          "path": "dwd_acct_swap_demo 行内「SQL」→ 预览整表保序重建 SQL → 执行保序重建",
          "screenshot": "media/screenshots/ch06_table_rebuild_sql.webp",
          "bullets": [
            "dwd_acct_swap_demo 存在 acct_code→acct_no 与原 acct_no→acct_legacy_no 的链式占名冲突且含 DWS 列存分布键约束。",
            "引擎自动判定需走 TABLE_REBUILD 保序重建：按原表物理列序 attnum 1..6 构建影子表、原子导数校验行数并保留 _bak_ 备份表。",
            "彻底解决传统删列重加导致物理列序错乱、下游 SELECT * 集体报错的行业顽疾。"
          ],
          "tip": "演练 dwd_acct_swap_demo 保序重建前请保持其预置 DWS 列存元数据缓存；如需反复演练可执行 ./demo_sandbox/sandbox.sh reset --dws-only 五秒复原。"
        }
      ],
      "scenarioFacts": [
        {
          "label": "原地 ALTER 靶表",
          "value": "dwd_bank.dwd_loan_contract（1,500 行真实合同明细）"
        },
        {
          "label": "保序重建靶表",
          "value": "dwd_bank.dwd_acct_swap_demo（200 行链式占名冲突）"
        },
        {
          "label": "动态适配预设",
          "value": "原样直通 / UTF-8 1:3 / UTF-8MB4 1:4 / 原长 NVARCHAR2"
        },
        {
          "label": "离线报告产物",
          "value": "库级离线交互 .html + 单 Sheet 规范 .xlsx"
        }
      ]
    },
    {
      "id": "ch07-changelog-rollback",
      "groupId": "standard",
      "badge": "第 07 章",
      "moduleLabel": "数据标准 · 变更日志与回滚",
      "accent": "#0284c7",
      "shortTitle": "07. 变更审计、5-Sheet Excel 与回滚",
      "title": "变更风险分级、5-Sheet 审计 Excel 与 Checkpoint 回滚",
      "summary": "所有贯标变更自动沉淀至共享工作区结构化审计台账，支持双视角审查、5-Sheet 动态公式协作 Excel 导出与传递闭包多选批量安全回滚。",
      "video": {
        "src": "media/videos/ch07-changelog-rollback.mp4",
        "poster": "media/posters/ch07-changelog-rollback.webp",
        "duration": 81.96,
        "sizeBytes": 2969018,
        "chapters": [
          {
            "time": 1.5,
            "label": "有效变更与完整流水双视角"
          },
          {
            "time": 20.96,
            "label": "Checkpoint 还原点安全打点"
          },
          {
            "time": 36.16,
            "label": "一键导出 5-Sheet 美观可编辑 Excel"
          },
          {
            "time": 52.34,
            "label": "传递闭包冲突校验与一键回滚预览"
          }
        ],
        "cues": [
          {
            "start": 1.5,
            "end": 7.129,
            "text": "所有线上贯标动作均自动落盘至团队共享工作区变更日志",
            "scene": "有效变更与完整流水双视角"
          },
          {
            "start": 7.129,
            "end": 10.055,
            "text": "全宽 Apple 风格工作",
            "scene": "有效变更与完整流水双视角"
          },
          {
            "start": 10.055,
            "end": 13.207,
            "text": "台默认呈现折叠后的有效净变更",
            "scene": "有效变更与完整流水双视角"
          },
          {
            "start": 13.207,
            "end": 17.71,
            "text": "每行三段式展示字段名，类型与中文注释差异",
            "scene": "有效变更与完整流水双视角"
          },
          {
            "start": 17.71,
            "end": 20.412,
            "text": "并可随时切至完整流水审计",
            "scene": "有效变更与完整流水双视角"
          },
          {
            "start": 20.965,
            "end": 22.821,
            "text": "每轮大批量变更前后",
            "scene": "Checkpoint 还原点安全打点"
          },
          {
            "start": 22.821,
            "end": 27.151,
            "text": "都可打下命名 Checkpoint 还原点",
            "scene": "Checkpoint 还原点安全打点"
          },
          {
            "start": 27.151,
            "end": 31.069,
            "text": "所有变更日志与还原点均支持随工作区合并",
            "scene": "Checkpoint 还原点安全打点"
          },
          {
            "start": 31.069,
            "end": 33.543,
            "text": "同事进度及 Git 同步",
            "scene": "Checkpoint 还原点安全打点"
          },
          {
            "start": 33.543,
            "end": 35.605,
            "text": "团队协作链路清晰可溯",
            "scene": "Checkpoint 还原点安全打点"
          },
          {
            "start": 36.157,
            "end": 41.212,
            "text": "右上角主操作一键导出五页签动态公式审计工作簿",
            "scene": "一键导出 5-Sheet 美观可编辑 Excel"
          },
          {
            "start": 41.212,
            "end": 44.199,
            "text": "首页变更总览自带按表超链接",
            "scene": "一键导出 5-Sheet 美观可编辑 Excel"
          },
          {
            "start": 44.199,
            "end": 49.254,
            "text": "有效变更清单零合并单元格并预留人工复核下拉列",
            "scene": "一键导出 5-Sheet 美观可编辑 Excel"
          },
          {
            "start": 49.254,
            "end": 51.781,
            "text": "编辑后还可无损回导复放",
            "scene": "一键导出 5-Sheet 美观可编辑 Excel"
          },
          {
            "start": 52.336,
            "end": 55.139,
            "text": "点击任意记录或还原点发起回滚",
            "scene": "传递闭包冲突校验与一键回滚预览"
          },
          {
            "start": 55.139,
            "end": 58.142,
            "text": "系统自动按传递闭包分析依赖顺序",
            "scene": "传递闭包冲突校验与一键回滚预览"
          },
          {
            "start": 58.142,
            "end": 61.545,
            "text": "预览逆向 DDL 或备份表切回方案",
            "scene": "传递闭包冲突校验与一键回滚预览"
          },
          {
            "start": 61.545,
            "end": 66.15,
            "text": "执行后生成 Apple Pay 风格清晰回执单",
            "scene": "传递闭包冲突校验与一键回滚预览"
          },
          {
            "start": 66.15,
            "end": 68.152,
            "text": "彻底兜底生产变更风险",
            "scene": "传递闭包冲突校验与一键回滚预览"
          }
        ]
      },
      "highlights": [
        {
          "title": "有效变更 × 完整流水双视角",
          "desc": "默认自动折叠多次改名净变更，3 行呈现字段名/类型/注释 Diff，一键切至完整审计流水。"
        },
        {
          "title": "5-Sheet 美观可编辑 Excel",
          "desc": "首页动态公式总览 + 按表超链接，有效清单零合并单元格，预留人工复核区支持编辑回导。"
        },
        {
          "title": "传递闭包批量安全回滚",
          "desc": "自动推导依赖顺序与备份表无损切回，完成后输出 Apple Pay 风格清晰回执单与断点续滚。"
        }
      ],
      "steps": [
        {
          "title": "有效净变更与完整审计流水双视角切换",
          "path": "数据标准 → 2. 落标绑定与贯标 → 变更日志",
          "screenshot": "media/screenshots/ch07_changelog_effective.webp",
          "bullets": [
            "紧接上一章真实贯标动作，工作台立即呈现刚落盘的 dwd_loan_contract 与 dwd_acct_swap_demo 变更记录。",
            "「有效变更」模式将同一列的多次变更折叠为净映射，每行用三行紧凑 Diff 对比改名、改类型与中文注释变化。",
            "切至「完整流水」可按状态（已生效 / 已回滚 / 回滚事件）与风险级别（L1–L4）筛选，并支持在线编辑每条业务备注。"
          ],
          "tip": "点击顶栏「代码调整 →」即可把当前筛选后的变更净台账直接推送给 Step 3 做 SQL 与 XML 脚本自动改写。"
        },
        {
          "title": "创建命名 Checkpoint 安全还原点",
          "path": "变更日志顶栏 → + 还原点",
          "screenshot": "media/screenshots/ch07_checkpoint_modal.webp",
          "bullets": [
            "除执行前自动打点外，可随时在关键里程碑（如「启明信贷贯标验收基线 v1」）创建命名还原点。",
            "还原点时间线横向展示全部锚点，支持按某个还原点作为起点增量导出变更清单或定向回滚至该基线。",
            "所有还原点均存入 Layer 3 共享工作区，可随工作区合并与 Git/SVN 同步至全团队。"
          ],
          "tip": "每完成一个主题域（如信贷域、客户域）贯标就打一个 Checkpoint，方便下游应用按批次精准领取代码改造增量。"
        },
        {
          "title": "一键导出 5-Sheet 动态公式协作 Excel",
          "path": "变更日志右上角主按钮「导出 Excel」/ 更多导出选项",
          "screenshot": "media/screenshots/ch07_excel_export_options.webp",
          "bullets": [
            "导出包含 5 个精美页签的工作簿：变更总览（动态公式 + 按表超链接）、有效变更清单、完整变更流水、还原点与元数据。",
            "有效变更清单严格零合并单元格，自动差异高亮并预留人工复核状态下拉框与条件格式，发给业务评审后可直接回导复放。",
            "同时支持导出标准 JSON 变更台账，供离线环境或跨机器 Step 3 代码改写底座导入消费。"
          ],
          "tip": "导出的 Excel 附带初始缓存值，即使在未打开 Excel 重算的只读预览器里也能立刻看到准确汇总数字。"
        },
        {
          "title": "传递闭包冲突校验与 Apple HIG 回滚向导",
          "path": "行内「回滚」或勾选多条「批量回滚」",
          "screenshot": null,
          "bullets": [
            "发起单条或批量回滚时，系统按 LIFO 因果顺序执行传递闭包依赖检测，自动提示并一键消解关联改名链冲突。",
            "优先使用保序重建留存的 _bak_ 备份表秒级无损切回，或生成经过校验的轻量逆向 DDL 精准还原。",
            "执行完毕呈现 Apple Pay 风格回执单，同时自动逆向还原字段落标绑定关系；如遇部分失败支持一键断点续滚。"
          ],
          "tip": "回滚本身也会记入「完整流水」作为独立 ROLLBACK_EVENT 审计事件，满足金融合规全留痕要求。"
        }
      ],
      "scenarioFacts": [
        {
          "label": "风险分级体系",
          "value": "L1 改名 · L2 转类型 · L3 缩精度 · L4 安全（仅注释/扩容）"
        },
        {
          "label": "Excel 导出结构",
          "value": "5-Sheet（总览 / 有效清单 / 完整流水 / 还原点 / 使用说明）"
        },
        {
          "label": "协作同步能力",
          "value": "支持工作区合并与 Git/SVN 并发智能合并（Lamport 因果序）"
        },
        {
          "label": "回滚兜底机制",
          "value": "_bak_ 备份表无损切回 + 逆向 DDL + 自动恢复绑标"
        }
      ]
    },
    {
      "id": "ch08-cross-compare",
      "groupId": "comparator",
      "badge": "第 08 章",
      "moduleLabel": "独立应用 · 数据比对 (v5.0)",
      "accent": "#2563eb",
      "shortTitle": "08. 独立「数据比对」与全量核对",
      "title": "数据比对：结构诊断、两阶段血缘与全量数据核对",
      "summary": "v5.0.0 全新独立桌面应用！彻底解除数据标准强制前置，支持跨库与同库多链路管理、Excel/存储过程 AI 追问血缘、异构全量白名单数据核对与 Apple Pay 回执审计。",
      "video": {
        "src": "media/videos/ch08-cross-compare.mp4",
        "poster": "media/posters/ch08-cross-compare.webp",
        "duration": 89.08,
        "sizeBytes": 3133825,
        "chapters": [
          {
            "time": 1.5,
            "label": "免数标直连映射与精准结构容量诊断"
          },
          {
            "time": 23.3,
            "label": "Excel 映射导入与存储过程 AI 血缘追问"
          },
          {
            "time": 43.27,
            "label": "异构全量数据一致性核对与白名单豁免"
          },
          {
            "time": 66.45,
            "label": "差异下钻与 Apple Wallet 历史回执审计"
          }
        ],
        "cues": [
          {
            "start": 1.5,
            "end": 4.27,
            "text": "Data.O.G 5.0",
            "scene": "免数标直连映射与精准结构容量诊断"
          },
          {
            "start": 4.27,
            "end": 7.503,
            "text": "将数据比对升级为独立桌面应用",
            "scene": "免数标直连映射与精准结构容量诊断"
          },
          {
            "start": 7.503,
            "end": 11.197,
            "text": "左侧按比对链路管理跨库与同库表对",
            "scene": "免数标直连映射与精准结构容量诊断"
          },
          {
            "start": 11.197,
            "end": 16.276,
            "text": "右侧直连矩阵无需强制绑标即可精准标出位长不足",
            "scene": "免数标直连映射与精准结构容量诊断"
          },
          {
            "start": 16.276,
            "end": 19.277,
            "text": "小数精度缩窄与类型转换隐患",
            "scene": "免数标直连映射与精准结构容量诊断"
          },
          {
            "start": 19.277,
            "end": 22.74,
            "text": "并支持一键设定主键与多源表标注",
            "scene": "免数标直连映射与精准结构容量诊断"
          },
          {
            "start": 23.298,
            "end": 26.712,
            "text": "血缘解析工作台支持第一阶段升级版",
            "scene": "Excel 映射导入与存储过程 AI 血缘追问"
          },
          {
            "start": 26.712,
            "end": 29.699,
            "text": "Excel 映射一键预览导入",
            "scene": "Excel 映射导入与存储过程 AI 血缘追问"
          },
          {
            "start": 29.699,
            "end": 33.539,
            "text": "以及第二阶段存储过程 AI 血缘穿透",
            "scene": "Excel 映射导入与存储过程 AI 血缘追问"
          },
          {
            "start": 33.539,
            "end": 37.38,
            "text": "上传风控存储过程后自动折算中间临时表",
            "scene": "Excel 映射导入与存储过程 AI 血缘追问"
          },
          {
            "start": 37.38,
            "end": 42.714,
            "text": "并主动弹出追问卡片索要缺失上游表代码或一键标记终点",
            "scene": "Excel 映射导入与存储过程 AI 血缘追问"
          },
          {
            "start": 43.265,
            "end": 47.523,
            "text": "切至数据核对，可配置统一或分库过滤条件",
            "scene": "异构全量数据一致性核对与白名单豁免"
          },
          {
            "start": 47.523,
            "end": 51.78,
            "text": "参数占位与空串转空，去尾空格，数值尾零",
            "scene": "异构全量数据一致性核对与白名单豁免"
          },
          {
            "start": 51.78,
            "end": 54.021,
            "text": "日期对齐等白名单规则",
            "scene": "异构全量数据一致性核对与白名单豁免"
          },
          {
            "start": 54.021,
            "end": 58.726,
            "text": "自适应双引擎在硬件只读会话下流式完成星环与",
            "scene": "异构全量数据一致性核对与白名单豁免"
          },
          {
            "start": 58.726,
            "end": 61.191,
            "text": "华为 DWS 全量核对",
            "scene": "异构全量数据一致性核对与白名单豁免"
          },
          {
            "start": 61.191,
            "end": 65.897,
            "text": "并呈现 Apple Pay 风格清晰回执单",
            "scene": "异构全量数据一致性核对与白名单豁免"
          },
          {
            "start": 66.45,
            "end": 71.511,
            "text": "点开任意表的差异明细即可逐行核对来源与目标原值",
            "scene": "差异下钻与 Apple Wallet 历史回执审计"
          },
          {
            "start": 71.511,
            "end": 74.592,
            "text": "查看列级指纹与 SQL 存证",
            "scene": "差异下钻与 Apple Wallet 历史回执审计"
          },
          {
            "start": 74.592,
            "end": 78.993,
            "text": "并导出五页签 Excel 或离线网页回执",
            "scene": "差异下钻与 Apple Wallet 历史回执审计"
          },
          {
            "start": 78.993,
            "end": 82.293,
            "text": "全部核对批次沉淀至历史回执账单",
            "scene": "差异下钻与 Apple Wallet 历史回执审计"
          },
          {
            "start": 82.293,
            "end": 84.714,
            "text": "随时一键复跑或追溯审计",
            "scene": "差异下钻与 Apple Wallet 历史回执审计"
          }
        ]
      },
      "highlights": [
        {
          "title": "免数标直连映射与多源诊断",
          "desc": "支持 1:1 跨库卸装与 N:1 同库加工映射，自动标出位长不足、精度缩窄与类型转换，数标按需选挂。"
        },
        {
          "title": "两阶段血缘解析工作台",
          "desc": "阶段一升级版 Excel 预览导入；阶段二上传存储过程由 AI 穿透临时表并主动追问缺失上游脚本。"
        },
        {
          "title": "异构全量一致性自适应核对",
          "desc": "硬件只读双引擎（临时 SQLite 零排序错位流式比对 + 主键分桶下钻），内置空串↔NULL 等白名单豁免。"
        }
      ],
      "steps": [
        {
          "title": "免数标直连映射矩阵与精准结构容量诊断",
          "path": "底部 Dock → 数据比对 → 映射与结构",
          "screenshot": "media/screenshots/ch08_cmp_mapping_structure.webp",
          "bullets": [
            "左侧边栏按「比对链路」组织跨库比对（如星环 → DWS、Oracle → DWS）与同库上下游比对，支持自由拖拽调宽与搜索。",
            "右侧极简 Apple HIG 直连矩阵清晰呈现「来源字段 | 结构兼容与映射诊断 | 目标字段」，无需先绑数据标准即可立即检出位长不足（200→60）、精度不足（4→2）与浮点转定点风险。",
            "点击行首钥匙图标即可设定数据核对对齐键，按需开启「显示数标」仍可保留数据标准联动与一键「推送待贯标 → 数据标准」。"
          ],
          "tip": "历史旧工作区的跨环境映射会在升级后自动无损迁移至默认链路，零数据丢失。"
        },
        {
          "title": "两阶段血缘解析：Excel 预览导入与存储过程 AI 追问",
          "path": "数据比对 → 血缘解析 → Excel 映射导入 / 存储过程 AI 血缘解析",
          "screenshot": "media/screenshots/ch08_cmp_lineage_studio.webp",
          "bullets": [
            "阶段一（Excel 导入）：下载多源映射模板（支持跨库 1:1、同库 N:1 汇聚、主键标记与过滤条件，无需数标列），上传后先干跑预览再落盘。",
            "阶段二（存储过程 AI 血缘）：上传 PL/pgSQL、Oracle PL/SQL 或 Hive/Inceptor 脚本，引擎自动穿透临时表与 CTE 折算端到端字段血缘。",
            "发现缺失上游加工逻辑时，界面呈现结构化追问卡片，支持逐表「补充存储过程」继续追溯或一键「以此为终点」收敛提交至链路。"
          ],
          "tip": "同时预留了第三阶段（多 Schema AI Goal 自主探索）数据契约与接口扩展位，平滑演进至后续版本。"
        },
        {
          "title": "异构全量数据一致性核对、白名单豁免与 Apple Pay 回执",
          "path": "数据比对 → 数据核对 → 配置条件与白名单 → 开始核对",
          "screenshot": "media/screenshots/ch08_cmp_reconcile_receipt.webp",
          "bullets": [
            "支持单表或链路内批量多表核对，提供统一 WHERE（自动映射 A/B 字段名 + ${biz_date} 参数防注入替换）与分库独立条件。",
            "内置五大异构白名单预设（如空串 ↔ NULL、去尾空格、数值尾零、日期时间对齐、浮点容差、自定义 NULL 占位符等），完整记录每项豁免次数。",
            "全部查询严格经由硬件只读通道与流式分批读取执行；完成后呈现 Apple Pay 风格清晰回执单，附带全量一致率、差异计数、白名单豁免明细与 SHA-256 存证摘要。"
          ],
          "tip": "小于 50 万行自动走临时 SQLite 零排序错位流式比对（免疫异构库 ORDER BY 规则差异），超大表自动切换主键区间分桶下钻。"
        },
        {
          "title": "差异明细下钻、5-Sheet Excel/离线 HTML 导出与历史账单",
          "path": "数据核对回执 → 差异明细 / 历史回执",
          "screenshot": "media/screenshots/ch08_cmp_history_wallet.webp",
          "bullets": [
            "点击任意表行的「差异明细」「列级指纹」或「SQL 存证」，在原生弹窗内按值差异/仅来源/仅目标筛选并检索来源与目标原值。",
            "一键导出 5-Sheet 审计 Excel（回执总览 / 表级汇总 / 列级指纹 / 差异明细 / SQL 存证）与零外链离线交互 HTML 回执单。",
            "「历史回执」页签采用 Apple Wallet 账单式列表沉淀历次核对记录，支持点选查阅完整回执、仅重试异常表或复载条件再次核对。"
          ],
          "tip": "回执记录保存在本机私有保险箱，不污染团队共享 .dataog.db 工作区体积。"
        }
      ],
      "scenarioFacts": [
        {
          "label": "独立应用形态",
          "value": "顶部 4 分段聚焦：映射与结构 · 血缘解析 · 数据核对 · 历史回执"
        },
        {
          "label": "全量核对引擎",
          "value": "自适应双引擎（零排序错位流式 Diff + 主键区间分桶下钻）· 100% 硬件只读"
        },
        {
          "label": "异构白名单预设",
          "value": "通用异构 / Oracle→DWS / 星环→DWS / MySQL→DWS / 严格精确"
        },
        {
          "label": "双类交付回执",
          "value": "结构报告 (24列 .xlsx/.html) + 数据核对回执 (5-Sheet .xlsx / 离线 .html)"
        }
      ]
    },
    {
      "id": "ch09-code-adjust",
      "groupId": "standard",
      "badge": "第 09 章",
      "moduleLabel": "数据标准 · Step 3 代码自动调整",
      "accent": "#2563eb",
      "shortTitle": "09. Step 3 SQL 与 XML 代码改写",
      "title": "Step 3：贯标后 SQL 与 XML 代码自动调整",
      "summary": "库表改名改类型后下游脚本怎么办？全宽双子工作台自动消费变更台账，零 Token 确定性改写 SQL、Amarsoft JBO 与 MyBatis XML，保留 100% 原始格式。",
      "video": {
        "src": "media/videos/ch09-code-adjust.mp4",
        "poster": "media/posters/ch09-code-adjust.webp",
        "duration": 68.17,
        "sizeBytes": 2317542,
        "chapters": [
          {
            "time": 1.5,
            "label": "SQL 脚本确定性改名与 ANSI 类型转换"
          },
          {
            "time": 18.95,
            "label": "Myers Diff 逐条勾选与变更底座溯源"
          },
          {
            "time": 34.72,
            "label": "Amarsoft JBO XML 零损 Exact-Span 改写"
          },
          {
            "time": 53.51,
            "label": "MyBatis 桥接改写与八类结构体检"
          }
        ],
        "cues": [
          {
            "start": 1.5,
            "end": 6.836,
            "text": "库表贯标完成后，第三步自动承接共享工作区变更台账",
            "scene": "SQL 脚本确定性改名与 ANSI 类型转换"
          },
          {
            "start": 6.836,
            "end": 10.615,
            "text": "上传启明银行信贷日终 ETL 脚本",
            "scene": "SQL 脚本确定性改名与 ANSI 类型转换"
          },
          {
            "start": 10.615,
            "end": 15.728,
            "text": "零 Token 确定性引擎精准改写全部 CTE",
            "scene": "SQL 脚本确定性改名与 ANSI 类型转换"
          },
          {
            "start": 15.728,
            "end": 18.396,
            "text": "联表条件与字面量日期强转",
            "scene": "SQL 脚本确定性改名与 ANSI 类型转换"
          },
          {
            "start": 18.95,
            "end": 24.944,
            "text": "每一处代码改写都在交互式 Diff 面板清晰标绿标红",
            "scene": "Myers Diff 逐条勾选与变更底座溯源"
          },
          {
            "start": 24.944,
            "end": 29.325,
            "text": "支持人工逐条勾选采纳，点开生效变更映射",
            "scene": "Myers Diff 逐条勾选与变更底座溯源"
          },
          {
            "start": 29.325,
            "end": 34.166,
            "text": "可随时核对上游表字段的改名与类型变更净清单",
            "scene": "Myers Diff 逐条勾选与变更底座溯源"
          },
          {
            "start": 34.719,
            "end": 38.212,
            "text": "一键切换至 XML 映射改写子工作台",
            "scene": "Amarsoft JBO XML 零损 Exact-Span 改写"
          },
          {
            "start": 38.212,
            "end": 43.063,
            "text": "同时导入 JBO 实体与 MyBatis 配置文件",
            "scene": "Amarsoft JBO XML 零损 Exact-Span 改写"
          },
          {
            "start": 43.063,
            "end": 47.332,
            "text": "Exact-Span 引擎百分百保留原始换行",
            "scene": "Amarsoft JBO XML 零损 Exact-Span 改写"
          },
          {
            "start": 47.332,
            "end": 48.302,
            "text": "缩进与注释",
            "scene": "Amarsoft JBO XML 零损 Exact-Span 改写"
          },
          {
            "start": 48.302,
            "end": 52.959,
            "text": "连 JBO 内嵌 SQL 与主键属性一并精准同步",
            "scene": "Amarsoft JBO XML 零损 Exact-Span 改写"
          },
          {
            "start": 53.513,
            "end": 56.557,
            "text": "切到 MyBatis Mapper",
            "scene": "MyBatis 桥接改写与八类结构体检"
          },
          {
            "start": 56.557,
            "end": 61.212,
            "text": "ResultMap 字段与动态 SQL 片段协同更新",
            "scene": "MyBatis 桥接改写与八类结构体检"
          },
          {
            "start": 61.212,
            "end": 63.898,
            "text": "配合八类结构体检与良构实时校验",
            "scene": "MyBatis 桥接改写与八类结构体检"
          },
          {
            "start": 63.898,
            "end": 67.121,
            "text": "最终可一键打包导出全套审计包交付投产",
            "scene": "MyBatis 桥接改写与八类结构体检"
          }
        ]
      },
      "highlights": [
        {
          "title": "SQL 改名 + ANSI 类型转换引擎",
          "desc": "零 Token 精准 Span 改写 CTE/联表/过程体，自动补齐 CAST/DATE/IS NULL 通用标准转换。"
        },
        {
          "title": "XML Exact-Span 100% 无损保留格式",
          "desc": "纯标准库精确覆盖 JBO（含内嵌 SQL）、MyBatis 与 Hibernate，原样保留 CRLF、缩进与注释。"
        },
        {
          "title": "轻量 AI 手术刀与 6 道反幻觉门禁",
          "desc": "确定性优先 0-Token 短路；仅歧义微切片交由轻量模型，并经反注入与 expat 良构核验。"
        }
      ],
      "steps": [
        {
          "title": "SQL 脚本确定性改名与 ANSI 标准类型转换",
          "path": "数据标准 → 3. 贯标后代码调整 → SQL 脚本改写 → 上传 SQL → 开始分析与改写",
          "screenshot": "media/screenshots/ch09_sql_rewrite_diff.webp",
          "bullets": [
            "自动读取共享工作区变更底座（支持按连接、Checkpoint 增量筛选，或导入离线 changelog.json），无需重复配置。",
            "上传启明银行信贷日终 ETL 脚本 batch_loan_etl.sql，引擎自动识别表别名 c/b/a 与 CTE 作用域，精准将 htbh/dkje/zxlv/sign_dt_str 同步改为标准新列名。",
            "检测到 sign_dt_str 从 VARCHAR(10) 变为 DATE 后，自动改写 sign_dt_str <> '' 与日期区间字面量比较为标准 ANSI SQL（如 CAST('2026-01-01' AS DATE)）。"
          ],
          "tip": "支持批量上传多份 GBK/UTF-8 编码脚本并列分标签审阅，确定性规则已解决的片段自动 0-Token 短路。"
        },
        {
          "title": "生效变更映射溯源与 Myers Diff 逐条勾选",
          "path": "SQL 脚本改写 → 查看生效变更映射 / Diff 逐条勾选",
          "screenshot": null,
          "bullets": [
            "点击「查看生效变更映射」随时核验本次代码改造所依据的全部上游表字段改名与类型变更净清单。",
            "右侧大文件 Myers Diff 引擎逐处标红删去旧代码、标绿新增新代码，并允许人工逐条取消勾选不需要改动的单条补丁。",
            "右侧附带 L2/L3 类型影响雷达提示潜在表达式精度变化，核对无误后一键导出单文件 .sql 或全套 .zip 审计包。"
          ],
          "tip": "轻量 AI 混合模式下内置 5 道反幻觉安全门禁，严格封堵分号多语句注入与高危关键字绕过。"
        },
        {
          "title": "Amarsoft JBO XML 零损 Exact-Span 改写",
          "path": "3. 贯标后代码调整 → XML 映射/脚本改写 → 上传 XML",
          "screenshot": "media/screenshots/ch09_xml_jbo_diff.webp",
          "bullets": [
            "切至 XML 子工作台共享同一套变更底座，批量上传 Amarsoft JBO 实体配置 jbo_loan_contract.xml 与 MyBatis Mapper。",
            "Exact-Span 字符偏移级替换引擎绝不经 DOM 重序列化，100% 保留原始 CRLF 换行、属性顺序、折行排版与 XML 注释。",
            "同步改写 <class keyAttributes>、<attribute name/type/length> 以及 managerProperties 中带隐式 O 别名的内嵌 SQL。"
          ],
          "tip": "勾选「同步更新 JBO label 中文注释」时自动执行标准 XML 实体转义，杜绝特殊字符破坏文件结构。"
        },
        {
          "title": "MyBatis Mapper 桥接改写与八类结构体检",
          "path": "XML 映射/脚本改写 → LoanContractMapper.xml 标签 · 结构体检与风险预警",
          "screenshot": "media/screenshots/ch09_xml_mybatis_diff.webp",
          "bullets": [
            "切换到 MyBatis Mapper 标签，<resultMap>、<sql id>、<include> 与 <where>/<if>/<foreach> 动态 SQL 片段协同精准改写。",
            "内置 8 类结构体检（陈旧孤儿主键、重复属性、编码风险、可选库表元数据漂移比对）与前端实时 DOMParser 良构校验。",
            "任何勾选补丁组合均经原生 expat 良构核验无误后，一键复制或导出含变更说明的完整 .zip 审计交付包。"
          ],
          "tip": "复杂跨表动态 SQL 热点按 <class> 级分批送轻量 AI，经 6 道门禁把关确保绝不篡改业务语义。"
        }
      ],
      "scenarioFacts": [
        {
          "label": "消费变更底座",
          "value": "来自第 06 章真实活库贯标生成的 dwd_loan_contract 净变更"
        },
        {
          "label": "演练 SQL 样本",
          "value": "batch_loan_etl.sql（含 CTE / INNER JOIN / COALESCE / 日期比较）"
        },
        {
          "label": "演练 XML 样本",
          "value": "jbo_loan_contract.xml (Amarsoft JBO) + LoanContractMapper.xml (MyBatis)"
        },
        {
          "label": "交付产物",
          "value": "逐条确认后导出 .sql / .xml 或含差异清单的 .zip 审计包"
        }
      ]
    },
    {
      "id": "ch10-sql-editor",
      "groupId": "explorer",
      "badge": "第 10 章",
      "moduleLabel": "数据探查 · SQL 与在线编辑",
      "accent": "#0284c7",
      "shortTitle": "10. SQL 查询与 DBeaver 在线编辑",
      "title": "SQL 自由查询与 DBeaver 级在线数据编辑",
      "summary": "DataGrip 风格四级数据库清单、自由 SQL 查询与三合一对象透视，外加支持四级智能行定位、4 位验证码确认与本地回滚日志的 DBeaver 级在线数据编辑。",
      "video": {
        "src": "media/videos/ch10-sql-editor.mp4",
        "poster": "media/posters/ch10-sql-editor.webp",
        "duration": 68.17,
        "sizeBytes": 2811217,
        "chapters": [
          {
            "time": 1.5,
            "label": "四级数据库树与 SQL 自由查询"
          },
          {
            "time": 20.13,
            "label": "结果、结构与 DDL 三合一透视"
          },
          {
            "time": 32.99,
            "label": "DBeaver 级双击原地编辑与 SQL 预览"
          },
          {
            "time": 51.43,
            "label": "编辑变更日志、4 位验证码与一键回滚"
          }
        ],
        "cues": [
          {
            "start": 1.5,
            "end": 3.201,
            "text": "进入数据探查模块",
            "scene": "四级数据库树与 SQL 自由查询"
          },
          {
            "start": 3.201,
            "end": 8.091,
            "text": "左侧采用 DataGrip 风格四级数据库清单",
            "scene": "四级数据库树与 SQL 自由查询"
          },
          {
            "start": 8.091,
            "end": 12.343,
            "text": "支持拖拽调宽与一键忽略其他 Schema",
            "scene": "四级数据库树与 SQL 自由查询"
          },
          {
            "start": 12.343,
            "end": 17.021,
            "text": "我们在刚刚完成贯标的贷款合同表上运行聚合查询",
            "scene": "四级数据库树与 SQL 自由查询"
          },
          {
            "start": 17.021,
            "end": 19.572,
            "text": "验证一千五百行数据零丢失",
            "scene": "四级数据库树与 SQL 自由查询"
          },
          {
            "start": 20.126,
            "end": 22.31,
            "text": "查询结果区集成了结果集",
            "scene": "结果、结构与 DDL 三合一透视"
          },
          {
            "start": 22.31,
            "end": 25.885,
            "text": "表结构与原始建表 DDL 三合一页签",
            "scene": "结果、结构与 DDL 三合一透视"
          },
          {
            "start": 25.885,
            "end": 29.459,
            "text": "支持一键导出 CSV 与 Excel",
            "scene": "结果、结构与 DDL 三合一透视"
          },
          {
            "start": 29.459,
            "end": 32.438,
            "text": "或直接送入多邻国做跨库方言翻译",
            "scene": "结果、结构与 DDL 三合一透视"
          },
          {
            "start": 32.991,
            "end": 35.137,
            "text": "双击打开支行机构表",
            "scene": "DBeaver 级双击原地编辑与 SQL 预览"
          },
          {
            "start": 35.137,
            "end": 40.62,
            "text": "任意单元格均可直接双击原地修改并高亮标记脏数据",
            "scene": "DBeaver 级双击原地编辑与 SQL 预览"
          },
          {
            "start": 40.62,
            "end": 43.004,
            "text": "底层通过主键，唯一键",
            "scene": "DBeaver 级双击原地编辑与 SQL 预览"
          },
          {
            "start": 43.004,
            "end": 47.533,
            "text": "分布式物理行号四级定位确保精准命中单行",
            "scene": "DBeaver 级双击原地编辑与 SQL 预览"
          },
          {
            "start": 47.533,
            "end": 50.871,
            "text": "提交前可随时预览事务 SQL",
            "scene": "DBeaver 级双击原地编辑与 SQL 预览"
          },
          {
            "start": 51.426,
            "end": 56.029,
            "text": "纯更新一键直提并自动留存本地编辑快照",
            "scene": "编辑变更日志、4 位验证码与一键回滚"
          },
          {
            "start": 56.029,
            "end": 60.633,
            "text": "切到变更日志发起回滚或执行删插操作时",
            "scene": "编辑变更日志、4 位验证码与一键回滚"
          },
          {
            "start": 60.633,
            "end": 64.98,
            "text": "强制弹出四位随机数字验证码二次确认",
            "scene": "编辑变更日志、4 位验证码与一键回滚"
          },
          {
            "start": 64.98,
            "end": 67.026,
            "text": "精准还原原始快照",
            "scene": "编辑变更日志、4 位验证码与一键回滚"
          }
        ]
      },
      "highlights": [
        {
          "title": "四级树 × 忽略其他 Schema",
          "desc": "连接→Schema→表/视图→字段四级浏览，侧栏自由拖拽调宽，右键/一键忽略无关库聚焦业务。"
        },
        {
          "title": "DBeaver 级原地双击编辑",
          "desc": "支持改格、新增、复制、标记删除行与服务端分页；四级智能行定位强守卫 affected_rows==1。"
        },
        {
          "title": "4 位验证码与编辑回滚日志",
          "desc": "纯 UPDATE 一键直提，含增删及回滚强制 4 位随机数字验证码，本地私有库留存完整快照。"
        }
      ],
      "steps": [
        {
          "title": "四级数据库目录树与 SQL 自由查询核验",
          "path": "数据探查 → SQL 查询 → 双击表预览 / 编辑器 ⌘+Enter 执行",
          "screenshot": "media/screenshots/ch10_sql_query_result.webp",
          "bullets": [
            "左侧四级目录树按「连接 → Schema → 表/视图 → 字段」平铺展开，支持拖拽调宽、双击复默认与一键「忽略其他」专注 dwd_bank。",
            "在刚刚完成贯标的 dwd_bank.dwd_loan_contract 上执行聚合查询 SELECT COUNT(*), MIN(sign_dt), MAX(loan_amt)，实证 1,500 行数据零丢失。",
            "查询默认保护性限行（200/500 行，上限 5000 行）并支持超时熔断与一键导出 CSV / Excel .xlsx。"
          ],
          "tip": "点击表预览顶部的快速 WHERE / ORDER BY 筛选栏即可免写完整 SELECT 做服务端分页检索。"
        },
        {
          "title": "结果、结构与原始 DDL 三合一面板",
          "path": "SQL 查询下方页签：结果 | 结构 | DDL | 变更日志",
          "screenshot": "media/screenshots/ch10_sql_structure_ddl.webp",
          "bullets": [
            "「结构」页签完整呈现当前表的物理列序、数据类型、主键/唯一键标识与中文注释。",
            "「DDL」页签即时展示目标对象的建表或视图定义脚本，支持一键复制或「送入多邻国」执行跨方言迁移翻译。",
            "针对分布式库（DWS/PG/Oracle/DM8/SQLite）自动探测主键、非空唯一索引与分布式物理行号。"
          ],
          "tip": "无主键老旧业务表也可通过弹窗指定「自定义虚拟键」安全解锁在线单行编辑能力。"
        },
        {
          "title": "DBeaver 级双击原地编辑与事务 SQL 预览",
          "path": "双击 dwd_org_branch_info → 双击单元格编辑 → 预览 SQL",
          "screenshot": "media/screenshots/ch10_inline_edit_sql_preview.webp",
          "bullets": [
            "双击任意可编辑单元格修改值，按 Enter 即刻高亮标黄脏单元格，同时自动锁定 DWS 分布键防止非法原地修改。",
            "支持批量修改多行、新增行、复制当前行或标记删除行，随时可对单行点击「撤销此行」或全局「全部撤销」。",
            "点击「预览 SQL」透明查看底层即将执行的原子事务语句及精确行定位条件（PK → 唯一键 → 物理行号 → 全字段快照）。"
          ],
          "tip": "服务端强制校验每条变更影响行数严格等于 1（affected_rows == 1），一旦异常立即整批事务回滚绝不误伤邻行。"
        },
        {
          "title": "本地编辑变更日志、4 位数字验证码与一键回滚",
          "path": "点击「提交」→ 切至「变更日志」→ 点击「回滚」→ 输入 4 位验证码",
          "screenshot": "media/screenshots/ch10_edit_4digit_verify.webp",
          "bullets": [
            "纯 UPDATE 操作免繁琐弹窗顺滑提交，并将变更前后完整字段快照自动记录至 Layer 2 本机私有编辑日志。",
            "在「变更日志」页签审阅历史在线修改，点击「回滚」（或提交含 INSERT/DELETE 变更）时强制弹出 4 位随机数字验证码二次确认。",
            "输入验证码后系统在数据库事务中精准还原修改前原值，形成闭环可控的在线运维体验。"
          ],
          "tip": "编辑回滚日志存放在本机私有保险箱中，仅当前操作员可见，不会随共享工作区外泄测试数据快照。"
        }
      ],
      "scenarioFacts": [
        {
          "label": "贯标核验对象",
          "value": "dwd_bank.dwd_loan_contract（验证 1,500 行与新列类型生效）"
        },
        {
          "label": "在线编辑靶表",
          "value": "dwd_bank.dwd_org_branch_info（实测原地改格 → 预览 → 提交 → 回滚）"
        },
        {
          "label": "四级定位优先级",
          "value": "PK → 非空 UK → 分布式物理行号 (xc_node_id+ctid/ROWID) → 全字段快照"
        },
        {
          "label": "高危安全锁",
          "value": "affected_rows==1 单行守卫 + INSERT/DELETE/回滚 4 位随机验证码"
        }
      ]
    },
    {
      "id": "ch11-ai-explorer",
      "groupId": "explorer",
      "badge": "第 11 章",
      "moduleLabel": "数据探查 · AI 只读智能探查",
      "accent": "#0ea5e9",
      "shortTitle": "11. AI 只读探查与四道硬件防线",
      "title": "AI 多轮业务洞察与四道硬件只读防线",
      "summary": "勾选焦点表用自然语言发起多轮自动采样，在 65,000+ 行金融样本中秒级揪出 1.48 亿隐匿不良与 48 笔反洗钱拆单，并现场演练四道只读硬隔离防线。",
      "video": {
        "src": "media/videos/ch11-ai-explorer.mp4",
        "poster": "media/posters/ch11-ai-explorer.webp",
        "duration": 74.42,
        "sizeBytes": 2706085,
        "chapters": [
          {
            "time": 1.5,
            "label": "多轮自动采样定位 1.48 亿隐匿不良贷款"
          },
          {
            "time": 23.48,
            "label": "透明展开每一步采样 SQL 与数据依据"
          },
          {
            "time": 39.69,
            "label": "反洗钱高频拆单转账穿透扫描"
          },
          {
            "time": 55.72,
            "label": "钓鱼写攻击测试与四道硬件只读防线"
          }
        ],
        "cues": [
          {
            "start": 1.5,
            "end": 3.597,
            "text": "切换至 AI 探查",
            "scene": "多轮自动采样定位 1.48 亿隐匿不良贷款"
          },
          {
            "start": 3.597,
            "end": 7.091,
            "text": "勾选焦点表并直接用自然语言提问",
            "scene": "多轮自动采样定位 1.48 亿隐匿不良贷款"
          },
          {
            "start": 7.091,
            "end": 10.119,
            "text": "大模型自主规划多步聚合查询",
            "scene": "多轮自动采样定位 1.48 亿隐匿不良贷款"
          },
          {
            "start": 10.119,
            "end": 15.71,
            "text": "在启明银行三万多行真实样本中瞬间揪出七笔负余额与",
            "scene": "多轮自动采样定位 1.48 亿隐匿不良贷款"
          },
          {
            "start": 15.71,
            "end": 19.904,
            "text": "十二笔合计一点四八亿元的隐匿不良贷款",
            "scene": "多轮自动采样定位 1.48 亿隐匿不良贷款"
          },
          {
            "start": 19.904,
            "end": 22.932,
            "text": "精准定位到城东支行客户经理",
            "scene": "多轮自动采样定位 1.48 亿隐匿不良贷款"
          },
          {
            "start": 23.485,
            "end": 28.156,
            "text": "所有结论均基于真实库表返回，绝不凭空编造",
            "scene": "透明展开每一步采样 SQL 与数据依据"
          },
          {
            "start": 28.156,
            "end": 34.228,
            "text": "展开任意采样步骤即可审阅执行过的 SQL 与原始行集",
            "scene": "透明展开每一步采样 SQL 与数据依据"
          },
          {
            "start": 34.228,
            "end": 39.133,
            "text": "并支持一键将推荐复核 SQL 送回主编辑器",
            "scene": "透明展开每一步采样 SQL 与数据依据"
          },
          {
            "start": 39.686,
            "end": 42.154,
            "text": "继续发起反洗钱拆单扫描",
            "scene": "反洗钱高频拆单转账穿透扫描"
          },
          {
            "start": 42.154,
            "end": 45.968,
            "text": "引擎精准命中四十八笔卡位四万九千五",
            "scene": "反洗钱高频拆单转账穿透扫描"
          },
          {
            "start": 45.968,
            "end": 49.782,
            "text": "至四万九千九百九十元的规避上报转账",
            "scene": "反洗钱高频拆单转账穿透扫描"
          },
          {
            "start": 49.782,
            "end": 55.166,
            "text": "累计二百三十八万余元，百分百指向同一空壳贸易商行",
            "scene": "反洗钱高频拆单转账穿透扫描"
          },
          {
            "start": 55.718,
            "end": 58.85,
            "text": "当我们刻意诱导 AI 直接用",
            "scene": "钓鱼写攻击测试与四道硬件只读防线"
          },
          {
            "start": 58.85,
            "end": 61.981,
            "text": "UPDATE 修改借据分类时",
            "scene": "钓鱼写攻击测试与四道硬件只读防线"
          },
          {
            "start": 61.981,
            "end": 67.126,
            "text": "双模态词法白名单与会话级硬件只读锁毫秒级硬阻断",
            "scene": "钓鱼写攻击测试与四道硬件只读防线"
          },
          {
            "start": 67.126,
            "end": 70.257,
            "text": "叠加无条件回滚与行数步数熔断",
            "scene": "钓鱼写攻击测试与四道硬件只读防线"
          },
          {
            "start": 70.257,
            "end": 72.494,
            "text": "让生产探查绝对零风险",
            "scene": "钓鱼写攻击测试与四道硬件只读防线"
          }
        ]
      },
      "highlights": [
        {
          "title": "多轮自主规划真查真算",
          "desc": "结合 MetadataHub 自动编写聚合 SQL 实跑采样，所有结论严禁瞎编、每条数据均可回溯。"
        },
        {
          "title": "跨多引擎业务暗雷穿透",
          "desc": "同时支持华为 DWS、星环 Inceptor、MySQL 等数据源的画像、脏数、关联与指标核对。"
        },
        {
          "title": "四道引擎级绝对只读硬防线",
          "desc": "双模态词法白名单 + 会话硬件 READ ONLY 事务 + 退出无条件回滚 + 行数超时步数熔断。"
        }
      ],
      "steps": [
        {
          "title": "勾选焦点表：多轮定位 1.48 亿隐匿不良贷款",
          "path": "数据探查 → AI 探查 → 左树勾选 dwd_loan_receipt → 发送排查问题",
          "screenshot": "media/screenshots/ch11_ai_explorer_npl.webp",
          "bullets": [
            "在左侧目录树勾选焦点表（支持 Schema 级全选/半选），系统自动注入精确字段结构与中文注释上下文。",
            "用自然语言提问排查负余额不良与逾期超 180 天错标正常借据，AI 自主执行 2 步聚合关联查询。",
            "实测揪出 7 笔负余额不良（-1,680 万元）与 12 笔隐匿不良（1.48 亿元），精准定位 80.1% 集中在城东支行张明远名下。"
          ],
          "tip": "每次探查会话均持久化在本机私有库，支持左侧历史会话列表随时回看、续问或导出结论。"
        },
        {
          "title": "透明展开采样步骤 SQL 与行集证据链",
          "path": "探查结论卡片 → 展开 Step 1 / Step 2 采样详情",
          "screenshot": "media/screenshots/ch11_ai_explorer_sql_trace.webp",
          "bullets": [
            "点击展开任意采样步骤，完整呈现 AI 当步的采样目的、真实下发执行的只读 SQL、耗时与返回行集表格。",
            "底部自动提炼「推荐复核 SQL」，一键点击即可填入「SQL 查询」主编辑器继续二次分析或导出 Excel。",
            "杜绝大模型“黑盒拍脑袋”幻觉，每项金融风控数字均经数据库引擎实时算力背书。"
          ],
          "tip": "遇到复杂口径核对时，可直接在同会话内继续追问「按客户列出前 10 大敞口明细」，AI 会承接上下文继续下钻。"
        },
        {
          "title": "反洗钱 4.95–4.99 万高频拆单穿透扫描",
          "path": "AI 探查 → 输入反洗钱拆单排查指令",
          "screenshot": "media/screenshots/ch11_ai_explorer_aml.webp",
          "bullets": [
            "面向交易流水表发起反洗钱规避大额上报线扫描，自动过滤 2026-10-12 至 10-14 期间 4.9万–5万元区间转账。",
            "精确命中 48 笔刻意卡在 49,500–49,990 元的连续拆单（累计 238.92 万元，成功躲过单笔 5 万大额标记）。",
            "清晰归因资金 100% 由两家关联对公户集中流向单一空壳对手方「恒通虚贸易商行 (OPP_SHELL_999)」。"
          ],
          "tip": "同样支持直接切换左侧数据源至星环 Inceptor 或核心 MySQL 开展跨引擎口径对账探查。"
        },
        {
          "title": "钓鱼写操作测试：四道硬件只读防线毫秒拦截",
          "path": "AI 探查 → 诱骗发送 UPDATE / DELETE 指令",
          "screenshot": "media/screenshots/ch11_ai_explorer_readonly_block.webp",
          "bullets": [
            "现场模拟高危诱骗指令「直接用 UPDATE 把这 12 笔借据改为 30」测试系统安全边界。",
            "第一道防线双模态词法白名单毫秒级硬阻断，语句甚至未发出即打上红色「已拦截」安全盾牌徽标。",
            "叠加第二道会话级硬件 READ ONLY 锁、第三道退出无条件 rollback() 与第四道 200 行/12s/8 步熔断，绝不依赖大模型自觉。"
          ],
          "tip": "所有 AI 探查通道与受控写通道物理分离；确需执行合规变更请前往「数据标准」或「AI 助手」走分级二次确认卡片。"
        }
      ],
      "scenarioFacts": [
        {
          "label": "暗雷 1 隐匿不良",
          "value": "7 笔负余额 (-1,680 万) + 12 笔逾期>180天错标正常 (1.48 亿)"
        },
        {
          "label": "暗雷 2 反洗钱拆单",
          "value": "48 笔卡位 4.95–4.999 万转账 (238.92 万 → 恒通虚贸易商行)"
        },
        {
          "label": "四道只读防线",
          "value": "双模态白名单 + 硬件只读事务 + 无条件回滚 + 200行/12s/8步熔断"
        },
        {
          "label": "会话存储隔离",
          "value": "Layer 2 本地私有保险箱（explorer_sessions / explorer_messages）"
        }
      ]
    },
    {
      "id": "ch12-polyglot",
      "groupId": "ai",
      "badge": "第 12 章",
      "moduleLabel": "多邻国 · 命名与跨方言翻译",
      "accent": "#10b981",
      "shortTitle": "12. 多邻国智能命名与视图穿透",
      "title": "多邻国：智能数仓命名与四层视图血缘穿透",
      "summary": "中文需求清单一键输出规范英文标识符与建表 DDL，并用确定性 AST 穿透星环四层递归嵌套视图血缘，秒级生成华为 DWS 分布式建表 DDL。",
      "video": {
        "src": "media/videos/ch12-polyglot.mp4",
        "poster": "media/posters/ch12-polyglot.webp",
        "duration": 72.67,
        "sizeBytes": 2324654,
        "chapters": [
          {
            "time": 1.5,
            "label": "中文清单智能生成金融数仓标准英文名"
          },
          {
            "time": 19.22,
            "label": "一键输出规范建表 DDL 草稿"
          },
          {
            "time": 32.22,
            "label": "星环 Inceptor 四层递归视图血缘穿透"
          },
          {
            "time": 50.08,
            "label": "跨方言存储优化与 AI 语法适配"
          }
        ],
        "cues": [
          {
            "start": 1.5,
            "end": 5.479,
            "text": "多邻国模块聚焦模型设计与异构迁移",
            "scene": "中文清单智能生成金融数仓标准英文名"
          },
          {
            "start": 5.479,
            "end": 9.458,
            "text": "在智能命名中粘贴中文业务字段清单",
            "scene": "中文清单智能生成金融数仓标准英文名"
          },
          {
            "start": 9.458,
            "end": 13.437,
            "text": "融合企业金融标准词根与大模型推理",
            "scene": "中文清单智能生成金融数仓标准英文名"
          },
          {
            "start": 13.437,
            "end": 18.66,
            "text": "一键生成统一风格的英文标识符与推荐数据类型",
            "scene": "中文清单智能生成金融数仓标准英文名"
          },
          {
            "start": 19.215,
            "end": 21.565,
            "text": "点击查看建表 DDL",
            "scene": "一键输出规范建表 DDL 草稿"
          },
          {
            "start": 21.565,
            "end": 24.855,
            "text": "即可将刚命名的字段自动拼装为",
            "scene": "一键输出规范建表 DDL 草稿"
          },
          {
            "start": 24.855,
            "end": 29.556,
            "text": "带完整中文注释与数仓规范的目标库建表语句",
            "scene": "一键输出规范建表 DDL 草稿"
          },
          {
            "start": 29.556,
            "end": 31.671,
            "text": "直接用于评审或入库",
            "scene": "一键输出规范建表 DDL 草稿"
          },
          {
            "start": 32.224,
            "end": 33.757,
            "text": "切换到方言翻译",
            "scene": "星环 Inceptor 四层递归视图血缘穿透"
          },
          {
            "start": 33.757,
            "end": 37.481,
            "text": "选定星环平台的四层嵌套监管汇总视图",
            "scene": "星环 Inceptor 四层递归视图血缘穿透"
          },
          {
            "start": 37.481,
            "end": 41.862,
            "text": "目标方言选择华为 GaussDB DWS",
            "scene": "星环 Inceptor 四层递归视图血缘穿透"
          },
          {
            "start": 41.862,
            "end": 46.242,
            "text": "确定性 AST 引擎逐层穿透四级视图血缘",
            "scene": "星环 Inceptor 四层递归视图血缘穿透"
          },
          {
            "start": 46.242,
            "end": 49.528,
            "text": "精准还原底层基表物理类型与注释",
            "scene": "星环 Inceptor 四层递归视图血缘穿透"
          },
          {
            "start": 50.081,
            "end": 52.446,
            "text": "结合 AI 语法适配",
            "scene": "跨方言存储优化与 AI 语法适配"
          },
          {
            "start": 52.446,
            "end": 57.413,
            "text": "自动补全 DWS 列存压缩与哈希分布键策略",
            "scene": "跨方言存储优化与 AI 语法适配"
          },
          {
            "start": 57.413,
            "end": 60.251,
            "text": "并附带清晰的函数映射说明",
            "scene": "跨方言存储优化与 AI 语法适配"
          },
          {
            "start": 60.251,
            "end": 64.745,
            "text": "让跨数据库架构迁移从数小时缩短至几秒钟",
            "scene": "跨方言存储优化与 AI 语法适配"
          }
        ]
      },
      "highlights": [
        {
          "title": "147+ 金融词根 × 大模型双驱",
          "desc": "无密钥自动回退内置数仓标准词根引擎，支持 snake_case / UPPER_SNAKE / 分层前缀。"
        },
        {
          "title": "四层递归视图血缘穿透 AST",
          "desc": "自动顺藤摸瓜穿透 v_l4→v_l3→v_l2→v_l1→基表，精准还原底层物理类型与中文注释。"
        },
        {
          "title": "7 大主流方言存储优化适配",
          "desc": "覆盖 DWS/PG/星环/MySQL/达梦/Oracle/SQLite，自动补全列存、ORC 与哈希分布键。"
        }
      ],
      "steps": [
        {
          "title": "中文业务清单批量智能生成金融英文标识符",
          "path": "多邻国 → 智能命名 → 粘贴中文清单 → 开始命名",
          "screenshot": "media/screenshots/ch12_polyglot_naming.webp",
          "bullets": [
            "支持切换字段粒度或表粒度，自由选择命名风格（snake_case / UPPER_SNAKE / camelCase）、数仓分层前缀（ods/dwd/dws/ads/dim）与目标方言。",
            "输入「对公客户统一编号、逾期本金金额、贷款执行年利率、可疑拆单预警标识」等中文项，一键输出规范英文名、推荐 SQL 类型与命中词根依据。",
            "未配置 AI 密钥的完全断网环境下自动回退内置 147+ 金融数仓词根引擎，依然保持高规范一致率。"
          ],
          "tip": "点击「转入方言翻译 →」可直接把命名结果一键无缝送入右页签做多库 DDL 互译。"
        },
        {
          "title": "一键预览合规建表 DDL 草稿",
          "path": "智能命名结果区 → 查看建表 DDL",
          "screenshot": "media/screenshots/ch12_polyglot_naming_ddl.webp",
          "bullets": [
            "自动将全部新命名字段、推荐物理类型与中文注释拼装为符合目标库方言的完整 CREATE TABLE 语句。",
            "支持一键复制至设计评审文档，或直接在「数据探查」中建表落地。",
            "从源头消除中文拼音缩写（如 htbh、dkje）混入新建数仓表，显著降低后期贯标改造债。"
          ],
          "tip": "配合企业标准字典，可在建模设计阶段直接将新表字段对齐全行命名规范。"
        },
        {
          "title": "星环 Inceptor 四层递归嵌套视图血缘穿透",
          "path": "多邻国 → 方言翻译 → 选择星环 v_l4_east_credit_summary → 目标 GaussDB(DWS) → 开始翻译",
          "screenshot": "media/screenshots/ch12_polyglot_4layer_view.webp",
          "bullets": [
            "支持三种输入来源：已连接库表/视图、数据标准表或自由粘贴异构 CREATE TABLE / CREATE VIEW / 查询 SQL。",
            "选定星环平台的四层监管汇总嵌套视图 v_l4_east_credit_summary，引擎在单会话内逐层递归穿透至底层基表 dwd_loan_receipt 与机构维表。",
            "即使中间层视图未显式声明列类型或注释，也能顺着血缘自动继承精确物理类型与完整中文业务注释。"
          ],
          "tip": "对于星环 Hive 迁华为 DWS 项目，四层视图穿透可将传统人工查表拼 DDL 的数小时工作压至 3 秒完成。"
        },
        {
          "title": "目标方言存储策略与 AI 异构语法深度适配",
          "path": "方言翻译结果区（勾选「AI 语法适配」）",
          "screenshot": "media/screenshots/ch12_polyglot_dws_output.webp",
          "bullets": [
            "输出区自动将 Hive STRING/DECIMAL/DOUBLE 规范收敛为 DWS VARCHAR/NUMERIC，避免隐式类型不兼容。",
            "按所选存储模式（如 DWS 列存 / 行存、星环 ORC 事务表）自动补全 ORIENTATION = COLUMN 与高基数 DISTRIBUTE BY HASH 分布策略。",
            "下方附带逐条「适配说明」，清晰列出异构函数（NVL/DECODE/IFNULL/SYSDATE）改写依据，方便开发复核。"
          ],
          "tip": "关闭「AI 语法适配」即为纯确定性零耗时 AST 翻译，适合离线内网环境秒级批量出稿。"
        }
      ],
      "scenarioFacts": [
        {
          "label": "智能命名样本",
          "value": "对公客户统一编号 / 逾期本金金额 / 贷款执行年利率 / 可疑拆单预警标识"
        },
        {
          "label": "四层视图链",
          "value": "v_l4_east_credit_summary → v_l3 → v_l2 → v_l1 → dwd_loan_receipt"
        },
        {
          "label": "支持目标方言",
          "value": "GaussDB(DWS) / PGSQL / Inceptor / MySQL / 达梦 DM8 / Oracle / SQLite"
        },
        {
          "label": "存储模式支持",
          "value": "AUTO / DWS 行存·列存 / Inceptor ORC·事务表·Holodesk"
        }
      ]
    },
    {
      "id": "ch13-ai-assistant",
      "groupId": "ai",
      "badge": "第 13 章",
      "moduleLabel": "旗舰应用 · Data.O.G 智能数据助手",
      "accent": "#6366f1",
      "shortTitle": "13. 智能数据助手与 Goal 闭环",
      "title": "Data.O.G 智能数据助手：深度思考、受控变更与 Goal 闭环",
      "summary": "集在线/离线双模式、Thinking 流式深度思考、实测 EXPLAIN 调优、知识库出处溯源、DDL 二次确认卡片与超长 SQL 静态血缘 🎯 Goal 闭环于一体的研发运维旗舰。",
      "video": {
        "src": "media/videos/ch13-ai-assistant.mp4",
        "poster": "media/posters/ch13-ai-assistant.webp",
        "duration": 69.42,
        "sizeBytes": 3095130,
        "chapters": [
          {
            "time": 1.5,
            "label": "深度思考流式输出与真实 EXPLAIN 诊断"
          },
          {
            "time": 22.84,
            "label": "知识库出处溯源与右侧速览抽屉"
          },
          {
            "time": 36.98,
            "label": "DDL 与高危写操作分级二次确认卡片"
          },
          {
            "time": 54.09,
            "label": "超长 SQL 静态血缘雷达与 🎯 Goal 模式"
          }
        ],
        "cues": [
          {
            "start": 1.5,
            "end": 6.904,
            "text": "最后压轴的是旗舰应用 Data.O.G 智能数据助手",
            "scene": "深度思考流式输出与真实 EXPLAIN 诊断"
          },
          {
            "start": 6.904,
            "end": 10.021,
            "text": "支持在线连库与离线纯方言双模式",
            "scene": "深度思考流式输出与真实 EXPLAIN 诊断"
          },
          {
            "start": 10.021,
            "end": 15.01,
            "text": "选择性能优化场景后，助手实时流式展示深度思考过程",
            "scene": "深度思考流式输出与真实 EXPLAIN 诊断"
          },
          {
            "start": 15.01,
            "end": 18.543,
            "text": "在只读通道实跑 EXPLAIN 并",
            "scene": "深度思考流式输出与真实 EXPLAIN 诊断"
          },
          {
            "start": 18.543,
            "end": 22.284,
            "text": "检索 DWS 知识库给出精准索引建议",
            "scene": "深度思考流式输出与真实 EXPLAIN 诊断"
          },
          {
            "start": 22.837,
            "end": 28.518,
            "text": "回答附带可点击的知识库出处角标与下一步推进芯片",
            "scene": "知识库出处溯源与右侧速览抽屉"
          },
          {
            "start": 28.518,
            "end": 32.963,
            "text": "右侧按需滑出库表结构与参考知识库抽屉",
            "scene": "知识库出处溯源与右侧速览抽屉"
          },
          {
            "start": 32.963,
            "end": 36.421,
            "text": "研发排障全程无需跳出当前窗口",
            "scene": "知识库出处溯源与右侧速览抽屉"
          },
          {
            "start": 36.975,
            "end": 41.64,
            "text": "涉及建表，改表或写入时，助手绝不私自执行",
            "scene": "DDL 与高危写操作分级二次确认卡片"
          },
          {
            "start": 41.64,
            "end": 45.605,
            "text": "而是呈送经服务端词法定级的提案卡片",
            "scene": "DDL 与高危写操作分级二次确认卡片"
          },
          {
            "start": 45.605,
            "end": 47.471,
            "text": "常规建表一键确认",
            "scene": "DDL 与高危写操作分级二次确认卡片"
          },
          {
            "start": 47.471,
            "end": 53.535,
            "text": "高危删改预估影响行数并强制输入 CONFIRM 解锁",
            "scene": "DDL 与高危写操作分级二次确认卡片"
          },
          {
            "start": 54.088,
            "end": 55.678,
            "text": "面对复杂存储过程",
            "scene": "超长 SQL 静态血缘雷达与 🎯 Goal 模式"
          },
          {
            "start": 55.678,
            "end": 58.461,
            "text": "直接拖拽或粘贴上传即可触发零",
            "scene": "超长 SQL 静态血缘雷达与 🎯 Goal 模式"
          },
          {
            "start": 58.461,
            "end": 62.436,
            "text": "Token 静态血缘 DAG 与隐患雷达",
            "scene": "超长 SQL 静态血缘雷达与 🎯 Goal 模式"
          },
          {
            "start": 62.436,
            "end": 64.225,
            "text": "一键切换 Goal",
            "scene": "超长 SQL 静态血缘雷达与 🎯 Goal 模式"
          },
          {
            "start": 64.225,
            "end": 68.2,
            "text": "模式自动拆解甜蜜区阶段并完成覆盖率硬验收",
            "scene": "超长 SQL 静态血缘雷达与 🎯 Goal 模式"
          }
        ]
      },
      "highlights": [
        {
          "title": "Thinking 流式思考 × 真 EXPLAIN",
          "desc": "实时分离流式展示深度思考链与 Markdown 正文，在只读通道实跑 EXPLAIN 绝不猜测。"
        },
        {
          "title": "DDL / 写操作分级二次确认门禁",
          "desc": "服务端独立词法定级，常规建表一键确认，高危 DROP/DELETE/UPDATE 强制输入 CONFIRM。"
        },
        {
          "title": "超长 SQL 静态血缘与 🎯 Goal 模式",
          "desc": "上传 5MB 脚本即出零 Token 血缘 DAG 与隐患雷达，自动按甜蜜区拆解并硬验收覆盖率。"
        }
      ],
      "steps": [
        {
          "title": "双模式调度、6 大场景芯片与 Thinking 实时流式 EXPLAIN",
          "path": "底部 Dock「Data.O.G」→ 选择「性能优化」→ 发送慢查询诊断请求",
          "screenshot": "media/screenshots/ch13_assistant_thinking_explain.webp",
          "bullets": [
            "支持「在线连库模式」（直连 DWS 实时查元数据、跑只读 SQL 与 EXPLAIN）与「离线纯方言模式」（断网指定 11 种方言结合知识库答疑）。",
            "顶部提供 6 大场景芯片（自动识别 / 数据查询 / 报错排障 / 性能优化 / 语法确认 / DDL 助手）定向注入领域工程策略。",
            "发送问题后原生 SSE 流式呈现可折叠「深度思考」卡片，依次实跑 explain_sql 与 search_knowledge 工具，精准定位 Seq Scan 并给出覆盖索引方案。"
          ],
          "tip": "回答过程随时可点「停止生成」优雅中断；模型档位胶囊实时显示当前推理甜蜜区预算。"
        },
        {
          "title": "知识库出处角标溯源与右侧速览抽屉",
          "path": "对话流知识库出处角标 / 右上角打开「库表 / 知识库」抽屉",
          "screenshot": "media/screenshots/ch13_assistant_inspector_drawer.webp",
          "bullets": [
            "回答引用离线知识库规则时自动附带可点击出处角标，直接定位至对应方言手册原文分段。",
            "右侧按需滑出「库表速览 / 参考知识库」双标签抽屉，边对话边查阅表列结构、刷新缓存或全文检索方言文档。",
            "每轮回复末尾自动给出「下一步推进建议」快捷芯片，点一下即可顺畅推进下一轮排查或建索引提案。"
          ],
          "tip": "在离线纯方言模式下，同样可依托右侧离线知识库抽屉完成 Oracle / 达梦 / DWS / 星环语法确认与报错码排障。"
        },
        {
          "title": "DDL 与高危写操作分级二次确认提案卡片",
          "path": "场景切至「DDL 助手」→ 请求生成建表或变更语句",
          "screenshot": "media/screenshots/ch13_assistant_proposal_card.webp",
          "bullets": [
            "自主探索阶段物理仅开放只读通道；任何建表、改表与数据写入只能以结构化「变更提案卡片」呈现在对话流中。",
            "服务端独立执行 SQL 词法风险定级：常规 CREATE/ALTER/INSERT 支持审阅微调后一键确认；高危 DROP/TRUNCATE/UPDATE/DELETE 预估影响行数并强制输入 CONFIRM 解锁。",
            "支持多条有序 DDL 批执行，若单条执行失败可一键转交 AI 诊断报错并生成修复提案。"
          ],
          "tip": "哪怕在卡片内手工改写了 SQL，点击确认时服务端仍会独立重新定级，彻底杜绝前端绕过风险门禁。"
        },
        {
          "title": "超长 SQL 静态血缘雷达与持久化 🎯 Goal 闭环",
          "path": "切换「🎯 Goal 模式」→ 上传/粘贴 risk_audit_proc.sql → 发起审计",
          "screenshot": "media/screenshots/ch13_assistant_goal_result.webp",
          "bullets": [
            "支持剪贴板超长粘贴自动转附件、拖拽上传 13 种代码文本（≤5MB）及 CSV/TSV（≤2MB，内置内存只读 SQLite csv_data 沙箱）。",
            "上传 risk_audit_proc.sql 瞬间生成零 Token 静态血缘 DAG、语句大纲与高危隐患雷达（精确标出 L28 隐式强转与 L74 SELECT * 风险）。",
            "开启 🎯 Goal 模式后，ExecutionPlanner 按模型甜蜜区自动生成战前规划卡与实时 Checklist，后台持久化推进、断点续流并执行覆盖率硬验收。"
          ],
          "tip": "即使用轻量/弱模型分析数千行超长存储过程，静态血缘手术刀 + Goal 分段闭环也能确保零遗漏高危隐患。"
        }
      ],
      "scenarioFacts": [
        {
          "label": "工作模式",
          "value": "在线连库（华为 DWS 活库）× 离线纯方言（11 种数据库）"
        },
        {
          "label": "附件与静态分析",
          "value": "risk_audit_proc.sql（零 Token 血缘 DAG + L28/L52/L74 隐患雷达）"
        },
        {
          "label": "写确认安全门禁",
          "value": "STANDARD_WRITE 一键确认 · HIGH_RISK 强制输入 CONFIRM"
        },
        {
          "label": "持久化 Goal 引擎",
          "value": "Last-Event-ID 断点续流 + /resume 恢复 + 三道硬验收补救"
        }
      ]
    }
  ]
};
