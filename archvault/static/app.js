"use strict";

const SOURCE_META = {
  pacman: { label: "Pacman", color: "#4f739e", badge: "badge-pacman" },
  aur: { label: "Yay / AUR", color: "#52918a", badge: "badge-aur" },
  flatpak: { label: "Flatpak", color: "#727ba8", badge: "badge-flatpak" },
  cargo: { label: "Cargo", color: "#b57553", badge: "badge-toolchain" },
  uv: { label: "uv tool", color: "#b0934f", badge: "badge-toolchain" },
  pipx: { label: "pipx", color: "#9e6d84", badge: "badge-toolchain" },
  npm: { label: "npm global", color: "#ae6161", badge: "badge-toolchain" },
  go: { label: "Go bin", color: "#578b9c", badge: "badge-toolchain" },
  bin: { label: "Bin Folders", color: "#5b8f6b", badge: "badge-bin" },
  opt: { label: "Opt Dirs", color: "#829456", badge: "badge-bin" },
  desktop: { label: "Desktop Apps", color: "#856fa1", badge: "badge-bin" },
};

const state = {
  view: "overview",
  inventory: null,
  history: null,
  settings: {
    default_bin_dir: "~/.local/bin",
    trash_on_remove: true,
    ui_scale_mode: "auto",
    ui_scale: 1.0,
  },
  systemScale: {
    display_scale: 1.0,
    text_scale: 1.0,
    main_scale: 1.0,
    auto_app_scale: 1.0,
    effective_scale: 1.0,
    desktop_runtime: Boolean(window.__archvaultDesktop),
    source: "default",
  },
  pkgFilter: "all",
  pkgQuery: "",
  pkgSort: { key: "name", dir: "asc" },
  pkgLimit: 180,
  binQuery: "",
  binSort: { key: "name", dir: "asc" },
  historyQuery: "",
  historyAction: "all",
  activeDetailItem: null,
  renameTargetBin: null,
  iconTargetBin: null,
  iconModalDesktopFile: "",
  iconSuggestions: [],
  iconRev: 1,
};

const collator = new Intl.Collator(undefined, { numeric: true, sensitivity: "base" });

function el(tag, attrs = {}, children = []) {
  const node = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs)) {
    if (v === null || v === undefined || v === false) continue;
    if (k === "class") node.className = v;
    else if (k === "text") node.textContent = String(v);
    else if (k === "dataset") Object.assign(node.dataset, v);
    else if (k.startsWith("on") && typeof v === "function") node.addEventListener(k.slice(2).toLowerCase(), v);
    else if (v === true) node.setAttribute(k, "");
    else node.setAttribute(k, String(v));
  }
  for (const child of Array.isArray(children) ? children : [children]) {
    if (child === null || child === undefined || child === false) continue;
    node.append(typeof child === "string" ? document.createTextNode(child) : child);
  }
  return node;
}

function svgEl(tag, attrs = {}, children = []) {
  const node = document.createElementNS("http://www.w3.org/2000/svg", tag);
  for (const [k, v] of Object.entries(attrs)) {
    if (v !== null && v !== undefined) node.setAttribute(k, String(v));
  }
  for (const child of Array.isArray(children) ? children : [children]) {
    if (child) node.append(child);
  }
  return node;
}

function formatBytes(bytes) {
  const n = Number(bytes || 0);
  if (!n || n <= 0) return "—";
  const units = ["B", "KiB", "MiB", "GiB", "TiB"];
  let idx = 0;
  let val = n;
  while (val >= 1024 && idx < units.length - 1) {
    val /= 1024;
    idx += 1;
  }
  return `${val >= 100 || idx === 0 ? val.toFixed(0) : val.toFixed(1)} ${units[idx]}`;
}

function formatDate(iso) {
  if (!iso) return "—";
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return iso.slice(0, 16).replace("T", " ");
  return d.toLocaleDateString(undefined, { year: "numeric", month: "short", day: "numeric" });
}

async function apiJson(url, opts = {}) {
  const res = await fetch(url, opts);
  const data = await res.json().catch(() => ({}));
  if (!res.ok) {
    throw new Error(data.error || `Request failed (${res.status})`);
  }
  return data;
}

const ICON_FILE_EXT_RE = /\.(svgz?|png|jpe?g|webp|ico|xpm)$/i;

function isIconFilePath(path) {
  return ICON_FILE_EXT_RE.test(String(path || "").trim());
}

function iconApiUrl(spec) {
  return `/api/icon?spec=${encodeURIComponent(spec)}&rev=${state.iconRev}`;
}

function renderIconIntoBox(boxEl, spec, fallbackText = "⌘") {
  if (!boxEl) return;
  const clean = String(spec || "").trim();
  if (!clean) {
    boxEl.replaceChildren(document.createTextNode(fallbackText));
    return;
  }
  const img = el("img", { src: iconApiUrl(clean), alt: "" });
  img.addEventListener("error", () => {
    boxEl.replaceChildren(document.createTextNode(fallbackText));
  });
  boxEl.replaceChildren(img);
}

function makeRowIconEl(spec, labelName) {
  const clean = String(spec || "").trim();
  const fallbackChar = (String(labelName || "?").trim()[0] || "⌘").toUpperCase();
  const fallback = el("span", { class: "bin-row-icon-fallback", "aria-hidden": "true", text: fallbackChar });
  if (!clean || clean === "application-x-executable") {
    return fallback;
  }
  const img = el("img", {
    class: "bin-row-icon",
    src: iconApiUrl(clean),
    alt: "",
    width: 26,
    height: 26,
    loading: "lazy",
  });
  img.addEventListener("error", () => img.replaceWith(fallback));
  return img;
}

async function uploadIconFile(file) {
  const fd = new FormData();
  fd.append("file", file);
  const res = await apiJson("/api/bin/upload-icon", { method: "POST", body: fd });
  return res.path;
}

async function pickOrUploadIcon(fileInputEl) {
  const res = await apiJson("/api/system/pick-path", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ mode: "icon" }),
  });
  if (res.path) return res.path;
  if (res.available === false && fileInputEl) {
    fileInputEl.value = "";
    fileInputEl.click();
  }
  return "";
}

function wireIconDropTarget(targetEl, onIconPath) {
  if (!targetEl) return;
  targetEl.addEventListener("dragover", (e) => {
    e.preventDefault();
    targetEl.classList.add("is-dragover");
  });
  targetEl.addEventListener("dragleave", () => targetEl.classList.remove("is-dragover"));
  targetEl.addEventListener("drop", async (e) => {
    e.preventDefault();
    targetEl.classList.remove("is-dragover");
    const file = e.dataTransfer?.files?.[0];
    if (!file) return;
    try {
      const stagedPath = await uploadIconFile(file);
      onIconPath(stagedPath, file.name);
    } catch (err) {
      showToast(err.message, "error");
    }
  });
}

function renderIconCandidateChips(container, entries, currentVal, onSelect) {
  if (!container) return;
  if (!entries?.length) {
    container.hidden = true;
    container.replaceChildren();
    return;
  }
  container.hidden = false;
  const activeSpec = String(currentVal || "").trim();
  container.replaceChildren(
    ...entries.map((entry) => {
      const spec = typeof entry === "string" ? entry : entry.abs_path;
      const label = typeof entry === "string" ? entry : entry.name;
      const img = el("img", { src: iconApiUrl(spec), alt: "", width: 18, height: 18 });
      img.addEventListener("error", () => {
        img.hidden = true;
      });
      return el("button", {
        type: "button",
        class: "icon-cand-chip",
        title: typeof entry === "string" ? entry : entry.rel_path || entry.abs_path,
        "aria-pressed": activeSpec === spec ? "true" : "false",
        onClick: () => onSelect(spec),
      }, [img, el("span", { text: label })]);
    })
  );
}

async function loadIconSuggestions() {
  try {
    const res = await apiJson("/api/icon/suggestions");
    const icons = res.icons || [];
    state.iconSuggestions = icons;
    const dl = document.getElementById("icon-theme-suggestions");
    if (dl) {
      dl.replaceChildren(...icons.map((name) => el("option", { value: name })));
    }
  } catch {
    // Non-fatal
  }
}

// ---------- Persistent Toast Notifications (popover="manual" + live region fallback) ----------
function showToast(message, variant = "info", durationMs = 4500, { dedupeKey = null } = {}) {
  const region = document.getElementById("toast-region");
  const openModal = document.querySelector("dialog:modal");
  if (openModal) {
    // Do not surface toasts behind modal dialogs; announce after or silently skip if modal active
    setTimeout(() => {
      if (!document.querySelector("dialog:modal")) showToast(message, variant, durationMs, { dedupeKey });
    }, 600);
    return;
  }

  if (dedupeKey) {
    for (const prev of region.querySelectorAll(`[data-toast-key="${dedupeKey}"]`)) {
      prev.remove();
    }
  }

  const toast = el("div", {
    class: `toast-item toast-${variant}`,
    popover: "manual",
    dataset: dedupeKey ? { toastKey: dedupeKey } : {},
  });
  const msgSpan = el("span", { text: message });
  const closeBtn = el("button", {
    type: "button",
    class: "btn btn-ghost btn-sm btn-icon",
    "aria-label": "Dismiss notification",
    text: "✕",
    onClick: () => closeToast(toast),
  });
  toast.append(msgSpan, closeBtn);
  region.append(toast);

  try {
    toast.showPopover();
  } catch {
    toast.classList.add(":popover-open");
  }

  const announcer = document.getElementById("sr-announcer");
  if ("ariaNotify" in Document.prototype && typeof document.ariaNotify === "function") {
    document.ariaNotify(message);
  } else {
    announcer.textContent = message;
  }

  let timer = setTimeout(() => {
    if (!toast.matches(":focus-within")) closeToast(toast);
  }, durationMs);

  toast.addEventListener("focusout", () => {
    clearTimeout(timer);
    timer = setTimeout(() => {
      if (!toast.matches(":focus-within")) closeToast(toast);
    }, 2000);
  });
}

function closeToast(toast) {
  if (!toast.isConnected) return;
  try {
    toast.hidePopover();
  } catch {
    toast.classList.remove(":popover-open");
  }
  setTimeout(() => toast.remove(), 220);
}

// ---------- Dialog Fallback & Reset ----------
function openModalDialog(dialog) {
  dialog.returnValue = "";
  if (!dialog.open) dialog.showModal();
}

function setupDialogFallbacks() {
  if (!("closedBy" in HTMLDialogElement.prototype)) {
    for (const dialog of document.querySelectorAll('dialog[closedby="any"]')) {
      let pressedOutside = false;
      const isOutside = (e) => {
        const r = dialog.getBoundingClientRect();
        return e.clientX < r.left || e.clientX > r.right || e.clientY < r.top || e.clientY > r.bottom;
      };
      dialog.addEventListener("pointerdown", (e) => {
        pressedOutside = isOutside(e);
      });
      dialog.addEventListener("pointerup", (e) => {
        if (pressedOutside && isOutside(e)) dialog.close("");
      });
    }
  }
}

// ---------- Form Validation Sync (:user-invalid + aria-invalid) ----------
function setupFormValidationSync() {
  const announcer = document.getElementById("sr-announcer");
  let announceTimer;
  const linkError = (input, shown) => {
    const errId = input.dataset.error;
    if (!errId) return;
    const ids = (input.getAttribute("aria-describedby") || "")
      .split(/\s+/)
      .filter((id) => id && id !== errId);
    if (shown) ids.push(errId);
    if (ids.length) input.setAttribute("aria-describedby", ids.join(" "));
    else input.removeAttribute("aria-describedby");
  };

  const sync = (input, announce = false) => {
    if (!input.matches?.("input, select, textarea")) return;
    const invalid = input.matches(":user-invalid") || input.classList.contains("user-invalid-fallback");
    input.setAttribute("aria-invalid", invalid ? "true" : "false");
    linkError(input, invalid);
    if (invalid && announce && input.dataset.error) {
      const errEl = document.getElementById(input.dataset.error);
      if (errEl) {
        clearTimeout(announceTimer);
        announceTimer = setTimeout(() => {
          announcer.textContent = errEl.textContent.trim();
        }, 400);
      }
    }
  };

  document.querySelectorAll("input, select, textarea").forEach((inp) => sync(inp, false));
  document.addEventListener("blur", (e) => sync(e.target, true), true);
  document.addEventListener("input", (e) => {
    if (e.target.hasAttribute("aria-invalid")) sync(e.target, false);
  });
  document.addEventListener("invalid", (e) => sync(e.target, false), true);
}

// ---------- Theme Switcher (3-state: System, Dark, Light) ----------
function setupThemeControl() {
  const mql = window.matchMedia("(prefers-color-scheme: dark)");
  const meta = document.querySelector('meta[name="color-scheme"]');
  const sysBtn = document.getElementById("theme-btn-system");

  const updateUI = () => {
    let stored = null;
    try {
      stored = localStorage.getItem("color-scheme");
    } catch {}
    const currentMode = stored === "light" || stored === "dark" ? stored : "system";
    if (meta) meta.content = currentMode === "system" ? "light dark" : currentMode;
    sysBtn.textContent = `System (${mql.matches ? "Dark" : "Light"})`;
    for (const btn of document.querySelectorAll("[data-theme-choice]")) {
      btn.setAttribute("aria-pressed", btn.dataset.themeChoice === currentMode ? "true" : "false");
    }
  };

  for (const btn of document.querySelectorAll("[data-theme-choice]")) {
    btn.addEventListener("click", () => {
      const choice = btn.dataset.themeChoice;
      try {
        if (choice === "system") localStorage.removeItem("color-scheme");
        else localStorage.setItem("color-scheme", choice);
      } catch {}
      updateUI();
    });
  }

  mql.addEventListener("change", updateUI);
  window.addEventListener("storage", (e) => {
    if (e.key === "color-scheme") updateUI();
  });
  updateUI();
}

// ---------- UI Scale Controller (Auto/System + Manual + Shortcuts) ----------
const MIN_UI_SCALE = 0.7;
const MAX_UI_SCALE = 2.0;

