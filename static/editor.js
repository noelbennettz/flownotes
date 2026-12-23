/**
 * Tiptap wrapper: Markdown in, Markdown out.
 *
 * Everything comes from static/vendor/editor.bundle.js (built locally by
 * vendor-build), so no network requests are made at runtime.
 */
import {
  Editor,
  Mark,
  mergeAttributes,
  StarterKit,
  TaskList,
  TaskItem,
  Image,
  Placeholder,
  Markdown,
  Table,
  TableRow,
  TableHeader,
  TableCell,
  CodeBlockLowlight,
  createLowlight,
  languages,
  Plugin,
  PluginKey,
  Decoration,
  DecorationSet,
} from "./vendor/editor.bundle.js";

import { t } from "./i18n.js";
import { apiFetch } from "./ui.js";

/**
 * Syntax highlighting is decoration only: the Markdown serializer never sees it, so a code
 * block still round-trips as the same fence with the same language tag. Grammars come from
 * the bundle (highlight.js), which keeps the "no runtime requests" rule.
 */
const lowlight = createLowlight();
Object.entries(languages).forEach(([name, grammar]) => lowlight.register(name, grammar));

/**
 * The highlighting plugin re-runs lowlight over every code block on every keystroke, which
 * costs ~40 ms per key in a 2000-line block. This wrapper remembers the tree per (language,
 * code) pair, so only the block being edited is highlighted again, and skips blocks above
 * HIGHLIGHT_MAX_CHARS entirely: they are still shown as code, just without colours, which is
 * the difference between a usable and an unusable note.
 */
const HIGHLIGHT_MAX_CHARS = 6000;
const HIGHLIGHT_CACHE_ENTRIES = 40;

/** Plugin key for the link-state decorations (note exists vs missing). */
const LINK_STATE_KEY = new PluginKey("flownotesLinkState");

function cachedHighlighter(instance) {
  const languages = instance.listLanguages();
  const cache = new Map();
  const remember = (key, compute) => {
    const hit = cache.get(key);
    if (hit !== undefined) return hit;
    const value = compute();
    cache.set(key, value);
    if (cache.size > HIGHLIGHT_CACHE_ENTRIES) cache.delete(cache.keys().next().value);
    return value;
  };
  return {
    listLanguages: () => languages,
    highlight: (language, code) =>
      code.length > HIGHLIGHT_MAX_CHARS
        ? { children: [] }
        : remember(`${language}\u0000${code}`, () => instance.highlight(language, code)),
    highlightAuto: (code) =>
      code.length > HIGHLIGHT_MAX_CHARS
        ? { children: [] }
        : remember(`\u0000${code}`, () => instance.highlightAuto(code)),
  };
}

const highlighter = cachedHighlighter(lowlight);

/** Milliseconds of quiet before a block is highlighted again. */
const HIGHLIGHT_REFRESH_MS = 200;

/** Decoration spans for one lowlight tree, starting at `start` (the block's first character). */
function tokenDecorations(tree, start) {
  const decorations = [];
  let offset = start;
  const visit = (nodes, classes) => {
    for (const node of nodes || []) {
      if (node.type === "text") {
        const from = offset;
        offset += (node.value || "").length;
        if (from !== offset && classes.length) {
          decorations.push(Decoration.inline(from, offset, { class: classes.join(" ") }));
        }
        continue;
      }
      const own = node.properties && node.properties.className;
      const next = own ? classes.concat(Array.isArray(own) ? own : [own]) : classes;
      visit(node.children, next);
    }
  };
  if (tree) visit(tree.children, []);
  return decorations;
}

/**
 * Code highlighting that stays off the keystroke path.
 *
 * The stock plugin re-runs lowlight over every block on every transaction — 12 ms for a
 * 300-line block, 38 ms for a 1000-line one. Here the decorations are mapped through the edit
 * (so the colours follow the text) and rebuilt only once typing pauses. A block over
 * HIGHLIGHT_MAX_CHARS is skipped by the highlighter, and a language that is not registered is
 * shown uncoloured instead of falling back to auto-detection.
 */
function codeHighlightPlugin(lowlightInstance, nodeName) {
  const key = new PluginKey("flownotesCodeHighlight");
  const rebuild = (doc) => {
    const decorations = [];
    doc.descendants((node, pos) => {
      if (node.type.name !== nodeName || !node.textContent.trim()) return;
      const language = node.attrs.language;
      let tree = null;
      if (language) {
        try {
          tree = lowlightInstance.highlight(language, node.textContent);
        } catch (error) {
          tree = null;
        }
      } else {
        try {
          tree = lowlightInstance.highlightAuto(node.textContent);
        } catch (error) {
          tree = null;
        }
      }
      decorations.push(...tokenDecorations(tree, pos + 1));
    });
    return DecorationSet.create(doc, decorations);
  };
  return new Plugin({
    key,
    state: {
      init: (_config, state) => rebuild(state.doc),
      apply: (tr, previous, _before, after) => {
        if (tr.getMeta(key) === "refresh") return rebuild(after.doc);
        return tr.docChanged ? previous.map(tr.mapping, tr.doc) : previous;
      },
    },
    props: { decorations: (state) => key.getState(state) },
    view: () => {
      let timer = null;
      return {
        update: (view, previous) => {
          if (view.state.doc === previous.doc) return;
          clearTimeout(timer);
          timer = setTimeout(() => {
            timer = null;
            view.dispatch(view.state.tr.setMeta(key, "refresh"));
          }, HIGHLIGHT_REFRESH_MS);
        },
        destroy: () => clearTimeout(timer),
      };
    },
  });
}

