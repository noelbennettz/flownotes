/**
 * Main controller: tree, note switching, debounced autosave, Ctrl+K search,
 * M3 dialogs, drawer, theme and language. All requests are same-origin.
 */
import {
  apiFetch,
  apiJson,
  applyTheme,
  applyTone,
  askLink,
  askText,
  confirmAction,
  showMenu,
  showSnackbar,
  storedTheme,
  storedTone,
  toggleExplicitTheme,
  watchSystemTheme,
} from "./ui.js";
import { LOCALES, getLocale, initI18n, localeInfo, setLocale, t } from "./i18n.js";

const SAVE_DELAY = 600;
const DRAFT_DELAY = 400;
const SEARCH_DELAY = 150;
const SYNC_POLL_INTERVAL = 2500;
const TREE_POLL_INTERVAL = 5000;
const META_CHECK_INTERVAL = 1500;
const SYNC_NOTICE_GAP = 12000;
const MOBILE_QUERY = "(max-width: 900px)";

const STATUS_KEYS = {
  saved: "status.saved",
  saving: "status.saving",
  dirty: "status.dirty",
  error: "status.error",
};

const ICONS = {
  chevron:
    '<svg viewBox="0 0 24 24" width="16" height="16" aria-hidden="true"><path d="M10 8l4 4-4 4" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"/></svg>',
  noteAdd:
    '<svg viewBox="0 0 24 24" width="18" height="18" aria-hidden="true"><path d="M12 6v12M6 12h12" stroke="currentColor" stroke-width="1.9" stroke-linecap="round"/></svg>',
  rename:
    '<svg viewBox="0 0 24 24" width="18" height="18" aria-hidden="true"><path d="M15.5 4.9a1.9 1.9 0 0 1 2.7 2.7L8.6 17.2 5 18l.8-3.6z" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linejoin="round"/></svg>',
  trash:
    '<svg viewBox="0 0 24 24" width="18" height="18" aria-hidden="true"><path d="M5 7h14M9.5 7V5.2h5V7M6.8 7l.6 12h9.2l.6-12" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round"/></svg>',
};

const els = {
  layout: document.getElementById("layout"),
  drawer: document.getElementById("drawer"),
  scrim: document.getElementById("drawer-scrim"),
  tree: document.getElementById("tree"),
  breadcrumb: document.getElementById("breadcrumb"),
  outlineButton: document.getElementById("btn-outline"),
  outlinePanel: document.getElementById("outline-panel"),
  outlineList: document.getElementById("outline-list"),
  outlineEmpty: document.getElementById("outline-empty"),
  outlineClose: document.getElementById("btn-outline-close"),
  status: document.getElementById("save-status"),
  canvas: document.getElementById("canvas"),
  editorHost: document.getElementById("editor"),
  newNote: document.getElementById("btn-new-note"),
  newFolder: document.getElementById("btn-new-folder"),
  searchTrigger: document.getElementById("btn-search"),
  themeButton: document.getElementById("btn-theme"),
  languageButton: document.getElementById("btn-language"),
  exportButton: document.getElementById("btn-export"),
  toggleDrawer: document.getElementById("btn-toggle-drawer"),
  closeDrawer: document.getElementById("btn-close-drawer"),
  userName: document.getElementById("user-name"),
  userAvatar: document.getElementById("user-avatar"),
  searchDialog: document.getElementById("search-dialog"),
  searchInput: document.getElementById("search-input"),
  searchResults: document.getElementById("search-results"),
  settingsLink: document.getElementById("btn-settings"),
  settingsBack: document.getElementById("btn-settings-back"),
  trashButton: document.getElementById("btn-trash"),
  trashDialog: document.getElementById("trash-dialog"),
  trashHint: document.getElementById("trash-hint"),
  trashList: document.getElementById("trash-list"),
  trashEmpty: document.getElementById("trash-empty"),
  trashClose: document.getElementById("trash-close"),
};

const state = {
  username: null,
  tree: [],
  currentPath: null,
  version: null,
  // The text this device last read from (or wrote to) the server. It is sent back as
  // base_content so a save that lost the race is merged instead of overwriting the other side.
  baseMarkdown: null,
  dirty: false,
  saveTimer: null,
  searchTimer: null,
  draftTimer: null,
  searchResults: [],
  searchIndex: -1,
  searchAbort: null,
  searchQuery: "",
  searchHasMore: false,
  pendingMarkdown: null,
  // Text sent by the hidden-tab keepalive flush; its response is unreadable, so the outcome
  // is confirmed by comparing the stored note when the tab becomes visible again.
  pendingWrite: null,
  expanded: new Set(),
  // Only open folders have rows in the DOM, so these two maps are how the rest of the code
  // reaches a node: treeIndex is the data, nodeElements the rendered wrapper (if any).
  treeIndex: new Map(),
  nodeElements: new Map(),
  outlineOpen: false,
  outlineHeadings: [],
  outlineSignature: null,
  outlineJumpAt: 0,
  outlineActiveIndex: -1,
  outlineHeadingEls: [],
};

let currentStatus = "saved";
let lastSyncNotice = 0;

/** Background sync notices are throttled so two people editing continuously do not toast per save. */
function showSyncNotice(key, params) {
  const now = Date.now();
  if (now - lastSyncNotice < SYNC_NOTICE_GAP) return;
  lastSyncNotice = now;
  showSnackbar(t(key, params));
}

initI18n();
applyTheme(storedTheme());
applyTone(storedTone());

function scopedKey(name) {
  return `flownotes:${name}:${state.username || "anon"}`;
}

/* ---------- Unsaved drafts ---------- */

// A draft is the text this browser had in a note when the tab went away before the 600 ms
// autosave could land (offline, a failed save, a reload). It never leaves the device, it is
// cleared as soon as the server has the same text, and it is capped so a huge note cannot fill
// the storage quota and break the rest of the UI.
const DRAFT_MAX_CHARS = 512 * 1024;

function draftKey(path) {
  return scopedKey(`draft:${path}`);
}

function saveDraft(path, content) {
  if (!path || typeof content !== "string" || content.length > DRAFT_MAX_CHARS) return;
  try {
    localStorage.setItem(draftKey(path), JSON.stringify({ content, at: Date.now() }));
  } catch {
    // Storage full or blocked: autosave is still the primary path.
  }
}

function readDraft(path) {
  try {
    const raw = localStorage.getItem(draftKey(path));
    if (!raw) return null;
    const parsed = JSON.parse(raw);
    return parsed && typeof parsed.content === "string" ? parsed : null;
  } catch {
    return null;
  }
}

function clearDraft(path) {
  try {
    localStorage.removeItem(draftKey(path));
  } catch {
    /* ignore */
  }
}

/** Deleting a folder must not leave drafts of its notes behind. */
function clearDraftTree(path) {
  const prefix = `flownotes:draft:${path}/`;
  const suffix = `:${state.username || "anon"}`;
  try {
    const stale = [];
    for (let index = 0; index < localStorage.length; index += 1) {
      const key = localStorage.key(index);
      if (key && key.startsWith(prefix) && key.endsWith(suffix)) stale.push(key);
    }
    stale.forEach((key) => localStorage.removeItem(key));
  } catch {
    /* ignore */
  }
}

function readJson(key, fallback) {
  try {
    const raw = localStorage.getItem(key);
    return raw ? JSON.parse(raw) : fallback;
  } catch (error) {
    return fallback;
  }
}

function setStatus(name, text) {
  currentStatus = name;
  els.status.dataset.state = name;
  els.status.textContent = text || t(STATUS_KEYS[name] || "status.saved");
}

function isMobile() {
  return window.matchMedia(MOBILE_QUERY).matches;
}

function setDrawer(collapsed, { persist = true } = {}) {
  els.layout.classList.toggle("is-collapsed", collapsed);
  if (persist) localStorage.setItem("flownotes:drawer", collapsed ? "collapsed" : "open");
}

function restoreDrawer() {
  const stored = localStorage.getItem("flownotes:drawer");
  if (stored === "open" || stored === "collapsed") {
    setDrawer(stored === "collapsed", { persist: false });
  } else {
    setDrawer(isMobile(), { persist: false });
  }
}

const SETTINGS_PATH = "/settings";
// The open note lives in the address bar, so a reload, a bookmark or a link pasted into
// another browser all land on the same note. localStorage is only the fallback for "/":
// private windows, blocked storage and cleared site data would otherwise send the user back
// to whichever note happens to come first in the tree.
const NOTE_PARAM = "note";

