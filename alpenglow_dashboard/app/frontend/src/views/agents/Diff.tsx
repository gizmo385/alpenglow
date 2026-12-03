/* A unified diff (git diff output) shown file by file, unified or side by
 * side, with syntax highlighting picked from each file's extension.
 *
 * highlight.js escapes the code it's given and returns only its own <span>s,
 * so setting its output as HTML can't inject markup from the diff. */

import { type ReactNode, useMemo, useState } from "react";
import { CaretDownIcon, CaretRightIcon, ColumnsIcon, RowsIcon } from "@phosphor-icons/react";
import hljs from "highlight.js/lib/core";
import bash from "highlight.js/lib/languages/bash";
import css from "highlight.js/lib/languages/css";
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

import styles from "./diff.module.css";

const LANGS = { bash, css, dockerfile, go, ini, javascript, json, markdown, python, rust, sql, typescript, xml, yaml };
for (const [name, lang] of Object.entries(LANGS)) hljs.registerLanguage(name, lang);

const BY_EXT: Record<string, string> = {
  py: "python", ts: "typescript", tsx: "typescript", js: "javascript", jsx: "javascript", mjs: "javascript",
  cjs: "javascript", json: "json", yaml: "yaml", yml: "yaml", sh: "bash", bash: "bash", css: "css", go: "go",
  rs: "rust", sql: "sql", md: "markdown", html: "xml", xml: "xml", svg: "xml", toml: "ini", ini: "ini",
  conf: "ini", env: "bash", example: "bash",
};

export function languageOf(path: string): string | null {
  const base = path.split("/").pop() ?? "";
  if (/^Dockerfile/i.test(base) || /\.dockerfile$/i.test(base)) return "dockerfile";
  if (/^\.?env(\.|$)/.test(base)) return "bash";
  const ext = base.includes(".") ? base.split(".").pop()!.toLowerCase() : "";
  return BY_EXT[ext] ?? null;
}

type Line = { kind: "ctx" | "add" | "del"; text: string; old?: number; new?: number };
type Hunk = { header: string; lines: Line[] };
export type FileDiff = { path: string; oldPath: string; status: "added" | "deleted" | "renamed" | "changed"; binary: boolean; hunks: Hunk[] };

/** git diff output, file by file. */
export function parseDiff(diff: string): FileDiff[] {
  const files: FileDiff[] = [];
  let file: FileDiff | null = null;
  let hunk: Hunk | null = null;
  let oldNo = 0;
  let newNo = 0;
  for (const raw of diff.replace(/\n$/, "").split("\n")) {
    if (raw.startsWith("diff --git ")) {
      const m = /^diff --git a\/(.*) b\/(.*)$/.exec(raw);
      file = { path: m?.[2] ?? raw.slice(11), oldPath: m?.[1] ?? "", status: "changed", binary: false, hunks: [] };
      files.push(file);
      hunk = null;
      continue;
    }
    if (!file) continue;
    if (!hunk) {
      if (raw.startsWith("new file")) file.status = "added";
      else if (raw.startsWith("deleted file")) file.status = "deleted";
      else if (raw.startsWith("rename from")) file.status = "renamed";
      else if (raw.startsWith("Binary files")) file.binary = true;
    }
    const h = /^@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@(.*)$/.exec(raw);
    if (h) {
      oldNo = Number(h[1]);
      newNo = Number(h[2]);
      hunk = { header: h[3].trim(), lines: [] };
      file.hunks.push(hunk);
      continue;
    }
    if (!hunk) continue;
    if (raw.startsWith("+")) hunk.lines.push({ kind: "add", text: raw.slice(1), new: newNo++ });
    else if (raw.startsWith("-")) hunk.lines.push({ kind: "del", text: raw.slice(1), old: oldNo++ });
    else if (raw.startsWith(" ") || raw === "") hunk.lines.push({ kind: "ctx", text: raw.slice(1), old: oldNo++, new: newNo++ });
    // "\ No newline at end of file" and anything else is skipped.
  }
  return files;
}

/** Side-by-side rows: a run of deletions next to the additions that follow it. */
export function splitRows(lines: Line[]): [Line | null, Line | null][] {
  const rows: [Line | null, Line | null][] = [];
  let i = 0;
  while (i < lines.length) {
    if (lines[i].kind === "ctx") {
      rows.push([lines[i], lines[i]]);
      i++;
      continue;
    }
    const dels: Line[] = [];
    const adds: Line[] = [];
    while (i < lines.length && lines[i].kind === "del") dels.push(lines[i++]);
    while (i < lines.length && lines[i].kind === "add") adds.push(lines[i++]);
    for (let k = 0; k < Math.max(dels.length, adds.length); k++) rows.push([dels[k] ?? null, adds[k] ?? null]);
  }
  return rows;
}