// Only our plugin: the parent addProseMirrorPlugins() is what installs the stock, always-on
// lowlight plugin, and CodeBlock itself contributes none.
const HighlightedCodeBlock = CodeBlockLowlight.extend({
  addProseMirrorPlugins() {
    return [codeHighlightPlugin(highlighter, this.name)];
  },
});

/** GFM delimiter rows; `null` (no alignment) is the plain `---`. */
const ALIGNMENT_MARKERS = { left: ":---", center: ":---:", right: "---:" };

/**
 * Text as it has to appear inside a GFM table cell.
 *
 * A `|` inside a cell ends the cell — even inside a code span — so it is written as `\|`
 * (markdown-it turns that back into a plain `|` in the cell). The editor is happy to take
 * `a || b` or `cmd | grep` in a cell, and without this the table and every column after it
 * shift on the next save. Line breaks are folded into spaces: GFM cells are single-line.
 */
function escapeCellText(text) {
  return text
    .replace(/\\\n/g, " ")
    .replace(/\s*\n\s*/g, " ")
    .replace(/(?<!\\)\|/g, (match) => `\\${match}`)
    .trim();
}

/** One cell's Markdown: inline content when it is a single paragraph, plain text otherwise. */
function cellMarkdown(state, cell) {
  const paragraph = cell.childCount === 1 && cell.firstChild.isTextblock ? cell.firstChild : null;
  // The serializer inserts the blank line between blocks lazily, on the next write. Writing
  // into a scratch buffer would swallow it, so flush first and then take the cell's text.
  state.flushClose();
  const before = state.out.length;
  if (paragraph) state.renderInline(paragraph);
  else state.write(cell.textContent.replace(/\s+/g, " ").trim());
  const raw = state.out.slice(before);
  state.out = state.out.slice(0, before);
  return escapeCellText(raw);
}

/**
 * GFM pipe tables, written by hand instead of through tiptap-markdown's table node.
 *
 * The bundled serializer writes cell text verbatim, so a pipe inside a cell breaks the table on
 * the next save, and it drops `:---:` alignment. This one escapes pipes, writes the delimiter
 * row from each header cell's `alignment` attribute, and falls back to plain text for rows that
 * GFM cannot express (a merged cell, several paragraphs in one cell) instead of losing them.
 */
function serializeTable(state, node) {
  state.inTable = true;
  const rows = [];
  node.forEach((row) => {
    const cells = [];
    row.forEach((cell) => cells.push(cellMarkdown(state, cell)));
    if (cells.length) rows.push(cells);
  });
  if (!rows.length) {
    state.inTable = false;
    return;
  }

  const width = Math.max(...rows.map((cells) => cells.length));
  const headerRow = node.firstChild;
  const alignments = [];
  for (let index = 0; index < width; index += 1) {
    const cell = headerRow && headerRow.childCount > index ? headerRow.child(index) : null;
    alignments.push((cell && cell.attrs.alignment) || null);
  }

  rows.forEach((cells, rowIndex) => {
    const padded = cells.concat(Array(Math.max(0, width - cells.length)).fill(""));
    state.write(`| ${padded.join(" | ")} |`);
    state.ensureNewLine();
    if (rowIndex === 0) {
      state.write(`| ${alignments.map((alignment) => ALIGNMENT_MARKERS[alignment] || "---").join(" | ")} |`);
      state.ensureNewLine();
    }
  });
  state.inTable = false;
  state.closeBlock(node);
}

/** Table cells remember their Markdown alignment so it survives a save. */
function withAlignment(base) {
  return base.extend({
    addAttributes() {
      return {
        ...this.parent?.(),
        alignment: {
          default: null,
          parseHTML: (element) => element.style.textAlign || null,
          renderHTML: (attributes) =>
            attributes.alignment ? { style: `text-align: ${attributes.alignment}` } : {},
        },
      };
    },
  });
}

const AlignedTableHeader = withAlignment(TableHeader);
const AlignedTableCell = withAlignment(TableCell);
const MarkdownTable = Table.extend({
  addStorage() {
    return { markdown: { serialize: serializeTable } };
  },
});

/** GFM has no merged cells; drop the spans so a table pasted from a browser stays writable. */
function stripMergedCells(html) {
  return html.replace(/\s(?:colspan|rowspan)="?\d+"?/gi, "");
}

/**
 * Stop the serializer from turning `<` and `>` into `&lt;`/`&gt;`.
 *
 * tiptap-markdown's text node escapes both unconditionally, so a note containing `a < b`,
 * `vector<int>` or `<div>` is rewritten the first time it is touched. Its text spec is
 * internal and not configurable, but the serializer builds its node table from a getter, so
 * the `text` entry can be replaced with the plain prosemirror-markdown one: it escapes the
 * Markdown syntax (backticks, `*`, `[`, …) and leaves angle brackets as written.
 */