function clampUiScale(val) {
  const n = Number(val);
  if (!Number.isFinite(n)) return 1.0;
  return Math.round(Math.max(MIN_UI_SCALE, Math.min(MAX_UI_SCALE, n)) * 100) / 100;
}

function isDesktopRuntime() {
  return Boolean(window.__archvaultDesktop || state.systemScale?.desktop_runtime);
}

function getEffectiveUiScale() {
  if (state.settings.ui_scale_mode === "manual") {
    return clampUiScale(state.settings.ui_scale);
  }
  return clampUiScale(state.systemScale?.auto_app_scale ?? 1.0);
}

function syncScaleSliderVisual(slider, pctValue) {
  if (!slider) return;
  slider.value = String(pctValue);
  slider.setAttribute("aria-valuetext", `${pctValue}%`);
  slider.style.setProperty("--attr-min", slider.min || "70");
  slider.style.setProperty("--attr-max", slider.max || "200");
  slider.style.setProperty("--control-value", String(pctValue));
}

function applyScaleToClient() {
  const mode = state.settings.ui_scale_mode === "manual" ? "manual" : "auto";
  const effective = getEffectiveUiScale();
  if (isDesktopRuntime()) {
    document.documentElement.style.fontSize = "";
  } else if (mode === "auto" && Math.abs(effective - 1.0) < 0.005) {
    document.documentElement.style.fontSize = "";
  } else {
    document.documentElement.style.fontSize = `${Math.round(effective * 100)}%`;
  }
}

function syncScaleUI() {
  const mode = state.settings.ui_scale_mode === "manual" ? "manual" : "auto";
  const manualScale = clampUiScale(state.settings.ui_scale);
  const sysMain = Number(state.systemScale?.main_scale || 1.0);
  const sysDisp = Number(state.systemScale?.display_scale || 1.0);
  const sysText = Number(state.systemScale?.text_scale || 1.0);
  const effective = getEffectiveUiScale();
  const effectivePct = Math.round(effective * 100);
  const mainPct = Math.round(sysMain * 100);
  const dispPct = Math.round(sysDisp * 100);
  const textPct = Math.round(sysText * 100);

  const autoBtn = document.getElementById("scale-btn-auto");
  if (autoBtn) {
    autoBtn.textContent = `Auto (System ${mainPct}%)`;
    autoBtn.setAttribute("aria-pressed", mode === "auto" ? "true" : "false");
  }

  for (const btn of document.querySelectorAll("[data-scale-preset]")) {
    const presetVal = clampUiScale(btn.dataset.scalePreset);
    const active = mode === "manual" && Math.abs(manualScale - presetVal) < 0.015;
    btn.setAttribute("aria-pressed", active ? "true" : "false");
  }

  const slider = document.getElementById("setting-ui-scale-range");
  const out = document.getElementById("setting-ui-scale-value");
  const hint = document.getElementById("setting-ui-scale-hint");
  const displayPct = mode === "manual" ? Math.round(manualScale * 100) : effectivePct;
  syncScaleSliderVisual(slider, displayPct);
  if (out) out.textContent = `${displayPct}%`;
  if (hint) {
    hint.textContent =
      mode === "auto"
        ? `Following main system scale: ${mainPct}% (Display ${dispPct}% · Text ${textPct}%). Shortcuts: Ctrl + / Ctrl - / Ctrl 0`
        : `Manual scale: ${displayPct}% (Main system scale: ${mainPct}%). Shortcuts: Ctrl + / Ctrl - / Ctrl 0`;
  }
}

async function setScalePreference(mode, scaleValue, { persist = true, announce = false } = {}) {
  const cleanMode = mode === "manual" ? "manual" : "auto";
  const cleanScale = clampUiScale(scaleValue ?? state.settings.ui_scale ?? 1.0);
  state.settings.ui_scale_mode = cleanMode;
  state.settings.ui_scale = cleanScale;
  try {
    localStorage.setItem("ui-scale-mode", cleanMode);
    localStorage.setItem("ui-scale", String(cleanScale));
  } catch {}

  applyScaleToClient();
  syncScaleUI();

  if (announce) {
    const label =
      cleanMode === "auto"
        ? `UI scale: Auto (System ${Math.round((state.systemScale?.main_scale || 1.0) * 100)}%)`
        : `UI scale: ${Math.round(cleanScale * 100)}%`;
    showToast(label, "info", 2200, { dedupeKey: "ui-scale" });
  }

  if (persist) {
    try {
      const updated = await apiJson("/api/settings", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ ui_scale_mode: cleanMode, ui_scale: cleanScale }),
      });
      state.settings = { ...state.settings, ...updated };
    } catch (err) {
      showToast(`Failed saving UI scale: ${err.message}`, "error");
    }
  }
}

function stepUiScale(delta) {
  const base = getEffectiveUiScale();
  const next = clampUiScale(Math.round((base + delta) * 20) / 20);
  setScalePreference("manual", next, { persist: true, announce: true });
}

function resetUiScale() {
  setScalePreference("auto", state.systemScale?.auto_app_scale || 1.0, { persist: true, announce: true });
}

async function refreshSystemScale() {
  try {
    const info = await apiJson("/api/system/scale");
    state.systemScale = info;
    applyScaleToClient();
    syncScaleUI();
  } catch {
    // Non-fatal during startup or background refresh
  }
}

function setupScaleControl() {
  const autoBtn = document.getElementById("scale-btn-auto");
  const resetBtn = document.getElementById("btn-scale-reset");
  const slider = document.getElementById("setting-ui-scale-range");
  const out = document.getElementById("setting-ui-scale-value");

  // Restore cached local scale immediately when opening in browser mode
  try {
    const savedMode = localStorage.getItem("ui-scale-mode");
    const savedVal = parseFloat(localStorage.getItem("ui-scale") || "1");
    if (savedMode === "auto" || savedMode === "manual") {
      state.settings.ui_scale_mode = savedMode;
    }
    if (Number.isFinite(savedVal)) {
      state.settings.ui_scale = clampUiScale(savedVal);
    }
  } catch {}

  if (autoBtn) {
    autoBtn.addEventListener("click", () => {
      setScalePreference("auto", state.settings.ui_scale || 1.0, { persist: true, announce: false });
    });
  }
  if (resetBtn) {
    resetBtn.addEventListener("click", () => {
      setScalePreference("auto", state.settings.ui_scale || 1.0, { persist: true, announce: false });
    });
  }
  for (const btn of document.querySelectorAll("[data-scale-preset]")) {
    btn.addEventListener("click", () => {
      setScalePreference("manual", clampUiScale(btn.dataset.scalePreset), { persist: true, announce: false });
    });
  }

  if (slider) {
    slider.addEventListener("input", () => {
      const pct = Number(slider.value);
      syncScaleSliderVisual(slider, pct);
      if (out) out.textContent = `${pct}%`;
    });
    slider.addEventListener("change", () => {
      const pct = Number(slider.value);
      setScalePreference("manual", pct / 100, { persist: true, announce: false });
    });
  }

  window.archvaultStepScale = (delta) => stepUiScale(Number(delta));
  window.archvaultResetScale = () => resetUiScale();
  window.archvaultOnSystemScaleChanged = (info) => {
    if (info && typeof info === "object") {
      state.systemScale = { ...state.systemScale, ...info };
      applyScaleToClient();
      syncScaleUI();
    }
  };

  document.addEventListener("keydown", (e) => {
    if (isDesktopRuntime()) return;
    if (!(e.ctrlKey || e.metaKey) || e.altKey) return;
    if (e.key === "+" || e.key === "=" || e.code === "Equal" || e.code === "NumpadAdd") {
      e.preventDefault();
      stepUiScale(0.1);
    } else if (e.key === "-" || e.key === "_" || e.code === "Minus" || e.code === "NumpadSubtract") {
      e.preventDefault();
      stepUiScale(-0.1);
    } else if (e.key === "0" || e.code === "Digit0" || e.code === "Numpad0") {
      e.preventDefault();
      resetUiScale();
    }
  });

  window.addEventListener("focus", () => {
    if (!isDesktopRuntime() && state.settings.ui_scale_mode === "auto") {
      refreshSystemScale();
    }
  });
  document.addEventListener("visibilitychange", () => {
    if (!document.hidden && !isDesktopRuntime() && state.settings.ui_scale_mode === "auto") {
      refreshSystemScale();
    }
  });
  window.addEventListener("storage", (e) => {
    if (e.key === "ui-scale-mode" || e.key === "ui-scale") {
      try {
        state.settings.ui_scale_mode = localStorage.getItem("ui-scale-mode") === "manual" ? "manual" : "auto";
        state.settings.ui_scale = clampUiScale(localStorage.getItem("ui-scale") || 1.0);
      } catch {}
      applyScaleToClient();
      syncScaleUI();
    }
  });

  applyScaleToClient();
  syncScaleUI();
}

// ---------- Navigation ----------
const VIEW_TITLES = {
  overview: ["Overview & Visuals", "Unified inventory across Pacman, Yay/AUR, Flatpak, Toolchains, Bin & Curl"],
  packages: ["All Apps & Packages", "Browse, inspect dependencies, and uninstall from any Arch Linux source"],
  curl: ["Curl Studio", "Install from curl URLs, GitHub releases, or audited install scripts straight into bin"],
  bin: ["Bin Manager", "Drop any local binary, AppImage, script, or archive directly into ~/.local/bin or /usr/local/bin"],
  history: ["Download & Uninstall Tracking", "Combined timeline from /var/log/pacman.log, ArchVault installs, and snapshot diffs"],
  settings: ["Settings & Sources", "Configure default bin folder, custom watched directories, theme, and updates"],
};

function switchView(viewName) {
  state.view = viewName;
  for (const btn of document.querySelectorAll(".nav-btn[data-view]")) {
    if (btn.dataset.view === viewName) btn.setAttribute("aria-current", "page");
    else btn.removeAttribute("aria-current");
  }
  for (const panel of document.querySelectorAll(".view-panel")) {
    panel.hidden = panel.id !== `view-${viewName}`;
  }
  const [title, sub] = VIEW_TITLES[viewName] || ["ArchVault", ""];
  document.getElementById("page-title").textContent = title;
  document.getElementById("page-subtitle").textContent = sub;

  if (viewName === "history") loadHistory();
}

// ---------- Data Loading ----------
async function loadInventory(refresh = false, { silent = false } = {}) {
  try {
    const data = await apiJson(`/api/inventory${refresh ? "?refresh=1" : ""}`);
    state.inventory = data;
    state.settings = { ...state.settings, ...(data.settings || {}) };
    if (data.system_scale) {
      state.systemScale = data.system_scale;
    }
    syncSettingsUI();
    renderAllViews();
    if (refresh && !silent) showToast("All sources rescanned.", "success");
  } catch (err) {
    showToast(`Failed scanning packages: ${err.message}`, "error");
  }
}

async function loadHistory() {
  try {
    const data = await apiJson("/api/history?limit=800");
    state.history = data;
    renderTimelineChart();
    renderHistoryView();
  } catch (err) {
    showToast(`Failed loading history: ${err.message}`, "error");
  }
}

async function refreshAppState({ silent = true } = {}) {
  await Promise.all([
    loadInventory(true, { silent }),
    loadHistory(),
  ]);
}

function syncSettingsUI() {
  const defBin = state.settings.default_bin_dir || "~/.local/bin";
  const displayDefault = defBin.includes("/usr/local/bin") ? "/usr/local/bin" : "~/.local/bin";
  document.getElementById("sidebar-bin-default").textContent = `Default bin: ${displayDefault}`;

  const binSel = document.getElementById("bin-target-dir");
  if (binSel) binSel.value = displayDefault;
  const setSel = document.getElementById("setting-default-bin");
  if (setSel) setSel.value = displayDefault;
  const trashChk = document.getElementById("setting-trash-remove");
  if (trashChk) trashChk.checked = Boolean(state.settings.trash_on_remove);

  try {
    localStorage.setItem("ui-scale-mode", state.settings.ui_scale_mode === "manual" ? "manual" : "auto");
    localStorage.setItem("ui-scale", String(clampUiScale(state.settings.ui_scale)));
  } catch {}
  applyScaleToClient();
  syncScaleUI();
}

function renderAllViews() {
  if (!state.inventory) return;
  const items = state.inventory.items || [];
  if (state.activeDetailItem) {
    state.activeDetailItem = items.find((i) => i.id === state.activeDetailItem.id) || null;
  }
  document.getElementById("nav-count-packages").textContent = String(items.length);
  document.getElementById("nav-count-bin").textContent = String(items.filter((i) => i.source === "bin").length);

  renderOverview();
  renderPackagesView();
  renderBinView();
  renderCustomSourcesList();
}

// ---------- View 1: Overview & Visuals ----------
function renderOverview() {
  const { items, summary } = state.inventory;
  const bySourceMap = Object.fromEntries((summary.by_source || []).map((s) => [s.source, s]));
  const pacCount = bySourceMap.pacman?.count || 0;
  const aurCount = bySourceMap.aur?.count || 0;
  const flatpakCount = bySourceMap.flatpak?.count || 0;
  const toolCount = ["cargo", "uv", "pipx", "npm", "go"].reduce((acc, k) => acc + (bySourceMap[k]?.count || 0), 0);
  const binOptCount = ["bin", "opt", "desktop"].reduce((acc, k) => acc + (bySourceMap[k]?.count || 0), 0);
  const issues = summary.health_issues || [];
  const orphanCount = summary.pacman_reasons?.orphan || 0;

  const kpiGrid = document.getElementById("kpi-grid");
  kpiGrid.replaceChildren(
    makeKpiCard("Total Installed", String(summary.total_items), formatBytes(summary.total_bytes) + " total tracked footprint", () => {
      state.pkgFilter = "all";
      switchView("packages");
      renderPackagesView();
    }),
    makeKpiCard("Pacman Official", String(pacCount), `${summary.pacman_reasons?.explicit || 0} explicit · ${summary.pacman_reasons?.dependency || 0} deps`, () => {
      state.pkgFilter = "pacman";
      switchView("packages");
      renderPackagesView();
    }),
    makeKpiCard("Yay / AUR", String(aurCount), formatBytes(bySourceMap.aur?.size_bytes || 0), () => {
      state.pkgFilter = "aur";
      switchView("packages");
      renderPackagesView();
    }),
    makeKpiCard("Flatpak & Toolchains", String(flatpakCount + toolCount), `${flatpakCount} Flatpak · ${toolCount} Cargo/uv/pipx/npm/Go`, () => {
      state.pkgFilter = "toolchains";
      switchView("packages");
      renderPackagesView();
    }),
    makeKpiCard("Bin & Health", String(binOptCount), `${orphanCount} orphans · ${issues.length} notices`, () => {
      if (issues.length > 0) {
        state.pkgFilter = "health";
        switchView("packages");
        renderPackagesView();
      } else {
        switchView("bin");
      }
    })
  );

  renderSourceDonut(summary.by_source || [], summary.total_items);
  renderPacmanBreakdown(summary);
  renderTopLargest(summary.top_largest || [], items);
  renderHealthAlerts(issues, orphanCount);
  if (state.history) renderTimelineChart();
}