function highlighter(lang: string | null): (text: string) => string {
  const cache = new Map<string, string>();
  return (text) => {
    let out = cache.get(text);
    if (out === undefined) {
      out = lang
        ? hljs.highlight(text, { language: lang, ignoreIllegals: true }).value
        : text.replace(/[&<>"']/g, (c) => `&#${c.charCodeAt(0)};`);
      cache.set(text, out);
    }
    return out;
  };
}

function Code({ html }: { html: string }) {
  return <code className={styles.code} dangerouslySetInnerHTML={{ __html: html || " " }} />;
}

const MARK = { add: "+", del: "−", ctx: " " } as const;

function FileBlock({ file, split }: { file: FileDiff; split: boolean }) {
  const lines = file.hunks.flatMap((h) => h.lines);
  const added = lines.filter((l) => l.kind === "add").length;
  const removed = lines.filter((l) => l.kind === "del").length;
  // Big files start folded so one doesn't bury the rest.
  const [open, setOpen] = useState(lines.length <= 400);
  const hl = useMemo(() => highlighter(languageOf(file.path)), [file.path]);
  const status = { added: "new", deleted: "deleted", renamed: `from ${file.oldPath}`, changed: "" }[file.status];
  return (
    <section className={styles.file}>
      <button className={styles.fileHead} onClick={() => setOpen(!open)} aria-expanded={open}>
        {open ? <CaretDownIcon size={12} /> : <CaretRightIcon size={12} />}
        <span className={styles.path}>{file.path}</span>
        {status && <span className={styles.status}>{status}</span>}
        <span className={styles.counts}>
          <span className={styles.plus}>+{added}</span> <span className={styles.minus}>−{removed}</span>
        </span>
      </button>
      {open && file.binary && <p className={styles.note}>Binary file, not shown.</p>}
      {open && !file.binary && (
        <div className={styles.scroll}>
          <table className={`${styles.table} ${split ? styles.split : ""}`}>
            {split && (
              <colgroup>
                <col className={styles.numCol} />
                <col />
                <col className={styles.numCol} />
                <col />
              </colgroup>
            )}
            <tbody>
              {file.hunks.map((h, hi) => [
                <tr key={`h${hi}`} className={styles.hunk}>
                  <td colSpan={split ? 4 : 3}>{h.header ? `… ${h.header}` : "…"}</td>
                </tr>,
                ...(split
                  ? splitRows(h.lines).map(([l, r], i) => (
                      <tr key={`${hi}-${i}`}>
                        <td className={`${styles.no} ${l ? styles[l.kind] : styles.empty}`}>{l?.old ?? ""}</td>
                        <td className={`${styles.cell} ${l ? styles[l.kind] : styles.empty}`}>
                          {l && <Code html={hl(l.text)} />}
                        </td>
                        <td className={`${styles.no} ${r ? styles[r.kind] : styles.empty}`}>{r?.new ?? ""}</td>
                        <td className={`${styles.cell} ${r ? styles[r.kind] : styles.empty}`}>
                          {r && <Code html={hl(r.text)} />}
                        </td>
                      </tr>
                    ))
                  : h.lines.map((l, i) => (
                      <tr key={`${hi}-${i}`} className={styles[l.kind]}>
                        <td className={styles.no}>{l.old ?? ""}</td>
                        <td className={styles.no}>{l.new ?? ""}</td>
                        <td className={styles.cell}>
                          <span className={styles.mark}>{MARK[l.kind]}</span>
                          <Code html={hl(l.text)} />
                        </td>
                      </tr>
                    ))),
              ])}
            </tbody>
          </table>
        </div>
      )}
    </section>
  );
}

const VIEW_KEY = "ag.diff.view";

export function Diff({ diff, title, children }: { diff: string; title: string; children?: ReactNode }) {
  const files = useMemo(() => parseDiff(diff), [diff]);
  const all = files.flatMap((f) => f.hunks.flatMap((h) => h.lines));
  const added = all.filter((l) => l.kind === "add").length;
  const removed = all.filter((l) => l.kind === "del").length;
  const [split, setSplit] = useState(() => {
    try {
      return localStorage.getItem(VIEW_KEY) === "split";
    } catch {
      return false;
    }
  });
  const choose = (s: boolean) => {
    setSplit(s);
    try {
      localStorage.setItem(VIEW_KEY, s ? "split" : "unified");
    } catch {
      /* not remembered */
    }
  };
  return (
    <div className={styles.diff}>
      <div className={styles.head}>
        <div className="card-kicker">{title}</div>
        <span className={styles.summary}>
          {files.length} file{files.length === 1 ? "" : "s"} · <span className={styles.plus}>+{added}</span>{" "}
          <span className={styles.minus}>−{removed}</span>
        </span>
        <div className={styles.toggle} role="group" aria-label="Diff layout">
        <button className={!split ? styles.on : ""} onClick={() => choose(false)} aria-pressed={!split}>
          <RowsIcon size={13} /> Unified
        </button>
        <button className={split ? styles.on : ""} onClick={() => choose(true)} aria-pressed={split}>
          <ColumnsIcon size={13} /> Side by side
        </button>
        </div>
      </div>
      {children}
      {files.map((f) => (
        <FileBlock key={f.path} file={f} split={split} />
      ))}
    </div>
  );
}
