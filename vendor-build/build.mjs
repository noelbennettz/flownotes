// Bundle Tiptap and all of its dependencies into one ES module.
// This virtual entry is also the public API list: static/editor.js may only import
// what is exported here, so keep both sides in sync or the browser fails at runtime.
import { mkdir } from "node:fs/promises";
import { dirname, resolve } from "node:path";
import { fileURLToPath } from "node:url";

import { build } from "esbuild";

const here = dirname(fileURLToPath(import.meta.url));
const outfile = resolve(here, "../static/vendor/editor.bundle.js");

const entry = `
import { Editor } from "@tiptap/core";
import { Mark, mergeAttributes } from "@tiptap/core";
import StarterKit from "@tiptap/starter-kit";
import TaskList from "@tiptap/extension-task-list";
import TaskItem from "@tiptap/extension-task-item";
import Image from "@tiptap/extension-image";
import Placeholder from "@tiptap/extension-placeholder";
import { Markdown } from "tiptap-markdown";
import Table from "@tiptap/extension-table";
import TableRow from "@tiptap/extension-table-row";
import TableHeader from "@tiptap/extension-table-header";
import TableCell from "@tiptap/extension-table-cell";
import CodeBlockLowlight from "@tiptap/extension-code-block-lowlight";
import { createLowlight } from "lowlight";
import { Plugin, PluginKey } from "@tiptap/pm/state";
import { Decoration, DecorationSet } from "@tiptap/pm/view";

// The grammars that show up in notes; anything else falls back to plain text.
import bash from "highlight.js/lib/languages/bash";
import c from "highlight.js/lib/languages/c";
import cpp from "highlight.js/lib/languages/cpp";
import csharp from "highlight.js/lib/languages/csharp";
import css from "highlight.js/lib/languages/css";
import diff from "highlight.js/lib/languages/diff";
import go from "highlight.js/lib/languages/go";
import java from "highlight.js/lib/languages/java";
import javascript from "highlight.js/lib/languages/javascript";
import json from "highlight.js/lib/languages/json";
import kotlin from "highlight.js/lib/languages/kotlin";
import markdown from "highlight.js/lib/languages/markdown";
import php from "highlight.js/lib/languages/php";
import python from "highlight.js/lib/languages/python";
import ruby from "highlight.js/lib/languages/ruby";
import rust from "highlight.js/lib/languages/rust";
import sql from "highlight.js/lib/languages/sql";
import typescript from "highlight.js/lib/languages/typescript";
import xml from "highlight.js/lib/languages/xml";
import yaml from "highlight.js/lib/languages/yaml";

const languages = {
  bash, c, cpp, csharp, css, diff, go, java, javascript, json,
  kotlin, markdown, php, python, ruby, rust, sql, typescript, xml, yaml,
};

export { Editor, Mark, mergeAttributes, StarterKit, TaskList, TaskItem, Image, Placeholder, Markdown,
         Table, TableRow, TableHeader, TableCell, CodeBlockLowlight,
         createLowlight, languages, Plugin, PluginKey, Decoration, DecorationSet };
`;

await mkdir(dirname(outfile), { recursive: true });

const result = await build({
  stdin: {
    contents: entry,
    resolveDir: here,
    sourcefile: "vendor-entry.js",
    loader: "js",
  },
  bundle: true,
  format: "esm",
  platform: "browser",
  target: ["es2020"],
  minify: true,
  legalComments: "none",
  // Use Tiptap's production branch so dev warnings are not bundled.
  define: { "process.env.NODE_ENV": '"production"' },
  outfile,
  logLevel: "info",
});

if (result.errors.length > 0) {
  process.exitCode = 1;
} else {
  console.log("Wrote", outfile);
}
