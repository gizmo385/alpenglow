/* Syntax highlighting for diffs and code blocks in replies: highlight.js with
 * the languages the home server's repo uses.
 *
 * highlight.js escapes the code it's given and returns only its own <span>s,
 * so setting its output as HTML can't inject markup. Colours are in
 * highlight.module.css, under its .hl class. */

import hljs from "highlight.js/lib/core";
import bash from "highlight.js/lib/languages/bash";
import css from "highlight.js/lib/languages/css";
import diff from "highlight.js/lib/languages/diff";
import dockerfile from "highlight.js/lib/languages/dockerfile";
import go from "highlight.js/lib/languages/go";
import ini from "highlight.js/lib/languages/ini";
import javascript from "highlight.js/lib/languages/javascript";
import json from "highlight.js/lib/languages/json";
import markdown from "highlight.js/lib/languages/markdown";
import python from "highlight.js/lib/languages/python";
import rust from "highlight.js/lib/languages/rust";
import sql from "highlight.js/lib/languages/sql";
import typescript from "highlight.js/lib/languages/typescript";
import xml from "highlight.js/lib/languages/xml";
import yaml from "highlight.js/lib/languages/yaml";

const LANGS = { bash, css, diff, dockerfile, go, ini, javascript, json, markdown, python, rust, sql, typescript, xml, yaml };
for (const [name, lang] of Object.entries(LANGS)) hljs.registerLanguage(name, lang);

const BY_EXT: Record<string, string> = {
  py: "python", ts: "typescript", tsx: "typescript", js: "javascript", jsx: "javascript", mjs: "javascript",
  cjs: "javascript", json: "json", yaml: "yaml", yml: "yaml", sh: "bash", bash: "bash", css: "css", go: "go",
  rs: "rust", sql: "sql", patch: "diff", md: "markdown", html: "xml", xml: "xml", svg: "xml", toml: "ini", ini: "ini",
  conf: "ini", env: "bash", example: "bash",
};

/** The language for a file, from its name. */
export function languageOf(path: string): string | null {
  const base = path.split("/").pop() ?? "";
  if (/^Dockerfile/i.test(base) || /\.dockerfile$/i.test(base)) return "dockerfile";
  if (/^\.?env(\.|$)/.test(base)) return "bash";
  const ext = base.includes(".") ? base.split(".").pop()!.toLowerCase() : "";
  return BY_EXT[ext] ?? null;
}

const ALIASES: Record<string, string> = { shell: "bash", console: "bash", zsh: "bash", html: "xml", docker: "dockerfile" };

/** The language for a fenced code block's info string ("yaml", "sh", "py", …). */
export function languageNamed(info: string): string | null {
  const name = info.trim().split(/\s+/)[0]?.toLowerCase() ?? "";
  if (!name) return null;
  if (name in LANGS) return name;
  return ALIASES[name] ?? BY_EXT[name] ?? null;
}

/** Highlighted HTML for one piece of code; escaped plain text without a language. */
export function highlight(text: string, lang: string | null): string {
  return lang
    ? hljs.highlight(text, { language: lang, ignoreIllegals: true }).value
    : text.replace(/[&<>"']/g, (c) => `&#${c.charCodeAt(0)};`);
}
