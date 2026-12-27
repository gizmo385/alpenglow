/* A small, safe Markdown renderer for Claude's replies.
 *
 * Covers what the agents' replies use: paragraphs, headings (# or a line
 * that is all **bold**), "- " and "1. " lists (nested by indent, with
 * paragraphs and code blocks inside an item), > quotes, pipe tables, ```
 * fenced code blocks (highlighted when the fence names a language, with a
 * header that names it and a Copy button), and inline **bold**, *italic*,
 * `code` and [links](https://…). It builds React elements, never HTML
 * strings, so nothing in a reply can inject markup; the one exception is
 * highlight.js's output for code blocks, which escapes the code and adds only
 * its own <span>s. Links are kept only for http(s) URLs. With `plainLinks`, a
 * link is shown as its text and full address, not clickable: for agents that
 * read private logs, where a link could carry data out in its query string. */

import { useState, type ReactNode } from "react";

import { highlight, languageNamed } from "./highlight";
import hl from "./highlight.module.css";
import styles from "./markdown.module.css";

const INLINE =
  /(\*\*([^*]+)\*\*|`([^`]+)`|\[([^\]]+)\]\((https?:\/\/[^)\s]+)\)|(?<![\w*])\*(?![\s*])([^*\n]+?)(?<!\s)\*(?![\w*])|(?<![\w_])_(?![\s_])([^_\n]+?)(?<!\s)_(?![\w_]))/g;

export function inline(text: string, key = "", plainLinks = false): ReactNode[] {
  const out: ReactNode[] = [];
  let last = 0;
  let i = 0;
  for (const m of text.matchAll(INLINE)) {
    const at = m.index ?? 0;
    if (at > last) out.push(text.slice(last, at));
    const k = `${key}-${i++}`;
    if (m[2] !== undefined) out.push(<strong key={k}>{inline(m[2], k, plainLinks)}</strong>);
    else if (m[3] !== undefined) out.push(<code key={k}>{m[3]}</code>);
    else if (m[6] !== undefined || m[7] !== undefined) out.push(<em key={k}>{inline(m[6] ?? m[7], k, plainLinks)}</em>);
    else if (plainLinks)
      out.push(
        <span key={k}>
          {m[4]} (<code>{m[5]}</code>)
        </span>,
      );
    else
      out.push(
        <a key={k} href={m[5]} target="_blank" rel="noopener noreferrer">
          {inline(m[4], k)}
        </a>,
      );
    last = at + m[0].length;
  }
  if (last < text.length) out.push(text.slice(last));
  return out;
}

type Item = { blocks: Block[] };
type Block =
  | { kind: "p"; text: string }
  | { kind: "h"; text: string }
  | { kind: "quote"; blocks: Block[] }
  | { kind: "list"; ordered: boolean; start: number; items: Item[] }
  | { kind: "pre"; lang: string | null; label: string; text: string }
  | { kind: "table"; head: string[]; align: ("left" | "center" | "right" | undefined)[]; rows: string[][] };

const ITEM = /^(\s*)(?:([-*•+])|(\d{1,9})[.)])\s+(.*)$/;
const HEADING = /^(?:#{1,6}\s+(.+?)\s*#*|\*\*([^*]+)\*\*:?)$/;
const TABLE_SEP = /^\s*\|?\s*:?-+:?\s*(\|\s*:?-+:?\s*)+\|?\s*$|^\s*\|\s*:?-+:?\s*\|?\s*$/;
const FENCE = /^(\s*)(`{3,}|~{3,})(.*)$/;
const QUOTE = /^\s*>\s?(.*)$/;

function cells(line: string): string[] {
  let t = line.trim();
  if (t.startsWith("|")) t = t.slice(1);
  if (t.endsWith("|") && !t.endsWith("\\|")) t = t.slice(0, -1);
  return t.split(/(?<!\\)\|/).map((c) => c.replace(/\\\|/g, "|").trim());
}

const indentOf = (line: string) => line.length - line.trimStart().length;

/** Whether a line opens a code fence (and not an inline ```code``` span). */
function fenceOpen(line: string) {
  const m = FENCE.exec(line);
  return m && !(m[2][0] === "`" && m[3].includes("`")) ? m : null;
}

/** The fence opened at `from`: where its code stops and the line after it.
 * An unclosed fence runs to the end, as in GitHub's Markdown. */