function currentView() {
  return window.location.pathname === SETTINGS_PATH ? "settings" : "notes";
}

function noteFromUrl() {
  const value = new URLSearchParams(window.location.search).get(NOTE_PARAM);
  return value || null;
}

function noteUrl(path) {
  return path ? `/?${NOTE_PARAM}=${encodeURIComponent(path)}` : "/";
}

/** Keep the address bar on the note that is open, without adding history entries. */
function syncUrlToNote(path) {
  const here = window.location.pathname + window.location.search;
  if (here !== SETTINGS_PATH && here !== noteUrl(path)) {
    history.replaceState({ view: "notes" }, "", noteUrl(path));
  }
}

function applyDocumentTitle() {
  if (currentView() === "settings") {
    document.title = `${t("settings.title")} · ${t("app.name")}`;
    return;
  }
  document.title = state.username ? `${state.username} · ${t("app.name")}` : t("app.name");
}

/**
 * The editor bundle is ~570 kB and only the notes view needs it, so load it when a note is
 * first opened instead of on every page load (a deep link to /settings never fetches it).
 */
let editor = null;

/**
 * The account-relative note path a Markdown href points at, whether or not that note exists.
 * A `.md` link is resolved against the open note's folder (a leading `/` starts at the account
 * root); web URLs and other relative links return null and keep their normal browser meaning.
 */
function resolveNotePath(href) {
  const raw = String(href || "").trim();
  if (!raw) return null;
  if (/^[a-z][a-z0-9+.-]*:/i.test(raw) || raw.startsWith("//")) return null;
  const clean = raw.split("#")[0].split("?")[0];
  if (!clean || !clean.toLowerCase().endsWith(".md")) return null;
  let decoded = clean;
  try {
    decoded = decodeURIComponent(clean);
  } catch (error) {
    return null;
  }
  const parts = decoded.startsWith("/")
    ? []
    : state.currentPath
      ? state.currentPath.split("/").slice(0, -1)
      : [];
  for (const segment of decoded.replace(/^\/+/, "").split("/")) {
    if (!segment || segment === ".") continue;
    if (segment === "..") {
      if (parts.length) parts.pop();
    } else {
      parts.push(segment);
    }
  }
  return parts.length ? parts.join("/") : null;
}

function noteExists(path) {
  return state.treeIndex.get(path)?.type === "file";
}

async function ensureEditor() {
  if (editor) return editor;
  const { createEditor } = await import("./editor.js");
  editor = createEditor({
    element: els.editorHost,
    onChange: (markdown) => {
      state.pendingMarkdown = markdown;
      state.dirty = true;
      setStatus("dirty");
      scheduleDraft();
      scheduleSave();
      scheduleOutlineRefresh();
    },
    onUpload: (phase, message) => {
      if (phase === "start") setStatus("saving", t("status.saving"));
      else if (phase === "done") setStatus(state.dirty ? "dirty" : "saved");
      else {
        // Show the server's reason (quota, size, format) instead of a generic failure.
        setStatus("error", message || t("toast.imageUploadFailed"));
        showSnackbar(message || t("toast.imageUploadFailed"));
      }
    },
    // Programmatic loads (open, remote reload, reset) report fresh headings here. While the
    // panel is closed there is no reason to build its DOM at all; setOutlineOpen() refreshes it.
    onOutlineChange: (headings) => {
      if (state.outlineOpen) renderOutline(headings);
    },
    onRequestLink: ({ text }) => askLink({ text }),
    resolveLink: (href) => {
      const path = resolveNotePath(href);
      if (!path) return { kind: "external" };
      return { kind: noteExists(path) ? "note" : "missing", path };
    },
    onLinkClick: (href) => {
      const target = resolveNotePath(href);
      if (target) {
        if (noteExists(target)) {
          void openNote(target);
        } else {
          showSnackbar(t("link.missingTooltip", { path: target }));
        }
        return true;
      }
      if (/^(?:https?:|mailto:)/i.test(href)) {
        window.open(href, "_blank", "noopener,noreferrer");
        return true;
      }
      return false;
    },
  });
  editor.setPlaceholder(t("editor.placeholder"));
  return editor;
}

function scheduleSave() {
  window.clearTimeout(state.saveTimer);
  state.saveTimer = window.setTimeout(() => {
    // The local copy goes first: if the request fails or the tab dies mid-save, the text is
    // still here when the note is opened again.
    saveDraft(state.currentPath, state.pendingMarkdown);
    void flushSave();
  }, SAVE_DELAY);
}

/** Keep the local copy a little fresher than the save timer, without writing on every key. */
function scheduleDraft() {
  window.clearTimeout(state.draftTimer);
  state.draftTimer = window.setTimeout(() => {
    state.draftTimer = null;
    saveDraft(state.currentPath, state.pendingMarkdown);
  }, DRAFT_DELAY);
}

// Only one save may be in flight: a second request quoting the same base would race the first
// and turn an ordinary merge into a conflict copy. Later edits wait for it and are merged next.
let saveInFlight = null;

async function flushSave() {
  window.clearTimeout(state.saveTimer);
  state.saveTimer = null;
  if (!state.dirty || !state.currentPath || state.pendingMarkdown === null) {
    state.pendingWrite = null;
    return true;
  }

  if (saveInFlight) {
    const previous = await saveInFlight.catch(() => false);
    if (!previous) return false;
    if (state.currentPath === null) return true;
    return flushSave();
  }

  const path = state.currentPath;
  if (state.pendingWrite?.path === path) {
    // A keepalive flush may already have stored the text it sent; its response was unreadable.
    // Settle it first so this save quotes the right base.
    await confirmPendingWrite(path);
    if (state.currentPath !== path) return false;
    if (!state.dirty) return true;
  }

  const content = state.pendingMarkdown;
  if (content === null) return true;
  setStatus("saving");
  // base_content lets the server merge when another device saved between our read and this
  // write; without it a mismatch is a plain 409.
  const body = { path, content, base_version: state.version };
  if (typeof state.baseMarkdown === "string") body.base_content = state.baseMarkdown;

  saveInFlight = (async () => {
    try {
      const data = await apiJson("/api/note", { method: "PUT", body });
      applySaveResult(path, content, data);
      return true;
    } catch (error) {
      if (state.currentPath !== path) return false;
      if (error.status === 404) {
        // Renamed or deleted on another device: drop the stale entry from the tree.
        void refreshTree().catch(() => {});
      }
      setStatus("error", error.message || t("status.error"));
      return false;
    }
  })();
  try {
    return await saveInFlight;
  } finally {
    saveInFlight = null;
  }
}

/* ---------- Concurrent edits ---------- */

/**
 * Apply the server's answer to a save. Three shapes matter: a note that vanished before the
 * write landed (the text was kept as a new note), a merge that could not place both edits
 * (both texts survive, this device's in a “(conflict …)” copy), and a clean merge whose text
 * has to replace what the editor is showing.
 */