function makeKpiCard(label, value, sub, onClick) {
  return el("button", { type: "button", class: "kpi-card", onClick }, [
    el("div", { class: "kpi-label", text: label }),
    el("div", { class: "kpi-value", text: value }),
    el("div", { class: "kpi-sub", text: sub }),
  ]);
}

function renderSourceDonut(bySource, total) {
  const box = document.getElementById("source-donut-box");
  if (!total) {
    box.replaceChildren(el("p", { class: "muted", text: "No packages detected." }));
    return;
  }

  const size = 180;
  const cx = 90;
  const cy = 90;
  const r = 68;
  const circ = 2 * Math.PI * r;
  const svg = svgEl("svg", { class: "donut-svg", viewBox: `0 0 ${size} ${size}`, role: "img", "aria-label": "Packages by source donut chart" });
  svg.append(svgEl("circle", { cx, cy, r, fill: "none", stroke: "var(--surface-2)", "stroke-width": 16 }));

  let offset = 0;
  const legend = el("div", { class: "donut-legend" });

  for (const row of bySource) {
    const meta = SOURCE_META[row.source] || { label: row.source, color: "#64748b" };
    const frac = row.count / total;
    const dash = Math.max(2, frac * circ);
    const circle = svgEl("circle", {
      cx,
      cy,
      r,
      fill: "none",
      stroke: meta.color,
      "stroke-width": 16,
      "stroke-dasharray": `${dash} ${circ - dash}`,
      "stroke-dashoffset": -offset,
      transform: `rotate(-90 ${cx} ${cy})`,
      style: "cursor:pointer",
    });
    circle.append(svgEl("title", {}, `${meta.label}: ${row.count} (${formatBytes(row.size_bytes)})`));
    circle.addEventListener("click", () => {
      state.pkgFilter = row.source;
      switchView("packages");
      renderPackagesView();
    });
    svg.append(circle);
    offset += dash;

    legend.append(
      el("button", {
        type: "button",
        class: "legend-row",
        onClick: () => {
          state.pkgFilter = row.source;
          switchView("packages");
          renderPackagesView();
        },
      }, [
        el("span", { class: "legend-left" }, [
          el("span", { class: "swatch", style: `background:${meta.color}` }),
          el("span", { text: meta.label }),
        ]),
        el("span", { class: "muted", text: `${row.count} · ${formatBytes(row.size_bytes)}` }),
      ])
    );
  }

  const centerText = svgEl("text", { x: cx, y: cy - 2, "text-anchor": "middle", fill: "currentColor", "font-size": "22", "font-weight": "600" }, String(total));
  const centerSub = svgEl("text", { x: cx, y: cy + 16, "text-anchor": "middle", fill: "var(--muted)", "font-size": "11" }, "total items");
  svg.append(centerText, centerSub);

  box.replaceChildren(svg, legend);
}

function renderPacmanBreakdown(summary) {
  const box = document.getElementById("pacman-breakdown-box");
  const reasons = summary.pacman_reasons || { explicit: 0, dependency: 0, orphan: 0 };
  const totalPac = Math.max(1, reasons.explicit + reasons.dependency + reasons.orphan);

  const cleanBtn = document.getElementById("btn-clean-orphans");
  cleanBtn.hidden = reasons.orphan === 0;
  cleanBtn.textContent = `Clean ${reasons.orphan} Orphan${reasons.orphan === 1 ? "" : "s"}`;

  const stacked = el("div", { class: "stacked-bar", role: "img", "aria-label": `Explicit ${reasons.explicit}, Dependencies ${reasons.dependency}, Orphans ${reasons.orphan}` }, [
    el("div", { style: `width:${(reasons.explicit / totalPac) * 100}%;background:var(--accent)`, title: `Explicit: ${reasons.explicit}` }),
    el("div", { style: `width:${(reasons.dependency / totalPac) * 100}%;background:color-mix(in oklab, var(--accent) 38%, var(--surface-2))`, title: `Dependencies: ${reasons.dependency}` }),
    el("div", { style: `width:${(reasons.orphan / totalPac) * 100}%;background:var(--warning)`, title: `Orphans: ${reasons.orphan}` }),
  ]);

  const reasonLegend = el("div", { class: "pill-list" }, [
    el("span", { class: "badge badge-pacman", text: `Explicit: ${reasons.explicit}` }),
    el("span", { class: "badge", text: `Dependencies: ${reasons.dependency}` }),
    el("span", { class: reasons.orphan ? "badge badge-warning" : "badge", text: `Orphans: ${reasons.orphan}` }),
  ]);

  const repos = (summary.by_repo || []).slice(0, 8);
  const maxRepo = Math.max(1, ...repos.map((r) => r.count));
  const repoBars = el("div", { class: "bar-list", style: "margin-top:0.85rem" });
  for (const r of repos) {
    repoBars.append(
      el("button", {
        type: "button",
        class: "bar-row",
        onClick: () => {
          state.pkgFilter = r.repo.includes("AUR") ? "aur" : "pacman";
          state.pkgQuery = r.repo.includes("AUR") ? "" : r.repo;
          document.getElementById("pkg-search").value = state.pkgQuery;
          switchView("packages");
          renderPackagesView();
        },
      }, [
        el("span", { class: "bar-name", text: r.repo }),
        el("div", { class: "bar-track" }, el("div", { class: "bar-fill", style: `width:${(r.count / maxRepo) * 100}%` })),
        el("span", { class: "bar-val", text: String(r.count) }),
      ])
    );
  }

  box.replaceChildren(stacked, reasonLegend, repoBars);
}

function renderTopLargest(topItems, allItems) {
  const box = document.getElementById("top-largest-box");
  if (!topItems.length) {
    box.replaceChildren(el("p", { class: "muted", text: "No size metadata available." }));
    return;
  }
  const byId = new Map(allItems.map((i) => [i.id, i]));
  const maxBytes = Math.max(1, topItems[0].size_bytes);
  const list = el("div", { class: "bar-list" });
  for (const row of topItems.slice(0, 10)) {
    const full = byId.get(row.id);
    list.append(
      el("button", {
        type: "button",
        class: "bar-row",
        onClick: () => full && openDetailDialog(full),
      }, [
        el("span", { class: "bar-name", text: `${row.name} (${row.source_label})` }),
        el("div", { class: "bar-track" }, el("div", { class: "bar-fill", style: `width:${(row.size_bytes / maxBytes) * 100}%` })),
        el("span", { class: "bar-val", text: formatBytes(row.size_bytes) }),
      ])
    );
  }
  box.replaceChildren(list);
}

function renderTimelineChart() {
  const box = document.getElementById("activity-timeline-box");
  if (!state.history || !state.history.daily_counts?.length) {
    box.replaceChildren(el("p", { class: "muted", text: "Loading activity timeline..." }));
    return;
  }
  const days = state.history.daily_counts.slice(-35);
  const maxDay = Math.max(1, ...days.map((d) => d.installed + d.upgraded + d.removed));
  const w = 560;
  const h = 190;
  const padB = 22;
  const chartH = h - padB - 10;
  const barW = Math.max(4, Math.floor((w - 20) / days.length) - 2);

  const svg = svgEl("svg", { class: "timeline-svg", viewBox: `0 0 ${w} ${h}`, role: "img", "aria-label": "Package install, upgrade, and removal timeline" });
  days.forEach((d, idx) => {
    const x = 10 + idx * ((w - 20) / days.length);
    const total = d.installed + d.upgraded + d.removed;
    const hInst = (d.installed / maxDay) * chartH;
    const hUpg = (d.upgraded / maxDay) * chartH;
    const hRem = (d.removed / maxDay) * chartH;

    let yCur = h - padB;
    const g = svgEl("g");
    g.append(svgEl("title", {}, `${d.date}: +${d.installed} installed, ↑${d.upgraded} upgraded, -${d.removed} removed (total ${total})`));
    if (hInst > 0) {
      yCur -= hInst;
      g.append(svgEl("rect", { x, y: yCur, width: barW, height: Math.max(2, hInst), rx: 2, fill: "var(--success)" }));
    }
    if (hUpg > 0) {
      yCur -= hUpg;
      g.append(svgEl("rect", { x, y: yCur, width: barW, height: Math.max(2, hUpg), rx: 2, fill: "var(--accent)" }));
    }
    if (hRem > 0) {
      yCur -= hRem;
      g.append(svgEl("rect", { x, y: yCur, width: barW, height: Math.max(2, hRem), rx: 2, fill: "var(--danger)" }));
    }
    svg.append(g);
  });

  svg.append(svgEl("text", { x: 10, y: h - 4, fill: "var(--muted)", "font-size": "10" }, days[0]?.date || ""));
  svg.append(svgEl("text", { x: w - 10, y: h - 4, "text-anchor": "end", fill: "var(--muted)", "font-size": "10" }, days[days.length - 1]?.date || ""));

  const legend = el("div", { class: "pill-list", style: "margin-top:0.5rem" }, [
    el("span", { class: "badge" }, [el("span", { class: "swatch", style: "background:var(--success)" }), "Installed / Curl / Bin"]),
    el("span", { class: "badge" }, [el("span", { class: "swatch", style: "background:var(--accent)" }), "Upgraded"]),
    el("span", { class: "badge" }, [el("span", { class: "swatch", style: "background:var(--danger)" }), "Removed"]),
  ]);

  box.replaceChildren(svg, legend);
}

function renderHealthAlerts(issues, orphanCount) {
  const box = document.getElementById("health-alerts-box");
  const label = document.getElementById("health-count-label");
  label.textContent = `${issues.length} issue(s)`;

  if (!issues.length) {
    box.replaceChildren(el("p", { class: "muted", text: "All scanned packages, symlinks, and virtualenvs look healthy." }));
    return;
  }

  const byId = new Map((state.inventory?.items || []).map((i) => [i.id, i]));
  const list = el("div", { class: "stack-gap" });
  for (const iss of issues.slice(0, 12)) {
    const item = byId.get(iss.id);
    list.append(
      el("div", { class: "promote-item" }, [
        el("div", {}, [
          el("strong", { text: iss.name }),
          el("span", { class: `badge ${iss.health === "broken" ? "badge-danger" : "badge-warning"}`, style: "margin-inline-start:0.5rem", text: iss.source_label }),
          el("div", { class: "row-sub", text: iss.reason }),
        ]),
        el("div", { class: "table-actions" }, [
          item && el("button", { type: "button", class: "btn btn-sm btn-secondary", text: "Inspect", onClick: () => openDetailDialog(item) }),
          item?.can_uninstall && el("button", { type: "button", class: "btn btn-sm btn-danger", text: "Uninstall", onClick: () => openUninstallDialog(item) }),
        ]),
      ])
    );
  }
  if (issues.length > 12) {
    list.append(
      el("button", {
        type: "button",
        class: "btn btn-secondary btn-sm",
        text: `View all ${issues.length} notices (${orphanCount} orphans) in Packages`,
        onClick: () => {
          state.pkgFilter = "health";
          switchView("packages");
          renderPackagesView();
        },
      })
    );
  }
  box.replaceChildren(list);
}