function fence(lines: string[], from: number): { stop: number; end: number } {
  const open = FENCE.exec(lines[from])!;
  for (let n = from + 1; n < lines.length; n++) {
    const c = FENCE.exec(lines[n]);
    if (c && c[2][0] === open[2][0] && c[2].length >= open[2].length && !c[3].trim()) return { stop: n, end: n + 1 };
  }
  return { stop: lines.length, end: lines.length };
}
const fenceEnd = (lines: string[], from: number) => fence(lines, from).end;

/** Strip up to `by` columns of leading spaces. */
const dedent = (line: string, by: number) => line.slice(Math.min(indentOf(line), by));

export function blocks(md: string): Block[] {
  return parse(md.replace(/\r/g, "").replace(/\t/g, "    ").split("\n"));
}

function parse(lines: string[]): Block[] {
  const out: Block[] = [];
  let para: string[] = [];
  const flush = () => {
    if (para.length) out.push({ kind: "p", text: para.join("\n") });
    para = [];
  };
  let n = 0;
  while (n < lines.length) {
    const raw = lines[n];
    const line = raw.trimEnd();
    if (!line.trim()) {
      flush();
      n++;
      continue;
    }

    const open = fenceOpen(raw);
    if (open) {
      flush();
      const { stop, end } = fence(lines, n);
      const body = lines.slice(n + 1, stop);
      // Drop the fence's own indent, as when it sits under a bullet.
      const text = body.map((l) => dedent(l, open[1].length)).join("\n");
      const label = open[3].trim().split(/\s+/)[0] ?? "";
      out.push({ kind: "pre", lang: languageNamed(open[3]), label, text });
      n = end;
      continue;
    }

    // A table is a header row with pipes, then a |---|---| separator row.
    if (line.includes("|") && n + 1 < lines.length && TABLE_SEP.test(lines[n + 1])) {
      flush();
      const head = cells(line);
      const align = cells(lines[n + 1]).map((c) =>
        c.startsWith(":") ? (c.endsWith(":") ? "center" : "left") : c.endsWith(":") ? "right" : undefined,
      );
      const rows: string[][] = [];
      for (n += 2; n < lines.length && lines[n].trim() && lines[n].includes("|"); n++) rows.push(cells(lines[n]));
      out.push({ kind: "table", head, align, rows });
      continue;
    }

    if (QUOTE.test(line)) {
      flush();
      const inner: string[] = [];
      for (; n < lines.length && QUOTE.test(lines[n]); n++) inner.push(QUOTE.exec(lines[n])![1]);
      out.push({ kind: "quote", blocks: parse(inner) });
      continue;
    }

    const item = ITEM.exec(line);
    if (item) {
      flush();
      n = list(lines, n, out);
      continue;
    }

    const h = HEADING.exec(line.trim());
    if (h) {
      flush();
      out.push({ kind: "h", text: (h[1] ?? h[2]).trim() });
      n++;
      continue;
    }
    para.push(line.trim());
    n++;
  }
  flush();
  return out;
}

/** A list starting at line `from`: its items, each with whatever is indented
 * under it (more text, a nested list, a code block). Returns the line after it. */
function list(lines: string[], from: number, out: Block[]): number {
  const first = ITEM.exec(lines[from])!;
  const base = first[1].length;
  const ordered = first[3] !== undefined;
  const block: Block = { kind: "list", ordered, start: ordered ? Number(first[3]) : 1, items: [] };
  out.push(block);
  let n = from;
  while (n < lines.length) {
    // A blank line between two items keeps the list going.
    let k = n;
    while (k < lines.length && !lines[k].trim()) k++;
    const m = ITEM.exec(lines[k] ?? "");
    if (m && k > n && m[1].length === base && (m[3] !== undefined) === ordered) n = k;
    if (!m || k !== n || m[1].length !== base || (m[3] !== undefined) !== ordered) break;
    // Content lines sit under the item's text: its marker's width in.
    const contentIndent = base + (lines[n].trimStart().length - m[4].length);
    const body = [m[4]];
    n++;
    while (n < lines.length) {
      const l = lines[n];
      if (!l.trim()) {
        // A blank line ends the item unless something indented follows.
        let k = n + 1;
        while (k < lines.length && !lines[k].trim()) k++;
        if (k < lines.length && indentOf(lines[k]) > base && !(ITEM.test(lines[k]) && indentOf(lines[k]) <= base)) {
          for (; n < k; n++) body.push("");
          continue;
        }
        break;
      }
      const ind = indentOf(l);
      if (ind <= base) {
        // A fence at the item's own level still belongs to it when the item
        // is a "1. run this:" line; anything else ends it.
        if (fenceOpen(l) && ind === base && ind > 0) {
          const end = fenceEnd(lines, n);
          for (; n < end; n++) body.push(dedent(lines[n], base));
          continue;
        }
        // A lazy continuation of the item's paragraph.
        if (!ITEM.test(l) && !fenceOpen(l) && !HEADING.test(l.trim()) && body[body.length - 1] !== "" && body.length === 1) {
          body.push(l.trim());
          n++;
          continue;
        }
        break;
      }
      if (fenceOpen(l)) {
        const end = fenceEnd(lines, n);
        for (; n < end; n++) body.push(dedent(lines[n], Math.min(contentIndent, ind)));
        continue;
      }
      body.push(dedent(l, Math.min(contentIndent, ind)));
      n++;
    }
    block.items.push({ blocks: parse(body) });
  }
  return n;
}