function applySaveResult(path, sent, data) {
  const copy = data.conflict_copy;
  const serverText = typeof data.content === "string" ? data.content : null;
  if (copy && !data.missing && state.pendingMarkdown === sent) {
    // A true same-character overlap: stay in this note on the server's version and offer the
    // copy holding this device's text, instead of silently moving one reader to another file.
    state.version = data.version ?? state.version;
    state.baseMarkdown = serverText ?? sent;
    state.pendingMarkdown = serverText ?? sent;
    state.pendingWrite = null;
    state.dirty = false;
    setStatus("saved");
    clearDraft(path);
    if (serverText !== null && serverText !== sent) {
      editor?.setMarkdown(serverText, { restoreSelection: true });
    }
    void refreshTree().catch(() => {});
    showSnackbar(t("toast.keptBoth", { path: copy }), {
      actionLabel: t("toast.openCopy"),
      onAction: () => void openNote(copy),
      timeout: 12000,
    });
    return;
  }
  if (data.missing || copy) {
    // Follow this device's text to the note that now holds it, so the editor and the file stay
    // in sync; the original keeps whatever the other device saved.
    state.currentPath = copy || path;
    state.version = copy ? (data.conflict_copy_version ?? null) : (data.version ?? null);
    state.baseMarkdown = sent;
    // A keepalive write for the original path must not be confirmed against this copy later.
    state.pendingWrite = null;
    clearDraft(path);
    localStorage.setItem(scopedKey("last-note"), state.currentPath);
    syncUrlToNote(state.currentPath);
    expandAncestors(state.currentPath);
    renderBreadcrumb(state.currentPath);
    void refreshTree().catch(() => {});
    if (state.pendingMarkdown !== sent) {
      // Keystrokes arrived while saving: keep them and write them into the copy next tick.
      state.dirty = true;
      setStatus("dirty");
      scheduleSave();
    } else {
      state.pendingMarkdown = sent;
      state.dirty = false;
      setStatus("saved");
    }
    const message = data.missing
      ? t("toast.savedAsCopy", { path: copy })
      : t("toast.keptBoth", { path: copy });
    showSnackbar(message, {
      // A renamed or deleted original has nothing left to open; the copy is what matters.
      actionLabel: data.missing ? undefined : t("toast.openOriginal"),
      onAction: data.missing ? undefined : () => void openNote(path),
      timeout: 8000,
    });
    return;
  }

  const mergedText = typeof data.content === "string" ? data.content : sent;
  if (state.pendingMarkdown !== sent) {
    // Keystrokes arrived while saving. Quote exactly the text this save carried, so the next
    // tick merges those keystrokes on top of whatever the server now holds instead of writing
    // this device's older text over the merge.
    state.baseMarkdown = sent;
    state.version = data.sent_version ?? state.version;
    setStatus("dirty");
    scheduleSave();
    return;
  }
  state.version = data.version ?? state.version;
  state.baseMarkdown = mergedText;
  state.pendingMarkdown = mergedText;
  state.dirty = false;
  setStatus("saved");
  // The server has this text now, so the local copy has nothing left to protect.
  clearDraft(state.currentPath);
  if (mergedText !== sent && editor) {
    editor.setMarkdown(mergedText, { restoreSelection: true });
  }
  if (data.merged) showSyncNotice("toast.merged");
}

/** Coming back to the tab: pick up edits saved elsewhere while this note was idle. */
let lastMetaCheck = 0;

/**
 * The response of the keepalive PUT sent while the tab was hidden cannot be read, so its
 * outcome is unknown. Whatever the file now holds becomes this device's merge base; if the
 * stored text is exactly what was sent, the save is simply done. A keepalive write that the
 * server merged with another device's edits arrives here as different text, and showing it
 * keeps the editor from re-saving a stale version over the merge.
 */
async function confirmPendingWrite(path) {
  const pending = state.pendingWrite;
  if (!pending || pending.path !== path) return false;
  state.pendingWrite = null;
  try {
    const data = await apiJson(`/api/note?path=${encodeURIComponent(path)}`);
    if (state.currentPath !== path) return false;
    const stored = data.content ?? "";
    state.version = data.version ?? null;
    state.baseMarkdown = stored;
    if (state.pendingMarkdown !== pending.content) {
      // Newer keystrokes are waiting; they will merge against the stored text on the next tick.
      return false;
    }
    state.pendingMarkdown = stored;
    state.dirty = false;
    setStatus("saved");
    if (stored !== pending.content) {
      editor?.setMarkdown(stored, { restoreSelection: true });
      showSyncNotice("toast.merged");
    }
    return true;
  } catch (error) {
    return false;
  }
}

async function syncOpenNote() {
  if (document.visibilityState !== "visible") return;
  const path = state.currentPath;
  if (!path) return;

  // A pending keepalive write is the likely reason the version looks stale; settle it (or
  // save newer text on top) before treating any difference as an edit from another device.
  if (state.pendingWrite) {
    if (state.pendingWrite.path !== path) {
      state.pendingWrite = null;
    } else {
      await flushSave();
      if (state.currentPath !== path || state.dirty) return;
    }
  }

  if (state.dirty) return;
  if (Date.now() - lastMetaCheck < META_CHECK_INTERVAL) return;
  lastMetaCheck = Date.now();
  try {
    const meta = await apiJson(`/api/note/meta?path=${encodeURIComponent(path)}`);
    if (state.currentPath !== path || state.dirty) return;
    if (!meta.version || meta.version === state.version) return;
    const data = await apiJson(`/api/note?path=${encodeURIComponent(path)}`);
    if (state.currentPath !== path || state.dirty) return;
    const view = await ensureEditor();
    state.version = data.version ?? null;
    state.baseMarkdown = data.content ?? "";
    state.pendingMarkdown = null;
    view.setMarkdown(data.content || "", { restoreSelection: true });
    setStatus("saved");
    showSyncNotice("toast.reloadedFromServer");
  } catch (error) {
    if (error.status !== 404) return;
    // Deleted or renamed elsewhere: clear the stale note instead of silently saving into nothing.
    window.clearTimeout(state.saveTimer);
    state.currentPath = null;
    state.version = null;
    state.dirty = false;
    state.pendingMarkdown = null;
    resetEditorView();
    localStorage.removeItem(scopedKey("last-note"));
    showSnackbar(t("toast.noteGone"));
    await refreshTree().catch(() => {});
  }
}

/* ---------- Foreground sync polling ---------- */

let syncPollTimer = null;
let syncPollBusy = false;
let lastTreePoll = 0;

function stopSyncPolling() {
  if (syncPollTimer !== null) {
    window.clearInterval(syncPollTimer);
    syncPollTimer = null;
  }
}

function startSyncPolling() {
  if (syncPollTimer !== null) return;
  if (document.visibilityState !== "visible" || currentView() !== "notes") return;
  syncPollTimer = window.setInterval(() => void pollRemoteChanges(), SYNC_POLL_INTERVAL);
}

function treeIsBusy() {
  if (dragState) return true;
  return Boolean(document.querySelector(".dialog-scrim:not([hidden])"));
}

async function pollRemoteChanges() {
  if (syncPollBusy || document.visibilityState !== "visible" || currentView() !== "notes") return;
  syncPollBusy = true;
  try {
    await syncOpenNote();
    const now = Date.now();
    if (now - lastTreePoll >= TREE_POLL_INTERVAL && !treeIsBusy()) {
      lastTreePoll = now;
      await refreshTree();
    }
  } catch (error) {
    /* Offline or navigating away: the next tick retries. */
  } finally {
    syncPollBusy = false;
  }
}

/** Send pending edits when the tab is closed or hidden (keepalive fetch). */
function flushOnLeave() {
  if (!state.dirty || !state.currentPath || state.pendingMarkdown === null) return;
  const path = state.currentPath;
  const content = state.pendingMarkdown;
  if (state.pendingWrite?.path === path && state.pendingWrite.content === content) return;
  // The response cannot be read while the page is going away, so remember what was sent and
  // stay dirty: syncOpenNote() confirms the write when the tab is shown again. Marking the
  // note clean here would also lose the text if the keepalive request never arrived.
  state.pendingWrite = { path, content };
  saveDraft(path, content);
  window.clearTimeout(state.saveTimer);
  state.saveTimer = null;
  try {
    fetch("/api/note", {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ path, content, base_version: state.version }),
      keepalive: true,
    }).catch(() => {});
  } catch (error) {
    /* Nothing else we can do while unloading. */
  }
}

function displayName(name) {
  return name.replace(/\.md$/i, "");
}