// ---------- View 2: All Apps & Packages ----------
function renderPackagesView() {
  const items = state.inventory?.items || [];
  const counts = {};
  let orphanCount = 0;
  let healthCount = 0;
  let toolCount = 0;
  for (const i of items) {
    counts[i.source] = (counts[i.source] || 0) + 1;
    if (i.install_reason === "orphan") orphanCount += 1;
    if (i.health !== "ok") healthCount += 1;
    if (["cargo", "uv", "pipx", "npm", "go"].includes(i.source)) toolCount += 1;
  }

  const filterDefs = [
    ["all", `All (${items.length})`],
    ["pacman", `Pacman (${counts.pacman || 0})`],
    ["aur", `Yay / AUR (${counts.aur || 0})`],
    ["flatpak", `Flatpak (${counts.flatpak || 0})`],
    ["toolchains", `Toolchains (${toolCount})`],
    ["bin", `Bin (${counts.bin || 0})`],
    ["opt", `Opt (${counts.opt || 0})`],
    ["desktop", `Desktop (${counts.desktop || 0})`],
    ["orphans", `Orphans (${orphanCount})`],
    ["health", `Health (${healthCount})`],
  ];

  const chipsBox = document.getElementById("source-filter-chips");
  chipsBox.replaceChildren(
    ...filterDefs.map(([key, label]) =>
      el("button", {
        type: "button",
        class: "chip",
        "aria-pressed": state.pkgFilter === key ? "true" : "false",
        text: label,
        onClick: () => {
          state.pkgFilter = key;
          state.pkgLimit = 180;
          renderPackagesView();
        },
      })
    )
  );

  const q = state.pkgQuery.trim().toLowerCase();
  const filtered = items.filter((item) => {
    if (state.pkgFilter === "orphans" && item.install_reason !== "orphan") return false;
    else if (state.pkgFilter === "health" && item.health === "ok") return false;
    else if (state.pkgFilter === "toolchains" && !["cargo", "uv", "pipx", "npm", "go"].includes(item.source)) return false;
    else if (!["all", "orphans", "health", "toolchains"].includes(state.pkgFilter) && item.source !== state.pkgFilter) return false;

    if (!q) return true;
    const hay = `${item.name} ${item.source_label} ${item.description} ${item.version} ${(item.bins || []).join(" ")}`.toLowerCase();
    return hay.includes(q);
  });

  const factor = state.pkgSort.dir === "asc" ? 1 : -1;
  const k = state.pkgSort.key;
  filtered.sort((a, b) => {
    if (k === "size") return factor * ((a.size_bytes || 0) - (b.size_bytes || 0));
    if (k === "date") return factor * collator.compare(a.install_date || "", b.install_date || "");
    if (k === "source") return factor * collator.compare(a.source_label, b.source_label);
    if (k === "version") return factor * collator.compare(a.version, b.version);
    if (k === "reason") return factor * collator.compare(a.install_reason, b.install_reason);
    return factor * collator.compare(a.name, b.name);
  });

  // Update th[aria-sort] strictly on the active sorted header
  for (const th of document.querySelectorAll("#pkg-table thead th[data-type]")) {
    const btn = th.querySelector("button[data-sort]");
    if (btn && btn.dataset.sort === k) th.setAttribute("aria-sort", state.pkgSort.dir === "asc" ? "ascending" : "descending");
    else th.removeAttribute("aria-sort");
  }

  const visible = filtered.slice(0, state.pkgLimit);
  const tbody = document.getElementById("pkg-tbody");
  tbody.replaceChildren(
    ...visible.map((item) => {
      const meta = SOURCE_META[item.source] || { badge: "" };
      const reasonBadge =
        item.health === "broken"
          ? el("span", { class: "badge badge-danger", text: "Broken" })
          : item.install_reason === "orphan"
          ? el("span", { class: "badge badge-warning", text: "Orphan" })
          : el("span", { class: "badge", text: item.install_reason || "—" });

      const hasRowIcon = (item.source === "bin" || item.source === "desktop") && item.details?.icon && item.details.icon !== "application-x-executable";
      const titleBlock = hasRowIcon
        ? el("div", { class: "bin-cmd-cell" }, [
            makeRowIconEl(item.details.icon, item.name),
            el("div", {}, [
              el("button", { type: "button", class: "row-title-btn", text: item.name, onClick: () => openDetailDialog(item) }),
              el("div", { class: "row-sub", text: item.description || (item.bins || []).join(", ") }),
            ]),
          ])
        : [
            el("button", { type: "button", class: "row-title-btn", text: item.name, onClick: () => openDetailDialog(item) }),
            el("div", { class: "row-sub", text: item.description || (item.bins || []).join(", ") }),
          ];

      return el("tr", {}, [
        el("td", {}, titleBlock),
        el("td", {}, el("span", { class: `badge ${meta.badge}`, text: item.source_label })),
        el("td", { class: "mono", text: item.version || "—" }),
        el("td", {}, reasonBadge),
        el("td", { text: formatBytes(item.size_bytes), dataset: { value: String(item.size_bytes || 0) } }),
        el("td", { text: formatDate(item.install_date) }),
        el("td", {}, el("div", { class: "table-actions" }, [
          el("button", { type: "button", class: "btn btn-sm btn-secondary", text: "Inspect", onClick: () => openDetailDialog(item) }),
          item.can_put_in_bin && item.primary_exec_path && el("button", {
            type: "button",
            class: "btn btn-sm btn-secondary",
            text: "+ Bin",
            onClick: () => prefillPutInBin(item.primary_exec_path, item.name),
          }),
          item.can_uninstall && el("button", {
            type: "button",
            class: "btn btn-sm btn-danger",
            text: "Uninstall",
            onClick: () => openUninstallDialog(item),
          }),
        ])),
      ]);
    })
  );

  const footer = document.getElementById("pkg-table-footer");
  const countText = el("span", { text: `Showing ${visible.length} of ${filtered.length} matching item(s)` });
  const moreBtn = filtered.length > visible.length
    ? el("button", {
        type: "button",
        class: "btn btn-sm btn-secondary",
        text: `Show more (${filtered.length - visible.length} remaining)`,
        onClick: () => {
          state.pkgLimit += 300;
          renderPackagesView();
        },
      })
    : el("span");
  footer.replaceChildren(countText, moreBtn);
}

// ---------- Package Detail & Dependency Graph Modal ----------
function openDetailDialog(item) {
  state.activeDetailItem = item;
  const dialog = document.getElementById("pkg-detail-dialog");
  document.getElementById("pkg-detail-title").textContent = item.name;
  document.getElementById("pkg-detail-subtitle").textContent = `${item.source_label} · ${item.version || "unversioned"} · ${formatBytes(item.size_bytes)}`;

  const details = item.details || {};
  const overview = document.getElementById("dpanel-overview");
  const kv = el("div", { class: "kv-grid" }, [
    kvCell("Source", item.source_label),
    kvCell("Version", item.version || "—"),
    kvCell("Size", formatBytes(item.size_bytes)),
    kvCell("Reason / Type", item.install_reason || "—"),
    kvCell("Install / Modified", item.install_date || "—"),
    kvCell("Health", item.health_reason || "Healthy"),
  ]);

  const descBlock = el("p", { text: item.description || "No description provided." });
  const extraList = el("div", { class: "stack-gap" });
  if (details.url) {
    extraList.append(el("div", {}, [el("strong", { text: "Upstream URL: " }), el("a", { href: details.url, target: "_blank", rel: "noopener noreferrer", text: details.url })]));
  }
  if (details.source_url) {
    extraList.append(el("div", {}, [el("strong", { text: "Curl Source URL: " }), el("span", { class: "mono", text: details.source_url })]));
  }
  if (details.sha256) {
    extraList.append(el("div", {}, [el("strong", { text: "SHA-256: " }), el("code", { text: details.sha256 })]));
  }
  if (details.packager) {
    extraList.append(el("div", {}, [el("strong", { text: "Packager: " }), el("span", { text: details.packager })]));
  }
  if (details.licenses?.length) {
    extraList.append(el("div", {}, [el("strong", { text: "Licenses: " }), el("span", { text: details.licenses.join(", ") })]));
  }
  overview.replaceChildren(descBlock, kv, extraList);

  // Dependency graph tab
  const graphPanel = document.getElementById("dpanel-graph");
  const deps = details.depends || [];
  const reqBy = details.required_by || [];
  const optFor = details.optional_for || [];
  if (!deps.length && !reqBy.length && !optFor.length) {
    graphPanel.replaceChildren(el("p", { class: "muted", text: "No dependency graph metadata for this source." }));
  } else {
    graphPanel.replaceChildren(
      renderDepGraphSvg(item.name, deps, reqBy),
      depPillSection("Depends On", deps),
      depPillSection("Required By", reqBy),
      depPillSection("Optional For", optFor)
    );
  }

  // Binaries & files tab
  const binsPanel = document.getElementById("dpanel-bins");
  const binPaths = item.bins || [];
  const desktopFiles = details.desktop_files || [];
  const binsContent = el("div", { class: "stack-gap" });
  if (binPaths.length) {
    binsContent.append(el("h3", { text: "Executable / Bin Paths", style: "margin:0;font-size:0.95rem" }));
    for (const bp of binPaths) {
      binsContent.append(
        el("div", { class: "promote-item" }, [
          el("code", { text: bp }),
          el("div", { class: "table-actions" }, [
            el("button", { type: "button", class: "btn btn-sm btn-secondary", text: "Open Folder", onClick: () => openSystemPath(bp) }),
            !bp.startsWith("/usr/bin/") && !bp.includes("/.local/bin/") && el("button", {
              type: "button",
              class: "btn btn-sm btn-primary",
              text: "Put in ~/.local/bin",
              onClick: () => {
                dialog.close();
                prefillPutInBin(bp, item.name);
              },
            }),
          ]),
        ])
      );
    }
  } else {
    binsContent.append(el("p", { class: "muted", text: "No binaries recorded for this entry." }));
  }

  if (details.icon) {
    const iconBox = el("div", { class: "icon-preview-box", "aria-hidden": "true" });
    renderIconIntoBox(iconBox, details.icon, "⌘");
    binsContent.append(
      el("h3", { text: "App Icon", style: "margin:0.5rem 0 0;font-size:0.95rem" }),
      el("div", { class: "promote-item" }, [
        el("div", { class: "bin-cmd-cell" }, [iconBox, el("code", { text: details.icon })]),
        item.source === "bin" && details.bin_path && el("button", {
          type: "button",
          class: "btn btn-sm btn-secondary",
          text: details.has_custom_icon ? "Edit Icon" : "Set Icon",
          onClick: () => {
            dialog.close();
            openBinIconDialog(item);
          },
        }),
      ])
    );
  }
  if (desktopFiles.length) {
    binsContent.append(el("h3", { text: "Desktop Entries", style: "margin:0.5rem 0 0;font-size:0.95rem" }));
    for (const df of desktopFiles) {
      binsContent.append(el("code", { text: df }));
    }
  }
  if (details.opt_dir) {
    binsContent.append(el("div", {}, [el("strong", { text: "Opt Directory: " }), el("code", { text: details.opt_dir })]));
  }
  if (details.symlink_target) {
    binsContent.append(el("div", {}, [el("strong", { text: "Symlink Target: " }), el("code", { text: details.symlink_target })]));
  }
  binsPanel.replaceChildren(binsContent);

  const footer = document.getElementById("pkg-detail-footer");
  footer.replaceChildren(
    item.source === "bin" && details.bin_path && el("button", {
      type: "button",
      class: "btn btn-secondary",
      text: details.has_custom_icon ? "Edit Icon" : "+ Set Icon",
      onClick: () => {
        dialog.close();
        openBinIconDialog(item);
      },
    }),
    item.can_put_in_bin && item.primary_exec_path && el("button", {
      type: "button",
      class: "btn btn-secondary",
      text: "Put in Bin Folder",
      onClick: () => {
        dialog.close();
        prefillPutInBin(item.primary_exec_path, item.name);
      },
    }),
    item.can_uninstall && el("button", {
      type: "button",
      class: "btn btn-danger",
      text: "Uninstall",
      onClick: () => {
        dialog.close();
        openUninstallDialog(item);
      },
    }),
    el("button", { type: "button", class: "btn btn-primary", text: "Close", onClick: () => dialog.close() })
  );

  selectDetailTab("overview");
  if (!dialog.open) dialog.showModal();
}

function kvCell(label, val) {
  return el("div", { class: "kv-cell" }, [
    el("div", { class: "kv-label", text: label }),
    el("div", { class: "kv-val", text: val }),
  ]);
}

function depPillSection(title, names) {
  if (!names.length) return null;
  const allByName = new Map((state.inventory?.items || []).map((i) => [i.name, i]));
  return el("div", { class: "stack-gap" }, [
    el("strong", { text: `${title} (${names.length})` }),
    el("div", { class: "pill-list" },
      names.map((n) => {
        const clean = n.split(/[<>:=]/)[0];
        const match = allByName.get(clean);
        return el("button", {
          type: "button",
          class: "dep-pill",
          text: n,
          onClick: () => {
            if (match) openDetailDialog(match);
            else showToast(`${clean} is provided virtually or not separately installed.`, "info");
          },
        });
      })
    ),
  ]);
}

function renderDepGraphSvg(centerName, deps, reqBy) {
  const left = reqBy.slice(0, 8);
  const right = deps.slice(0, 8);
  const rows = Math.max(1, left.length, right.length);
  const h = Math.max(140, rows * 30 + 24);
  const w = 720;
  const svg = svgEl("svg", { viewBox: `0 0 ${w} ${h}`, style: "width:100%;height:auto;background:var(--surface-2);border-radius:8px;border:1px solid var(--border)" });

  const cx = w / 2;
  const cy = h / 2;

  left.forEach((name, idx) => {
    const y = ((idx + 1) / (left.length + 1)) * h;
    svg.append(svgEl("path", { d: `M 165 ${y} C 240 ${y}, 260 ${cy}, ${cx - 80} ${cy}`, fill: "none", stroke: "color-mix(in oklab, var(--accent-2) 55%, transparent)", "stroke-width": 1.4 }));
    svg.append(svgEl("rect", { x: 14, y: y - 11, width: 150, height: 22, rx: 5, fill: "var(--surface)", stroke: "var(--accent-2)" }));
    svg.append(svgEl("text", { x: 89, y: y + 4, "text-anchor": "middle", fill: "currentColor", "font-size": "11" }, name.slice(0, 19)));
  });

  right.forEach((name, idx) => {
    const y = ((idx + 1) / (right.length + 1)) * h;
    svg.append(svgEl("path", { d: `M ${cx + 80} ${cy} C 460 ${cy}, 480 ${y}, 555 ${y}`, fill: "none", stroke: "color-mix(in oklab, var(--accent) 55%, transparent)", "stroke-width": 1.4 }));
    svg.append(svgEl("rect", { x: 555, y: y - 11, width: 150, height: 22, rx: 5, fill: "var(--surface)", stroke: "var(--accent)" }));
    svg.append(svgEl("text", { x: 630, y: y + 4, "text-anchor": "middle", fill: "currentColor", "font-size": "11" }, name.slice(0, 19)));
  });

  svg.append(svgEl("rect", { x: cx - 80, y: cy - 17, width: 160, height: 34, rx: 7, fill: "var(--accent-solid)" }));
  svg.append(svgEl("text", { x: cx, y: cy + 5, "text-anchor": "middle", fill: "var(--accent-fg)", "font-size": "12", "font-weight": "600" }, centerName.slice(0, 20)));
  return svg;
}

function selectDetailTab(tabKey) {
  const tabs = document.querySelectorAll('.dialog-tabs [role="tab"]');
  tabs.forEach((t) => {
    const active = t.dataset.dtab === tabKey;
    t.setAttribute("aria-selected", active ? "true" : "false");
    t.tabIndex = active ? 0 : -1;
    const panel = document.getElementById(`dpanel-${t.dataset.dtab}`);
    if (panel) panel.hidden = !active;
  });
}

// ---------- Uninstall Preview & Execution ----------
let activeUninstallSession = null;
let uninstallRequestSeq = 0;

