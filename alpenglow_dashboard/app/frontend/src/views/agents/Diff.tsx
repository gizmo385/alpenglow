/* A unified diff (git diff output) shown file by file, unified or side by
 * side, with syntax highlighting picked from each file's extension
 * (lib/highlight.ts, whose output is safe to set as HTML). Where a removed
 * line is followed by the line that replaced it, the words that changed are
 * marked on both. */

import { type ReactNode, useMemo, useState } from "react";
import { CaretDownIcon, CaretRightIcon, ColumnsIcon, RowsIcon } from "@phosphor-icons/react";
import { highlight, languageOf } from "../../lib/highlight";
import hlStyles from "../../lib/highlight.module.css";
import styles from "./diff.module.css";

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

/** The span of a line that changed against its counterpart, widened to whole
 *  words; null when nothing or nearly everything changed, where a mark adds
 *  nothing. */
function changedSpan(a: string, b: string): [[number, number], [number, number]] | null {
  if (a === b) return null;
  let p = 0;
  while (p < a.length && p < b.length && a[p] === b[p]) p++;
  let s = 0;
  while (s < a.length - p && s < b.length - p && a[a.length - 1 - s] === b[b.length - 1 - s]) s++;
  const word = /[\w$]/;
  while (p > 0 && word.test(a[p - 1]) && word.test(b[p - 1] ?? "")) p--;
  const widen = (t: string, end: number) => {
    while (end < t.length && word.test(t[end]) && end > 0 && word.test(t[end - 1])) end++;
    return end;
  };
  const ra: [number, number] = [p, widen(a, a.length - s)];
  const rb: [number, number] = [p, widen(b, b.length - s)];
  const share = (r: [number, number], t: string) => (r[1] - r[0]) / Math.max(1, t.trim().length);
  if (share(ra, a) > 0.7 && share(rb, b) > 0.7) return null;
  return [ra, rb];
}

/** Each removed line paired with the added line that took its place, in a run
 *  of removals followed by additions, mapped to the span that changed. */
function wordChanges(lines: Line[]): Map<Line, [number, number]> {
  const out = new Map<Line, [number, number]>();
  for (const [l, r] of splitRows(lines)) {
    if (l?.kind !== "del" || r?.kind !== "add") continue;
    const c = changedSpan(l.text, r.text);
    if (!c) continue;
    if (c[0][1] > c[0][0]) out.set(l, c[0]);
    if (c[1][1] > c[1][0]) out.set(r, c[1]);
  }
  return out;
}

/** Highlighted HTML with the characters from start to end wrapped in <mark>.
 *  It only splits the text nodes highlight.js made, so it stays safe. */
function markSpan(html: string, [start, end]: [number, number], cls: string): string {
  const t = document.createElement("template");
  t.innerHTML = html;
  const walker = document.createTreeWalker(t.content, NodeFilter.SHOW_TEXT);
  const nodes: Text[] = [];
  for (let n = walker.nextNode(); n; n = walker.nextNode()) nodes.push(n as Text);
  let at = 0;
  for (const node of nodes) {
    const len = node.data.length;
    const from = Math.max(start, at) - at;
    const to = Math.min(end, at + len) - at;
    if (from < to) {
      const mid = from > 0 ? node.splitText(from) : node;
      mid.splitText(to - from);
      const mark = document.createElement("mark");
      mark.className = cls;
      mid.replaceWith(mark);
      mark.append(mid);
    }
    at += len;
  }
  return t.innerHTML;
}

function highlighter(lang: string | null): (text: string) => string {
  const cache = new Map<string, string>();
  return (text) => {
    let out = cache.get(text);
    if (out === undefined) {
      out = highlight(text, lang);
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
  const lines = useMemo(() => file.hunks.flatMap((h) => h.lines), [file]);
  const added = lines.filter((l) => l.kind === "add").length;
  const removed = lines.filter((l) => l.kind === "del").length;
  // Big files start folded so one doesn't bury the rest.
  const [open, setOpen] = useState(lines.length <= 400);
  const hl = useMemo(() => highlighter(languageOf(file.path)), [file.path]);
  const words = useMemo(() => wordChanges(lines), [lines]);
  const html = (l: Line) => {
    const span = words.get(l);
    return span ? markSpan(hl(l.text), span, styles.word) : hl(l.text);
  };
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
                          {l && <Code html={html(l)} />}
                        </td>
                        <td className={`${styles.no} ${r ? styles[r.kind] : styles.empty}`}>{r?.new ?? ""}</td>
                        <td className={`${styles.cell} ${r ? styles[r.kind] : styles.empty}`}>
                          {r && <Code html={html(r)} />}
                        </td>
                      </tr>
                    ))
                  : h.lines.map((l, i) => (
                      <tr key={`${hi}-${i}`} className={styles[l.kind]}>
                        <td className={styles.no}>{l.old ?? ""}</td>
                        <td className={styles.no}>{l.new ?? ""}</td>
                        <td className={styles.cell}>
                          <span className={styles.mark}>{MARK[l.kind]}</span>
                          <Code html={html(l)} />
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
    <div className={`${styles.diff} ${hlStyles.hl}`}>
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