function CodeBlock({ lang, label, text }: { lang: string | null; label: string; text: string }) {
  const [copied, setCopied] = useState(false);
  const copy = () => {
    void navigator.clipboard?.writeText(text).then(() => {
      setCopied(true);
      setTimeout(() => setCopied(false), 1500);
    });
  };
  return (
    <div className={styles.code}>
      <div className={styles.codeHead}>
        <span className={styles.codeLang}>{label || "text"}</span>
        <button type="button" className={styles.copy} onClick={copy}>
          {copied ? "Copied" : "Copy"}
        </button>
      </div>
      <pre className={`${styles.pre} ${hl.hl}`}>
        <code dangerouslySetInnerHTML={{ __html: highlight(text, lang) }} />
      </pre>
    </div>
  );
}

/** A paragraph's text, keeping the reply's own line breaks. */
function withBreaks(text: string, key: string, plainLinks: boolean): ReactNode[] {
  return text.split("\n").flatMap((l, i) => (i ? [<br key={`${key}br${i}`} />, ...inline(l, `${key}l${i}`, plainLinks)] : inline(l, `${key}l${i}`, plainLinks)));
}

function render(bs: Block[], key: string, plainLinks: boolean, tight = false): ReactNode[] {
  return bs.map((b, i) => {
    const k = `${key}.${i}`;
    if (b.kind === "h") return <h4 key={k}>{inline(b.text, k, plainLinks)}</h4>;
    if (b.kind === "p")
      // A list item's lone line needs no paragraph margins.
      return tight && bs.length === 1 ? <span key={k}>{withBreaks(b.text, k, plainLinks)}</span> : <p key={k}>{withBreaks(b.text, k, plainLinks)}</p>;
    if (b.kind === "pre") return <CodeBlock key={k} lang={b.lang} label={b.label} text={b.text} />;
    if (b.kind === "quote") return <blockquote key={k}>{render(b.blocks, k, plainLinks)}</blockquote>;
    if (b.kind === "table")
      return (
        <div key={k} className={styles.tableWrap}>
          <table className={styles.table}>
            <thead>
              <tr>
                {b.head.map((c, j) => (
                  <th key={j} style={{ textAlign: b.align[j] }}>
                    {inline(c, `${k}-h${j}`, plainLinks)}
                  </th>
                ))}
              </tr>
            </thead>
            <tbody>
              {b.rows.map((r, j) => (
                <tr key={j}>
                  {b.head.map((_, c) => (
                    <td key={c} style={{ textAlign: b.align[c] }}>
                      {inline(r[c] ?? "", `${k}-${j}-${c}`, plainLinks)}
                    </td>
                  ))}
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      );
    const items = b.items.map((it, j) => <li key={j}>{render(it.blocks, `${k}-${j}`, plainLinks, true)}</li>);
    return b.ordered ? (
      <ol key={k} start={b.start !== 1 ? b.start : undefined}>
        {items}
      </ol>
    ) : (
      <ul key={k}>{items}</ul>
    );
  });
}

export function Markdown({ text, className, plainLinks = false }: { text: string; className?: string; plainLinks?: boolean }) {
  return <div className={`${styles.md} ${className ?? ""}`}>{render(blocks(text), "b", plainLinks)}</div>;
}