function renderNode(node, depth) {
  if (node.type === "folder") {
    const wrapper = document.createElement("div");
    wrapper.className = "tree-node";
    wrapper.dataset.path = node.path;
    wrapper.dataset.type = "folder";
    if (state.expanded.has(node.path)) wrapper.classList.add("is-open");

    const row = document.createElement("div");
    row.className = "tree-row tree-row--folder";
    row.style.paddingInlineStart = `${8 + depth * 14}px`;
    row.dataset.path = node.path;
    row.dataset.type = "folder";
    row.tabIndex = 0;
    row.setAttribute("role", "treeitem");
    row.setAttribute("aria-expanded", String(state.expanded.has(node.path)));
    row.draggable = true;

    const toggle = document.createElement("button");
    toggle.type = "button";
    toggle.className = "tree-toggle";
    toggle.dataset.action = "toggle";
    toggle.setAttribute("aria-label", node.name);
    toggle.innerHTML = ICONS.chevron;

    const label = document.createElement("span");
    label.className = "tree-label";
    label.textContent = node.name;

    const actions = document.createElement("span");
    actions.className = "tree-actions";
    actions.innerHTML =
      `<button type="button" class="tree-action" data-action="new-note" title="${t("sidebar.newNote")}" aria-label="${t("sidebar.newNote")}">${ICONS.noteAdd}</button>` +
      `<button type="button" class="tree-action" data-action="rename" title="${t("common.rename")}" aria-label="${t("common.rename")}">${ICONS.rename}</button>` +
      `<button type="button" class="tree-action" data-action="delete" title="${t("common.delete")}" aria-label="${t("common.delete")}">${ICONS.trash}</button>`;

    row.append(toggle, label, actions);

    const children = document.createElement("div");
    children.className = "tree-children";

    wrapper.append(row, children);
    state.nodeElements.set(node.path, wrapper);
    // A closed folder costs three elements; its children are built the first time it opens.
    if (state.expanded.has(node.path)) fillChildren(wrapper, node);
    return wrapper;
  }

  const row = document.createElement("div");
  row.className = "tree-row tree-row--file";
  row.style.paddingInlineStart = `${8 + depth * 14 + 28}px`;
  row.dataset.path = node.path;
  row.dataset.type = "file";
  row.tabIndex = 0;
  row.setAttribute("role", "treeitem");
  row.draggable = true;
  if (node.path === state.currentPath) row.classList.add("is-active");

  const label = document.createElement("span");
  label.className = "tree-label";
  label.textContent = displayName(node.name);

  const actions = document.createElement("span");
  actions.className = "tree-actions";
  actions.innerHTML =
    `<button type="button" class="tree-action" data-action="rename" title="${t("common.rename")}" aria-label="${t("common.rename")}">${ICONS.rename}</button>` +
    `<button type="button" class="tree-action" data-action="delete" title="${t("common.delete")}" aria-label="${t("common.delete")}">${ICONS.trash}</button>`;

  row.append(label, actions);
  return row;
}

function renderTree() {
  els.tree.textContent = "";
  state.nodeElements.clear();
  state.treeIndex.clear();
  const index = (nodes) => {
    nodes.forEach((node) => {
      state.treeIndex.set(node.path, node);
      index(node.children || []);
    });
  };
  index(state.tree);
  if (state.tree.length === 0) {
    const empty = document.createElement("p");
    empty.className = "tree__empty";
    empty.textContent = t("canvas.emptyTitle");
    els.tree.append(empty);
    return;
  }
  state.tree.forEach((node) => els.tree.append(renderNode(node, 0)));
}

/** Rows for a folder's children, built on first open instead of on every page load. */
function fillChildren(wrapper, node) {
  if (wrapper.dataset.loaded === "1") return;
  wrapper.dataset.loaded = "1";
  const box = wrapper.lastElementChild;
  const depth = node.path.split("/").length;
  (node.children || []).forEach((child) => box.append(renderNode(child, depth)));
}

function highlightCurrent() {
  els.tree.querySelectorAll(".tree-row").forEach((row) => {
    const active = row.dataset.type === "file" && row.dataset.path === state.currentPath;
    row.classList.toggle("is-active", active);
  });
}

/**
 * Reflect state.expanded on the tree. Folders that should be open have their rows built first
 * (top-down, because a child's wrapper only exists once its parent is rendered), then the open
 * class is set. Nothing is thrown away: a click that only changes open state stays cheap.
 */
function applyExpanded() {
  const visit = (nodes) => {
    nodes.forEach((node) => {
      if (node.type !== "folder") return;
      const wrapper = state.nodeElements.get(node.path);
      if (!wrapper) return;
      const open = state.expanded.has(node.path);
      wrapper.classList.toggle("is-open", open);
      const row = wrapper.firstElementChild;
      if (row) row.setAttribute("aria-expanded", String(open));
      if (!open) return;
      fillChildren(wrapper, node);
      visit(node.children || []);
    });
  };
  visit(state.tree);
}

let treeEtag = null;

async function refreshTree() {
  // The server answers 304 while the tree's shape is unchanged, in which case the DOM is
  // already right and there is nothing to parse or rebuild.
  const headers = treeEtag ? { "If-None-Match": treeEtag } : {};
  const response = await apiFetch("/api/tree", { headers, allow304: true });
  if (response.status === 304) return;
  treeEtag = response.headers.get("ETag");
  const data = await response.json();
  state.tree = Array.isArray(data.tree) ? data.tree : [];
  renderTree();
  highlightCurrent();
  // A renamed, created or deleted note changes which links point at a live target.
  editor?.refreshLinks();
}

function persistExpanded() {
  localStorage.setItem(scopedKey("expanded"), JSON.stringify([...state.expanded]));
}

function expandAncestors(path) {
  const parts = path.split("/");
  parts.pop();
  let current = "";
  parts.forEach((part) => {
    current = current ? `${current}/${part}` : part;
    state.expanded.add(current);
  });
  persistExpanded();
}

function renderBreadcrumb(path) {
  els.breadcrumb.textContent = "";
  if (!path) return;
  const parts = displayName(path).split("/");
  parts.forEach((part, index) => {
    const item = document.createElement("span");
    item.className = "breadcrumb__item";
    item.textContent = part;
    els.breadcrumb.append(item);
    if (index < parts.length - 1) {
      const separator = document.createElement("span");
      separator.className = "breadcrumb__sep";
      separator.textContent = "/";
      els.breadcrumb.append(separator);
    }
  });
}

/* ---------- Document outline ---------- */

let outlineRefreshTimer = null;

/** DOM headings in document order, matching getHeadings(); cached between document edits. */
function outlineHeadingElements() {
  const cached = state.outlineHeadingEls;
  if (cached.length && cached[0].isConnected && cached[cached.length - 1].isConnected) {
    return cached;
  }
  const headings = [...els.editorHost.querySelectorAll("h1, h2, h3, h4, h5, h6")].filter((heading) =>
    heading.textContent.trim(),
  );
  state.outlineHeadingEls = headings;
  return headings;
}

function markOutlineActive(index) {
  const items = els.outlineList.querySelectorAll(".outline__item");
  if (state.outlineActiveIndex !== index) {
    const previous = items[state.outlineActiveIndex];
    if (previous) {
      previous.classList.remove("is-active");
      previous.removeAttribute("aria-current");
    }
    const next = items[index];
    if (next) {
      next.classList.add("is-active");
      next.setAttribute("aria-current", "location");
    }
    state.outlineActiveIndex = index;
  }
  const active = items[index];
  if (!active || !state.outlineOpen) return;
  const box = els.outlineList.getBoundingClientRect();
  const rect = active.getBoundingClientRect();
  if (rect.top < box.top) els.outlineList.scrollTop -= box.top - rect.top;
  else if (rect.bottom > box.bottom) els.outlineList.scrollTop += rect.bottom - box.bottom;
}

function updateOutlineActive() {
  const items = els.outlineList.querySelectorAll(".outline__item");
  if (!items.length) return;
  // A click sets the active row itself; the scroll it causes must not immediately undo that
  // (a short note cannot always scroll the chosen heading all the way to the top).
  if (Date.now() - state.outlineJumpAt < 400) return;
  const headings = outlineHeadingElements();
  if (!headings.length) return;
  const threshold = els.canvas.getBoundingClientRect().top + 96;
  let low = 0;
  let high = headings.length - 1;
  let active = 0;
  while (low <= high) {
    const middle = (low + high) >> 1;
    if (headings[middle].getBoundingClientRect().top <= threshold) {
      active = middle;
      low = middle + 1;
    } else {
      high = middle - 1;
    }
  }
  markOutlineActive(Math.min(active, items.length - 1));
}

function renderOutline(headings = []) {
  state.outlineHeadings = Array.isArray(headings) ? headings : [];
  const signature = state.outlineHeadings.map((heading) => `${heading.level}:${heading.text}`).join("\n");
  if (signature !== state.outlineSignature) {
    state.outlineSignature = signature;
    state.outlineActiveIndex = -1;
    const minLevel = state.outlineHeadings.length
      ? Math.min(...state.outlineHeadings.map((heading) => Math.max(1, heading.level || 1)))
      : 1;
    const fragment = document.createDocumentFragment();
    state.outlineHeadings.forEach((heading, index) => {
      const level = Math.max(1, heading.level || 1);
      const item = document.createElement("button");
      item.type = "button";
      item.className = "outline__item";
      item.dataset.index = String(index);
      item.dataset.level = String(level);
      item.style.paddingInlineStart = `${12 + (level - minLevel) * 14}px`;
      item.textContent = heading.text;
      item.title = heading.text;
      fragment.append(item);
    });
    els.outlineList.replaceChildren(fragment);
  }
  state.outlineHeadingEls = [];
  const empty = state.outlineHeadings.length === 0;
  els.outlineEmpty.hidden = !empty;
  els.outlineList.hidden = empty;
  if (!empty) updateOutlineActive();
}

