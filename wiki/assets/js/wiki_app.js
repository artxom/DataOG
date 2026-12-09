/**
 * Data.O.G 功能操作手册与平行演示中心交互引擎 (wiki_app.js)
 *
 * 工程与安全规范：
 * 1. 经典独立脚本（非 ES Module），100% 兼容离线 file:// 双击直开与 FastAPI /wiki/ 同源访问；
 * 2. 严格零 XSS：绝不使用不安全 HTML 字符串拼接，全部节点通过纯 DOM 工厂构建；
 * 3. 完整支持：全景导览 / 13 章实景手册 / 14 支高清配音视频影院 / 同步字幕跳播 /
 *    ⌘K Spotlight 全文与解说词检索 / 高清截图灯箱 / 键盘导航 / 深浅主题切换。
 */
(function () {
  "use strict";

  var DATA = window.DATAOG_WIKI_DATA || {
    version: "5.0.0",
    groups: [],
    apps: [],
    sandbox: [],
    overviewVideo: null,
    chapters: [],
  };

  var ICONS = {
    search: "M21 21l-4.35-4.35M10.5 18a7.5 7.5 0 1 1 0-15 7.5 7.5 0 0 1 0 15z",
    menu: "M4 6h16M4 12h16M4 18h16",
    sun: "M12 3v2m0 14v2m9-9h-2M5 12H3m15.36-6.36l-1.42 1.42M7.05 16.95l-1.41 1.41m12.72 0l-1.42-1.41M7.05 7.05L5.64 5.64M12 8a4 4 0 1 0 0 8 4 4 0 0 0 0-8z",
    moon: "M21 12.79A9 9 0 1 1 11.21 3 7 7 0 0 0 21 12.79z",
    play: "M8 5v14l11-7z",
    volume: "M11 5L6 9H2v6h4l5 4V5zm4.54 3.46a5 5 0 0 1 0 7.07m2.83-9.9a9 9 0 0 1 0 12.73",
    settings: "M12 15a3 3 0 1 0 0-6 3 3 0 0 0 0 6zm7.4-2.1a7.8 7.8 0 0 0 0-1.8l2-1.5-2-3.4-2.3.9a7.6 7.6 0 0 0-1.6-.9L15 3.7h-4l-.5 2.5a7.6 7.6 0 0 0-1.6.9l-2.3-.9-2 3.4 2 1.5a7.8 7.8 0 0 0 0 1.8l-2 1.5 2 3.4 2.3-.9a7.6 7.6 0 0 0 1.6.9l.5 2.5h4l.5-2.5a7.6 7.6 0 0 0 1.6-.9l2.3.9 2-3.4-2-1.5z",
    compass: "M12 22a10 10 0 1 0 0-20 10 10 0 0 0 0 20zm3.8-13.8l-2.1 5.7-5.7 2.1 2.1-5.7 5.7-2.1z",
    layers: "M12 2L2 7l10 5 10-5-10-5zM2 17l10 5 10-5M2 12l10 5 10-5",
    swap: "M3 5a2 2 0 0 1 2-2h4a2 2 0 0 1 2 2v14a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V5zm10 0a2 2 0 0 1 2-2h4a2 2 0 0 1 2 2v14a2 2 0 0 1-2 2h-4a2 2 0 0 1-2-2V5z",
    globe: "M12 2a10 10 0 1 0 0 20 10 10 0 0 0 0-20zM2 12h20M12 2a15.3 15.3 0 0 1 4 10 15.3 15.3 0 0 1-4 10 15.3 15.3 0 0 1-4-10 15.3 15.3 0 0 1 4-10z",
    sparkles: "M12 3l1.8 4.6L18.5 9l-4.7 1.4L12 15l-1.8-4.6L5.5 9l4.7-1.4L12 3zm6.5 11l.9 2.1 2.1.9-2.1.9-.9 2.1-.9-2.1-2.1-.9 2.1-.9.9-2.1z",
    shield: "M12 3l7 3v5c0 5-3.5 8.5-7 10-3.5-1.5-7-5-7-10V6l7-3z",
    database: "M12 4c4.4 0 8 1.3 8 3s-3.6 3-8 3-8-1.3-8-3 3.6-3 8-3zm-8 5v5c0 1.7 3.6 3 8 3s8-1.3 8-3V9m-16 5v4c0 1.7 3.6 3 8 3s8-1.3 8-3v-4",
    code: "M8 7l-5 5 5 5M16 7l5 5-5 5M14 4l-4 16",
    check: "M20 6L9 17l-5-5",
  };

  function el(tag, attrs) {
    var node = document.createElement(tag);
    if (attrs) {
      Object.keys(attrs).forEach(function (key) {
        var val = attrs[key];
        if (val === undefined || val === null || val === false) return;
        if (key === "className") node.className = String(val);
        else if (key === "text") node.textContent = String(val);
        else if (key === "style" && typeof val === "object") {
          Object.keys(val).forEach(function (sk) {
            node.style[sk] = val[sk];
          });
        } else if (key.indexOf("on") === 0 && typeof val === "function") {
          node.addEventListener(key.slice(2).toLowerCase(), val);
        } else if (key === "dataset" && typeof val === "object") {
          Object.keys(val).forEach(function (dk) {
            node.dataset[dk] = String(val[dk]);
          });
        } else if (val === true) {
          node.setAttribute(key, "");
        } else {
          node.setAttribute(key, String(val));
        }
      });
    }
    for (var i = 2; i < arguments.length; i++) {
      appendChildSafe(node, arguments[i]);
    }
    return node;
  }

  function appendChildSafe(parent, child) {
    if (child === null || child === undefined || child === false) return;
    if (Array.isArray(child)) {
      child.forEach(function (c) {
        appendChildSafe(parent, c);
      });
      return;
    }
    if (child instanceof Node) {
      parent.appendChild(child);
    } else {
      parent.appendChild(document.createTextNode(String(child)));
    }
  }

  function clearEl(node) {
    while (node.firstChild) node.removeChild(node.firstChild);
    for (var i = 1; i < arguments.length; i++) {
      appendChildSafe(node, arguments[i]);
    }
  }

  function svgIcon(name, size, fill) {
    var ns = "http://www.w3.org/2000/svg";
    var svg = document.createElementNS(ns, "svg");
    svg.setAttribute("width", String(size || 16));
    svg.setAttribute("height", String(size || 16));
    svg.setAttribute("viewBox", "0 0 24 24");
    svg.setAttribute("fill", fill ? "currentColor" : "none");
    svg.setAttribute("stroke", fill ? "none" : "currentColor");
    svg.setAttribute("stroke-width", "1.9");
    svg.setAttribute("stroke-linecap", "round");
    svg.setAttribute("stroke-linejoin", "round");
    svg.setAttribute("aria-hidden", "true");
    var path = document.createElementNS(ns, "path");
    path.setAttribute("d", ICONS[name] || ICONS.sparkles);
    svg.appendChild(path);
    return svg;
  }

  function formatTime(sec) {
    var s = Math.max(0, Math.floor(Number(sec) || 0));
    var mm = Math.floor(s / 60);
    var ss = s % 60;
    return (mm < 10 ? "0" : "") + mm + ":" + (ss < 10 ? "0" : "") + ss;
  }

  /* ---------- 状态管理 ---------- */
  var state = {
    view: "overview", // overview | chapter | cinema
    chapterId: DATA.chapters[0] ? DATA.chapters[0].id : "",
    cinemaFilter: "all",
    theme: "light",
    visited: {},
    lightboxItems: [],
    lightboxIndex: 0,
    pendingSeekSec: null,
  };

  function loadPersisted() {
    try {
      var savedTheme = localStorage.getItem("dataog_wiki_theme");
      if (savedTheme === "dark" || savedTheme === "light") {
        state.theme = savedTheme;
      } else if (window.matchMedia && window.matchMedia("(prefers-color-scheme: dark)").matches) {
        state.theme = "dark";
      }
      var vis = JSON.parse(localStorage.getItem("dataog_wiki_visited") || "{}");
      if (vis && typeof vis === "object") state.visited = vis;
    } catch (_e) {}
  }

  function saveVisited(id) {
    if (!id) return;
    state.visited[id] = true;
    try {
      localStorage.setItem("dataog_wiki_visited", JSON.stringify(state.visited));
    } catch (_e) {}
  }

  function applyTheme(t) {
    state.theme = t === "dark" ? "dark" : "light";
    document.documentElement.setAttribute("data-theme", state.theme);
    var host = document.getElementById("icon-theme");
    if (host) clearEl(host, svgIcon(state.theme === "dark" ? "sun" : "moon", 15));
    try {
      localStorage.setItem("dataog_wiki_theme", state.theme);
    } catch (_e) {}
  }

  function getChapter(id) {
    for (var i = 0; i < DATA.chapters.length; i++) {
      if (DATA.chapters[i].id === id) return DATA.chapters[i];
    }
    return DATA.chapters[0] || null;
  }

  function getChapterIndex(id) {
    for (var i = 0; i < DATA.chapters.length; i++) {
      if (DATA.chapters[i].id === id) return i;
    }
    return 0;
  }

  /* ---------- 导航与哈希同步 ---------- */
  function navigate(view, chapterId, seekSec) {
    state.view = view;
    if (chapterId) {
      state.chapterId = chapterId;
      saveVisited(chapterId);
    }
    state.pendingSeekSec = typeof seekSec === "number" ? seekSec : null;

    var hash = view === "chapter" && state.chapterId ? "#" + state.chapterId : "#" + view;
    if (window.location.hash !== hash) {
      try {
        history.replaceState(null, "", hash);
      } catch (_e) {
        window.location.hash = hash;
      }
    }

    var sidebar = document.getElementById("wiki-sidebar");
    if (sidebar) sidebar.classList.remove("is-open");

    syncTopbarSeg();
    renderSidebar();
    renderMain();

    var mainEl = document.getElementById("wiki-main");
    if (mainEl) mainEl.scrollTop = 0;
  }

  function syncTopbarSeg() {
    var btns = document.querySelectorAll("#topbar-seg .seg-btn");
    btns.forEach(function (b) {
      var active = b.dataset.view === state.view;
      b.classList.toggle("is-active", active);
      b.setAttribute("aria-selected", active ? "true" : "false");
    });
  }

  /* ---------- 左侧目录树 ---------- */
  function renderSidebar() {
    var nav = document.getElementById("sidebar-nav");
    var footer = document.getElementById("sidebar-footer");
    if (!nav) return;

    var nodes = [];
    // 顶部全景导览与影院快捷项
    nodes.push(
      el(
        "div",
        { className: "nav-group" },
        el("div", { className: "nav-group-title", text: "演示入口" }),
        el(
          "button",
          {
            type: "button",
            className: "nav-item" + (state.view === "overview" ? " is-active" : ""),
            onClick: function () {
              navigate("overview");
            },
          },
          el("span", { className: "nav-dot", style: { background: "#0071e3" } }),
          el("span", { className: "nav-label", text: "全景导览与架构图谱" }),
          el("span", {
            className: "nav-dur",
            text: DATA.overviewVideo ? formatTime(DATA.overviewVideo.duration) : "",
          })
        ),
        el(
          "button",
          {
            type: "button",
            className: "nav-item" + (state.view === "cinema" ? " is-active" : ""),
            onClick: function () {
              navigate("cinema");
            },
          },
          el("span", { className: "nav-dot", style: { background: "#8b5cf6" } }),
          el("span", { className: "nav-label", text: "全部演示视频影院" }),
          el("span", { className: "nav-dur", text: String(DATA.chapters.length + 1) + " 支" })
        )
      )
    );

    DATA.groups.forEach(function (grp) {
      var chItems = DATA.chapters.filter(function (c) {
        return c.groupId === grp.id;
      });
      if (!chItems.length) return;
      var grpEl = el("div", { className: "nav-group" }, el("div", { className: "nav-group-title", text: grp.title }));
      chItems.forEach(function (ch) {
        var isActive = state.view === "chapter" && state.chapterId === ch.id;
        var isVisited = Boolean(state.visited[ch.id]);
        grpEl.appendChild(
          el(
            "button",
            {
              type: "button",
              className: "nav-item" + (isActive ? " is-active" : "") + (isVisited ? " is-visited" : ""),
              title: ch.title,
              onClick: function () {
                navigate("chapter", ch.id);
              },
            },
            el("span", { className: "nav-dot", style: { background: ch.accent || "#0071e3" } }),
            el("span", { className: "nav-label", text: ch.shortTitle }),
            el("span", { className: "nav-dur", text: formatTime(ch.video && ch.video.duration) })
          )
        );
      });
      nodes.push(grpEl);
    });

    clearEl(nav, nodes);

    if (footer) {
      var total = DATA.chapters.length || 1;
      var doneCount = DATA.chapters.filter(function (c) {
        return Boolean(state.visited[c.id]);
      }).length;
      var pct = Math.round((doneCount / total) * 100);
      clearEl(
        footer,
        el(
          "div",
          { className: "progress-row" },
          el("span", { text: "手册查阅进度" }),
          el("span", { className: "mono", text: doneCount + " / " + total + " 章" })
        ),
        el(
          "div",
          { className: "progress-track" },
          el("div", { className: "progress-fill", style: { width: pct + "%" } })
        )
      );
    }
  }

  /* ---------- 构建交互式视频剧院组件（章节页 & 影院弹窗复用） ---------- */
  function buildVideoTheatre(videoObj, autoSeekSec) {
    var vid = el("video", {
      className: "theatre-video",
      controls: true,
      playsinline: true,
      preload: "metadata",
      poster: videoObj.poster || "",
      src: videoObj.src || "",
    });

    var speeds = [0.75, 1, 1.25, 1.5, 2];
    var speedBtns = [];
    var speedGroup = el(
      "div",
      { className: "speed-pills", role: "group", "aria-label": "播放倍速" },
      speeds.map(function (spd) {
        var btn = el("button", {
          type: "button",
          className: "speed-pill" + (spd === 1 ? " is-active" : ""),
          text: spd + "x",
          onClick: function () {
            vid.playbackRate = spd;
            speedBtns.forEach(function (b) {
              b.classList.toggle("is-active", b === btn);
            });
          },
        });
        speedBtns.push(btn);
        return btn;
      })
    );

    var sceneBtns = [];
    var chapters = Array.isArray(videoObj.chapters) ? videoObj.chapters : [];
    var sceneRow = el(
      "div",
      { className: "scene-pills" },
      chapters.map(function (sc, idx) {
        var btn = el(
          "button",
          {
            type: "button",
            className: "scene-pill" + (idx === 0 ? " is-active" : ""),
            onClick: function () {
              vid.currentTime = Number(sc.time) || 0;
              vid.play().catch(function () {});
            },
          },
          el("span", { className: "scene-pill-time", text: formatTime(sc.time) }),
          el("span", { text: sc.label })
        );
        sceneBtns.push({ btn: btn, time: Number(sc.time) || 0 });
        return btn;
      })
    );

    var cueBtns = [];
    var cues = Array.isArray(videoObj.cues) ? videoObj.cues : [];
    var transcriptList = el(
      "div",
      { className: "transcript-list" },
      cues.map(function (cue) {
        var row = el(
          "button",
          {
            type: "button",
            className: "cue-row",
            onClick: function () {
              vid.currentTime = Math.max(0, Number(cue.start) || 0);
              vid.play().catch(function () {});
            },
          },
          el("span", { className: "cue-time", text: formatTime(cue.start) }),
          el("span", { className: "cue-text", text: cue.text })
        );
        cueBtns.push({ row: row, start: Number(cue.start) || 0, end: Number(cue.end) || 0 });
        return row;
      })
    );

    var activeCueIdx = -1;
    vid.addEventListener("timeupdate", function () {
      var t = vid.currentTime || 0;
      var activeScene = 0;
      for (var i = 0; i < sceneBtns.length; i++) {
        if (t >= sceneBtns[i].time - 0.15) activeScene = i;
      }
      sceneBtns.forEach(function (item, i) {
        item.btn.classList.toggle("is-active", i === activeScene);
      });

      var hitCue = -1;
      for (var j = 0; j < cueBtns.length; j++) {
        if (t >= cueBtns[j].start - 0.1 && t <= cueBtns[j].end + 0.15) {
          hitCue = j;
          break;
        }
      }
      if (hitCue !== activeCueIdx) {
        activeCueIdx = hitCue;
        cueBtns.forEach(function (item, idx) {
          item.row.classList.toggle("is-active", idx === hitCue);
        });
        if (hitCue >= 0 && cueBtns[hitCue]) {
          try {
            cueBtns[hitCue].row.scrollIntoView({ block: "nearest", behavior: "smooth" });
          } catch (_e) {}
        }
      }
    });

    if (typeof autoSeekSec === "number" && autoSeekSec > 0) {
      vid.addEventListener(
        "loadedmetadata",
        function () {
          vid.currentTime = autoSeekSec;
          vid.play().catch(function () {});
        },
        { once: true }
      );
    }

    var card = el(
      "section",
      { className: "theatre-card", "aria-label": "实景操作演示视频与同步字幕" },
      el(
        "div",
        { className: "theatre-stage" },
        vid,
        el(
          "div",
          { className: "theatre-controls" },
          el(
            "div",
            { className: "theatre-controls-top" },
            el(
              "span",
              { className: "theatre-voice-tag" },
              svgIcon("volume", 14),
              el("span", { text: "磁性低沉男声配音 · 实景高清录屏 · 内嵌中文字幕" })
            ),
            speedGroup
          ),
          sceneRow
        )
      ),
      el(
        "aside",
        { className: "transcript-pane" },
        el(
          "div",
          { className: "transcript-head" },
          el("span", { className: "transcript-title", text: "同步字幕与解说脚本" }),
          el("span", { className: "transcript-hint", text: "点击任意句即刻跳播" })
        ),
        transcriptList
      )
    );

    return { el: card, video: vid };
  }

  /* ---------- 视图 1：全景导览 ---------- */
  function renderOverview(host) {
    var ov = DATA.overviewVideo;
    var totalShots = 0;
    var totalSec = ov ? Number(ov.duration || 0) : 0;
    DATA.chapters.forEach(function (ch) {
      totalShots += (ch.steps || []).filter(function (s) {
        return Boolean(s.screenshot);
      }).length;
      totalSec += Number((ch.video && ch.video.duration) || 0);
    });
    var totalMin = Math.max(1, Math.round(totalSec / 60));

    var heroVideo = ov
      ? el(
          "div",
          { className: "hero-video-wrap" },
          el("video", {
            controls: true,
            playsinline: true,
            preload: "metadata",
            poster: ov.poster || "",
            src: ov.src || "",
          }),
          el(
            "div",
            { className: "hero-video-bar" },
            el("span", { text: "全景导览预告片 · 真实三引擎活库实录" }),
            el("span", { className: "mono", text: formatTime(ov.duration) })
          )
        )
      : null;

    var hero = el(
      "section",
      { className: "hero-card" },
      el(
        "div",
        { className: "hero-copy" },
        el("span", { className: "badge-pill", text: "平行操作手册与实景演示系统" }),
        el("h1", { text: "Data.O.G v" + DATA.version + " 全功能实战手册" }),
        el("p", {
          className: "hero-lead",
          text: "基于「启明商业银行信创数仓迁移」真实三引擎活库场景全实景录制。零概念空谈，涵盖从离线授权、标准贯标、五栏跨库比对、SQL/XML 代码自动改写到 AI 探查与智能助手的每一处实战细节。",
        }),
        el(
          "div",
          { className: "hero-metrics" },
          el("div", { className: "metric-chip" }, el("div", { className: "metric-val", text: String(DATA.chapters.length + 1) + " 支" }), el("div", { className: "metric-lbl", text: "高清配音字幕演示视频" })),
          el("div", { className: "metric-chip" }, el("div", { className: "metric-val", text: String(totalShots) + " 张" }), el("div", { className: "metric-lbl", text: "Retina 实景分步截图" })),
          el("div", { className: "metric-chip" }, el("div", { className: "metric-val", text: "约 " + totalMin + " 分钟" }), el("div", { className: "metric-lbl", text: "深度场景全链路实操" })),
          el("div", { className: "metric-chip" }, el("div", { className: "metric-val", text: "100% 离线" }), el("div", { className: "metric-lbl", text: "静态直开 · 内嵌系统菜单" }))
        ),
        el(
          "div",
          { className: "hero-actions" },
          el(
            "button",
            {
              type: "button",
              className: "primary-btn",
              onClick: function () {
                if (DATA.chapters[0]) navigate("chapter", DATA.chapters[0].id);
              },
            },
            el("span", { text: "从第 01 章开始浏览 →" })
          ),
          el(
            "button",
            {
              type: "button",
              className: "secondary-btn",
              onClick: function () {
                navigate("cinema");
              },
            },
            svgIcon("play", 15, true),
            el("span", { text: "进入 14 支视频影院" })
          )
        )
      ),
      heroVideo
    );

    var appMatrix = el(
      "section",
      {},
      el(
        "div",
        { className: "section-heading" },
        el("h2", { text: "五大应用模块与章节直达" }),
        el("span", { text: "对应底部 Dock 全部核心能力，点击直达实景演示" })
      ),
      el(
        "div",
        { className: "app-matrix" },
        DATA.apps.map(function (app) {
          return el(
            "article",
            { className: "app-card" },
            el(
              "div",
              { className: "app-card-head" },
              el(
                "div",
                { className: "app-squircle", style: { background: app.gradient } },
                svgIcon(app.icon, 20)
              ),
              el(
                "div",
                {},
                el("div", { className: "app-card-title", text: app.title }),
                el("div", { className: "app-card-sub", text: app.subtitle })
              )
            ),
            el(
              "div",
              { className: "app-card-links" },
              app.chapterIds.map(function (cid) {
                var ch = getChapter(cid);
                if (!ch) return null;
                return el(
                  "button",
                  {
                    type: "button",
                    className: "app-chapter-link",
                    onClick: function () {
                      navigate("chapter", ch.id);
                    },
                  },
                  el("span", { text: ch.shortTitle }),
                  el("span", { className: "nav-dur", text: formatTime(ch.video && ch.video.duration) })
                );
              })
            )
          );
        })
      )
    );

    var sandboxSec = el(
      "section",
      {},
      el(
        "div",
        { className: "section-heading" },
        el("h2", { text: "全手册演示场景：启明商业银行信创数仓沙箱" }),
        el("span", { text: "所有视频与截图均由真实合成金融数据实时运行生成，绝非概念模拟图" })
      ),
      el(
        "div",
        { className: "sandbox-card" },
        el("span", {
          className: "badge-pill is-success",
          text: "三引擎活库实连 + 156×162 百表中台压测快照 + 本地 Git 分片同步仓库",
        }),
        el(
          "div",
          { className: "sandbox-grid" },
          DATA.sandbox.map(function (item) {
            return el(
              "div",
              { className: "sandbox-cell" },
              el("div", { className: "sandbox-cell-title", text: item.title }),
              el("div", { className: "sandbox-cell-meta", text: item.detail })
            );
          })
        )
      )
    );

    clearEl(host, hero, appMatrix, sandboxSec);
  }

  /* ---------- 视图 2：章节操作手册 ---------- */
  function renderChapter(host) {
    var ch = getChapter(state.chapterId);
    if (!ch) {
      renderOverview(host);
      return;
    }

    var idx = getChapterIndex(ch.id);
    var prevCh = idx > 0 ? DATA.chapters[idx - 1] : null;
    var nextCh = idx < DATA.chapters.length - 1 ? DATA.chapters[idx + 1] : null;

    var chShots = [];
    (ch.steps || []).forEach(function (st, sIdx) {
      if (st.screenshot) {
        chShots.push({
          src: st.screenshot,
          title: "步骤 " + String(sIdx + 1).padStart(2, "0") + " · " + st.title,
          desc: (st.bullets || []).join("；"),
        });
      }
    });

    var header = el(
      "header",
      { className: "chapter-header" },
      el(
        "div",
        { className: "chapter-breadcrumb" },
        el("span", { className: "badge-pill", text: ch.badge }),
        el("span", { className: "badge-pill is-neutral", text: ch.moduleLabel }),
        el("span", {
          className: "badge-pill is-success tabular",
          text: "实景视频 " + formatTime(ch.video && ch.video.duration),
        }),
        el("span", {
          className: "badge-pill is-neutral tabular",
          text: String(chShots.length) + " 张高清截图",
        })
      ),
      el(
        "div",
        { className: "chapter-title-row" },
        el("h1", { text: ch.title })
      ),
      el("p", { className: "chapter-summary", text: ch.summary })
    );

    var theatre = ch.video ? buildVideoTheatre(ch.video, state.pendingSeekSec).el : null;
    state.pendingSeekSec = null;

    var highlights =
      ch.highlights && ch.highlights.length
        ? el(
            "section",
            { className: "highlights-grid" },
            ch.highlights.map(function (h) {
              return el(
                "article",
                { className: "highlight-card" },
                el("h3", { text: h.title }),
                el("p", { text: h.desc })
              );
            })
          )
        : null;

    var shotCursor = 0;
    var stepsSection = el(
      "section",
      {},
      el(
        "div",
        { className: "section-heading" },
        el("h2", { text: "实景分步操作详解" }),
        el("span", { text: "点击任意系统截图可放大至高清原图灯箱" })
      ),
      el(
        "div",
        { className: "steps-stack" },
        (ch.steps || []).map(function (st, sIdx) {
          var myShotIdx = -1;
          if (st.screenshot) {
            myShotIdx = shotCursor;
            shotCursor += 1;
          }
          var shotEl = st.screenshot
            ? el(
                "button",
                {
                  type: "button",
                  className: "shot-frame",
                  "aria-label": "放大查看截图：" + st.title,
                  onClick: function () {
                    openLightbox(chShots, myShotIdx);
                  },
                },
                el("img", { src: st.screenshot, alt: st.title, loading: "lazy" }),
                el("span", { className: "shot-zoom-badge", text: "点击放大原图" })
              )
            : null;

          return el(
            "article",
            { className: "step-card" },
            el(
              "div",
              {},
              el(
                "div",
                { className: "step-badge-row" },
                el("span", { className: "step-num", text: String(sIdx + 1).padStart(2, "0") }),
                el("h3", { text: st.title })
              ),
              st.path ? el("div", { className: "step-path mono", text: st.path }) : null,
              el(
                "ul",
                { className: "step-bullets" },
                (st.bullets || []).map(function (b) {
                  return el("li", { text: b });
                })
              ),
              st.tip ? el("div", { className: "step-tip", text: "实战要点：" + st.tip }) : null
            ),
            shotEl
          );
        })
      )
    );

    var scenarioSec =
      ch.scenarioFacts && ch.scenarioFacts.length
        ? el(
            "section",
            { className: "scenario-box" },
            el("div", { style: { fontWeight: "700", fontSize: "14.5px" }, text: "本章演示数据与实战参数" }),
            el(
              "div",
              { className: "scenario-list" },
              ch.scenarioFacts.map(function (kv) {
                return el(
                  "div",
                  { className: "scenario-kv" },
                  el("div", { className: "scenario-k", text: kv.label }),
                  el("div", { className: "scenario-v", text: kv.value })
                );
              })
            )
          )
        : null;

    var pager = el(
      "nav",
      { className: "chapter-pager", "aria-label": "章节翻页" },
      prevCh
        ? el(
            "button",
            {
              type: "button",
              className: "pager-btn",
              onClick: function () {
                navigate("chapter", prevCh.id);
              },
            },
            el("span", { className: "pager-dir", text: "← 上一章" }),
            el("span", { className: "pager-title", text: prevCh.shortTitle })
          )
        : el("div"),
      nextCh
        ? el(
            "button",
            {
              type: "button",
              className: "pager-btn is-next",
              onClick: function () {
                navigate("chapter", nextCh.id);
              },
            },
            el("span", { className: "pager-dir", text: "下一章 →" }),
            el("span", { className: "pager-title", text: nextCh.shortTitle })
          )
        : el(
            "button",
            {
              type: "button",
              className: "pager-btn is-next",
              onClick: function () {
                navigate("overview");
              },
            },
            el("span", { className: "pager-dir", text: "全册查阅完毕" }),
            el("span", { className: "pager-title", text: "返回全景导览 →" })
          )
    );

    clearEl(host, header, theatre, highlights, stepsSection, scenarioSec, pager);
  }

  /* ---------- 视图 3：全部演示视频影院 ---------- */
  function renderCinema(host) {
    var allVideos = [];
    if (DATA.overviewVideo) {
      allVideos.push({
        id: "overview",
        chapterId: null,
        groupId: "desktop",
        badge: "全景预告片",
        title: "Data.O.G v" + DATA.version + " 全功能实景导览",
        desc: "一分钟纵览 macOS 桌面工作台、数据标准闭环、跨库比对、AI 探查与 Git 团队同步。",
        video: DATA.overviewVideo,
      });
    }
    DATA.chapters.forEach(function (ch) {
      if (!ch.video) return;
      allVideos.push({
        id: ch.id,
        chapterId: ch.id,
        groupId: ch.groupId,
        badge: ch.badge,
        title: ch.title,
        desc: ch.summary,
        video: ch.video,
      });
    });

    var filterDefs = [{ id: "all", label: "全部视频 (" + allVideos.length + ")" }].concat(
      DATA.groups.map(function (g) {
        return { id: g.id, label: g.title };
      })
    );

    var filtered =
      state.cinemaFilter === "all"
        ? allVideos
        : allVideos.filter(function (v) {
            return v.groupId === state.cinemaFilter;
          });

    var head = el(
      "header",
      { className: "chapter-header" },
      el("span", { className: "badge-pill", text: "实景高清配音演示库" }),
      el("h1", { style: { margin: "10px 0 6px", fontSize: "28px" }, text: "功能演示视频影院" }),
      el("p", {
        className: "chapter-summary",
        text: "全部 " + allVideos.length + " 支视频均基于启明商业银行真实活库实录，配备磁性低沉中文男声配音、PingFang 磨砂中文字幕与可点击跳播解说词。",
      })
    );

    var filters = el(
      "div",
      { className: "cinema-filters" },
      filterDefs.map(function (f) {
        return el("button", {
          type: "button",
          className: "filter-pill" + (state.cinemaFilter === f.id ? " is-active" : ""),
          text: f.label,
          onClick: function () {
            state.cinemaFilter = f.id;
            renderCinema(host);
          },
        });
      })
    );

    var grid = el(
      "div",
      { className: "cinema-grid" },
      filtered.map(function (item) {
        return el(
          "button",
          {
            type: "button",
            className: "video-card",
            onClick: function () {
              openCinemaModal(item);
            },
          },
          el(
            "div",
            { className: "video-thumb-wrap" },
            el("img", { src: item.video.poster || "", alt: item.title, loading: "lazy" }),
            el("span", { className: "video-play-circle" }, svgIcon("play", 22, true)),
            el("span", { className: "video-dur-chip", text: formatTime(item.video.duration) })
          ),
          el(
            "div",
            { className: "video-card-body" },
            el("span", { className: "badge-pill is-neutral", style: { alignSelf: "flex-start" }, text: item.badge }),
            el("div", { className: "video-card-title", text: item.title }),
            el("div", { className: "video-card-desc", text: item.desc })
          )
        );
      })
    );

    clearEl(host, head, filters, grid);
  }

  function renderMain() {
    var host = document.getElementById("wiki-content");
    if (!host) return;
    if (state.view === "chapter") renderChapter(host);
    else if (state.view === "cinema") renderCinema(host);
    else renderOverview(host);
  }

  /* ---------- 高清截图灯箱 ---------- */
  function openLightbox(items, idx) {
    if (!items || !items.length) return;
    state.lightboxItems = items;
    state.lightboxIndex = Math.max(0, Math.min(idx || 0, items.length - 1));
    syncLightbox();
    var dlg = document.getElementById("wiki-lightbox-dialog");
    if (dlg && !dlg.open) dlg.showModal();
  }

  function syncLightbox() {
    var item = state.lightboxItems[state.lightboxIndex];
    if (!item) return;
    var counter = document.getElementById("lightbox-counter");
    var cap = document.getElementById("lightbox-caption");
    var img = document.getElementById("lightbox-img");
    var desc = document.getElementById("lightbox-desc");
    if (counter) counter.textContent = state.lightboxIndex + 1 + " / " + state.lightboxItems.length;
    if (cap) cap.textContent = item.title;
    if (img) {
      img.src = item.src;
      img.alt = item.title;
    }
    if (desc) desc.textContent = item.desc || "";
  }

  /* ---------- 影院快速播放弹窗 ---------- */
  var activeCinemaVideo = null;
  function openCinemaModal(item) {
    var dlg = document.getElementById("wiki-cinema-dialog");
    var badgeEl = document.getElementById("cinema-modal-badge");
    var titleEl = document.getElementById("cinema-modal-title");
    var bodyEl = document.getElementById("cinema-modal-body");
    var gotoBtn = document.getElementById("btn-cinema-goto");
    if (!dlg || !bodyEl) return;

    if (badgeEl) badgeEl.textContent = item.badge;
    if (titleEl) titleEl.textContent = item.title;
    if (gotoBtn) {
      gotoBtn.hidden = !item.chapterId;
      gotoBtn.onclick = function () {
        closeCinemaModal();
        if (item.chapterId) navigate("chapter", item.chapterId);
      };
    }

    var built = buildVideoTheatre(item.video, null);
    activeCinemaVideo = built.video;
    clearEl(bodyEl, built.el);
    if (!dlg.open) dlg.showModal();
    built.video.play().catch(function () {});
  }

  function closeCinemaModal() {
    if (activeCinemaVideo) {
      try {
        activeCinemaVideo.pause();
      } catch (_e) {}
      activeCinemaVideo = null;
    }
    var dlg = document.getElementById("wiki-cinema-dialog");
    if (dlg && dlg.open) dlg.close();
  }

  /* ---------- Spotlight ⌘K 全局全文与字幕检索 ---------- */
  function buildSearchIndex() {
    var rows = [];
    DATA.chapters.forEach(function (ch) {
      rows.push({
        type: "章节",
        chapterId: ch.id,
        title: ch.title,
        text: ch.summary + " " + (ch.highlights || []).map(function (h) { return h.title + " " + h.desc; }).join(" "),
        seekSec: null,
        badge: ch.badge,
      });
      (ch.steps || []).forEach(function (st, idx) {
        rows.push({
          type: "步骤",
          chapterId: ch.id,
          title: ch.shortTitle + " · 步骤 " + (idx + 1) + " " + st.title,
          text: (st.path || "") + " " + (st.bullets || []).join(" ") + " " + (st.tip || ""),
          seekSec: null,
          badge: "实操步骤",
        });
      });
      if (ch.video && Array.isArray(ch.video.cues)) {
        ch.video.cues.forEach(function (cue) {
          rows.push({
            type: "字幕",
            chapterId: ch.id,
            title: ch.shortTitle + " · " + formatTime(cue.start),
            text: cue.text,
            seekSec: Number(cue.start) || 0,
            badge: "视频解说 " + formatTime(cue.start),
          });
        });
      }
    });
    return rows;
  }

  var searchIndex = buildSearchIndex();

  function renderSearchResults(query) {
    var box = document.getElementById("wiki-search-results");
    if (!box) return;
    var q = String(query || "").trim().toLowerCase();
    var hits = [];
    if (!q) {
      hits = DATA.chapters.slice(0, 8).map(function (ch) {
        return {
          chapterId: ch.id,
          title: ch.title,
          text: ch.summary,
          seekSec: null,
          badge: ch.badge,
        };
      });
    } else {
      for (var i = 0; i < searchIndex.length; i++) {
        var r = searchIndex[i];
        var hay = (r.title + " " + r.text + " " + r.badge).toLowerCase();
        if (hay.indexOf(q) !== -1) {
          hits.push(r);
          if (hits.length >= 24) break;
        }
      }
    }

    if (!hits.length) {
      clearEl(
        box,
        el("div", {
          style: { padding: "28px", textAlign: "center", color: "var(--text-muted)", fontSize: "13.5px" },
          text: "未找到与「" + query + "」匹配的章节、步骤或视频字幕。",
        })
      );
      return;
    }

    clearEl(
      box,
      hits.map(function (h) {
        return el(
          "button",
          {
            type: "button",
            className: "search-hit",
            onClick: function () {
              var dlg = document.getElementById("wiki-search-dialog");
              if (dlg && dlg.open) dlg.close();
              navigate("chapter", h.chapterId, h.seekSec);
            },
          },
          el(
            "div",
            { className: "search-hit-top" },
            el("span", { className: "search-hit-title", text: h.title }),
            el("span", { className: "badge-pill is-neutral", text: h.badge })
          ),
          el("span", { className: "search-hit-sub", text: h.text.slice(0, 120) })
        );
      })
    );
  }

  function openSearchDialog() {
    var dlg = document.getElementById("wiki-search-dialog");
    var inp = document.getElementById("wiki-search-input");
    if (!dlg) return;
    renderSearchResults(inp ? inp.value : "");
    if (!dlg.open) dlg.showModal();
    if (inp) {
      inp.focus();
      inp.select();
    }
  }

  /* ---------- 初始化与事件绑定 ---------- */
  function bootstrap() {
    loadPersisted();
    applyTheme(state.theme);

    var icoSearch = document.getElementById("icon-search");
    if (icoSearch) clearEl(icoSearch, svgIcon("search", 14));
    var icoSearchM = document.getElementById("icon-search-modal");
    if (icoSearchM) clearEl(icoSearchM, svgIcon("search", 17));
    var icoSidebar = document.getElementById("icon-sidebar-toggle");
    if (icoSidebar) clearEl(icoSidebar, svgIcon("menu", 16));

    // 当以内嵌平行模式通过 http(s)://127.0.0.1 访问时，显示「返回工作台」按钮
    var backBtn = document.getElementById("btn-back-workbench");
    if (backBtn && /^https?:$/i.test(window.location.protocol)) {
      backBtn.hidden = false;
      backBtn.addEventListener("click", function () {
        if (window.opener && !window.opener.closed) {
          try {
            window.opener.focus();
          } catch (_e) {}
          window.close();
        } else {
          window.location.href = "/";
        }
      });
    }

    document.getElementById("btn-wiki-home")?.addEventListener("click", function () {
      navigate("overview");
    });

    document.querySelectorAll("#topbar-seg .seg-btn").forEach(function (btn) {
      btn.addEventListener("click", function () {
        var targetView = btn.dataset.view;
        if (targetView === "chapter") {
          navigate("chapter", state.chapterId || (DATA.chapters[0] && DATA.chapters[0].id));
        } else {
          navigate(targetView);
        }
      });
    });

    document.getElementById("btn-sidebar-toggle")?.addEventListener("click", function () {
      var sb = document.getElementById("wiki-sidebar");
      if (sb) sb.classList.toggle("is-open");
    });

    document.getElementById("btn-theme")?.addEventListener("click", function () {
      applyTheme(state.theme === "dark" ? "light" : "dark");
    });

    document.getElementById("btn-spotlight")?.addEventListener("click", openSearchDialog);
    document.getElementById("btn-search-close")?.addEventListener("click", function () {
      var dlg = document.getElementById("wiki-search-dialog");
      if (dlg && dlg.open) dlg.close();
    });
    document.getElementById("wiki-search-input")?.addEventListener("input", function (e) {
      renderSearchResults(e.target.value);
    });

    document.getElementById("btn-lightbox-prev")?.addEventListener("click", function () {
      if (!state.lightboxItems.length) return;
      state.lightboxIndex = (state.lightboxIndex - 1 + state.lightboxItems.length) % state.lightboxItems.length;
      syncLightbox();
    });
    document.getElementById("btn-lightbox-next")?.addEventListener("click", function () {
      if (!state.lightboxItems.length) return;
      state.lightboxIndex = (state.lightboxIndex + 1) % state.lightboxItems.length;
      syncLightbox();
    });
    document.getElementById("btn-lightbox-close")?.addEventListener("click", function () {
      var dlg = document.getElementById("wiki-lightbox-dialog");
      if (dlg && dlg.open) dlg.close();
    });
    document.getElementById("btn-cinema-close")?.addEventListener("click", closeCinemaModal);
    document.getElementById("wiki-cinema-dialog")?.addEventListener("close", function () {
      if (activeCinemaVideo) {
        try {
          activeCinemaVideo.pause();
        } catch (_e) {}
        activeCinemaVideo = null;
      }
    });

    // 全局快捷键：⌘K / Ctrl+K 打开检索，灯箱左右切换
    document.addEventListener("keydown", function (e) {
      if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === "k") {
        e.preventDefault();
        openSearchDialog();
        return;
      }
      var lb = document.getElementById("wiki-lightbox-dialog");
      if (lb && lb.open) {
        if (e.key === "ArrowLeft") {
          state.lightboxIndex = (state.lightboxIndex - 1 + state.lightboxItems.length) % state.lightboxItems.length;
          syncLightbox();
        } else if (e.key === "ArrowRight") {
          state.lightboxIndex = (state.lightboxIndex + 1) % state.lightboxItems.length;
          syncLightbox();
        }
      }
    });

    // 解析初始 URL 哈希路由
    var initHash = String(window.location.hash || "").replace(/^#/, "");
    if (initHash === "cinema") {
      navigate("cinema");
    } else if (initHash && initHash !== "overview" && getChapter(initHash)?.id === initHash) {
      navigate("chapter", initHash);
    } else {
      navigate("overview");
    }
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", bootstrap, { once: true });
  } else {
    bootstrap();
  }
})();
