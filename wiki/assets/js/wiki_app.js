/**
 * Data.O.G 功能操作手册与演示中心交互引擎 (wiki_app.js)
 *
 * 设计要点：
 * 1. 经典独立脚本（非 ES Module），100% 兼容离线 file:// 双击直开与 FastAPI /wiki/ 同源访问；
 * 2. 严格零 XSS：全部节点通过安全 DOM 工厂构建，禁用不安全 HTML 注入与阻塞弹窗；
 * 3. 结构：1 支全景导览串讲 + 6 支核心应用串讲 + 3 支官方插件串讲 + 16 章分步操作轨迹微视频；
 * 4. 完整支持：视口自动播放/暂停、点击暂停/重播、灯箱放大逐帧查看、分段与字幕点击跳播、⌘K 全局检索与深浅主题切换。
 */
(function () {
  "use strict";

  var DATA = window.DATAOG_WIKI_DATA || {
    version: "5.1.2",
    groups: [],
    apps: [],
    sandbox: [],
    overviewVideo: null,
    videos: [],
    chapters: [],
  };

  var ICONS = {
    search: "M21 21l-4.35-4.35M10.5 18a7.5 7.5 0 1 1 0-15 7.5 7.5 0 0 1 0 15z",
    menu: "M4 6h16M4 12h16M4 18h16",
    sun: "M12 3v2m0 14v2m9-9h-2M5 12H3m15.36-6.36l-1.42 1.42M7.05 16.95l-1.41 1.41m12.72 0l-1.42-1.41M7.05 7.05L5.64 5.64M12 8a4 4 0 1 0 0 8 4 4 0 0 0 0-8z",
    moon: "M21 12.79A9 9 0 1 1 11.21 3 7 7 0 0 0 21 12.79z",
    play: "M8 5v14l11-7z",
    pause: "M7 5h3v14H7V5zm7 0h3v14h-3V5z",
    replay: "M3 12a9 9 0 1 0 3-6.7L3 8m0-5v5h5",
    expand: "M15 3h6v6M9 21H3v-6M21 3l-7 7M3 21l7-7",
    settings: "M12 15a3 3 0 1 0 0-6 3 3 0 0 0 0 6zm7.4-2.1a7.8 7.8 0 0 0 0-1.8l2-1.5-2-3.4-2.3.9a7.6 7.6 0 0 0-1.6-.9L15 3.7h-4l-.5 2.5a7.6 7.6 0 0 0-1.6.9l-2.3-.9-2 3.4 2 1.5a7.8 7.8 0 0 0 0 1.8l-2 1.5 2 3.4 2.3-.9a7.6 7.6 0 0 0 1.6.9l.5 2.5h4l.5-2.5a7.6 7.6 0 0 0 1.6-.9l2.3.9 2-3.4-2-1.5z",
    compass: "M12 22a10 10 0 1 0 0-20 10 10 0 0 0 0 20zm3.8-13.8l-2.1 5.7-5.7 2.1 2.1-5.7 5.7-2.1z",
    layers: "M12 2L2 7l10 5 10-5-10-5zM2 17l10 5 10-5M2 12l10 5 10-5",
    swap: "M3 5a2 2 0 0 1 2-2h4a2 2 0 0 1 2 2v14a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V5zm10 0a2 2 0 0 1 2-2h4a2 2 0 0 1 2 2v14a2 2 0 0 1-2 2h-4a2 2 0 0 1-2-2V5z",
    globe: "M12 2a10 10 0 1 0 0 20 10 10 0 0 0 0-20zM2 12h20M12 2a15.3 15.3 0 0 1 4 10 15.3 15.3 0 0 1-4 10 15.3 15.3 0 0 1-4-10 15.3 15.3 0 0 1 4-10z",
    sparkles: "M12 3l1.8 4.6L18.5 9l-4.7 1.4L12 15l-1.8-4.6L5.5 9l4.7-1.4L12 3zm6.5 11l.9 2.1 2.1.9-2.1.9-.9 2.1-.9-2.1-2.1-.9 2.1-.9.9-2.1z",
    wrench: "M14.7 6.3a1 1 0 0 0 0 1.4l1.6 1.6a1 1 0 0 0 1.4 0l3.77-3.77a6 6 0 0 1-7.94 7.94l-6.91 6.91a2.12 2.12 0 0 1-3-3l6.91-6.91a6 6 0 0 1 7.94-7.94l-3.76 3.76z",
    transfer: "M7 16V4m0 0L3 8m4-4l4 4m6 0v12m0 0l4-4m-4 4l-4-4",
    table: "M3 5a2 2 0 0 1 2-2h14a2 2 0 0 1 2 2v14a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V5zm0 5h18M9 10v11",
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
  };

  var clipObserver = null;

  function resetClipObserver() {
    if (clipObserver) {
      try {
        clipObserver.disconnect();
      } catch (_e) {}
      clipObserver = null;
    }
    if (typeof IntersectionObserver !== "function") return;
    clipObserver = new IntersectionObserver(
      function (entries) {
        entries.forEach(function (entry) {
          var v = entry.target;
          if (!v || v.tagName !== "VIDEO") return;
          if (v.dataset.userPaused === "1") return;
          if (entry.isIntersecting) {
            v.play().catch(function () {});
          } else {
            try {
              v.pause();
            } catch (_e) {}
          }
        });
      },
      { threshold: 0.25 }
    );
  }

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

  function getWalkthroughVideo(videoId) {
    var list = Array.isArray(DATA.videos) ? DATA.videos : [];
    for (var i = 0; i < list.length; i++) {
      if (list[i].id === videoId) return list[i];
    }
    return null;
  }

  function findSceneTime(videoObj, sceneLabel) {
    if (!videoObj || !Array.isArray(videoObj.chapters) || !sceneLabel) return 0;
    for (var i = 0; i < videoObj.chapters.length; i++) {
      if (videoObj.chapters[i].label === sceneLabel) {
        return Number(videoObj.chapters[i].time) || 0;
      }
    }
    return 0;
  }

  /* ---------- 导航与哈希同步 ---------- */
  function navigate(view, chapterId) {
    state.view = view;
    if (chapterId) {
      state.chapterId = chapterId;
      saveVisited(chapterId);
    }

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

    var videoCount = Array.isArray(DATA.videos) ? DATA.videos.length : 0;
    var nodes = [];
    nodes.push(
      el(
        "div",
        { className: "nav-group" },
        el("div", { className: "nav-group-title", text: "快速开始" }),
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
          el("span", { className: "nav-label", text: "全景导览与上手路径" }),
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
          el("span", { className: "nav-label", text: "全部场景串讲视频" }),
          el("span", { className: "nav-dur", text: String(videoCount) + " 支" })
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
        var stepCount = (ch.steps || []).length;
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
            el("span", { className: "nav-dur", text: String(stepCount) + " 步" })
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
          el("span", { text: "阅读进度" }),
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

  /* ---------- 构建交互式串讲视频剧院组件（全景页 & 影院弹窗复用） ---------- */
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
      { className: "theatre-card", "aria-label": "场景串讲视频与同步文稿" },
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
            el("span", { className: "theatre-voice-tag", text: "分段速览 · 点击标签或右侧文稿直达对应步骤" }),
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
          el("span", { className: "transcript-title", text: "讲解文稿" }),
          el("span", { className: "transcript-hint", text: "点任意句跳播" })
        ),
        transcriptList
      )
    );

    return { el: card, video: vid };
  }

  /* ---------- 构建静音循环步骤操作微视频卡片 ---------- */
  function buildStepClipPlayer(step, lightboxList, myIdx) {
    var clip = step.clip;
    if (!clip || !clip.src) return null;

    var frame = el("div", { className: "clip-frame" });
    var vid = el("video", {
      className: "clip-video",
      muted: true,
      loop: true,
      playsinline: true,
      preload: "metadata",
      poster: clip.poster || "",
      src: clip.src,
    });
    vid.muted = true;
    vid.loop = true;

    var liveLabel = el("span", { text: "操作演示 · 循环中" });
    var livePill = el(
      "span",
      { className: "clip-live-pill" },
      el("span", { className: "clip-live-dot" }),
      liveLabel
    );

    var progBar = el("div", { className: "clip-progress-bar" });
    var progTrack = el("div", { className: "clip-progress-track" }, progBar);

    var pauseBtnLabel = el("span", { text: "暂停" });
    var pauseBtnIcon = el("span", {}, svgIcon("pause", 12, true));

    function syncPauseUI() {
      var paused = vid.paused;
      frame.classList.toggle("is-paused", paused);
      liveLabel.textContent = paused ? "已暂停 · 点击继续" : "操作演示 · 循环中";
      pauseBtnLabel.textContent = paused ? "继续" : "暂停";
      clearEl(pauseBtnIcon, svgIcon(paused ? "play" : "pause", 12, true));
    }

    function togglePlay() {
      if (vid.paused) {
        vid.dataset.userPaused = "0";
        vid.play().catch(function () {});
      } else {
        vid.dataset.userPaused = "1";
        vid.pause();
      }
      syncPauseUI();
    }

    vid.addEventListener("play", syncPauseUI);
    vid.addEventListener("pause", syncPauseUI);
    vid.addEventListener("timeupdate", function () {
      var d = vid.duration || clip.duration || 0;
      if (d > 0) {
        var pct = Math.min(100, Math.max(0, (vid.currentTime / d) * 100));
        progBar.style.width = pct.toFixed(1) + "%";
      }
    });

    var stage = el(
      "div",
      {
        className: "clip-stage",
        title: "点击暂停或继续播放",
        onClick: togglePlay,
      },
      vid,
      livePill,
      progTrack
    );

    var toolbar = el(
      "div",
      { className: "clip-toolbar" },
      el(
        "div",
        { className: "clip-toolbar-left" },
        el(
          "button",
          {
            type: "button",
            className: "clip-ctrl-btn",
            onClick: togglePlay,
          },
          pauseBtnIcon,
          pauseBtnLabel
        ),
        el(
          "button",
          {
            type: "button",
            className: "clip-ctrl-btn",
            onClick: function () {
              vid.dataset.userPaused = "0";
              vid.currentTime = 0;
              vid.play().catch(function () {});
              syncPauseUI();
            },
          },
          svgIcon("replay", 12),
          el("span", { text: "重播" })
        ),
        el("span", {
          className: "clip-dur-text",
          text: clip.duration ? clip.duration.toFixed(1) + "s" : "",
        })
      ),
      el(
        "div",
        { className: "clip-toolbar-right" },
        el(
          "button",
          {
            type: "button",
            className: "clip-ctrl-btn is-primary",
            onClick: function () {
              openLightbox(lightboxList, myIdx);
            },
          },
          svgIcon("expand", 12),
          el("span", { text: "放大细看" })
        )
      )
    );

    frame.appendChild(stage);
    frame.appendChild(toolbar);

    if (clipObserver) {
      clipObserver.observe(vid);
    } else {
      vid.play().catch(function () {});
    }

    return frame;
  }

  /* ---------- 视图 1：全景导览 ---------- */
  function renderOverview(host) {
    var ov = DATA.overviewVideo;
    var allVideos = Array.isArray(DATA.videos) ? DATA.videos : [];
    var totalClips = 0;
    var totalSec = 0;
    allVideos.forEach(function (v) {
      totalSec += Number(v.duration || 0);
    });
    DATA.chapters.forEach(function (ch) {
      totalClips += (ch.steps || []).filter(function (s) {
        return Boolean(s.clip && s.clip.src);
      }).length;
    });
    var totalMin = Math.max(1, Math.round(totalSec / 60));

    var coreApps = (DATA.apps || []).filter(function (a) {
      return a.category !== "plugin";
    });
    var pluginApps = (DATA.apps || []).filter(function (a) {
      return a.category === "plugin";
    });

    function buildAppCard(app) {
      var appVid = getWalkthroughVideo(app.videoId);
      return el(
        "article",
        { className: "app-card" + (app.category === "plugin" ? " is-plugin" : "") },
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
            { style: { minWidth: "0", flex: "1" } },
            el(
              "div",
              { className: "app-card-title-row" },
              el("span", { className: "app-card-title", text: app.title }),
              app.pluginVersion
                ? el("span", { className: "app-card-ver mono", text: app.pluginVersion })
                : null
            ),
            el("div", { className: "app-card-sub", text: app.subtitle })
          )
        ),
        appVid
          ? el(
              "button",
              {
                type: "button",
                className: "app-watch-btn",
                onClick: function () {
                  openCinemaModal(appVid, 0);
                },
              },
              el(
                "span",
                { className: "app-watch-btn-left" },
                svgIcon("play", 13, true),
                el("span", { text: app.category === "plugin" ? "观看插件串讲" : "观看应用串讲" })
              ),
              el("span", { className: "mono", style: { fontSize: "11px" }, text: formatTime(appVid.duration) })
            )
          : null,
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
              el("span", { className: "nav-dur", text: String((ch.steps || []).length) + " 步" })
            );
          })
        )
      );
    }

    var hero = el(
      "section",
      { className: "hero-card", style: { gridTemplateColumns: "1fr", gap: "18px" } },
      el(
        "div",
        { className: "hero-copy" },
        el("span", { className: "badge-pill", text: "国发银行实战操作手册" }),
        el("h1", { text: "Data.O.G v" + DATA.version + " 全功能操作手册" }),
        el("p", {
          className: "hero-lead",
          text:
            "围绕国发银行多引擎数仓迁移场景，完整覆盖 " +
            coreApps.length +
            " 大核心应用与 " +
            pluginApps.length +
            " 款官方扩展插件。可先观看全景导览了解整体衔接，再按需切入各模块串讲视频或 " +
            DATA.chapters.length +
            " 章分步操作演示。",
        }),
        el(
          "div",
          { className: "hero-metrics", style: { gridTemplateColumns: "repeat(auto-fit, minmax(170px, 1fr))" } },
          el("div", { className: "metric-chip" }, el("div", { className: "metric-val", text: String(allVideos.length) + " 支" }), el("div", { className: "metric-lbl", text: "核心应用与插件串讲视频" })),
          el("div", { className: "metric-chip" }, el("div", { className: "metric-val", text: String(totalClips) + " 段" }), el("div", { className: "metric-lbl", text: "分步操作轨迹微视频" })),
          el("div", { className: "metric-chip" }, el("div", { className: "metric-val", text: "约 " + totalMin + " 分钟" }), el("div", { className: "metric-lbl", text: "全套场景串讲总时长" })),
          el("div", { className: "metric-chip" }, el("div", { className: "metric-val", text: "离线直开" }), el("div", { className: "metric-lbl", text: "断网可查 · 支持 ⌘K 检索" }))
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
            el("span", { text: "从第 01 章开始查阅 →" })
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
            el("span", { text: "浏览全部 " + allVideos.length + " 支串讲视频" })
          )
        )
      )
    );

    var overviewTheatre = ov
      ? el(
          "section",
          { className: "overview-theatre-wrap" },
          el(
            "div",
            { className: "section-heading", style: { marginTop: "28px" } },
            el("h2", { text: "全景导览：国发银行数据治理全流程与插件体系" }),
            el("span", { text: "约 " + formatTime(ov.duration) + " · 覆盖六大核心应用与三款官方扩展插件" })
          ),
          buildVideoTheatre(ov, null).el
        )
      : null;

    var appMatrix = el(
      "section",
      {},
      el(
        "div",
        { className: "section-heading" },
        el("h2", { text: "六大核心应用" }),
        el("span", { text: "各模块均配专题串讲视频与分步操作微视频" })
      ),
      el("div", { className: "app-matrix" }, coreApps.map(buildAppCard))
    );

    var pluginMatrix = pluginApps.length
      ? el(
          "section",
          {},
          el(
            "div",
            { className: "section-heading" },
            el("h2", { text: "官方扩展插件" }),
            el("span", { text: "基于 4.0 Plugin SDK 构建，按需安装并平权共享工作台数据源与 AI 能力" })
          ),
          el("div", { className: "app-matrix is-plugins" }, pluginApps.map(buildAppCard))
        )
      : null;

    var sandboxSec = el(
      "section",
      {},
      el(
        "div",
        { className: "section-heading" },
        el("h2", { text: "演示环境基线：国发银行多引擎数仓项目" }),
        el("span", { text: "全部实景录制均运行于真实三引擎数据库与离线大模型网关" })
      ),
      el(
        "div",
        { className: "sandbox-card" },
        el(
          "div",
          { className: "sandbox-grid", style: { marginTop: "0" } },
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

    clearEl(host, hero, overviewTheatre, appMatrix, pluginMatrix, sandboxSec);
  }

  /* ---------- 视图 2：具体功能操作页（通俗案例 + 静音循环微视频） ---------- */
  function renderChapter(host) {
    resetClipObserver();
    var ch = getChapter(state.chapterId);
    if (!ch) {
      renderOverview(host);
      return;
    }

    var idx = getChapterIndex(ch.id);
    var prevCh = idx > 0 ? DATA.chapters[idx - 1] : null;
    var nextCh = idx < DATA.chapters.length - 1 ? DATA.chapters[idx + 1] : null;
    var appVid = getWalkthroughVideo(ch.appVideoId);
    var jumpSec = appVid ? findSceneTime(appVid, ch.appVideoScene) : 0;

    var chClips = [];
    (ch.steps || []).forEach(function (st, sIdx) {
      if (st.clip && st.clip.src) {
        chClips.push({
          kind: "video",
          src: st.clip.src,
          poster: st.clip.poster || "",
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
          text: String(chClips.length) + " 段操作轨迹演示",
        })
      ),
      el("div", { className: "chapter-title-row" }, el("h1", { text: ch.title })),
      el("p", { className: "chapter-summary", text: ch.summary })
    );

    var appVideoBanner = appVid
      ? el(
          "section",
          { className: "chapter-video-banner" },
          el(
            "div",
            { className: "chapter-video-banner-left" },
            el("span", { className: "chapter-video-icon" }, svgIcon("play", 16, true)),
            el(
              "div",
              {},
              el("div", { className: "chapter-video-title", text: "对应专题串讲：「" + appVid.shortTitle + "」完整演示" }),
              el("div", {
                className: "chapter-video-sub",
                text: "全长 " + formatTime(appVid.duration) + (jumpSec > 0 ? " · 点击将自动定位至本节 (" + formatTime(jumpSec) + ")" : ""),
              })
            )
          ),
          el(
            "button",
            {
              type: "button",
              className: "primary-btn-sm",
              onClick: function () {
                openCinemaModal(appVid, jumpSec);
              },
            },
            svgIcon("play", 13, true),
            el("span", { text: "播放本节串讲" })
          )
        )
      : null;

    var caseCard = ch.caseStory
      ? el(
          "section",
          { className: "case-story-card" },
          el("span", { className: "case-story-label", text: "国发银行案例" }),
          el("p", { className: "case-story-text", text: ch.caseStory })
        )
      : null;

    var clipCursor = 0;
    var stepsSection = el(
      "section",
      {},
      el(
        "div",
        { className: "section-heading", style: { marginTop: "24px" } },
        el("h2", { text: "分步操作指南" }),
        el("span", { text: "右侧微视频自动循环演示鼠标轨迹与界面反馈，支持暂停、重播与灯箱放大" })
      ),
      el(
        "div",
        { className: "steps-stack" },
        (ch.steps || []).map(function (st, sIdx) {
          var myIdx = -1;
          if (st.clip && st.clip.src) {
            myIdx = clipCursor;
            clipCursor += 1;
          }
          var mediaEl = myIdx >= 0 ? buildStepClipPlayer(st, chClips, myIdx) : null;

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
              st.tip ? el("div", { className: "step-tip", text: "要点：" + st.tip }) : null
            ),
            mediaEl
          );
        })
      )
    );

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
            el("span", { className: "pager-dir", text: "全册浏览完毕" }),
            el("span", { className: "pager-title", text: "返回全景导览 →" })
          )
    );

    clearEl(host, header, appVideoBanner, caseCard, stepsSection, pager);
  }

  /* ---------- 视图 3：场景串讲视频影院（全景 + 核心应用 + 官方插件） ---------- */
  function renderCinema(host) {
    var allVideos = Array.isArray(DATA.videos) ? DATA.videos : [];
    var coreCount = allVideos.filter(function (v) {
      return (v.category || (v.id === "vid-overview" ? "overview" : "core")) === "core";
    }).length;
    var pluginCount = allVideos.filter(function (v) {
      return v.category === "plugin";
    }).length;

    var filterDefs = [
      { id: "all", label: "全部串讲 (" + allVideos.length + ")" },
      { id: "overview", label: "全景导览" },
      { id: "core", label: "核心应用 (" + coreCount + ")" },
    ];
    if (pluginCount > 0) {
      filterDefs.push({ id: "plugin", label: "官方插件 (" + pluginCount + ")" });
    }

    var filtered =
      state.cinemaFilter === "all"
        ? allVideos
        : allVideos.filter(function (v) {
            var cat = v.category || (v.id === "vid-overview" ? "overview" : "core");
            return cat === state.cinemaFilter;
          });

    var head = el(
      "header",
      { className: "chapter-header" },
      el("span", { className: "badge-pill", text: "场景串讲合集" }),
      el("h1", { style: { margin: "10px 0 6px", fontSize: "28px" }, text: "功能演示视频影院" }),
      el("p", {
        className: "chapter-summary",
        text: "共 " + allVideos.length + " 支串讲视频，涵盖全景导览、" + coreCount + " 大核心应用与 " + pluginCount + " 款官方插件。播放时可随时调倍速，点击右侧同步文稿直接跳转对应画面。",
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
              openCinemaModal(item, 0);
            },
          },
          el(
            "div",
            { className: "video-thumb-wrap" },
            el("img", { src: item.poster || "", alt: item.title, loading: "lazy" }),
            el("span", { className: "video-play-circle" }, svgIcon("play", 22, true)),
            el("span", { className: "video-dur-chip", text: formatTime(item.duration) })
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
    resetClipObserver();
    if (state.view === "chapter") renderChapter(host);
    else if (state.view === "cinema") renderCinema(host);
    else renderOverview(host);
  }

  /* ---------- 灯箱弹窗（支持高清微视频与静态图） ---------- */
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
    var vid = document.getElementById("lightbox-video");
    var desc = document.getElementById("lightbox-desc");
    if (counter) counter.textContent = state.lightboxIndex + 1 + " / " + state.lightboxItems.length;
    if (cap) cap.textContent = item.title;
    if (desc) desc.textContent = item.desc || "";

    if (item.kind === "video" && vid) {
      if (img) img.hidden = true;
      vid.hidden = false;
      vid.poster = item.poster || "";
      vid.src = item.src;
      vid.currentTime = 0;
      vid.play().catch(function () {});
    } else if (img) {
      if (vid) {
        try {
          vid.pause();
        } catch (_e) {}
        vid.hidden = true;
      }
      img.hidden = false;
      img.src = item.src;
      img.alt = item.title;
    }
  }

  function closeLightbox() {
    var vid = document.getElementById("lightbox-video");
    if (vid) {
      try {
        vid.pause();
      } catch (_e) {}
    }
    var dlg = document.getElementById("wiki-lightbox-dialog");
    if (dlg && dlg.open) dlg.close();
  }

  /* ---------- 串讲影院快速播放弹窗 ---------- */
  var activeCinemaVideo = null;
  function openCinemaModal(item, seekSec) {
    var dlg = document.getElementById("wiki-cinema-dialog");
    var badgeEl = document.getElementById("cinema-modal-badge");
    var titleEl = document.getElementById("cinema-modal-title");
    var bodyEl = document.getElementById("cinema-modal-body");
    var gotoBtn = document.getElementById("btn-cinema-goto");
    if (!dlg || !bodyEl) return;

    if (badgeEl) badgeEl.textContent = item.badge || "场景串讲";
    if (titleEl) titleEl.textContent = item.title || "";
    var targetChapterId = item.firstChapterId || null;
    if (gotoBtn) {
      gotoBtn.hidden = !targetChapterId;
      gotoBtn.onclick = function () {
        closeCinemaModal();
        if (targetChapterId) navigate("chapter", targetChapterId);
      };
    }

    var built = buildVideoTheatre(item, typeof seekSec === "number" && seekSec > 0 ? seekSec : null);
    activeCinemaVideo = built.video;
    clearEl(bodyEl, built.el);
    if (!dlg.open) dlg.showModal();
    if (!(typeof seekSec === "number" && seekSec > 0)) {
      built.video.play().catch(function () {});
    }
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

  /* ---------- Spotlight ⌘K 全局全文与文稿检索 ---------- */
  function buildSearchIndex() {
    var rows = [];
    DATA.chapters.forEach(function (ch) {
      rows.push({
        type: "章节",
        chapterId: ch.id,
        videoObj: null,
        title: ch.title,
        text: (ch.summary || "") + " " + (ch.caseStory || ""),
        seekSec: null,
        badge: ch.badge,
      });
      (ch.steps || []).forEach(function (st, idx) {
        rows.push({
          type: "步骤",
          chapterId: ch.id,
          videoObj: null,
          title: ch.shortTitle + " · 步骤 " + (idx + 1) + " " + st.title,
          text: (st.path || "") + " " + (st.bullets || []).join(" ") + " " + (st.tip || ""),
          seekSec: null,
          badge: "操作步骤",
        });
      });
    });

    (DATA.videos || []).forEach(function (vid) {
      (vid.cues || []).forEach(function (cue) {
        rows.push({
          type: "文稿",
          chapterId: null,
          videoObj: vid,
          title: vid.shortTitle + " · " + formatTime(cue.start),
          text: cue.text,
          seekSec: Number(cue.start) || 0,
          badge: "串讲 " + formatTime(cue.start),
        });
      });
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
          videoObj: null,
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
          text: "未找到与「" + query + "」匹配的章节、操作步骤或串讲文稿。",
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
              if (h.videoObj) {
                openCinemaModal(h.videoObj, h.seekSec || 0);
              } else if (h.chapterId) {
                navigate("chapter", h.chapterId);
              }
            },
          },
          el(
            "div",
            { className: "search-hit-top" },
            el("span", { className: "search-hit-title", text: h.title }),
            el("span", { className: "badge-pill is-neutral", text: h.badge })
          ),
          el("span", { className: "search-hit-sub", text: (h.text || "").slice(0, 120) })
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
    document.getElementById("btn-lightbox-close")?.addEventListener("click", closeLightbox);
    document.getElementById("wiki-lightbox-dialog")?.addEventListener("close", function () {
      var vid = document.getElementById("lightbox-video");
      if (vid) {
        try {
          vid.pause();
        } catch (_e) {}
      }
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

    window.addEventListener("hashchange", function () {
      parseHashRoute();
    });

    function parseHashRoute() {
      var initHash = String(window.location.hash || "").replace(/^#/, "");
      if (initHash.indexOf("chapter/") === 0) {
        initHash = initHash.slice("chapter/".length);
      }
      if (initHash === "cinema") {
        navigate("cinema");
      } else if (initHash && initHash !== "overview" && getChapter(initHash)?.id === initHash) {
        navigate("chapter", initHash);
      } else {
        navigate("overview");
      }
    }

    parseHashRoute();
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", bootstrap, { once: true });
  } else {
    bootstrap();
  }
})();