function keepTextAsWritten(serializer) {
  const descriptor =
    Object.getOwnPropertyDescriptor(serializer, "nodes") ??
    Object.getOwnPropertyDescriptor(Object.getPrototypeOf(serializer), "nodes");
  if (!descriptor || typeof descriptor.get !== "function") return;
  Object.defineProperty(serializer, "nodes", {
    configurable: true,
    get() {
      return {
        ...descriptor.get.call(this),
        text: (state, node) => state.text(node.text, !state.inAutolink),
      };
    },
  });
}

/**
 * Schemes a note may carry.
 *
 * A note can be written by any editor and pasted from anywhere, so a `javascript:` or `data:`
 * href must never reach the DOM or the file. Relative paths and fragments are ours to keep
 * (`other.md`, `../work/a.md`, `#heading`), and everything else goes through URL().
 */
const SAFE_SCHEMES = new Set(["http:", "https:", "mailto:", "tel:"]);

function safeHref(raw) {
  const href = String(raw || "").trim();
  if (!href) return null;
  if (/^(?:[a-z][a-z0-9+.-]*:|\/\/)/i.test(href)) {
    try {
      return SAFE_SCHEMES.has(new URL(href).protocol) ? href : null;
    } catch {
      return null;
    }
  }
  return href;
}

/** prosemirror-markdown's rule for writing a link as `<url>` instead of `[url](url)`. */
function isPlainURL(link, parent, index) {
  if (link.attrs.title || !/^\w+:/.test(link.attrs.href || "")) return false;
  const content = parent.child(index);
  if (!content.isText || content.text !== link.attrs.href) return false;
  if (content.marks[content.marks.length - 1] !== link) return false;
  return index === parent.childCount - 1 || !link.isInSet(parent.child(index + 1).marks);
}

/**
 * `[text](href)`, or `<href>` when the text is the URL itself.
 *
 * tiptap-markdown serialises a mark it has no spec for as raw HTML, so a link mark that looked
 * right in the browser would be written back as `<a href="…">` and stop being Markdown. This is
 * prosemirror-markdown's own link spec, kept here so a link round-trips as plain GFM.
 */