function formatCommandPreview(preview, session) {
  if (preview.source === "flatpak" && session.deleteData && !preview.command_preview.includes("--delete-data")) {
    return `${preview.command_preview} --delete-data`;
  }
  if (preview.supports_trash && preview.paths?.length && !session.trash) {
    return `Permanently delete ${preview.paths.join(", ")}`;
  }
  return preview.command_preview;
}

function renderUninstallPreview(body, confirmBtn, preview, session, onReloadPreview) {
  const nodes = [];
  if (preview.is_critical) {
    nodes.push(el("div", { class: "danger-banner", text: "⚠ WARNING: This is a core system package! Removing it may break your Arch Linux system." }));
  }
  if (preview.blocked && preview.blocked_reasons?.length) {
    nodes.push(el("div", { class: "warning-banner" }, [
      el("strong", { text: "Dependency constraint detected:" }),
      ...preview.blocked_reasons.map((r) => el("div", { class: "mono", style: "font-size:0.8rem;margin-top:0.25rem", text: r })),
    ]));
  }
  if (preview.affected_packages?.length) {
    nodes.push(el("div", {}, [
      el("strong", { text: `Packages to remove (${preview.affected_packages.length}, freeing ${formatBytes(preview.total_freed_bytes)}):` }),
      el("div", { class: "pill-list", style: "margin-top:0.4rem" }, preview.affected_packages.map((p) => el("span", { class: "badge", text: `${p.name} ${p.version}` }))),
    ]));
  }
  if (preview.paths?.length) {
    nodes.push(el("div", {}, [
      el("strong", { text: "Files / Directories to remove:" }),
      ...preview.paths.map((p) => el("div", { class: "mono", style: "font-size:0.82rem;margin-top:0.2rem", text: p })),
    ]));
  }

  const cmdCode = el("code", { text: formatCommandPreview(preview, session) });
  nodes.push(el("div", {}, [el("span", { class: "muted", text: "Command: " }), cmdCode]));

  if (preview.supports_cascade) {
    const cascadeCheckbox = el("input", { type: "checkbox", id: "opt-cascade", checked: Boolean(session.cascade) });
    cascadeCheckbox.addEventListener("change", () => {
      session.cascade = cascadeCheckbox.checked;
      confirmBtn.disabled = true;
      onReloadPreview({ cascade: session.cascade });
    });
    nodes.push(el("label", { class: "checkbox-row" }, [cascadeCheckbox, el("span", { text: "Cascade remove dependent packages (-Rcns)" })]));
  }

  if (preview.supports_trash) {
    const trashCheckbox = el("input", { type: "checkbox", checked: Boolean(session.trash) });
    trashCheckbox.addEventListener("change", () => {
      session.trash = trashCheckbox.checked;
      cmdCode.textContent = formatCommandPreview(preview, session);
    });
    nodes.push(el("label", { class: "checkbox-row" }, [trashCheckbox, el("span", { text: "Move files to Freedesktop Trash (safer, recoverable)" })]));
  }

  if (preview.supports_delete_data) {
    const deleteDataCheckbox = el("input", { type: "checkbox", checked: Boolean(session.deleteData) });
    deleteDataCheckbox.addEventListener("change", () => {
      session.deleteData = deleteDataCheckbox.checked;
      cmdCode.textContent = formatCommandPreview(preview, session);
    });
    nodes.push(el("label", { class: "checkbox-row" }, [deleteDataCheckbox, el("span", { text: "Also delete Flatpak app user data" })]));
  }

  body.replaceChildren(...nodes);
  confirmBtn.disabled = Boolean(preview.blocked && !session.cascade);
}

async function runUninstallSession(session) {
  const { item } = session;
  const options = {
    cascade: Boolean(session.cascade),
    trash: Boolean(session.trash),
    delete_data: Boolean(session.deleteData),
    installation: item.details?.installation || "",
  };
  let refreshed = false;
  const refreshAfter = async () => {
    if (refreshed) return;
    refreshed = true;
    if (state.activeDetailItem?.id === item.id) {
      state.activeDetailItem = null;
    }
    await refreshAppState({ silent: true });
  };

  try {
    const res = await apiJson("/api/uninstall/execute", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ source: item.source, id: item.id, options }),
    });
    await trackJobModal(res.job_id, `Uninstalling ${item.name}`, {
      onComplete: refreshAfter,
    });
    await refreshAfter();
    showToast(`Uninstalled ${item.name}.`, "success");
  } catch (err) {
    await refreshAfter().catch(() => {});
    showToast(`Uninstall failed: ${err.message}`, "error");
  }
}

function setupUninstallDialog() {
  const dialog = document.getElementById("uninstall-dialog");
  const form = dialog.querySelector('form[method="dialog"]');

  const consumeAndRun = (choice) => {
    const session = activeUninstallSession;
    activeUninstallSession = null;
    if (session?.abortController) {
      session.abortController.abort();
    }
    if (choice !== "confirm" || !session || !session.preview) return;
    runUninstallSession(session);
  };

  document.getElementById("uninstall-x-close").addEventListener("click", () => {
    dialog.close("");
    consumeAndRun("");
  });

  if (form) {
    form.addEventListener("submit", (e) => {
      e.preventDefault();
      const choice = e.submitter?.value || "";
      const session = activeUninstallSession;
      activeUninstallSession = null;
      if (session?.abortController) session.abortController.abort();
      dialog.close("");
      if (choice === "confirm" && session && session.preview) {
        runUninstallSession(session);
      }
    });
  }

  dialog.addEventListener("close", () => {
    const choice = dialog.returnValue;
    dialog.returnValue = "";
    consumeAndRun(choice);
  });
}

async function openUninstallDialog(item) {
  const dialog = document.getElementById("uninstall-dialog");
  const body = document.getElementById("uninstall-body");
  const confirmBtn = document.getElementById("btn-confirm-uninstall");

  if (activeUninstallSession?.abortController) {
    activeUninstallSession.abortController.abort();
  }
  const reqId = ++uninstallRequestSeq;
  const abortController = new AbortController();
  const session = {
    reqId,
    item,
    preview: null,
    abortController,
    cascade: false,
    trash: Boolean(state.settings.trash_on_remove),
    deleteData: false,
  };
  activeUninstallSession = session;

  document.getElementById("uninstall-title").textContent = `Uninstall ${item.name}`;
  body.replaceChildren(el("p", { class: "muted", text: "Calculating uninstall impact..." }));
  confirmBtn.disabled = true;
  openModalDialog(dialog);

  const loadPreview = async (extraOpts = {}) => {
    try {
      const preview = await apiJson("/api/uninstall/preview", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        signal: abortController.signal,
        body: JSON.stringify({
          source: item.source,
          id: item.id,
          options: {
            installation: item.details?.installation || "",
            ...extraOpts,
          },
        }),
      });
      if (!activeUninstallSession || activeUninstallSession.reqId !== reqId) return;
      session.preview = preview;
      renderUninstallPreview(body, confirmBtn, preview, session, loadPreview);
    } catch (err) {
      if (err.name === "AbortError") return;
      if (!activeUninstallSession || activeUninstallSession.reqId !== reqId) return;
      confirmBtn.disabled = true;
      body.replaceChildren(el("div", { class: "danger-banner", text: err.message }));
    }
  };

  await loadPreview();
}

// ---------- Job Progress Modal (SSE + Polling Fallback) ----------
function trackJobModal(jobId, title, { onComplete = null } = {}) {
  return new Promise((resolve, reject) => {
    const dialog = document.getElementById("job-dialog");
    const titleEl = document.getElementById("job-dialog-title");
    const statusPill = document.getElementById("job-status-pill");
    const progressEl = document.getElementById("job-progress");
    const logOut = document.getElementById("job-log-output");
    const closeBtn = document.getElementById("job-close-btn");

    titleEl.textContent = title;
    statusPill.textContent = "Running";
    statusPill.className = "status-pill";
    statusPill.style.color = "";
    progressEl.removeAttribute("value");
    logOut.textContent = "";
    closeBtn.disabled = true;
    closeBtn.textContent = "Done";
    openModalDialog(dialog);

    const es = new EventSource(`/api/jobs/${jobId}/stream`);
    let seenLogs = 0;
    let finished = false;
    let finalPayload = null;
    let pollTimer = null;

    const appendLogs = (lines) => {
      if (!lines?.length) return;
      logOut.textContent += (logOut.textContent ? "\n" : "") + lines.join("\n");
      logOut.scrollTop = logOut.scrollHeight;
      seenLogs += lines.length;
    };

    const completeJob = async (payload) => {
      if (finished) return;
      finished = true;
      es.close();
      if (pollTimer) {
        clearTimeout(pollTimer);
        pollTimer = null;
      }
      finalPayload = payload;
      progressEl.value = payload.status === "done" ? 100 : (progressEl.hasAttribute("value") ? Number(progressEl.value) : 0);

      if (payload.status === "error" && payload.error && !logOut.textContent.includes(payload.error)) {
        appendLogs([`[ERROR] ${payload.error}`]);
      }

      if (typeof onComplete === "function") {
        statusPill.textContent = payload.status === "done" ? "Refreshing UI..." : "Failed — refreshing...";
        statusPill.style.color = payload.status === "done" ? "var(--accent)" : "var(--danger)";
        try {
          await onComplete(payload);
        } catch {
          // Non-fatal: caller handles refresh errors via toast
        }
      }

      if (payload.status === "done") {
        statusPill.textContent = "Completed";
        statusPill.style.color = "var(--success)";
      } else {
        statusPill.textContent = "Failed";
        statusPill.style.color = "var(--danger)";
      }
      closeBtn.disabled = false;
    };

    const pollJobFallback = async () => {
      if (finished) return;
      try {
        const snap = await apiJson(`/api/jobs/${jobId}`);
        if (snap.logs?.length > seenLogs) {
          appendLogs(snap.logs.slice(seenLogs));
        }
        if (typeof snap.progress === "number") {
          progressEl.value = snap.progress;
        }
        if (snap.status === "done" || snap.status === "error") {
          await completeJob(snap);
          return;
        }
        pollTimer = setTimeout(pollJobFallback, 400);
      } catch {
        finished = true;
        closeBtn.disabled = false;
        statusPill.textContent = "Disconnected";
        statusPill.style.color = "var(--danger)";
        finalPayload = { status: "error", error: "Lost connection to job stream." };
      }
    };

    es.onmessage = (ev) => {
      const data = JSON.parse(ev.data);
      if (data.type === "update") {
        appendLogs(data.logs);
        if (typeof data.progress === "number") {
          progressEl.value = data.progress;
        }
      } else if (data.type === "complete") {
        completeJob(data);
      } else if (data.type === "error") {
        completeJob({ status: "error", error: data.error || "Job error" });
      }
    };

    es.onerror = () => {
      es.close();
      if (!finished) {
        pollJobFallback();
      }
    };

    let resolved = false;
    const finishDialog = () => {
      if (resolved) return;
      resolved = true;
      dialog.returnValue = "";
      dialog.removeEventListener("cancel", onCancel);
      dialog.removeEventListener("close", onDialogClose);
      closeBtn.removeEventListener("click", onCloseBtn);
      es.close();
      if (pollTimer) {
        clearTimeout(pollTimer);
        pollTimer = null;
      }
      if (dialog.open) dialog.close("");
      if (finalPayload?.status === "error") reject(new Error(finalPayload.error || "Task failed"));
      else resolve(finalPayload?.result || {});
    };

    const onCancel = (e) => {
      if (!finished) e.preventDefault();
    };
    const onCloseBtn = () => {
      if (finished) finishDialog();
    };
    const onDialogClose = () => {
      finishDialog();
    };

    dialog.addEventListener("cancel", onCancel);
    dialog.addEventListener("close", onDialogClose);
    closeBtn.addEventListener("click", onCloseBtn);
  });
}

// ---------- View 3: Curl Studio ----------
function setupCurlStudio() {
  const form = document.getElementById("curl-inspect-form");
  const input = document.getElementById("curl-input");
  for (const chip of document.querySelectorAll("[data-curl-example]")) {
    chip.addEventListener("click", () => {
      input.value = chip.dataset.curlExample;
      form.requestSubmit();
    });
  }

  form.addEventListener("submit", async (e) => {
    e.preventDefault();
    if (!form.reportValidity()) return;
    const ws = document.getElementById("curl-workspace");
    ws.replaceChildren(el("div", { class: "card muted", text: "Inspecting target..." }));
    try {
      const info = await apiJson("/api/curl/inspect", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ input: input.value.trim() }),
      });
      if (info.mode === "github_release") renderCurlGithubRelease(info);
      else if (info.mode === "script") renderCurlScriptPreviewFlow(info);
      else renderCurlDirectDownloadReady(info);
    } catch (err) {
      ws.replaceChildren(el("div", { class: "danger-banner", text: err.message }));
    }
  });
}

function renderCurlGithubRelease(info) {
  const ws = document.getElementById("curl-workspace");
  const card = el("article", { class: "card stack-gap" }, [
    el("div", { class: "card-header" }, [
      el("div", {}, [
        el("h2", { text: `${info.repo} — ${info.tag}` }),
        el("div", { class: "muted", text: info.title }),
      ]),
      info.html_url && el("a", { href: info.html_url, target: "_blank", rel: "noopener noreferrer", class: "btn btn-sm btn-secondary", text: "Open Release Page" }),
    ]),
    el("div", { class: "muted", text: "Pick the Linux binary/archive asset to download with curl and install into bin:" }),
  ]);

  const list = el("div", { class: "stack-gap" });
  for (const a of info.assets || []) {
    list.append(
      el("div", { class: "promote-item" }, [
        el("div", {}, [
          el("strong", { text: a.name }),
          a.score >= 40 && el("span", { class: "badge badge-bin", style: "margin-inline-start:0.5rem", text: "Recommended Linux x86_64" }),
          el("div", { class: "row-sub", text: `${formatBytes(a.size_bytes)} · ${a.url}` }),
        ]),
        el("button", {
          type: "button",
          class: "btn btn-sm btn-primary",
          text: "Download & Stage",
          onClick: () => startCurlDownload(a.url),
        }),
      ])
    );
  }
  if (!info.assets?.length) list.append(el("p", { class: "muted", text: "No release assets attached." }));
  card.append(list);
  ws.replaceChildren(card);
}