/** Coalesce outline updates while typing; changing a heading text updates it after the pause. */
function scheduleOutlineRefresh() {
  if (!state.outlineOpen) return;
  if (outlineRefreshTimer !== null) window.clearTimeout(outlineRefreshTimer);
  outlineRefreshTimer = window.setTimeout(() => {
    outlineRefreshTimer = null;
    if (!state.outlineOpen || !editor) return;
    renderOutline(editor.getHeadings());
  }, 120);
}

function setOutlineOpen(open) {
  const next = Boolean(open);
  if (next === state.outlineOpen) return;
  state.outlineOpen = next;
  els.outlinePanel.hidden = !next;
  els.outlineButton.classList.toggle("is-active", next);
  els.outlineButton.setAttribute("aria-expanded", String(next));
  if (!next) {
    if (outlineRefreshTimer !== null) {
      window.clearTimeout(outlineRefreshTimer);
      outlineRefreshTimer = null;
    }
    state.outlineHeadingEls = [];
    return;
  }
  if (isMobile()) setDrawer(true);
  renderOutline(editor?.getHeadings?.() ?? []);
  window.requestAnimationFrame(() => updateOutlineActive());
}

function resetEditorView() {
  state.currentPath = null;
  state.version = null;
  state.baseMarkdown = null;
  state.dirty = false;
  state.pendingMarkdown = null;
  state.pendingWrite = null;
  // The editor only exists once a note has been opened; never load it just to clear it.
  if (editor) editor.setMarkdown("");
  els.canvas.classList.remove("has-note");
  renderBreadcrumb(null);
  renderOutline([]);
  setStatus("saved");
  highlightCurrent();
  syncUrlToNote(null);
}

/**
 * Offer the text this browser never managed to save.
 *
 * A draft that matches what the server holds is simply dropped; a different one is the last
 * chance to keep work that a failed save or a closed tab would have lost. Restoring marks the
 * note dirty so the autosave writes it back.
 */
async function maybeRestoreDraft(path) {
  const draft = readDraft(path);
  if (!draft) return;
  const current = typeof state.baseMarkdown === "string" ? state.baseMarkdown : "";
  if (draft.content === current) {
    clearDraft(path);
    return;
  }
  const restore = await confirmAction({
    title: t("draft.title"),
    body: t("draft.body", { path }),
    confirmLabel: t("draft.restore"),
    cancelLabel: t("draft.discard"),
  });
  if (state.currentPath !== path) return;
  if (!restore) {
    clearDraft(path);
    return;
  }
  const view = await ensureEditor();
  state.pendingMarkdown = draft.content;
  state.baseMarkdown = current;
  state.dirty = true;
  view.setMarkdown(draft.content);
  setStatus("dirty");
  scheduleSave();
}

async function openNote(path) {
  if (path === state.currentPath) {
    // Tapping the already-open note should still close the drawer on mobile.
    if (isMobile()) setDrawer(true);
    // It is also a cheap way to pick up an edit made on another device.
    await syncOpenNote();
    return;
  }
  if (!(await flushSave())) {
    showSnackbar(t("toast.saveBlocked"));
    return;
  }
  try {
    const data = await apiJson(`/api/note?path=${encodeURIComponent(path)}`);
    const view = await ensureEditor();
    state.currentPath = path;
    state.version = data.version ?? null;
    state.baseMarkdown = data.content ?? "";
    state.dirty = false;
    state.pendingMarkdown = null;
    state.pendingWrite = null;
    view.setMarkdown(data.content || "");
    els.canvas.classList.add("has-note");
    expandAncestors(path);
    renderBreadcrumb(path);
    applyExpanded();
    highlightCurrent();
    setStatus("saved");
    localStorage.setItem(scopedKey("last-note"), path);
    syncUrlToNote(path);
    if (isMobile()) setDrawer(true);
    view.focus();
    await maybeRestoreDraft(path);
  } catch (error) {
    // A stale "last note" (renamed or deleted elsewhere) must not stick around.
    if (localStorage.getItem(scopedKey("last-note")) === path) {
      localStorage.removeItem(scopedKey("last-note"));
    }
    // Same for an address bar pointing at a note that no longer exists: drop it, or every
    // reload would try the same missing file.
    if (noteFromUrl() === path) syncUrlToNote(null);
    showSnackbar(error.message || t("toast.readFailed"));
  }
}

async function createNote(parentPath = "") {
  const value = await askText({
    title: t("dialog.newNote.title"),
    label: t("dialog.newNote.label"),
    value: parentPath ? `${parentPath}/` : "",
    helper: t("dialog.newNote.helper"),
    confirmLabel: t("common.create"),
  });
  if (!value) return;
  try {
    if (!(await flushSave())) {
      showSnackbar(t("toast.saveBlocked"));
      return;
    }
    const data = await apiJson("/api/note", { method: "POST", body: { path: value, content: "" } });
    expandAncestors(data.path);
    await refreshTree();
    await openNote(data.path);
  } catch (error) {
    showSnackbar(error.message);
  }
}

async function createFolder(parentPath = "") {
  const value = await askText({
    title: t("dialog.newFolder.title"),
    label: t("dialog.newFolder.label"),
    value: parentPath ? `${parentPath}/` : "",
    helper: t("dialog.newFolder.helper"),
    confirmLabel: t("common.create"),
  });
  if (!value) return;
  try {
    const data = await apiJson("/api/folder", { method: "POST", body: { path: value } });
    state.expanded.add(data.path);
    persistExpanded();
    await refreshTree();
  } catch (error) {
    showSnackbar(error.message);
  }
}

function rekeyState(oldPath, newPath, isFolder) {
  if (state.currentPath === oldPath) {
    state.currentPath = newPath;
  } else if (state.currentPath && state.currentPath.startsWith(`${oldPath}/`)) {
    state.currentPath = newPath + state.currentPath.slice(oldPath.length);
  }
  if (isFolder) {
    const moved = [...state.expanded].map((path) => {
      if (path === oldPath) return newPath;
      if (path.startsWith(`${oldPath}/`)) return newPath + path.slice(oldPath.length);
      return path;
    });
    state.expanded = new Set(moved);
    persistExpanded();
  }
  renderBreadcrumb(state.currentPath);
  if (state.currentPath) localStorage.setItem(scopedKey("last-note"), state.currentPath);
  syncUrlToNote(state.currentPath);
}

/** Flatten folders into choices for the rename dialog (skips `exclude` and its children). */
function collectFolders(nodes, exclude = null, depth = 0, out = []) {
  nodes.forEach((node) => {
    if (node.type !== "folder") return;
    if (exclude && (node.path === exclude || node.path.startsWith(`${exclude}/`))) return;
    out.push({ path: node.path, label: `${"  ".repeat(depth)}${node.name}` });
    collectFolders(node.children || [], exclude, depth + 1, out);
  });
  return out;
}

/** Rename dialog: a text field for the name and a select for the target folder. */
function askRename({ title, name, folder, folders }) {
  const scrim = document.getElementById("rename-dialog");
  const titleEl = scrim.querySelector("#rename-title");
  const bodyEl = scrim.querySelector("#rename-body");
  const nameInput = scrim.querySelector("#rename-name");
  const folderSelect = scrim.querySelector("#rename-folder");
  const confirm = scrim.querySelector("#rename-confirm");
  const cancel = scrim.querySelector("#rename-cancel");

  titleEl.textContent = title;
  bodyEl.textContent = t("dialog.rename.body");
  scrim.querySelector("#rename-name-label").textContent = t("dialog.rename.name");
  scrim.querySelector("#rename-folder-label").textContent = t("dialog.rename.folder");
  confirm.textContent = t("common.rename");
  cancel.textContent = t("common.cancel");
  nameInput.value = name;

  folderSelect.textContent = "";
  folderSelect.append(new Option(t("dialog.rename.root"), ""));
  folders.forEach((item) => folderSelect.append(new Option(item.label, item.path)));
  folderSelect.value = folder || "";

  return new Promise((resolve) => {
    const controller = new AbortController();
    const { signal } = controller;
    const close = (result) => {
      controller.abort();
      scrim.hidden = true;
      resolve(result);
    };
    const submit = () => {
      const trimmed = nameInput.value.trim();
      if (!trimmed) {
        nameInput.focus();
        return;
      }
      close({ name: trimmed, folder: folderSelect.value });
    };

    confirm.addEventListener("click", submit, { signal });
    cancel.addEventListener("click", () => close(null), { signal });
    scrim.addEventListener(
      "mousedown",
      (event) => {
        if (event.target === scrim) close(null);
      },
      { signal },
    );
    nameInput.addEventListener(
      "keydown",
      (event) => {
        if (event.key === "Enter") {
          event.preventDefault();
          submit();
        }
      },
      { signal },
    );
    document.addEventListener(
      "keydown",
      (event) => {
        if (event.key === "Escape") close(null);
      },
      { signal },
    );

    scrim.hidden = false;
    nameInput.focus();
    nameInput.select();
  });
}

