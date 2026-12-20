/**
 * 组件部署平台多页签适配层（/deploy/ Vue SPA，2026-12-14 页签化改造）
 *
 * 页签模型（去重/LRU/六类操作/上限钳制/持久化/菜单禁用态）统一由共享内核
 * /static/js/tabs-core.js 提供（与备份灾备平台同源同份、共用上限配置）；
 * 本文件只负责 SPA 渲染适配：
 *   - 页签条 DOM（静态标记在 index.html）+ 右键菜单 + 工具栏下拉
 *   - render 钩子回调 Vue（window.DEPLOY_TAB_HOOKS）：v-show 保活视图，
 *     任务进度按任务 ID 独立页签（progress-view 组件自管 WS）
 *   - URL hash 深链（#/wizard、#/progress/<id>）+ sessionStorage F5 恢复
 *
 * 首页（部署向导 wizard）为固定页签：不可关闭，「关闭所有」后回到首页。
 */
(function () {
  "use strict";

  var tabBar = document.getElementById("tabBar");
  if (!window.TabCore || !window.DEPLOY_TAB_HOOKS) {
    // 内核缺失（独立部署等降级场景）：隐藏页签条，Vue 侧回退经典单页切换
    if (tabBar) tabBar.style.display = "none";
    return;
  }
  var H = window.DEPLOY_TAB_HOOKS;
  var HOME_KEY = "wizard";
  var SS_STATE = "pgdeploy-tabs-state-v1";
  var PROGRESS_PREFIX = "progress:";

  var scrollBox = document.getElementById("tabScroll");
  var ctxMenu = document.getElementById("tabCtx");
  var menu = document.getElementById("tabMenu");
  var menuBtn = document.getElementById("tabMenuBtn");
  var refreshBtn = document.getElementById("tabRefreshBtn");
  var countEl = document.getElementById("tabCount");
  var maxInput = document.getElementById("tabMaxInput");
  var maxSave = document.getElementById("tabMaxSave");
  var maxRow = document.getElementById("tabMaxRow");
  if (!scrollBox) return;

  var ctxTab = null;

  function validKey(key) {
    return typeof key === "string" &&
      (/^(wizard|status|teardown|history|bundle|tune)$/.test(key) ||
       /^progress:[A-Za-z0-9_-]+$/.test(key));
  }
  function syncOpened() {
    H.setOpened(mgr.tabs.map(function (t) { return t.key; }));
  }

  /* ---------------- 页签 DOM ---------------- */
  function renderTabEl(tab, front) {
    var el = document.createElement("div");
    el.className = "tab-item";
    el.setAttribute("role", "tab");
    el.setAttribute("data-key", tab.key);
    el.title = tab.title;
    el.innerHTML =
      (tab.pinned ? '<i class="tab-ico">⌂</i>' : "") +
      '<span class="tab-label"></span>' +
      (tab.pinned ? "" :
        '<button type="button" class="tab-close" tabindex="-1" aria-label="关闭">×</button>');
    el.querySelector(".tab-label").textContent = tab.title;
    el.addEventListener("click", function (e) {
      if (e.target.closest && e.target.closest(".tab-close")) { mgr.close(tab); return; }
      mgr.activate(tab);
    });
    el.addEventListener("mousedown", function (e) {
      if (e.button === 1 && mgr.closable(tab)) { e.preventDefault(); mgr.close(tab); }
    });
    el.addEventListener("contextmenu", function (e) {
      e.preventDefault();
      openCtx(tab, e.clientX, e.clientY);
    });
    if (front) scrollBox.insertBefore(el, scrollBox.firstChild);
    else scrollBox.appendChild(el);
    tab.el = el;
  }
  function refreshTabEl(tab) {
    if (!tab.el) return;
    tab.el.title = tab.title;
    var lab = tab.el.querySelector(".tab-label");
    if (lab) lab.textContent = tab.title;
  }
  function renderCount() {
    if (countEl) countEl.textContent = mgr.tabs.length + " / " + mgr.getMax();
  }

  /* ---------------- 共享内核管理器 ---------------- */
  var mgr = window.TabCore.createManager({
    homeKey: HOME_KEY, homeTitle: H.title(HOME_KEY), sessionKey: SS_STATE,
    titleFor: function (key) { return H.title(key); },
    validateKey: validKey,
    onFull: function (max) { alert("页签数已达上限（" + max + "）"); },
    afterActivate: function (tab) {
      if (tab.el && tab.el.scrollIntoView) {
        tab.el.scrollIntoView({ block: "nearest", inline: "nearest" });
      }
      syncHash(tab);
    },
    onChange: function () {
      renderCount();
      if (menu.classList.contains("show")) syncMenuState();
    },
    render: {
      create: function (tab, restored, front) { renderTabEl(tab, front); syncOpened(); },
      destroy: function (tab) {
        if (tab.el) { tab.el.remove(); tab.el = null; }
        syncOpened();   // Vue 移除视图：进度组件卸载即断 WS
      },
      activate: function (tab, on) {
        if (tab.el) tab.el.classList.toggle("active", on);
        if (on) H.setActive(tab.key);
      },
      refresh: function (tab) { H.refresh(tab.key); },
      rename: refreshTabEl
    }
  });

  function open(key) { mgr.open(key, H.title(key)); }

  /* ---------------- URL 深链 ---------------- */
  function syncHash(tab) {
    try {
      history.replaceState(null, "", location.pathname + "#" + encodeURIComponent(tab.key));
    } catch (e) { /* 隐私模式 */ }
  }

  /* ---------------- 右键上下文菜单 ---------------- */
  var CTX_META = [
    { act: "refresh", icon: "⟳", label: "刷新页签" },
    { act: "close", icon: "×", label: "关闭当前" },
    { act: "left", icon: "←", label: "关闭左侧" },
    { act: "right", icon: "→", label: "关闭右侧" },
    { act: "others", icon: "–", label: "关闭其他" },
    { act: "all", icon: "⤫", label: "关闭所有" }
  ];
  function openCtx(tab, x, y) {
    ctxTab = tab;
    var dis = mgr.ctxState(tab);
    ctxMenu.innerHTML = CTX_META.map(function (it) {
      return '<button type="button" class="tab-menu-item" data-act="' + it.act + '"' +
        (dis[it.act] ? " disabled" : "") + '><i class="mi">' + it.icon + "</i>" +
        "<span>" + it.label + "</span></button>";
    }).join("");
    ctxMenu.classList.add("show");
    var r = ctxMenu.getBoundingClientRect();
    ctxMenu.style.left = Math.max(4, Math.min(x, window.innerWidth - r.width - 8)) + "px";
    ctxMenu.style.top = Math.max(4, Math.min(y, window.innerHeight - r.height - 8)) + "px";
  }
  function hideCtx() { ctxMenu.classList.remove("show"); ctxTab = null; }
  ctxMenu.addEventListener("click", function (e) {
    var btn = e.target.closest ? e.target.closest(".tab-menu-item[data-act]") : null;
    if (!btn || btn.disabled) return;
    mgr.runAct(btn.getAttribute("data-act"), ctxTab);
    hideCtx();
  });

  /* ---------------- 工具栏下拉菜单 ---------------- */
  function syncMenuState() {
    var tab = mgr.activeTab();
    if (!tab) return;
    var dis = mgr.ctxState(tab);
    menu.querySelectorAll(".tab-menu-item[data-act]").forEach(function (btn) {
      btn.disabled = !!dis[btn.getAttribute("data-act")];
    });
    if (maxInput) maxInput.value = String(mgr.getMax());
  }
  function hideMenu() { menu.classList.remove("show"); }
  menuBtn.addEventListener("click", function (e) {
    e.stopPropagation();
    hideCtx();
    var show = !menu.classList.contains("show");
    menu.classList.toggle("show", show);
    if (show) syncMenuState();
  });
  menu.addEventListener("click", function (e) {
    var btn = e.target.closest ? e.target.closest(".tab-menu-item[data-act]") : null;
    if (!btn || btn.disabled) return;
    mgr.runAct(btn.getAttribute("data-act"), mgr.activeTab());
    hideMenu();
  });
  if (maxRow) maxRow.addEventListener("click", function (e) { e.stopPropagation(); });
  function applyMax(v) {
    v = mgr.setMax(v);
    if (maxInput) maxInput.value = String(v);
  }
  if (maxSave) maxSave.addEventListener("click", function () {
    applyMax(maxInput ? maxInput.value : window.TabCore.DEFAULT_MAX);
    hideMenu();
  });
  if (maxInput) maxInput.addEventListener("keydown", function (e) {
    if (e.key === "Enter") { applyMax(maxInput.value); hideMenu(); }
  });
  if (refreshBtn) refreshBtn.addEventListener("click", function () {
    mgr.runAct("refresh", mgr.activeTab());
  });

  /* ---------------- 全局事件 ---------------- */
  document.addEventListener("click", function (e) {
    if (ctxMenu.classList.contains("show") && !ctxMenu.contains(e.target)) hideCtx();
    if (menu.classList.contains("show") &&
        !menu.contains(e.target) && e.target !== menuBtn &&
        !(menuBtn.contains && menuBtn.contains(e.target))) hideMenu();
  });
  document.addEventListener("keydown", function (e) {
    if (e.key === "Escape") { hideCtx(); hideMenu(); }
  });
  window.addEventListener("resize", function () { hideCtx(); hideMenu(); });
  window.addEventListener("blur", function () { hideCtx(); hideMenu(); });

  // 页签条：纵向滚轮 → 横向滚动（页签多时不换行）
  scrollBox.addEventListener("wheel", function (e) {
    if (Math.abs(e.deltaY) > Math.abs(e.deltaX)) {
      e.preventDefault();
      scrollBox.scrollLeft += e.deltaY;
    }
  }, { passive: false });

  // 浏览器前进/后退 / 手工改 hash → 激活对应页签
  window.addEventListener("hashchange", function () {
    if (location.hash.length <= 1) return;
    var k;
    try { k = decodeURIComponent(location.hash.slice(1)); } catch (e) { return; }
    var act = mgr.activeTab();
    if (act && act.key === k) return;
    if (validKey(k)) open(k);
  });

  /* Vue 侧 / 外部调用入口 */
  window.DEPLOY_TABS = {
    open: open,
    rename: function (key, title) { mgr.rename(mgr.find(key), title); },
    refresh: function () { mgr.runAct("refresh", mgr.activeTab()); },
    closeAll: function () { mgr.closeAll(); }
  };

  /* ---------------- 恢复（F5 / 深链） ---------------- */
  var saved = null;
  try { saved = JSON.parse(sessionStorage.getItem(SS_STATE) || "null"); }
  catch (e) { saved = null; }
  var target = null;
  if (location.hash.length > 1) {
    try { target = decodeURIComponent(location.hash.slice(1)); } catch (e) {}
  }
  if (!validKey(target)) target = null;
  mgr.restore(saved, target);
})();