function renderCurlDirectDownloadReady(info) {
  const ws = document.getElementById("curl-workspace");
  ws.replaceChildren(
    el("article", { class: "card stack-gap" }, [
      el("div", { class: "card-header" }, [
        el("h2", { text: `Direct Download: ${info.filename}` }),
        el("span", { class: "badge badge-bin", text: formatBytes(info.size_bytes) }),
      ]),
      el("div", { class: "kv-grid" }, [
        kvCell("URL", info.url),
        kvCell("Content-Type", info.content_type || "unknown"),
        kvCell("Suggested Command", info.suggested_cmd),
      ]),
      el("div", {}, el("button", {
        type: "button",
        class: "btn btn-primary",
        text: "Download with curl & Inspect Executables",
        onClick: () => startCurlDownload(info.url),
      })),
    ])
  );
}

async function startCurlDownload(url) {
  const ws = document.getElementById("curl-workspace");
  try {
    const res = await apiJson("/api/curl/download", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ url }),
    });
    const staged = await trackJobModal(res.job_id, "Downloading with curl");
    renderCurlStagedInstaller(staged);
  } catch (err) {
    ws.append(el("div", { class: "danger-banner", text: err.message }));
  }
}

function renderCurlStagedInstaller(staged) {
  const ws = document.getElementById("curl-workspace");
  const cands = staged.candidates || [];
  if (!cands.length) {
    ws.replaceChildren(el("div", { class: "danger-banner", text: "Downloaded file contains no detected executable binaries." }));
    return;
  }

  let selectedCand = cands[0];
  const cmdInput = el("input", { type: "text", class: "input", value: selectedCand.suggested_cmd || staged.suggested_name, required: true });
  const targetDirSel = el("select", { class: "select" }, [
    el("option", { value: "~/.local/bin", text: "~/.local/bin (User Default)" }),
    el("option", { value: "/usr/local/bin", text: "/usr/local/bin (System-wide via pkexec)" }),
  ]);
  const defDisplay = (state.settings.default_bin_dir || "").includes("/usr/local/bin") ? "/usr/local/bin" : "~/.local/bin";
  targetDirSel.value = defDisplay;

  const methodSel = el("select", { class: "select" }, [
    el("option", { value: "opt_symlink", text: "Install bundle in ~/.local/opt + symlink in bin (Recommended for archives)" }),
    el("option", { value: "copy", text: "Copy single executable directly into bin folder" }),
  ]);
  methodSel.value = staged.is_archive ? "opt_symlink" : "copy";

  const desktopChk = el("input", { type: "checkbox" });
  let desktopTouched = false;
  desktopChk.addEventListener("change", () => {
    desktopTouched = true;
  });

  const iconPreview = el("div", { class: "icon-preview-box", "aria-hidden": "true", text: "⌘" });
  const iconInput = el("input", {
    type: "text",
    class: "input",
    list: "icon-theme-suggestions",
    autocorrect: "off",
    autocapitalize: "none",
    spellcheck: "false",
    placeholder: "/path/to/icon.png or utilities-terminal",
  });
  const iconFileInput = el("input", {
    type: "file",
    class: "visually-hidden",
    tabindex: "-1",
    "aria-hidden": "true",
    accept: ".svg,.svgz,.png,.jpg,.jpeg,.webp,.ico,.xpm,image/*",
  });
  const clearIconBtn = el("button", { type: "button", class: "btn btn-ghost btn-sm", text: "Clear", hidden: true });
  const browseIconBtn = el("button", { type: "button", class: "btn btn-secondary btn-sm", text: "Browse Icon" });
  const iconCandsBox = el("div", { class: "icon-candidates-row", hidden: true });
  const iconPickerRow = el("div", { class: "icon-picker-row" }, [iconPreview, iconInput, iconFileInput, browseIconBtn, clearIconBtn]);

  const applyCurlIcon = (val) => {
    const clean = String(val || "").trim();
    iconInput.value = clean;
    renderIconIntoBox(iconPreview, clean, "⌘");
    clearIconBtn.hidden = !clean;
    if (clean && !desktopTouched) desktopChk.checked = true;
    renderIconCandidateChips(iconCandsBox, staged.icon_candidates || [], clean, applyCurlIcon);
  };

  iconInput.addEventListener("input", () => applyCurlIcon(iconInput.value));
  clearIconBtn.addEventListener("click", () => applyCurlIcon(""));
  browseIconBtn.addEventListener("click", async () => {
    const chosen = await pickOrUploadIcon(iconFileInput);
    if (chosen) applyCurlIcon(chosen);
  });
  iconFileInput.addEventListener("change", async () => {
    const f = iconFileInput.files?.[0];
    if (!f) return;
    try {
      applyCurlIcon(await uploadIconFile(f));
    } catch (err) {
      showToast(err.message, "error");
    }
  });
  wireIconDropTarget(iconPickerRow, applyCurlIcon);
  renderIconCandidateChips(iconCandsBox, staged.icon_candidates || [], "", applyCurlIcon);

  const candSelect = el("select", { class: "select" }, cands.map((c, idx) =>
    el("option", { value: String(idx), text: `${c.rel_path} (${c.kind}, ${formatBytes(c.size_bytes)})` })
  ));
  candSelect.addEventListener("change", () => {
    selectedCand = cands[Number(candSelect.value)];
    cmdInput.value = selectedCand.suggested_cmd;
  });

  const installBtn = el("button", {
    type: "button",
    class: "btn btn-primary",
    text: "Install into Bin & Track",
    onClick: async () => {
      try {
        const res = await apiJson("/api/bin/install", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            source_path: selectedCand.abs_path,
            cmd_name: cmdInput.value.trim(),
            bin_dir: targetDirSel.value,
            method: methodSel.value,
            source_type: "curl",
            source_url: staged.url,
            sha256: staged.sha256,
            app_name: staged.suggested_name,
            opt_folder_name: staged.suggested_name,
            extracted_root: staged.extracted_dir || "",
            create_desktop: desktopChk.checked,
            icon: iconInput.value.trim(),
          }),
        });
        state.iconRev += 1;
        showToast(`Installed '${res.cmd_name}' at ${res.bin_path}`, "success");
        await refreshAppState({ silent: true });
        switchView("bin");
      } catch (err) {
        showToast(`Install failed: ${err.message}`, "error");
      }
    },
  });

  ws.replaceChildren(
    el("article", { class: "card stack-gap" }, [
      el("div", { class: "card-header" }, [
        el("h2", { text: `Staged & Ready: ${staged.filename}` }),
        el("span", { class: "badge badge-bin", text: `SHA256 ${staged.sha256.slice(0, 12)}...` }),
      ]),
      el("div", { class: "field" }, [el("label", { text: "Select Executable to Expose in Bin" }), candSelect]),
      el("div", { class: "form-grid-2" }, [
        el("div", { class: "field" }, [el("label", { text: "Command Name in Bin" }), cmdInput]),
        el("div", { class: "field" }, [el("label", { text: "Target Bin Folder" }), targetDirSel]),
      ]),
      el("div", { class: "field" }, [el("label", { text: "Install Layout" }), methodSel]),
      el("div", { class: "field" }, [
        el("label", { text: "App Icon (optional)" }),
        el("span", { class: "hint", text: "Image file (.svg, .png, .webp, .ico) or theme icon name." }),
        iconPickerRow,
        iconCandsBox,
      ]),
      el("label", { class: "checkbox-row" }, [desktopChk, el("span", { text: "Create KDE Application Menu (.desktop) shortcut" })]),
      el("div", {}, installBtn),
    ])
  );
}

async function renderCurlScriptPreviewFlow(info) {
  const ws = document.getElementById("curl-workspace");
  ws.replaceChildren(el("div", { class: "card muted", text: "Downloading script safely for inspection (not running yet)..." }));
  try {
    const data = await apiJson("/api/curl/fetch-script", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ url: info.url }),
    });

    const warningsEl = data.warnings?.length
      ? el("div", { class: "warning-banner" }, [
          el("strong", { text: "Security & System Notices Detected:" }),
          ...data.warnings.map((w) => el("div", { text: `• ${w}` })),
        ])
      : el("div", { class: "badge badge-bin", text: "No sudo / destructive patterns detected in static scan." });

    const shellSel = el("select", { class: "select", style: "width:9.5rem" }, [
      el("option", { value: "bash", text: "Run with bash" }),
      el("option", { value: "sh", text: "Run with sh" }),
    ]);
    shellSel.value = info.shell || "bash";
    const argsInput = el("input", { type: "text", class: "input", placeholder: "Optional script arguments (e.g. --yes)" });

    const runBtn = el("button", {
      type: "button",
      class: "btn btn-primary",
      text: "Run Script & Track Added Binaries",
      onClick: async () => {
        try {
          const jobRes = await apiJson("/api/curl/run-script", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({
              url: data.url,
              script: data.script,
              shell: shellSel.value,
              extra_args: argsInput.value,
            }),
          });
          const result = await trackJobModal(jobRes.job_id, `Running ${info.filename}`, {
            onComplete: () => refreshAppState({ silent: true }),
          });
          await refreshAppState({ silent: true });
          renderScriptPostRun(result);
        } catch (err) {
          showToast(`Script failed: ${err.message}`, "error");
        }
      },
    });

    ws.replaceChildren(
      el("article", { class: "card stack-gap" }, [
        el("div", { class: "card-header" }, [
          el("h2", { text: `Inspect Script Before Running (${data.line_count} lines · ${formatBytes(data.size_bytes)})` }),
          el("span", { class: "badge", text: `SHA256 ${data.sha256.slice(0, 12)}` }),
        ]),
        warningsEl,
        el("pre", { class: "script-preview", text: data.script }),
        el("div", { class: "input-action-row" }, [argsInput, shellSel]),
        el("div", { class: "table-actions" }, [
          runBtn,
          el("button", {
            type: "button",
            class: "btn btn-secondary",
            text: "Treat as Direct Binary Download Instead",
            onClick: () => startCurlDownload(data.url),
          }),
        ]),
      ])
    );
  } catch (err) {
    ws.replaceChildren(el("div", { class: "danger-banner", text: err.message }));
  }
}

function renderScriptPostRun(result) {
  const ws = document.getElementById("curl-workspace");
  const added = result.added || [];
  const list = added.length
    ? added.map((a) =>
        el("div", { class: "promote-item" }, [
          el("div", {}, [el("strong", { text: a.name }), el("div", { class: "row-sub", text: a.path })]),
          a.in_local_bin
            ? el("span", { class: "badge badge-bin", text: "In ~/.local/bin" })
            : el("button", {
                type: "button",
                class: "btn btn-sm btn-primary",
                text: "Link to ~/.local/bin",
                onClick: () => prefillPutInBin(a.path, a.name),
              }),
        ])
      )
    : [el("p", { class: "muted", text: "No new files detected inside standard bin/opt folders." })];

  ws.replaceChildren(
    el("article", { class: "card stack-gap" }, [
      el("h2", { text: "Curl Script Finished", style: "margin:0" }),
      ...list,
    ])
  );
}

// ---------- View 4: Bin Manager ----------
let binFormDesktopTouched = false;
let binFormIconCandidates = [];
let iconInspectSeq = 0;

function applyBinFormIcon(val) {
  const clean = String(val || "").trim();
  const inp = document.getElementById("bin-icon-input");
  const clearBtn = document.getElementById("btn-bin-clear-icon");
  const deskChk = document.getElementById("bin-create-desktop");
  if (inp) inp.value = clean;
  renderIconIntoBox(document.getElementById("bin-icon-preview-box"), clean, "⌘");
  if (clearBtn) clearBtn.hidden = !clean;
  if (clean && deskChk && !binFormDesktopTouched) deskChk.checked = true;
  renderIconCandidateChips(document.getElementById("bin-icon-candidates"), binFormIconCandidates, clean, applyBinFormIcon);
}