async function renameEntry(row) {
  const current = row.dataset.path;
  const isFolder = row.dataset.type === "folder";
  const segments = (isFolder ? current : displayName(current)).split("/");
  const name = segments.pop();
  const parent = segments.join("/");
  const folders = collectFolders(state.tree, isFolder ? current : null);

  const result = await askRename({
    title: isFolder ? t("dialog.renameFolder.title") : t("dialog.renameNote.title"),
    name,
    folder: parent,
    folders,
  });
  if (!result) return;

  const targetName = isFolder
    ? result.name
    : result.name.toLowerCase().endsWith(".md")
      ? result.name
      : `${result.name}.md`;
  const next = result.folder ? `${result.folder}/${targetName}` : targetName;
  if (next === current) return;

  try {
    if (!(await flushSave())) {
      showSnackbar(t("toast.saveBlocked"));
      return;
    }
    const data = await apiJson("/api/rename", {
      method: "POST",
      body: { old_path: current, new_path: next },
    });
    rekeyState(current, data.new_path, isFolder);
    if (result.folder) {
      state.expanded.add(result.folder);
      persistExpanded();
    }
    await refreshTree();
  } catch (error) {
    showSnackbar(error.message);
  }
}

/** Move a note or folder into targetFolder ("" means the root); used by drag and drop. */
async function movePath(path, type, targetFolder) {
  const name = path.split("/").pop();
  const newPath = targetFolder ? `${targetFolder}/${name}` : name;
  if (newPath === path) return;
  if (type === "folder" && newPath.startsWith(`${path}/`)) {
    showSnackbar(t("toast.invalidMove"));
    return;
  }
  try {
    if (!(await flushSave())) {
      showSnackbar(t("toast.saveBlocked"));
      return;
    }
    const data = await apiJson("/api/rename", {
      method: "POST",
      body: { old_path: path, new_path: newPath },
    });
    rekeyState(path, data.new_path, type === "folder");
    if (targetFolder) {
      state.expanded.add(targetFolder);
      persistExpanded();
    }
    await refreshTree();
    showSnackbar(t("toast.moved"));
  } catch (error) {
    showSnackbar(error.message);
  }
}

async function deleteEntry(row) {
  const path = row.dataset.path;
  const isFolder = row.dataset.type === "folder";
  const ok = await confirmAction({
    title: isFolder ? t("dialog.deleteFolder.title") : t("dialog.deleteNote.title"),
    body: isFolder ? t("dialog.deleteFolder.body", { path }) : t("dialog.deleteNote.body", { path }),
    confirmLabel: t("common.delete"),
    danger: true,
  });
  if (!ok) return;
  try {
    if (!(await flushSave())) {
      showSnackbar(t("toast.saveBlocked"));
      return;
    }
    const removed = await apiJson(`/api/note?path=${encodeURIComponent(path)}`, {
      method: "DELETE",
    });
    const removingCurrent =
      state.currentPath === path ||
      (isFolder && state.currentPath && state.currentPath.startsWith(`${path}/`));
    if (removingCurrent) {
      window.clearTimeout(state.saveTimer);
      resetEditorView();
      localStorage.removeItem(scopedKey("last-note"));
    }
    state.expanded.delete(path);
    persistExpanded();
    await refreshTree();
    clearDraft(path);
    if (isFolder) clearDraftTree(path);
    // One click takes it back out of the trash; the dialog is for the mistakes found later.
    showSnackbar(t("toast.movedToTrash"), {
      actionLabel: t("common.undo"),
      onAction: () => {
        void restoreTrashEntry({ stamp: removed.trash, path: removed.path });
      },
    });
  } catch (error) {
    showSnackbar(error.message);
  }
}

/* ---------- Recently deleted ---------- */