const serializeLink = {
  open(state, mark, parent, index) {
    state.inAutolink = isPlainURL(mark, parent, index);
    return state.inAutolink ? "<" : "[";
  },
  close(state, mark) {
    const autolink = state.inAutolink;
    state.inAutolink = undefined;
    if (autolink) return ">";
    const href = (mark.attrs.href || "").replace(/[()"]/g, "\\$&");
    const title = mark.attrs.title ? ` "${String(mark.attrs.title).replace(/"/g, '\\"')}"` : "";
    return `](${href}${title})`;
  },
  mixable: true,
};

/**
 * Links: the one piece of Markdown the editor was missing entirely.
 *
 * Without this mark tiptap-markdown parses `[a](url)` into plain text and the destination is
 * gone at the first autosave. `inclusive: false` keeps typing after a link from extending it.
 */
const Link = Mark.create({
  name: "link",
  inclusive: false,
  addAttributes() {
    return {
      href: {
        default: null,
        parseHTML: (element) => safeHref(element.getAttribute("href")),
        renderHTML: (attributes) => (attributes.href ? { href: attributes.href } : {}),
      },
      title: {
        default: null,
        parseHTML: (element) => element.getAttribute("title"),
        renderHTML: (attributes) => (attributes.title ? { title: attributes.title } : {}),
      },
    };
  },
  parseHTML() {
    return [{ tag: "a[href]" }];
  },
  renderHTML({ HTMLAttributes }) {
    const attrs = { rel: "noopener noreferrer" };
    if (/^https?:/i.test(HTMLAttributes.href || "")) attrs.target = "_blank";
    return ["a", mergeAttributes(HTMLAttributes, attrs), 0];
  },
  addStorage() {
    return { markdown: { serialize: serializeLink } };
  },
});

const SLASH_ITEMS = [
  {
    key: "h1",
    labelKey: "editor.slash.h1",
    hint: "H1",
    keywords: ["h1", "heading", "title", "標題"],
    command: (chain) => chain.toggleHeading({ level: 1 }),
  },
  {
    key: "h2",
    labelKey: "editor.slash.h2",
    hint: "H2",
    keywords: ["h2", "heading", "標題"],
    command: (chain) => chain.toggleHeading({ level: 2 }),
  },
  {
    key: "h3",
    labelKey: "editor.slash.h3",
    hint: "H3",
    keywords: ["h3", "heading", "標題"],
    command: (chain) => chain.toggleHeading({ level: 3 }),
  },
  {
    key: "task",
    labelKey: "editor.slash.task",
    hint: "Task",
    keywords: ["task", "todo", "check", "待辦"],
    command: (chain) => chain.toggleTaskList(),
  },
  {
    key: "h4",
    labelKey: "editor.slash.h4",
    hint: "H4",
    keywords: ["h4", "heading", "標題"],
    command: (chain) => chain.toggleHeading({ level: 4 }),
  },
  {
    key: "h5",
    labelKey: "editor.slash.h5",
    hint: "H5",
    keywords: ["h5", "heading", "標題"],
    command: (chain) => chain.toggleHeading({ level: 5 }),
  },
  {
    key: "h6",
    labelKey: "editor.slash.h6",
    hint: "H6",
    keywords: ["h6", "heading", "標題"],
    command: (chain) => chain.toggleHeading({ level: 6 }),
  },
  {
    key: "bullet",
    labelKey: "editor.slash.bullet",
    hint: "List",
    keywords: ["bullet", "list", "ul", "清單"],
    command: (chain) => chain.toggleBulletList(),
  },
  {
    key: "ordered",
    labelKey: "editor.slash.ordered",
    hint: "1.",
    keywords: ["ordered", "number", "ol", "編號"],
    command: (chain) => chain.toggleOrderedList(),
  },
  {
    key: "code",
    labelKey: "editor.slash.code",
    hint: "Code",
    keywords: ["code", "pre", "程式"],
    command: (chain) => chain.toggleCodeBlock(),
  },
  {
    key: "quote",
    labelKey: "editor.slash.quote",
    hint: "Quote",
    keywords: ["quote", "blockquote", "引用"],
    command: (chain) => chain.toggleBlockquote(),
  },
  {
    key: "bold",
    labelKey: "editor.slash.bold",
    hint: "B",
    keywords: ["bold", "strong", "粗體"],
    command: (chain) => chain.toggleBold(),
  },
  {
    key: "italic",
    labelKey: "editor.slash.italic",
    hint: "I",
    keywords: ["italic", "em", "斜體"],
    command: (chain) => chain.toggleItalic(),
  },
  {
    key: "strike",
    labelKey: "editor.slash.strike",
    hint: "S",
    keywords: ["strike", "strikethrough", "del", "刪除線"],
    command: (chain) => chain.toggleStrike(),
  },
  {
    key: "inlineCode",
    labelKey: "editor.slash.inlineCode",
    hint: "`",
    keywords: ["code", "inline", "行內"],
    command: (chain) => chain.toggleCode(),
  },
  {
    key: "link",
    labelKey: "editor.slash.link",
    hint: "↗",
    keywords: ["link", "url", "href", "連結", "链接", "lien", "enlace", "ссылка", "رابط"],
    action: "link",
  },
  {
    key: "image",
    labelKey: "editor.slash.image",
    hint: "Img",
    keywords: ["image", "picture", "upload", "圖片"],
    action: "image",
  },
  {
    key: "table",
    labelKey: "editor.slash.table",
    hint: "▦",
    keywords: ["table", "grid", "row", "column", "表格", "欄", "列"],
    command: (chain) => chain.insertTable({ rows: 3, cols: 3, withHeaderRow: true }),
  },
  {
    key: "divider",
    labelKey: "editor.slash.divider",
    hint: "---",
    keywords: ["divider", "hr", "line", "分隔"],
    command: (chain) => chain.setHorizontalRule(),
  },
];

const MENU_WIDTH = 216;
const MENU_MARGIN = 12;
// Matches .slash-menu padding in app.css; the list scrolls inside that padding box.
const MENU_PADDING = 8;

/**
 * Markdown out of the editor.
 *
 * The Markdown extension is configured with `breaks: true` so a plain newline in a note stays a
 * newline instead of being joined into one paragraph the first time anyone types in it. The
 * serialiser writes those line breaks as a backslash before the newline, which is noise in a
 * plain-text note (and would make a concurrent edit look like a whole-file change), so the
 * backslash is dropped again — except inside fenced code blocks, where it is content. The
 * result always ends with a newline so it compares line-for-line with the stored file.
 */
function normaliseMarkdown(markdown) {
  const lines = markdown.split("\n");
  let inFence = false;
  const cleaned = lines.map((line) => {
    if (/^\s*(```|~~~)/.test(line)) inFence = !inFence;
    return !inFence && line.endsWith("\\") ? line.slice(0, -1) : line;
  });
  const text = cleaned.join("\n");
  return text.trim() ? `${text.replace(/\n*$/, "")}\n` : "";
}

/**
 * Plain text plus the ProseMirror position each run starts at, with one `\n` between blocks.
 * Used to carry a cursor across a full Markdown re-parse when remote changes are applied.
 */
function plainTextMap(doc) {
  let text = "";
  const segments = [];
  const visit = (node, pos) => {
    if (node.isTextblock) {
      if (segments.length > 0) text += "\n";
      node.forEach((child, offset) => {
        const childPos = pos + 1 + offset;
        if (child.isText) {
          const start = text.length;
          text += child.text;
          segments.push({ start, end: text.length, pos: childPos });
        } else if (child.type.name === "hardBreak") {
          const start = text.length;
          text += "\n";
          segments.push({ start, end: text.length, pos: childPos });
        }
      });
      return;
    }
    if (node.isLeaf) return;
    node.forEach((child, offset) => visit(child, pos + 1 + offset));
  };
  doc.forEach((child, offset) => visit(child, offset));
  return { text, segments };
}

function offsetAtPosition(map, pos) {
  let after = 0;
  for (const segment of map.segments) {
    const length = segment.end - segment.start;
    if (pos >= segment.pos && pos <= segment.pos + length) {
      return segment.start + (pos - segment.pos);
    }
    if (segment.pos + length < pos) after = segment.end;
  }
  return after;
}

function positionAtOffset(map, offset) {
  const target = Math.max(0, Math.min(offset, map.text.length));
  for (const segment of map.segments) {
    if (target >= segment.start && target <= segment.end) {
      return segment.pos + (target - segment.start);
    }
    if (target < segment.start) return segment.pos;
  }
  const last = map.segments[map.segments.length - 1];
  return last ? last.pos + (last.end - last.start) : 1;
}

/** Move a text offset from the old document to the same context in the new one. */
function remapOffset(oldText, newText, offset) {
  const caret = Math.max(0, Math.min(offset, oldText.length));
  if (oldText === newText) return caret;
  const limit = Math.min(oldText.length, newText.length);
  let prefix = 0;
  while (prefix < limit && oldText.charCodeAt(prefix) === newText.charCodeAt(prefix)) prefix++;
  let suffix = 0;
  while (
    suffix < limit - prefix &&
    oldText.charCodeAt(oldText.length - 1 - suffix) === newText.charCodeAt(newText.length - 1 - suffix)
  ) {
    suffix++;
  }
  if (caret <= prefix) return caret;
  if (caret >= oldText.length - suffix) return newText.length - (oldText.length - caret);
  // The caret sits inside the edited span: anchor it on the nearest unchanged text around it.
  const before = oldText.slice(Math.max(0, caret - 32), caret);
  const after = oldText.slice(caret, caret + 32);
  if (before && after) {
    const index = newText.indexOf(before + after, Math.max(0, prefix - before.length));
    if (index >= 0) return index + before.length;
  }
  if (before) {
    const index = newText.indexOf(before, Math.max(0, prefix - before.length));
    if (index >= 0) return index + before.length;
  }
  if (after) {
    const index = newText.indexOf(after, Math.max(0, prefix - after.length));
    if (index >= 0) return index;
  }
  return Math.min(prefix, newText.length);
}

/**
 * @param {object} options
 * @param {HTMLElement} options.element container element
 * @param {(markdown: string) => void} [options.onChange] called on every content change (programmatic loads excluded)
 * @param {(state: "start" | "done" | "error") => void} [options.onUpload] paste-upload state
 * @param {(headings: {level: number, text: string, pos: number}[]) => void} [options.onOutlineChange] headings changed
 * @param {(href: string) => ({kind?: string, path?: string} | null)} [options.resolveLink] classify link destinations
 */
export function createEditor({
  element,
  onChange = () => {},
  onUpload = () => {},
  onOutlineChange = () => {},
  onRequestLink = () => Promise.resolve(null),
  onLinkClick = () => false,
  resolveLink = () => null,
}) {
  const menu = document.createElement("div");
  menu.className = "slash-menu";
  menu.hidden = true;
  menu.setAttribute("role", "listbox");
  document.body.appendChild(menu);

  const linkTooltip = document.createElement("div");
  linkTooltip.className = "link-tooltip";
  linkTooltip.id = "link-tooltip";
  linkTooltip.setAttribute("role", "tooltip");
  linkTooltip.hidden = true;
  document.body.append(linkTooltip);

  let editor = null;
  let slash = null; // { from, query, items, index }
  let applyingExternal = false;
  let tooltipAnchor = null;

  const hideLinkTooltip = () => {
    linkTooltip.hidden = true;
    linkTooltip.textContent = "";
    tooltipAnchor = null;
  };

  const showLinkTooltip = (anchor) => {
    const text = anchor.dataset.tooltip;
    if (!text) return;
    tooltipAnchor = anchor;
    linkTooltip.textContent = text;
    linkTooltip.hidden = false;
    const rect = anchor.getBoundingClientRect();
    const box = linkTooltip.getBoundingClientRect();
    let top = rect.bottom + 8;
    if (top + box.height > window.innerHeight - 8) top = Math.max(8, rect.top - box.height - 8);
    const left = Math.max(
      8,
      Math.min(rect.left + rect.width / 2 - box.width / 2, window.innerWidth - box.width - 8),
    );
    linkTooltip.style.left = `${Math.round(left)}px`;
    linkTooltip.style.top = `${Math.round(top)}px`;
  };

  const buildLinkDecorations = (doc) => {
    const decorations = [];
    doc.descendants((node, pos) => {
      if (!node.isText) return;
      const link = node.marks.find((mark) => mark.type.name === "link");
      if (!link) return;
      const href = link.attrs.href || "";
      const info = resolveLink(href);
      if (!info || info.kind === "external") return;
      const missing = info.kind === "missing";
      const path = info.path || href;
      const message = missing ? t("link.missingTooltip", { path }) : t("link.noteTooltip", { path });
      decorations.push(
        Decoration.inline(pos, pos + node.nodeSize, {
          class: `note-link${missing ? " is-missing" : ""}`,
          title: message,
          "data-link-state": missing ? "missing" : "ok",
          "data-tooltip": message,
        }),
      );
    });
    return DecorationSet.create(doc, decorations);
  };

  // Rebuilding decorations scans every text node, so only do it when a step can add, remove or
  // move a link (or when the app asks for a refresh after the tree or language changed). Plain
  // typing maps the existing decorations through the edit instead.
  const transactionTouchesLinks = (tr, oldState) => {
    const hasLinkMark = (node) => Boolean(node.marks && node.marks.some((mark) => mark.type.name === "link"));
    for (const step of tr.steps) {
      if (step.mark && step.mark.type.name === "link") return true;
      if (!step.slice) continue;
      let touched = false;
      step.slice.content.descendants((node) => {
        if (touched) return false;
        if (hasLinkMark(node)) touched = true;
        return !touched;
      });
      if (touched) return true;
      if (typeof step.from === "number" && typeof step.to === "number" && step.to > step.from) {
        oldState.doc.nodesBetween(step.from, Math.min(step.to, oldState.doc.content.size), (node) => {
          if (touched) return false;
          if (hasLinkMark(node)) touched = true;
          return !touched;
        });
        if (touched) return true;
      }
    }
    return false;
  };

  const linkStatePlugin = new Plugin({
    key: LINK_STATE_KEY,
    state: {
      init: (_config, state) => buildLinkDecorations(state.doc),
      apply: (tr, previous, oldState, newState) => {
        if (
          tr.getMeta(LINK_STATE_KEY) === "refresh" ||
          (tr.docChanged && transactionTouchesLinks(tr, oldState))
        ) {
          return buildLinkDecorations(newState.doc);
        }
        return previous.map(tr.mapping, tr.doc);
      },
    },
    props: { decorations: (state) => LINK_STATE_KEY.getState(state) },
  });

  /**
   * Headings of the open note, in document order, with the ProseMirror position of each
   * heading node. The outline panel uses the index in this list to jump back into the doc.
   */
  function getHeadings() {
    const headings = [];
    if (!editor) return headings;
    editor.state.doc.descendants((node, pos) => {
      if (node.type.name !== "heading") return;
      const text = node.textContent.trim();
      if (!text) return;
      headings.push({ level: Number(node.attrs.level) || 1, text, pos });
    });
    return headings;
  }

  function goToHeading(index) {
    if (!editor) return;
    const heading = getHeadings()[index];
    if (!heading) return;
    const node = editor.view.nodeDOM(heading.pos);
    const target = node && node.nodeType === 1 ? node : node?.parentElement;
    try {
      editor
        .chain()
        .focus()
        .setTextSelection(heading.pos + 1)
        .run();
    } catch (error) {
      /* A position invalidated by a concurrent edit just leaves the selection alone. */
    }
    if (target && typeof target.scrollIntoView === "function") {
      target.scrollIntoView({ block: "start", inline: "nearest" });
    }
  }

  const closeMenu = () => {
    slash = null;
    menu.hidden = true;
  };

  /**
   * Ask for a destination and apply it to the selection (or insert a fresh link).
   *
   * The dialog is owned by the app (ui.js) because it needs the shared modal styling and the
   * i18n strings; editor.js only knows how to put the result into the document.
   */
  const startLink = async () => {
    if (!editor) return;
    const { from, to, empty } = editor.state.selection;
    const selected = empty ? "" : editor.state.doc.textBetween(from, to, " ");
    const result = await onRequestLink({ text: selected });
    if (!result || !result.href) return;
    const href = result.href;
    const label = (result.text || "").trim();
    const finish = () => {
      // Leave the caret after the link with no stored mark, so the next keystroke is plain
      // text instead of silently joining the link.
      const end = editor.state.selection.to;
      editor.chain().focus().setTextSelection(end).unsetMark("link").run();
    };
    if (empty) {
      editor
        .chain()
        .focus()
        .insertContent({ type: "text", text: label || href, marks: [{ type: "link", attrs: { href } }] })
        .run();
      finish();
      return;
    }
    if (label && label !== selected) {
      editor
        .chain()
        .focus()
        .insertContentAt(
          { from, to },
          { type: "text", text: label, marks: [{ type: "link", attrs: { href } }] },
        )
        .run();
      finish();
      return;
    }
    editor.chain().focus().setTextSelection({ from, to }).setMark("link", { href }).run();
    finish();
  };

  const applyItem = (item) => {
    if (!slash || !item) return;
    const range = { from: slash.from, to: editor.state.selection.from };
    closeMenu();
    if (item.action === "image") {
      editor.chain().focus().deleteRange(range).run();
      fileInput.click();
      return;
    }
    if (item.action === "link") {
      editor.chain().focus().deleteRange(range).run();
      void startLink();
      return;
    }
    item.command(editor.chain().focus().deleteRange(range)).run();
  };

  const positionMenu = (from) => {
    const coords = editor.view.coordsAtPos(from);
    const rect = menu.getBoundingClientRect();
    const left = Math.max(MENU_MARGIN, Math.min(coords.left, window.innerWidth - MENU_WIDTH - MENU_MARGIN));
    let top = coords.bottom + 6;
    if (top + rect.height > window.innerHeight - MENU_MARGIN) {
      top = Math.max(MENU_MARGIN, coords.top - rect.height - 6);
    }
    menu.style.left = `${left}px`;
    menu.style.top = `${top}px`;
  };

  /**
   * Rebuilding the menu resets its scroll position, so a keyboard selection past the visible
   * rows would move out of sight in a list taller than .slash-menu's max-height. Keep the
   * active row inside the scroll box, moving the list rather than the page.
   */
  const revealActiveItem = () => {
    const active = menu.querySelector(".slash-menu__item.is-active");
    if (!active) return;
    const box = menu.getBoundingClientRect();
    const item = active.getBoundingClientRect();
    if (item.top < box.top + MENU_PADDING) {
      menu.scrollTop -= box.top + MENU_PADDING - item.top;
    } else if (item.bottom > box.bottom - MENU_PADDING) {
      menu.scrollTop += item.bottom - (box.bottom - MENU_PADDING);
    }
  };

  const renderMenu = () => {
    if (!slash) return;
    menu.innerHTML = slash.items
      .map(
        (item, index) => `
        <button type="button" class="slash-menu__item${index === slash.index ? " is-active" : ""}"
                role="option" aria-selected="${index === slash.index}" data-index="${index}">
          <span>${t(item.labelKey)}</span>
          <span class="slash-menu__hint">${item.hint}</span>
        </button>`,
      )
      .join("");
    menu.hidden = false;
    positionMenu(slash.from);
    revealActiveItem();
  };

  const syncSlashMenu = () => {
    const { selection } = editor.state;
    if (!selection.empty) return closeMenu();

    const { $from } = selection;
    const blockName = $from.parent.type.name;
    if (blockName !== "paragraph" && blockName !== "heading") return closeMenu();

    // Only a leading slash or one after whitespace, so URLs and dates do not trigger it.
    const before = $from.parent.textBetween(0, $from.parentOffset, "\n", "\0");
    const match = /(?:^|\s)\/([^\s/]*)$/.exec(before);
    if (!match) return closeMenu();

    const query = match[1];
    const lowered = query.toLowerCase();
    const items = SLASH_ITEMS.filter(
      (item) =>
        t(item.labelKey).toLowerCase().includes(lowered) ||
        item.hint.toLowerCase().includes(lowered) ||
        item.keywords.some((word) => word.includes(lowered)),
    );
    if (items.length === 0) return closeMenu();

    const from = $from.pos - (query.length + 1);
    const previous = slash;
    const index = previous && previous.from === from ? Math.min(previous.index, items.length - 1) : 0;
    slash = { from, query, items, index };
    renderMenu();
  };

  const uploadImage = async (file) => {
    const form = new FormData();
    form.append("file", file, file.name || "pasted-image.png");
    onUpload("start");
    try {
      const response = await apiFetch("/api/upload", { method: "POST", body: form });
      const data = await response.json();
      if (!data.url) throw new Error("Upload response has no url");
      editor
        .chain()
        .focus()
        .setImage({ src: data.url, alt: file.name || "" })
        .run();
      onUpload("done");
    } catch (error) {
      console.error(error);
      onUpload("error", error?.message || "");
    }
  };

  // Upload clipboard images instead of inlining base64 into the Markdown.
  const handlePaste = (_view, event) => {
    const clipboard = event.clipboardData;
    if (!clipboard) return false;
    const files = [];
    for (const item of clipboard.items || []) {
      if (item.kind === "file" && item.type.startsWith("image/")) {
        const file = item.getAsFile();
        if (file) files.push(file);
      }
    }
    if (files.length === 0) {
      // Pasting a URL over selected words links them instead of replacing them. Only clear
      // targets qualify: a URL, mailto:, or a path that names a note, never a stray word.
      const pasted = (clipboard.getData("text/plain") || "").trim();
      const isURL = /^(?:https?:\/\/|mailto:)\S+$/i.test(pasted);
      const isNote = /^[\w\-.~/]+\.md$/i.test(pasted) && pasted.includes("/");
      if (pasted && (isURL || isNote) && !editor.state.selection.empty) {
        event.preventDefault();
        editor.chain().focus().setMark("link", { href: pasted }).run();
        return true;
      }
      return false;
    }
    event.preventDefault();
    files.forEach((file) => {
      void uploadImage(file);
    });
    return true;
  };

  const handleKeyDown = (_view, event) => {
    // Ctrl/Cmd+K is the app's search; the link dialog needs its own combination.
    if ((event.ctrlKey || event.metaKey) && event.shiftKey && event.key.toLowerCase() === "k") {
      event.preventDefault();
      void startLink();
      return true;
    }
    if (menu.hidden || !slash) return false;
    if (event.key === "ArrowDown") {
      slash.index = (slash.index + 1) % slash.items.length;
      renderMenu();
      return true;
    }
    if (event.key === "ArrowUp") {
      slash.index = (slash.index - 1 + slash.items.length) % slash.items.length;
      renderMenu();
      return true;
    }
    if (event.key === "Enter" || event.key === "Tab") {
      event.preventDefault();
      applyItem(slash.items[slash.index]);
      return true;
    }
    if (event.key === "Escape") {
      event.preventDefault();
      closeMenu();
      return true;
    }
    return false;
  };

  const fileInput = document.createElement("input");
  fileInput.type = "file";
  fileInput.accept = "image/png,image/jpeg,image/gif,image/webp,image/avif";
  fileInput.hidden = true;
  document.body.append(fileInput);
  fileInput.addEventListener("change", () => {
    const file = fileInput.files?.[0];
    if (file) void uploadImage(file);
    fileInput.value = "";
  });

  const EditorLink = Link.extend({
    addProseMirrorPlugins() {
      return [linkStatePlugin];
    },
  });

  editor = new Editor({
    element,
    extensions: [
      // Code blocks are handled below, with highlighting; StarterKit's plain one would fight it.
      StarterKit.configure({ heading: { levels: [1, 2, 3, 4, 5, 6] }, codeBlock: false }),
      HighlightedCodeBlock.configure({ lowlight: highlighter }),
      TaskList,
      TaskItem.configure({ nested: true }),
      Image.configure({ inline: false, allowBase64: false }),
      EditorLink,
      Placeholder.configure({ placeholder: t("editor.placeholder") }),
      MarkdownTable.configure({ resizable: false }),
      TableRow,
      AlignedTableHeader,
      AlignedTableCell,
      Markdown.configure({
        html: false,
        tightLists: true,
        breaks: true,
        linkify: false,
        transformPastedText: true,
        transformCopiedText: true,
      }),
    ],
    editorProps: {
      // dir="auto" keeps an English note left-to-right even when the UI is Arabic.
      attributes: { class: "tiptap", spellcheck: "false", "aria-label": "Note content", dir: "auto" },
      transformPastedHTML: stripMergedCells,
      handlePaste,
      handleKeyDown,
      // A click on a link belongs to the app: notes open in place, web links in a new tab.
      // Returning false leaves fragments and anything the app does not claim to the browser.
      handleClick: (_view, _pos, event) => {
        const anchor = event.target.closest ? event.target.closest("a[href]") : null;
        if (!anchor) return false;
        const href = anchor.getAttribute("href");
        if (!href || !onLinkClick(href)) return false;
        event.preventDefault();
        return true;
      },
    },
    onUpdate: () => {
      syncSlashMenu();
      if (applyingExternal) return;
      onChange(normaliseMarkdown(editor.storage.markdown.getMarkdown()));
    },
    onBlur: () => closeMenu(),
  });

  keepTextAsWritten(editor.storage.markdown.serializer);

  // A hover may land on the decoration span or anywhere on the anchor around it (the
  // editor's DOM structure puts the inline decoration inside the <a>).
  const linkHintTarget = (event) =>
    event.target.closest?.(".note-link[data-tooltip]") ||
    event.target.closest?.("a[href]")?.querySelector(".note-link[data-tooltip]") ||
    null;

  editor.view.dom.addEventListener("mouseover", (event) => {
    const anchor = linkHintTarget(event);
    if (!anchor || anchor === tooltipAnchor) return;
    showLinkTooltip(anchor);
  });
  editor.view.dom.addEventListener("mouseout", (event) => {
    const anchor = linkHintTarget(event);
    if (!anchor || anchor !== tooltipAnchor) return;
    const next = event.relatedTarget;
    if (next && anchor.contains(next)) return;
    hideLinkTooltip();
  });
  editor.view.dom.addEventListener("focusin", (event) => {
    const anchor = linkHintTarget(event);
    if (anchor) showLinkTooltip(anchor);
  });
  editor.view.dom.addEventListener("focusout", (event) => {
    const anchor = linkHintTarget(event);
    if (anchor && anchor === tooltipAnchor) hideLinkTooltip();
  });
  document.addEventListener("scroll", hideLinkTooltip, true);
  document.addEventListener("keydown", (event) => {
    if (event.key === "Escape") hideLinkTooltip();
  });

  menu.addEventListener("mousedown", (event) => {
    const target = event.target.closest(".slash-menu__item");
    if (!target) return;
    event.preventDefault();
    applyItem(slash && slash.items[Number(target.dataset.index)]);
  });

  const handleDocumentMouseDown = (event) => {
    if (menu.hidden) return;
    if (menu.contains(event.target)) return;
    closeMenu();
  };
  document.addEventListener("mousedown", handleDocumentMouseDown);

  const setMarkdown = (markdown, { restoreSelection = false } = {}) => {
    // Reloading a note whose text changed elsewhere should keep the caret on the same words,
    // not at the same numeric offset: text inserted before the caret would shift it.
    let snapshot = null;
    if (restoreSelection) {
      const map = plainTextMap(editor.state.doc);
      const { from, to } = editor.state.selection;
      snapshot = {
        text: map.text,
        from: offsetAtPosition(map, from),
        to: offsetAtPosition(map, to),
      };
    }
    applyingExternal = true;
    try {
      if (markdown && markdown.trim()) {
        editor.commands.setContent(markdown, false);
      } else {
        // setContent runs the markdown parser, so pass neither "" nor HTML: clear the doc.
        editor.commands.clearContent(false);
      }
    } finally {
      applyingExternal = false;
    }
    if (snapshot) {
      const map = plainTextMap(editor.state.doc);
      const last = Math.max(1, editor.state.doc.content.size - 1);
      const clamp = (value) => Math.max(1, Math.min(value, last));
      const from = clamp(positionAtOffset(map, remapOffset(snapshot.text, map.text, snapshot.from)));
      const to = clamp(positionAtOffset(map, remapOffset(snapshot.text, map.text, snapshot.to)));
      try {
        editor.commands.setTextSelection({ from: Math.min(from, to), to: Math.max(from, to) });
      } catch (error) {
        /* A structural change can make the old position invalid; leaving the default is safe. */
      }
    }
    hideLinkTooltip();
    onOutlineChange(getHeadings());
    closeMenu();
  };

  /** Re-render the placeholder after a language switch. */
  function setPlaceholder(text) {
    const extension = editor.extensionManager.extensions.find((item) => item.name === "placeholder");
    if (extension) extension.options.placeholder = text;
    // An empty transaction forces the decoration plugin to recompute.
    editor.view.dispatch(editor.state.tr.setMeta("addToHistory", false));
  }

  return {
    setMarkdown,
    setPlaceholder,
    focus: () => editor.commands.focus("end"),
    getHeadings,
    goToHeading,
    refreshLinks: () => {
      hideLinkTooltip();
      editor.view.dispatch(editor.state.tr.setMeta("addToHistory", false).setMeta(LINK_STATE_KEY, "refresh"));
    },
  };
}
