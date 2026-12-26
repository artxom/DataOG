/**
 * Data.O.G 桌面模块 3：数据标准 (StandardView)
 * 窗口顶栏通过 macOS 分段控制器整合三步递进闭环：
 * 1. 标准字典 -> 2. 落标绑定与贯标 -> 3. 贯标后代码调整
 * （原「跨环境比对」已独立升级为 Data.O.G v5.0 独立桌面应用「数据比对」）
 */

import { clearEl, el } from "../core/dom.js";
import { store } from "../core/state.js";
import { CodeAdjustView } from "./code_adjust_view.js";
import { StandardDictView } from "./standard_dict_view.js";
import { StandardMigratorView } from "./standard_migrator_view.js";

const MODE_LABELS = {
  dictionary: "1. 标准字典",
  migrator: "2. 落标绑定与贯标",
  code_adjust: "3. 贯标后代码调整",
};

const VALID_MODES = ["dictionary", "migrator", "code_adjust"];

export class StandardView {
  constructor() {
    this.mode = "dictionary"; // dictionary | migrator | code_adjust
    this.refreshHeader = null;
    this._dictPane = null;
    this._migratorPane = null;
    this._codeAdjustPane = null;

    this.root = el("div", {
      style: { flex: "1", minHeight: "0", display: "flex", flexDirection: "column", overflow: "hidden" },
    });
  }

  get dictPane() {
    if (!this._dictPane) {
      this._dictPane = new StandardDictView({
        onStateUpdate: () => this.refreshHeader?.(),
        onGoStep2: async () => {
          this.mode = "migrator";
          this.render();
          this.refreshHeader?.();
          await this.migratorPane.ensureLoaded();
        },
      });
    }
    return this._dictPane;
  }

  get migratorPane() {
    if (!this._migratorPane) {
      this._migratorPane = new StandardMigratorView({
        onStateUpdate: () => this.refreshHeader?.(),
        onGoCodeAdjust: async ({ tab = "sql", connectionId = "", sinceCheckpointId = "" } = {}) => {
          this.mode = "code_adjust";
          const pane = this.codeAdjustPane;
          if (tab === "sql" || tab === "xml") {
            pane.activeTab = tab;
          }
          if (connectionId !== undefined) {
            pane.connectionFilter = connectionId || "";
          }
          pane.checkpointFilter = sinceCheckpointId ? String(sinceCheckpointId) : "";
          this.render();
          this.refreshHeader?.();
          await pane.refreshOnActivate();
        },
      });
    }
    return this._migratorPane;
  }

  get codeAdjustPane() {
    if (!this._codeAdjustPane) {
      this._codeAdjustPane = new CodeAdjustView({
        onStateUpdate: () => this.refreshHeader?.(),
      });
    }
    return this._codeAdjustPane;
  }

  destroy() {
    this._dictPane?.destroy?.();
    this._migratorPane?.destroy?.();
    this._codeAdjustPane?.destroy?.();
    this._dictPane = null;
    this._migratorPane = null;
    this._codeAdjustPane = null;
  }

  getHeaderParts() {
    store.setAppSummary("standard", MODE_LABELS[this.mode] || "数据标准");

    const center = el(
      "div",
      { className: "seg-group" },
      [
        { id: "dictionary", label: "1. 标准字典" },
        { id: "migrator", label: "2. 落标绑定与贯标" },
        { id: "code_adjust", label: "3. 贯标后代码调整" },
      ].map((tab) =>
        el("button", {
          type: "button",
          className: `seg-btn ${this.mode === tab.id ? "is-active" : ""}`,
          text: tab.label,
          onClick: async () => {
            this.mode = tab.id;
            this.render();
            this.refreshHeader?.();
            if (this.mode === "dictionary") await this.dictPane.ensureLoaded();
            else if (this.mode === "migrator") await this.migratorPane.refreshOnActivate();
            else await this.codeAdjustPane.refreshOnActivate();
          },
        })
      )
    );

    const right =
      this.mode === "dictionary"
        ? this.dictPane.renderHeaderActions()
        : this.mode === "migrator"
        ? this.migratorPane.renderHeaderActions()
        : this.codeAdjustPane.renderHeaderActions();

    return { center, right };
  }

  async mount(container, context = null, refreshHeader = null) {
    this.refreshHeader = refreshHeader;
    if (context?.mode === "comparator") {
      store.openApp("comparator", { tableKey: context?.tableKey || "" });
      return;
    }
    if (context?.mode && VALID_MODES.includes(context.mode)) {
      this.mode = context.mode;
    } else if (!context?.mode && (store.state.standardDictSummary?.total_count || 0) === 0) {
      this.mode = "dictionary";
    }
    const rawTargetTab = context?.tab || context?.subMode;
    const targetTab =
      rawTargetTab === "sql" || rawTargetTab === "sql_rewrite"
        ? "sql"
        : rawTargetTab === "xml" || rawTargetTab === "xml_rewrite"
        ? "xml"
        : "";
    if (this.mode === "code_adjust" && targetTab) {
      this.codeAdjustPane.activeTab = targetTab;
    }
    if (this.mode === "migrator" && context?.subMode === "queue") {
      this.migratorPane.subMode = "queue";
    }

    clearEl(container, this.root);
    this.render();
    this.refreshHeader?.();

    if (this.mode === "dictionary") {
      await this.dictPane.ensureLoaded();
    } else if (this.mode === "migrator") {
      await this.migratorPane.ensureLoaded();
    } else {
      await this.codeAdjustPane.ensureLoaded();
    }
  }

  _getActivePane() {
    if (this.mode === "dictionary") return this.dictPane;
    if (this.mode === "migrator") return this.migratorPane;
    return this.codeAdjustPane;
  }

  onShortcutSave(e) {
    return this._getActivePane()?.onShortcutSave?.(e);
  }

  onShortcutEscape(e) {
    return this._getActivePane()?.onShortcutEscape?.(e) ?? false;
  }

  onShortcutRun(e) {
    return this._getActivePane()?.onShortcutRun?.(e) ?? false;
  }

  onShortcutFocusSearch(e) {
    return this._getActivePane()?.onShortcutFocusSearch?.(e) ?? false;
  }

  onShortcutRefresh(e) {
    return this._getActivePane()?.onShortcutRefresh?.(e) ?? false;
  }

  getShortcutHints() {
    return this._getActivePane()?.getShortcutHints?.() || [];
  }

  render() {
    let targetPane = null;
    if (this.mode === "dictionary") {
      this.dictPane.render();
      targetPane = this.dictPane;
    } else if (this.mode === "migrator") {
      this.migratorPane.render();
      targetPane = this.migratorPane;
    } else {
      this.codeAdjustPane.render();
      targetPane = this.codeAdjustPane;
    }
    if (targetPane && (this.root.children.length !== 1 || this.root.children[0] !== targetPane.root)) {
      clearEl(this.root, targetPane.root);
    }
  }
}