function formatSize(bytes) {
  if (!bytes) return "0 KB";
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${Math.round(bytes / 1024)} KB`;
  return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
}

function renderTrash(entries, retentionDays) {
  els.trashList.textContent = "";
  els.trashHint.textContent =
    retentionDays > 0 ? t("trash.hintDays", { days: retentionDays }) : t("trash.hintForever");
  els.trashEmpty.disabled = entries.length === 0;
  if (entries.length === 0) {
    const empty = document.createElement("p");
    empty.className = "dialog__hint";
    empty.textContent = t("trash.emptyHint");
    els.trashList.append(empty);
    return;
  }
  entries.forEach((entry) => {
    const row = document.createElement("div");
    row.className = "user-row";

    const text = document.createElement("div");
    text.className = "user-row__text";
    const name = document.createElement("div");
    name.className = "user-row__name";
    name.textContent = entry.path;
    const meta = document.createElement("div");
    meta.className = "user-row__meta";
    const when = new Date(entry.deleted_at * 1000).toLocaleString(getLocale());
    meta.textContent = `${formatSize(entry.size)} · ${when}`;
    text.append(name, meta);

    const actions = document.createElement("div");
    actions.className = "user-row__actions";
    const restore = document.createElement("button");
    restore.type = "button";
    restore.className = "m3-btn m3-btn--text";
    restore.textContent = t("trash.restore");
    restore.addEventListener("click", () => void restoreTrashEntry(entry));
    const remove = document.createElement("button");
    remove.type = "button";
    remove.className = "m3-btn m3-btn--text";
    remove.textContent = t("trash.delete");
    remove.addEventListener("click", () => void deleteTrashEntry(entry));
    actions.append(restore, remove);

    row.append(text, actions);
    els.trashList.append(row);
  });
}

async function loadTrash() {
  try {
    const data = await apiJson("/api/trash");
    renderTrash(data.entries || [], data.retention_days || 0);
  } catch (error) {
    els.trashHint.textContent = error.message;
  }
}

function openTrash() {
  els.trashDialog.hidden = false;
  els.trashHint.textContent = t("trash.loading");
  els.trashList.textContent = "";
  els.trashEmpty.disabled = true;
  void loadTrash();
}

async function restoreTrashEntry(entry) {
  try {
    const data = await apiJson("/api/trash/restore", {
      method: "POST",
      body: { stamp: entry.stamp, path: entry.path },
    });
    await refreshTree();
    showSnackbar(t("trash.restored", { path: data.path }));
    if (!els.trashDialog.hidden) await loadTrash();
  } catch (error) {
    showSnackbar(error.message);
  }
}

async function deleteTrashEntry(entry) {
  const ok = await confirmAction({
    title: t("trash.deleteTitle"),
    body: t("trash.deleteBody", { path: entry.path }),
    confirmLabel: t("trash.delete"),
    danger: true,
  });
  if (!ok) return;
  try {
    await apiFetch(
      `/api/trash?stamp=${encodeURIComponent(entry.stamp)}&path=${encodeURIComponent(entry.path)}`,
      { method: "DELETE" },
    );
    await loadTrash();
  } catch (error) {
    showSnackbar(error.message);
  }
}

async function emptyTrash() {
  const ok = await confirmAction({
    title: t("trash.emptyTitle"),
    body: t("trash.emptyBody"),
    confirmLabel: t("trash.empty"),
    danger: true,
  });
  if (!ok) return;
  try {
    await apiFetch("/api/trash", { method: "DELETE" });
    showSnackbar(t("trash.emptied"));
    await loadTrash();
  } catch (error) {
    showSnackbar(error.message);
  }
}

function toggleFolder(path) {
  const expanded = !state.expanded.has(path);
  if (expanded) state.expanded.add(path);
  else state.expanded.delete(path);
  persistExpanded();
  // Only this node's open state changes: the first open builds its rows, later opens just flip
  // the class that CSS reads. Nothing else in the tree is touched.
  const wrapper = state.nodeElements.get(path);
  if (!wrapper) {
    renderTree();
    return;
  }
  if (expanded) {
    const node = state.treeIndex.get(path);
    if (node) fillChildren(wrapper, node);
  }
  wrapper.classList.toggle("is-open", expanded);
  wrapper.firstElementChild?.setAttribute("aria-expanded", String(expanded));
}

/* ---------- Ctrl+K search ---------- */

function renderSearchHint(text) {
  els.searchResults.textContent = "";
  const hint = document.createElement("p");
  hint.className = "dialog__hint";
  hint.textContent = text;
  els.searchResults.append(hint);
}

function renderSearchResults(query) {
  els.searchResults.textContent = "";
  if (state.searchResults.length === 0) {
    renderSearchHint(t("search.noResults", { query }));
    return;
  }
  state.searchResults.forEach((hit, index) => {
    const button = document.createElement("button");
    button.type = "button";
    button.className = `search-hit${index === state.searchIndex ? " is-active" : ""}`;
    button.dataset.index = String(index);

    const title = document.createElement("span");
    title.className = "search-hit__title";
    title.textContent = hit.title || displayName(hit.path);

    const path = document.createElement("span");
    path.className = "search-hit__path";
    path.textContent = hit.path;

    const snippet = document.createElement("span");
    snippet.className = "search-hit__snippet";
    // The server escapes the snippet and only keeps <mark> tags.
    snippet.innerHTML = hit.snippet || "";

    button.append(title, path, snippet);
    els.searchResults.append(button);
  });
  if (state.searchHasMore) {
    const more = document.createElement("button");
    more.type = "button";
    more.id = "search-more";
    more.className = "m3-btn m3-btn--text search-more";
    more.textContent = t("search.more");
    more.addEventListener("click", () => void runSearch(state.searchQuery, { append: true }));
    els.searchResults.append(more);
  }
}

async function runSearch(query, { append = false } = {}) {
  if (!query.trim()) {
    state.searchResults = [];
    state.searchIndex = -1;
    state.searchHasMore = false;
    renderSearchHint(t("search.hint"));
    return;
  }
  // Only the newest keystroke matters: drop the request still in flight instead of letting a
  // slow answer paint results for text the box no longer holds.
  state.searchAbort?.abort();
  const controller = new AbortController();
  state.searchAbort = controller;
  const offset = append ? state.searchResults.length : 0;
  try {
    const data = await apiJson(`/api/search?q=${encodeURIComponent(query)}&offset=${offset}`, {
      signal: controller.signal,
    });
    if (controller.signal.aborted) return;
    const page = Array.isArray(data.results) ? data.results : [];
    state.searchQuery = query;
    state.searchResults = append ? state.searchResults.concat(page) : page;
    state.searchHasMore = Boolean(data.has_more);
    if (!append || state.searchIndex < 0) {
      state.searchIndex = state.searchResults.length > 0 ? 0 : -1;
    }
    renderSearchResults(query);
  } catch (error) {
    if (controller.signal.aborted) return;
    renderSearchHint(error.message);
  }
}

async function openSearchResult(index) {
  const hit = state.searchResults[index];
  if (!hit) return;
  closeSearch();
  await openNote(hit.path);
}

function moveSearchSelection(delta) {
  if (state.searchResults.length === 0) return;
  const length = state.searchResults.length;
  state.searchIndex = (state.searchIndex + delta + length) % length;
  const items = els.searchResults.querySelectorAll(".search-hit");
  items.forEach((item, itemIndex) => item.classList.toggle("is-active", itemIndex === state.searchIndex));
  items[state.searchIndex]?.scrollIntoView({ block: "nearest" });
}

function openSearch() {
  els.searchDialog.hidden = false;
  els.searchInput.value = "";
  state.searchResults = [];
  state.searchIndex = -1;
  state.searchQuery = "";
  state.searchHasMore = false;
  renderSearchHint(t("search.hint"));
  els.searchInput.focus();
}

function closeSearch() {
  els.searchDialog.hidden = true;
  // A search still in flight has nowhere to land now.
  state.searchAbort?.abort();
  state.searchAbort = null;
}

/* ---------- Language and theme ---------- */

async function pickLanguage() {
  const choice = await showMenu(
    els.languageButton,
    LOCALES.map((locale) => ({
      value: locale.code,
      label: locale.name,
      selected: locale.code === getLocale(),
    })),
  );
  if (!choice) return;
  setLocale(choice);
}

function relocalize() {
  applyDocumentTitle();
  setStatus(currentStatus);
  renderTree();
  highlightCurrent();
  els.themeButton.title = t("sidebar.theme");
  els.themeButton.setAttribute("aria-label", t("sidebar.theme"));
  els.languageButton.title = `${t("sidebar.language")} · ${localeInfo().name}`;
  els.languageButton.setAttribute("aria-label", t("sidebar.language"));
  if (editor) {
    editor.setPlaceholder(t("editor.placeholder"));
    editor.refreshLinks();
  }
  if (!els.searchDialog.hidden) {
    if (els.searchInput.value.trim()) renderSearchResults(els.searchInput.value);
    else renderSearchHint(t("search.hint"));
  }
}

/* ---------- Events ---------- */

els.newNote.addEventListener("click", () => void createNote());
els.newFolder.addEventListener("click", () => void createFolder());
els.searchTrigger.addEventListener("click", openSearch);
els.exportButton.addEventListener("click", () => {
  window.location.href = "/api/export";
});
els.languageButton.addEventListener("click", () => void pickLanguage());
els.themeButton.addEventListener("click", () => {
  toggleExplicitTheme();
});

/* Document outline panel: closed on load, opened from the button left of the note name. */
let outlineScrollFrame = null;
els.outlineButton.addEventListener("click", () => setOutlineOpen(!state.outlineOpen));
els.outlineClose.addEventListener("click", () => {
  setOutlineOpen(false);
  els.outlineButton.focus();
});
els.outlineList.addEventListener("click", (event) => {
  const item = event.target.closest(".outline__item");
  if (!item) return;
  const index = Number(item.dataset.index);
  state.outlineJumpAt = Date.now();
  editor?.goToHeading(index);
  markOutlineActive(index);
});
els.canvas.addEventListener(
  "scroll",
  () => {
    if (!state.outlineOpen || outlineScrollFrame !== null) return;
    outlineScrollFrame = window.requestAnimationFrame(() => {
      outlineScrollFrame = null;
      updateOutlineActive();
    });
  },
  { passive: true },
);

els.toggleDrawer.addEventListener("click", () => {
  setDrawer(!els.layout.classList.contains("is-collapsed"));
});
els.closeDrawer.addEventListener("click", () => setDrawer(true));
els.scrim.addEventListener("click", () => setDrawer(true));

els.tree.addEventListener("click", (event) => {
  const row = event.target.closest(".tree-row");
  if (!row) return;
  const actionButton = event.target.closest("[data-action]");
  if (actionButton) {
    event.stopPropagation();
    const path = row.dataset.path;
    switch (actionButton.dataset.action) {
      case "toggle":
        toggleFolder(path);
        break;
      case "new-note":
        void createNote(path);
        break;
      case "rename":
        void renameEntry(row);
        break;
      case "delete":
        void deleteEntry(row);
        break;
      default:
        break;
    }
    return;
  }
  if (row.dataset.type === "folder") toggleFolder(row.dataset.path);
  else void openNote(row.dataset.path);
});

/* Drag and drop: drop a row on a folder (or on the empty tree area for the root). */
let dragState = null;

function clearDropStyles() {
  els.tree.classList.remove("is-drop-target");
  els.tree
    .querySelectorAll(".is-drop-target")
    .forEach((element) => element.classList.remove("is-drop-target"));
}

function canDropInto(folderPath) {
  if (!dragState) return false;
  return folderPath !== dragState.path && !folderPath.startsWith(`${dragState.path}/`);
}

els.tree.addEventListener("keydown", (event) => {
  if (event.key !== "Enter" && event.key !== " ") return;
  const row = event.target.closest(".tree-row");
  if (!row) return;
  event.preventDefault();
  if (row.dataset.type === "folder") toggleFolder(row.dataset.path);
  else void openNote(row.dataset.path);
});

els.tree.addEventListener("dragstart", (event) => {
  const row = event.target.closest(".tree-row");
  if (!row || event.target.closest(".tree-action")) {
    event.preventDefault();
    return;
  }
  dragState = { path: row.dataset.path, type: row.dataset.type };
  row.classList.add("is-dragging");
  if (event.dataTransfer) {
    event.dataTransfer.effectAllowed = "move";
    event.dataTransfer.setData("text/plain", row.dataset.path);
  }
});

els.tree.addEventListener("dragend", () => {
  dragState = null;
  els.tree.querySelectorAll(".is-dragging").forEach((element) => element.classList.remove("is-dragging"));
  clearDropStyles();
});

els.tree.addEventListener("dragover", (event) => {
  if (!dragState) return;
  const row = event.target.closest(".tree-row");
  clearDropStyles();
  if (!row) {
    event.preventDefault();
    els.tree.classList.add("is-drop-target");
    return;
  }
  if (row.dataset.type !== "folder" || !canDropInto(row.dataset.path)) return;
  event.preventDefault();
  if (event.dataTransfer) event.dataTransfer.dropEffect = "move";
  row.classList.add("is-drop-target");
});

els.tree.addEventListener("drop", async (event) => {
  if (!dragState) return;
  const drag = dragState;
  const row = event.target.closest(".tree-row");
  dragState = null;
  els.tree.querySelectorAll(".is-dragging").forEach((element) => element.classList.remove("is-dragging"));
  clearDropStyles();
  event.preventDefault();
  if (!row) {
    await movePath(drag.path, drag.type, "");
    return;
  }
  if (row.dataset.type !== "folder") return;
  if (row.dataset.path === drag.path || row.dataset.path.startsWith(`${drag.path}/`)) {
    showSnackbar(t("toast.invalidMove"));
    return;
  }
  await movePath(drag.path, drag.type, row.dataset.path);
});

els.searchResults.addEventListener("click", (event) => {
  const hit = event.target.closest(".search-hit");
  if (!hit) return;
  void openSearchResult(Number(hit.dataset.index));
});

els.searchDialog.addEventListener("mousedown", (event) => {
  if (event.target === els.searchDialog) closeSearch();
});

els.searchInput.addEventListener("input", () => {
  const query = els.searchInput.value;
  window.clearTimeout(state.searchTimer);
  state.searchTimer = window.setTimeout(() => {
    void runSearch(query);
  }, SEARCH_DELAY);
});

els.searchInput.addEventListener("keydown", (event) => {
  if (event.key === "Escape") {
    closeSearch();
    return;
  }
  if (event.key === "ArrowDown") {
    event.preventDefault();
    moveSearchSelection(1);
    return;
  }
  if (event.key === "ArrowUp") {
    event.preventDefault();
    moveSearchSelection(-1);
    return;
  }
  if (event.key === "Enter") {
    event.preventDefault();
    if (state.searchIndex >= 0) void openSearchResult(state.searchIndex);
    else void runSearch(els.searchInput.value);
  }
});

document.addEventListener("keydown", (event) => {
  const isSearchShortcut = (event.ctrlKey || event.metaKey) && event.key.toLowerCase() === "k";
  if (isSearchShortcut) {
    event.preventDefault();
    if (els.searchDialog.hidden) openSearch();
    else closeSearch();
    return;
  }
  if (event.key === "Escape" && !els.searchDialog.hidden) closeSearch();
  if (event.key === "Escape" && state.outlineOpen) {
    const modalOpen = [...document.querySelectorAll(".dialog-scrim")].some((el) => !el.hidden);
    if (!modalOpen) setOutlineOpen(false);
  }
});

document.addEventListener("localechange", relocalize);

window.addEventListener("pagehide", flushOnLeave);
document.addEventListener("visibilitychange", () => {
  if (document.visibilityState === "hidden") {
    stopSyncPolling();
    flushOnLeave();
  } else {
    startSyncPolling();
    void syncOpenNote();
  }
});
window.addEventListener("focus", () => {
  startSyncPolling();
  void syncOpenNote();
});

/**
 * A page restored from the back/forward cache keeps the DOM it had when it was left, and that
 * DOM is not always the view its URL asks for: open Settings, reload, then press Back and the
 * "/" entry comes back with the settings panel painted (its three password fields) while the
 * notes layout stays hidden. A bfcache restore fires pageshow but not popstate, so re-apply the
 * view whenever the two disagree. Normal loads already ran showView() from init().
 */
window.addEventListener("pageshow", (event) => {
  if (!event.persisted) return;
  if (document.documentElement.dataset.view === currentView()) {
    // Same view, but the note may have been edited elsewhere while this page was frozen.
    if (currentView() === "notes") {
      startSyncPolling();
      void syncOpenNote();
    }
    return;
  }
  void showView();
});

window.matchMedia(MOBILE_QUERY).addEventListener("change", () => {
  if (!isMobile() && els.layout.classList.contains("is-collapsed")) setDrawer(false, { persist: false });
});

/* ---------- Views and history ---------- */

let settingsModule = null;
let notesStarted = null;

/** Show the notes or the settings view for the current URL, without reloading the document. */
async function showView() {
  const view = currentView();
  document.documentElement.dataset.view = view;
  applyDocumentTitle();
  if (view === "settings") {
    stopSyncPolling();
    settingsModule ??= import("./settings.js");
    const module = await settingsModule;
    await module.initSettings();
    return;
  }
  startSyncPolling();
  void initNotes();
}

function openSettings() {
  if (currentView() === "settings") return;
  if (isMobile()) setDrawer(true, { persist: false });
  history.pushState({ view: "settings" }, "", SETTINGS_PATH);
  void showView();
}

function closeSettings() {
  if (history.state && history.state.view === "settings") {
    history.back();
    return;
  }
  // Opened from a bookmark, a reload or a new tab: there is no in-app entry to go back to.
  history.replaceState({ view: "notes" }, "", noteUrl(state.currentPath));
  void showView();
}

els.trashButton.addEventListener("click", openTrash);
els.trashClose.addEventListener("click", () => {
  els.trashDialog.hidden = true;
});
els.trashEmpty.addEventListener("click", () => void emptyTrash());
els.trashDialog.addEventListener("mousedown", (event) => {
  if (event.target === els.trashDialog) els.trashDialog.hidden = true;
});
document.addEventListener("keydown", (event) => {
  if (event.key === "Escape" && !els.trashDialog.hidden) els.trashDialog.hidden = true;
});

els.settingsLink.addEventListener("click", (event) => {
  // Middle-click and modifier-clicks keep the plain link behaviour (new tab, new window).
  if (event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
  event.preventDefault();
  openSettings();
});

els.settingsBack.addEventListener("click", closeSettings);
window.addEventListener("popstate", () => void showView());

/* ---------- Startup ---------- */

function findFirstNote(nodes) {
  for (const node of nodes) {
    if (node.type === "file") return node.path;
    const nested = findFirstNote(node.children || []);
    if (nested) return nested;
  }
  return null;
}

/** Load the tree and the last note once; later visits to the notes view reuse it. */
function initNotes() {
  notesStarted ??= startNotes();
  return notesStarted;
}

async function startNotes() {
  try {
    const me = await apiJson("/api/me");
    state.username = me.username;
    els.userName.textContent = me.username;
    els.userAvatar.textContent = me.username.slice(0, 1).toUpperCase();
    applyDocumentTitle();
  } catch (error) {
    if (error.message) showSnackbar(error.message);
    return;
  }

  state.expanded = new Set(readJson(scopedKey("expanded"), []));

  try {
    await refreshTree();
  } catch (error) {
    els.tree.textContent = error.message;
    return;
  }

  // The address bar wins over localStorage: it is what the user can see, bookmark and paste
  // elsewhere, and it survives private windows and cleared site data.
  const last = noteFromUrl() ?? localStorage.getItem(scopedKey("last-note"));
  if (last) await openNote(last);
  if (!state.currentPath) {
    const first = findFirstNote(state.tree);
    if (first) await openNote(first);
  }
  // A restored note deep in the tree may be below the fold of the drawer.
  els.tree.querySelector(".tree-row.is-active")?.scrollIntoView({ block: "nearest" });
  startSyncPolling();
}

async function init() {
  watchSystemTheme();
  restoreDrawer();
  relocalize();
  await showView();
}

void init();