function setupBinManager() {
  const dropzone = document.getElementById("bin-dropzone");
  const form = document.getElementById("bin-install-form");
  const iconInput = document.getElementById("bin-icon-input");
  const iconFileInput = document.getElementById("bin-icon-file-input");
  const desktopChk = document.getElementById("bin-create-desktop");

  desktopChk.addEventListener("change", () => {
    binFormDesktopTouched = true;
  });
  iconInput.addEventListener("input", () => applyBinFormIcon(iconInput.value));
  document.getElementById("btn-bin-clear-icon").addEventListener("click", () => applyBinFormIcon(""));
  document.getElementById("btn-bin-browse-icon").addEventListener("click", async () => {
    const chosen = await pickOrUploadIcon(iconFileInput);
    if (chosen) applyBinFormIcon(chosen);
  });
  iconFileInput.addEventListener("change", async () => {
    const f = iconFileInput.files?.[0];
    if (!f) return;
    try {
      applyBinFormIcon(await uploadIconFile(f));
    } catch (err) {
      showToast(err.message, "error");
    }
  });
  wireIconDropTarget(document.getElementById("bin-icon-drop-row"), applyBinFormIcon);

  document.getElementById("btn-bin-browse-file").addEventListener("click", async (e) => {
    e.stopPropagation();
    const res = await apiJson("/api/system/pick-path", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ mode: "file" }),
    });
    if (res.path) inspectAndFillBinForm(res.path);
  });

  document.getElementById("btn-bin-browse-dir").addEventListener("click", async (e) => {
    e.stopPropagation();
    const res = await apiJson("/api/system/pick-path", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ mode: "dir" }),
    });
    if (res.path) inspectAndFillBinForm(res.path);
  });

  dropzone.addEventListener("click", () => document.getElementById("btn-bin-browse-file").click());
  dropzone.addEventListener("keydown", (e) => {
    if (e.key === "Enter" || e.key === " ") {
      e.preventDefault();
      document.getElementById("btn-bin-browse-file").click();
    }
  });

  dropzone.addEventListener("dragover", (e) => {
    e.preventDefault();
    dropzone.classList.add("is-dragover");
  });
  dropzone.addEventListener("dragleave", () => dropzone.classList.remove("is-dragover"));
  dropzone.addEventListener("drop", async (e) => {
    e.preventDefault();
    dropzone.classList.remove("is-dragover");
    const files = e.dataTransfer?.files;
    if (files?.length) {
      if (isIconFilePath(files[0].name)) {
        try {
          applyBinFormIcon(await uploadIconFile(files[0]));
          showToast(`Selected icon ${files[0].name}`, "info");
        } catch (err) {
          showToast(err.message, "error");
        }
        return;
      }
      const fd = new FormData();
      fd.append("file", files[0]);
      try {
        const res = await apiJson("/api/bin/upload", { method: "POST", body: fd });
        document.getElementById("bin-source-path").value = res.path;
        document.getElementById("bin-cmd-name").value = res.suggested_cmd;
        showToast(`Loaded ${res.name} (${res.kind})`, "info");
      } catch (err) {
        showToast(err.message, "error");
      }
    }
  });

  // Native Qt Dolphin drop hook
  window.archvaultOnNativeDrop = (paths) => {
    if (Array.isArray(paths) && paths.length > 0) {
      const first = paths[0];
      if (isIconFilePath(first)) {
        const iconDlg = document.getElementById("bin-icon-dialog");
        if (iconDlg?.open && window.archvaultApplyModalIcon) {
          window.archvaultApplyModalIcon(first);
        } else {
          switchView("bin");
          applyBinFormIcon(first);
        }
        showToast("Selected app icon image.", "info");
        return;
      }
      switchView("bin");
      inspectAndFillBinForm(first);
    }
  };

  form.addEventListener("submit", async (e) => {
    e.preventDefault();
    if (!form.reportValidity()) return;
    try {
      const res = await apiJson("/api/bin/install", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          source_path: document.getElementById("bin-source-path").value.trim(),
          cmd_name: document.getElementById("bin-cmd-name").value.trim(),
          bin_dir: document.getElementById("bin-target-dir").value,
          method: document.getElementById("bin-method").value,
          source_type: "local",
          create_desktop: desktopChk.checked,
          terminal_app: document.getElementById("bin-terminal-app").checked,
          icon: iconInput.value.trim(),
        }),
      });
      state.iconRev += 1;
      showToast(`Installed '${res.cmd_name}' into ${res.bin_path}`, "success");
      binFormDesktopTouched = false;
      binFormIconCandidates = [];
      form.reset();
      applyBinFormIcon("");
      syncSettingsUI();
      await refreshAppState({ silent: true });
    } catch (err) {
      showToast(`Bin install failed: ${err.message}`, "error");
    }
  });

  // Rename dialog
  const renameDialog = document.getElementById("bin-rename-dialog");
  document.getElementById("bin-rename-x").addEventListener("click", () => renameDialog.close());
  document.getElementById("bin-rename-cancel").addEventListener("click", () => renameDialog.close());
  document.getElementById("bin-rename-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    const newName = document.getElementById("bin-rename-input").value.trim();
    if (!state.renameTargetBin || !newName) return;
    try {
      await runBinAction(state.renameTargetBin, "rename", { new_name: newName });
      renameDialog.close();
    } catch (err) {
      showToast(err.message, "error");
    }
  });

  setupBinIconDialog();
}

function setupBinIconDialog() {
  const dialog = document.getElementById("bin-icon-dialog");
  const form = document.getElementById("bin-icon-form");
  const iconInput = document.getElementById("bin-icon-modal-input");
  const fileInput = document.getElementById("bin-icon-modal-file");
  const previewBox = document.getElementById("bin-icon-modal-preview");
  const statusEl = document.getElementById("bin-icon-modal-status");
  const deskChk = document.getElementById("bin-icon-modal-desktop");
  const deskFields = document.getElementById("bin-icon-modal-desktop-fields");
  const nameInput = document.getElementById("bin-icon-modal-name");
  const termChk = document.getElementById("bin-icon-modal-terminal");
  const clearBtn = document.getElementById("btn-bin-icon-modal-clear");
  const saveBtn = document.getElementById("btn-bin-icon-modal-save");
  const candsBox = document.getElementById("bin-icon-modal-cands");
  const presetsBox = document.getElementById("bin-icon-modal-presets");

  let modalIconCands = [];
  let modalPresets = [];

  const syncModalPreview = (rawVal) => {
    const clean = String(rawVal || "").trim();
    renderIconIntoBox(previewBox, clean, "⌘");
    statusEl.textContent = clean ? `Selected icon: ${clean}` : "No custom icon selected (will use default fallback)";
    renderIconCandidateChips(candsBox, modalIconCands, clean, setModalIcon);
    renderIconCandidateChips(presetsBox, modalPresets, clean, setModalIcon);
  };

  const setModalIcon = (val) => {
    const clean = String(val || "").trim();
    iconInput.value = clean;
    syncModalPreview(clean);
  };

  window.archvaultApplyModalIcon = setModalIcon;
  window.archvaultSetModalIconLists = (cands, presets) => {
    modalIconCands = cands || [];
    modalPresets = presets || [];
    syncModalPreview(iconInput.value);
  };

  deskChk.addEventListener("change", () => {
    deskFields.hidden = !deskChk.checked;
  });
  iconInput.addEventListener("input", () => syncModalPreview(iconInput.value));
  document.getElementById("bin-icon-x").addEventListener("click", () => dialog.close(""));
  document.getElementById("btn-bin-icon-modal-cancel").addEventListener("click", () => dialog.close(""));

  document.getElementById("btn-bin-icon-modal-browse").addEventListener("click", async () => {
    const chosen = await pickOrUploadIcon(fileInput);
    if (chosen) setModalIcon(chosen);
  });
  fileInput.addEventListener("change", async () => {
    const f = fileInput.files?.[0];
    if (!f) return;
    try {
      setModalIcon(await uploadIconFile(f));
    } catch (err) {
      showToast(err.message, "error");
    }
  });
  wireIconDropTarget(document.getElementById("bin-icon-modal-drop"), setModalIcon);

  clearBtn.addEventListener("click", async () => {
    if (!state.iconTargetBin) return;
    clearBtn.disabled = true;
    saveBtn.disabled = true;
    try {
      const res = await apiJson("/api/bin/icon", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          bin_path: state.iconTargetBin,
          icon: "",
          create_desktop: deskChk.checked,
          desktop_file: state.iconModalDesktopFile,
        }),
      });
      state.iconRev += 1;
      dialog.close("");
      showToast(res.message || "Removed custom icon.", "success");
      await refreshAppState({ silent: true });
    } catch (err) {
      showToast(err.message, "error");
    } finally {
      clearBtn.disabled = false;
      saveBtn.disabled = false;
    }
  });

  form.addEventListener("submit", async (e) => {
    e.preventDefault();
    if (!state.iconTargetBin) return;
    saveBtn.disabled = true;
    clearBtn.disabled = true;
    try {
      const res = await apiJson("/api/bin/icon", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          bin_path: state.iconTargetBin,
          icon: iconInput.value.trim(),
          create_desktop: deskChk.checked,
          app_name: nameInput.value.trim(),
          terminal_app: termChk.checked,
          desktop_file: state.iconModalDesktopFile,
        }),
      });
      state.iconRev += 1;
      dialog.close("");
      showToast(res.message || "Updated app bin icon.", "success");
      await refreshAppState({ silent: true });
    } catch (err) {
      showToast(err.message, "error");
    } finally {
      saveBtn.disabled = false;
      clearBtn.disabled = false;
    }
  });
}

async function openBinIconDialog(item) {
  const d = item.details || {};
  const binPath = d.bin_path;
  if (!binPath) return;

  const dialog = document.getElementById("bin-icon-dialog");
  const reqId = ++iconInspectSeq;
  state.iconTargetBin = binPath;
  state.iconModalDesktopFile = (d.desktop_files && d.desktop_files[0]) || "";

  document.getElementById("bin-icon-title").textContent = `App Bin Icon — ${item.name}`;
  document.getElementById("bin-icon-subtitle").textContent = binPath;

  const currentKnown = d.has_custom_icon ? d.icon : "";
  const deskChk = document.getElementById("bin-icon-modal-desktop");
  const deskLabel = document.getElementById("bin-icon-modal-desktop-label");
  const deskFields = document.getElementById("bin-icon-modal-desktop-fields");
  const clearBtn = document.getElementById("btn-bin-icon-modal-clear");
  const candsWrap = document.getElementById("bin-icon-modal-cands-wrap");

  deskChk.checked = true;
  deskFields.hidden = false;
  deskLabel.textContent = state.iconModalDesktopFile
    ? `Update Icon in linked .desktop launcher (${state.iconModalDesktopFile.split("/").pop()})`
    : "Also create KDE App Menu (.desktop) shortcut";
  document.getElementById("bin-icon-modal-name").value = item.name;
  document.getElementById("bin-icon-modal-terminal").checked = false;
  clearBtn.hidden = !d.has_custom_icon;
  candsWrap.hidden = true;

  window.archvaultApplyModalIcon?.(currentKnown);
  window.archvaultSetModalIconLists?.([], state.iconSuggestions);
  openModalDialog(dialog);

  try {
    const ctx = await apiJson("/api/bin/icon-inspect", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ bin_path: binPath }),
    });
    if (reqId !== iconInspectSeq || !dialog.open) return;

    state.iconModalDesktopFile = ctx.desktop_file || "";
    deskLabel.textContent = ctx.desktop_file
      ? `Update Icon in linked .desktop launcher (${ctx.desktop_file.split("/").pop()})`
      : "Also create KDE App Menu (.desktop) shortcut";
    document.getElementById("bin-icon-modal-name").value = ctx.app_name || item.name;
    document.getElementById("bin-icon-modal-terminal").checked = Boolean(ctx.terminal_app);
    clearBtn.hidden = !ctx.has_custom_icon;

    const cands = ctx.icon_candidates || [];
    candsWrap.hidden = cands.length === 0;
    const initIcon = ctx.has_custom_icon ? ctx.current_icon : "";
    window.archvaultApplyModalIcon?.(initIcon);
    window.archvaultSetModalIconLists?.(cands, ctx.theme_suggestions || state.iconSuggestions);
  } catch (err) {
    if (reqId === iconInspectSeq) {
      showToast(`Could not inspect icon context: ${err.message}`, "error");
    }
  }
}

async function inspectAndFillBinForm(path) {
  try {
    const info = await apiJson("/api/bin/inspect-local", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ path }),
    });
    document.getElementById("bin-source-path").value = info.path;
    document.getElementById("bin-cmd-name").value = info.suggested_cmd;
    binFormIconCandidates = info.icon_candidates || [];
    renderIconCandidateChips(
      document.getElementById("bin-icon-candidates"),
      binFormIconCandidates,
      document.getElementById("bin-icon-input").value,
      applyBinFormIcon
    );
    const methodSel = document.getElementById("bin-method");
    if (info.is_dir || info.name.match(/\.(tar\.|tgz|zip|7z)/i)) methodSel.value = "opt_symlink";
    else if (info.kind === "python-script" || info.kind === "js-script") methodSel.value = "wrapper";
    else if (info.kind === "appimage") {
      methodSel.value = "copy";
      document.getElementById("bin-create-desktop").checked = true;
    }
    showToast(`Ready to install ${info.name} (${info.kind})`, "info");
  } catch (err) {
    document.getElementById("bin-source-path").value = path;
  }
}

function prefillPutInBin(execPath, suggestedName) {
  switchView("bin");
  binFormDesktopTouched = false;
  binFormIconCandidates = [];
  applyBinFormIcon("");
  document.getElementById("bin-source-path").value = execPath;
  document.getElementById("bin-cmd-name").value = (suggestedName || "").replace(/[^A-Za-z0-9._+-]/g, "-") || "app";
  document.getElementById("bin-method").value = "symlink";
  document.getElementById("bin-cmd-name").focus();
}

async function runBinAction(binPath, action, extra = {}) {
  const res = await apiJson("/api/bin/action", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ bin_path: binPath, action, ...extra }),
  });
  showToast(res.message || "Updated bin entry.", "success");
  await refreshAppState({ silent: true });
}

function renderBinView() {
  const items = state.inventory?.items || [];
  const candidates = items.filter((i) => i.can_put_in_bin && i.primary_exec_path && i.source !== "bin");
  const promoteBox = document.getElementById("bin-promote-list");
  if (!candidates.length) {
    promoteBox.replaceChildren(el("p", { class: "muted", text: "No external Go/Cargo/Opt/Desktop executables waiting to be linked." }));
  } else {
    promoteBox.replaceChildren(
      ...candidates.slice(0, 40).map((c) =>
        el("div", { class: "promote-item" }, [
          el("div", {}, [
            el("strong", { text: c.name }),
            el("span", { class: "badge", style: "margin-inline-start:0.4rem", text: c.source_label }),
            el("div", { class: "row-sub", text: c.primary_exec_path }),
          ]),
          el("button", {
            type: "button",
            class: "btn btn-sm btn-primary",
            text: "+ Put in ~/.local/bin",
            onClick: () => prefillPutInBin(c.primary_exec_path, c.name),
          }),
        ])
      )
    );
  }

  const q = state.binQuery.trim().toLowerCase();
  const binItems = items.filter((i) => {
    if (i.source !== "bin") return false;
    if (!q) return true;
    const d = i.details || {};
    return `${i.name} ${i.source_label} ${d.kind} ${d.owner} ${d.resolved_target}`.toLowerCase().includes(q);
  });

  const factor = state.binSort.dir === "asc" ? 1 : -1;
  const k = state.binSort.key;
  binItems.sort((a, b) => {
    if (k === "size") return factor * ((a.size_bytes || 0) - (b.size_bytes || 0));
    if (k === "folder") return factor * collator.compare(a.source_label, b.source_label);
    if (k === "kind") return factor * collator.compare(a.details?.kind || "", b.details?.kind || "");
    if (k === "owner") return factor * collator.compare(a.details?.owner || "", b.details?.owner || "");
    return factor * collator.compare(a.name, b.name);
  });

  for (const th of document.querySelectorAll("#bin-table thead th[data-type]")) {
    const btn = th.querySelector("button[data-sort]");
    if (btn && btn.dataset.sort === k) th.setAttribute("aria-sort", state.binSort.dir === "asc" ? "ascending" : "descending");
    else th.removeAttribute("aria-sort");
  }

  const tbody = document.getElementById("bin-tbody");
  tbody.replaceChildren(
    ...binItems.map((item) => {
      const d = item.details || {};
      const kindBadge = d.kind === "broken-symlink"
        ? el("span", { class: "badge badge-danger", text: "Broken Symlink" })
        : el("span", { class: "badge", text: d.kind || "file" });

      return el("tr", {}, [
        el("td", {}, el("div", { class: "bin-cmd-cell" }, [
          makeRowIconEl(d.icon, item.name),
          el("div", {}, [
            el("button", { type: "button", class: "row-title-btn", text: item.name, onClick: () => openDetailDialog(item) }),
            d.source_url && el("div", { class: "row-sub", text: d.source_url }),
          ]),
        ])),
        el("td", {}, el("span", { class: "badge badge-bin", text: item.source_label })),
        el("td", {}, kindBadge),
        el("td", {}, [
          el("div", { text: d.owner || "Manual" }),
          d.symlink_target && el("div", { class: "row-sub mono", text: `→ ${d.symlink_target}` }),
        ]),
        el("td", { text: formatBytes(item.size_bytes) }),
        el("td", {}, el("div", { class: "table-actions" }, [
          !d.is_executable && d.kind !== "broken-symlink" && el("button", {
            type: "button",
            class: "btn btn-sm btn-warning",
            text: "Fix +x",
            onClick: () => runBinAction(d.bin_path, "chmod").catch((e) => showToast(e.message, "error")),
          }),
          el("button", {
            type: "button",
            class: "btn btn-sm btn-secondary",
            text: d.has_custom_icon ? "Icon" : "+ Icon",
            onClick: () => openBinIconDialog(item),
          }),
          el("button", {
            type: "button",
            class: "btn btn-sm btn-secondary",
            text: "Rename",
            onClick: () => {
              state.renameTargetBin = d.bin_path;
              document.getElementById("bin-rename-input").value = item.name;
              document.getElementById("bin-rename-dialog").showModal();
            },
          }),
          !(d.desktop_files?.length) && el("button", {
            type: "button",
            class: "btn btn-sm btn-secondary",
            text: "+ .desktop",
            onClick: () => runBinAction(d.bin_path, "make_desktop").catch((e) => showToast(e.message, "error")),
          }),
          el("button", {
            type: "button",
            class: "btn btn-sm btn-secondary",
            text: "Folder",
            onClick: () => openSystemPath(d.bin_path),
          }),
          el("button", {
            type: "button",
            class: "btn btn-sm btn-danger",
            text: "Remove",
            onClick: () => openUninstallDialog(item),
          }),
        ])),
      ]);
    })
  );
}

// ---------- View 5: History ----------
function renderHistoryView() {
  if (!state.history) return;
  const totals = state.history.totals || {};
  document.getElementById("history-kpi-grid").replaceChildren(
    makeKpiCard("Pacman / Yay Installed", String(totals.installed || 0), "Historical ALPM installs", () => {}),
    makeKpiCard("Pacman / Yay Upgraded", String(totals.upgraded || 0), "Historical ALPM upgrades", () => {}),
    makeKpiCard("Uninstalled / Removed", String((totals.removed || 0) + (totals.bin_removed || 0)), "Pacman + ArchVault removals", () => {}),
    makeKpiCard("Curl & Bin Tracked", String((totals.curl_download || 0) + (totals.curl_script || 0) + (totals.bin_added || 0)), "Tracked via ArchVault", () => {})
  );

  const q = state.historyQuery.trim().toLowerCase();
  const actFilter = state.historyAction;
  const events = (state.history.events || []).filter((ev) => {
    if (actFilter === "installed" && !["installed", "reinstalled", "curl_download", "curl_script", "bin_added", "detected_install"].includes(ev.action)) return false;
    if (actFilter === "upgraded" && !["upgraded", "downgraded"].includes(ev.action)) return false;
    if (actFilter === "removed" && !["removed", "bin_removed", "detected_remove"].includes(ev.action)) return false;
    if (actFilter === "detected" && !["detected_install", "detected_remove"].includes(ev.action)) return false;
    if (!q) return true;
    const det = JSON.stringify(ev.details || {}).toLowerCase();
    return `${ev.name} ${ev.source} ${ev.action} ${ev.version} ${det}`.toLowerCase().includes(q);
  });

  const tbody = document.getElementById("history-tbody");
  tbody.replaceChildren(
    ...events.slice(0, 350).map((ev) => {
      const actionCls = ev.action.includes("remove")
        ? "badge-danger"
        : ev.action.includes("upgrade")
        ? "badge-pacman"
        : "badge-bin";
      const detailTxt = ev.details?.command || ev.details?.source_url || ev.details?.url || ev.details?.bin_path || "";
      return el("tr", {}, [
        el("td", { class: "mono", text: (ev.timestamp || "").slice(0, 19).replace("T", " ") }),
        el("td", {}, el("span", { class: `badge ${actionCls}`, text: ev.action })),
        el("td", {}, el("span", { class: "badge", text: ev.source })),
        el("td", {}, el("strong", { text: ev.name })),
        el("td", { class: "mono", text: ev.version || "—" }),
        el("td", { class: "row-sub", text: detailTxt }),
      ]);
    })
  );
}

// ---------- View 6: Settings & Sources ----------
function renderCustomSourcesList() {
  const list = document.getElementById("custom-sources-list");
  const sources = state.inventory?.custom_sources || [];
  if (!sources.length) {
    list.replaceChildren(el("p", { class: "muted", text: "No custom folders added yet. Click '+ Add Folder' to watch ~/Applications or other directories." }));
    return;
  }
  list.replaceChildren(
    ...sources.map((s) =>
      el("div", { class: "promote-item" }, [
        el("div", {}, [el("strong", { text: s.label }), el("div", { class: "row-sub mono", text: s.path })]),
        el("button", {
          type: "button",
          class: "btn btn-sm btn-danger",
          text: "Remove",
          onClick: async () => {
            await apiJson(`/api/custom-sources/${s.id}`, { method: "DELETE" });
            await loadInventory(false);
          },
        }),
      ])
    )
  );
}

function setupSettingsAndModals() {
  document.getElementById("btn-save-settings").addEventListener("click", async () => {
    const updated = await apiJson("/api/settings", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        default_bin_dir: document.getElementById("setting-default-bin").value,
        trash_on_remove: document.getElementById("setting-trash-remove").checked,
        ui_scale_mode: state.settings.ui_scale_mode,
        ui_scale: state.settings.ui_scale,
      }),
    });
    state.settings = { ...state.settings, ...updated };
    syncSettingsUI();
    showToast("Preferences saved.", "success");
  });

  document.getElementById("btn-add-custom-folder").addEventListener("click", async () => {
    const picked = await apiJson("/api/system/pick-path", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ mode: "dir" }),
    });
    if (!picked.path) return;
    await apiJson("/api/custom-sources", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ path: picked.path, kind: "bin_dir" }),
    });
    showToast(`Added watched folder ${picked.path}`, "success");
    await loadInventory(false);
  });

  document.getElementById("btn-check-updates").addEventListener("click", async () => {
    const box = document.getElementById("updates-box");
    box.replaceChildren(el("p", { class: "muted", text: "Checking Pacman, Yay/AUR, and Flatpak updates..." }));
    try {
      const res = await apiJson("/api/updates");
      if (!res.updates?.length) {
        box.replaceChildren(el("p", { class: "muted", text: "Everything is up to date!" }));
        return;
      }
      box.replaceChildren(
        el("div", { class: "stack-gap" }, res.updates.map((u) =>
          el("div", { class: "promote-item" }, [
            el("div", {}, [
              el("strong", { text: u.name }),
              el("span", { class: "badge", style: "margin-inline-start:0.4rem", text: u.source }),
            ]),
            el("span", { class: "mono", text: `${u.old || "current"} → ${u.new}` }),
          ])
        ))
      );
    } catch (err) {
      box.replaceChildren(el("div", { class: "danger-banner", text: err.message }));
    }
  });

  // Pacman / AUR Search & Install Dialog
  const pacDialog = document.getElementById("pacman-install-dialog");
  document.getElementById("btn-open-pacman-install").addEventListener("click", () => pacDialog.showModal());
  document.getElementById("pacman-install-close").addEventListener("click", () => pacDialog.close());
  document.getElementById("pacman-search-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    const q = document.getElementById("pacman-search-input").value.trim();
    const box = document.getElementById("pacman-search-results");
    if (q.length < 2) return;
    box.replaceChildren(el("p", { class: "muted", text: "Searching official repos & AUR via yay..." }));
    try {
      const res = await apiJson(`/api/pacman/search?q=${encodeURIComponent(q)}`);
      if (!res.results?.length) {
        box.replaceChildren(el("p", { class: "muted", text: "No packages matched." }));
        return;
      }
      box.replaceChildren(
        ...res.results.map((r) =>
          el("div", { class: "promote-item" }, [
            el("div", {}, [
              el("strong", { text: r.name }),
              el("span", { class: `badge ${r.repo === "aur" ? "badge-aur" : "badge-pacman"}`, style: "margin-inline-start:0.4rem", text: `${r.repo} ${r.version}` }),
              r.installed && el("span", { class: "badge badge-bin", style: "margin-inline-start:0.35rem", text: "Installed" }),
              el("div", { class: "row-sub", text: r.description }),
            ]),
            el("button", {
              type: "button",
              class: "btn btn-sm btn-primary",
              disabled: r.installed,
              text: r.installed ? "Installed" : "Install",
              onClick: async () => {
                pacDialog.close();
                try {
                  const j = await apiJson("/api/pacman/install", {
                    method: "POST",
                    headers: { "Content-Type": "application/json" },
                    body: JSON.stringify({ name: r.name, repo: r.repo }),
                  });
                  await trackJobModal(j.job_id, `Installing ${r.name}`, {
                    onComplete: () => refreshAppState({ silent: true }),
                  });
                  await refreshAppState({ silent: true });
                  showToast(`Installed ${r.name}`, "success");
                } catch (err) {
                  showToast(`Install failed: ${err.message}`, "error");
                }
              },
            }),
          ])
        )
      );
    } catch (err) {
      box.replaceChildren(el("div", { class: "danger-banner", text: err.message }));
    }
  });

  // Clean Orphans
  document.getElementById("btn-clean-orphans").addEventListener("click", async () => {
    try {
      const res = await apiJson("/api/pacman/clean-orphans", { method: "POST" });
      await trackJobModal(res.job_id, "Cleaning Pacman Orphans", {
        onComplete: () => refreshAppState({ silent: true }),
      });
      await refreshAppState({ silent: true });
      showToast("Orphan packages cleaned.", "success");
    } catch (err) {
      showToast(`Orphan cleanup failed: ${err.message}`, "error");
    }
  });

  // Detail modal tabs + close + uninstall dialog controller
  document.getElementById("pkg-detail-close").addEventListener("click", () => document.getElementById("pkg-detail-dialog").close(""));
  setupUninstallDialog();
  const dTabs = [...document.querySelectorAll('.dialog-tabs [role="tab"]')];
  dTabs.forEach((tab, idx) => {
    tab.addEventListener("click", () => selectDetailTab(tab.dataset.dtab));
    tab.addEventListener("keydown", (e) => {
      if (e.key === "ArrowRight") {
        const next = dTabs[(idx + 1) % dTabs.length];
        next.focus();
        selectDetailTab(next.dataset.dtab);
      } else if (e.key === "ArrowLeft") {
        const prev = dTabs[(idx - 1 + dTabs.length) % dTabs.length];
        prev.focus();
        selectDetailTab(prev.dataset.dtab);
      }
    });
  });
}

async function openSystemPath(path) {
  try {
    await apiJson("/api/system/open-path", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ path }),
    });
  } catch (err) {
    showToast(err.message, "error");
  }
}

// ---------- Wire Table Sorts, Searches, and Init ----------
function wireInteractions() {
  for (const btn of document.querySelectorAll(".nav-btn[data-view]")) {
    btn.addEventListener("click", () => switchView(btn.dataset.view));
  }
  document.getElementById("btn-quick-put-bin").addEventListener("click", () => switchView("bin"));
  document.getElementById("btn-global-refresh").addEventListener("click", () => refreshAppState({ silent: false }));

  document.getElementById("pkg-search").addEventListener("input", (e) => {
    state.pkgQuery = e.target.value;
    state.pkgLimit = 180;
    renderPackagesView();
  });

  document.getElementById("pkg-sort-select").addEventListener("change", (e) => {
    const [key, dir] = e.target.value.split(":");
    state.pkgSort = { key, dir };
    renderPackagesView();
  });

  for (const btn of document.querySelectorAll("#pkg-table thead button[data-sort]")) {
    btn.addEventListener("click", () => {
      const k = btn.dataset.sort;
      state.pkgSort = { key: k, dir: state.pkgSort.key === k && state.pkgSort.dir === "asc" ? "desc" : "asc" };
      renderPackagesView();
    });
  }

  document.getElementById("bin-filter-input").addEventListener("input", (e) => {
    state.binQuery = e.target.value;
    renderBinView();
  });
  for (const btn of document.querySelectorAll("#bin-table thead button[data-sort]")) {
    btn.addEventListener("click", () => {
      const k = btn.dataset.sort;
      state.binSort = { key: k, dir: state.binSort.key === k && state.binSort.dir === "asc" ? "desc" : "asc" };
      renderBinView();
    });
  }

  document.getElementById("history-search").addEventListener("input", (e) => {
    state.historyQuery = e.target.value;
    renderHistoryView();
  });
  document.getElementById("history-action-filter").addEventListener("change", (e) => {
    state.historyAction = e.target.value;
    renderHistoryView();
  });
}

document.addEventListener("DOMContentLoaded", async () => {
  setupDialogFallbacks();
  setupFormValidationSync();
  setupThemeControl();
  setupScaleControl();
  wireInteractions();
  setupCurlStudio();
  setupBinManager();
  setupSettingsAndModals();

  await Promise.all([loadInventory(false), loadHistory(), loadIconSuggestions()]);
});
