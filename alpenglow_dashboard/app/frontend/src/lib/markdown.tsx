/* A small, safe Markdown renderer for Claude's replies on Vikunja cards.
 *
 * Covers what the dispatcher's replies use: paragraphs, "- " bullets
 * (one level of nesting by indent), a line that is all **bold** as a
 * subheading, pipe tables, ``` fenced code blocks (highlighted when the fence names a
 * language), and inline **bold**, `code` and [links](https://…). It builds
 * React elements, never HTML strings, so nothing in a reply can inject
 * markup; the one exception is highlight.js's output for code blocks, which
 * escapes the code and adds only its own <span>s. Links are kept only for
 * http(s) URLs. With `plainLinks`, a link
 * is shown as its text and full address, not clickable: for agents that read
 * private logs, where a link could carry data out in its query string. */

import type { ReactNode } from "react";

import { highlight, languageNamed } from "./highlight";
import hl from "./highlight.module.css";
import styles from "./markdown.module.css";

const INLINE = /(\*\*([^*]+)\*\*|`([^`]+)`|\[([^\]]+)\]\((https?:\/\/[^)\s]+)\))/g;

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

type Block =
  | { kind: "p"; text: string }
  | { kind: "h"; text: string }
  | { kind: "ul"; items: { text: string; sub: string[] }[] }
  | { kind: "pre"; lang: string | null; text: string }
  | { kind: "table"; head: string[]; align: ("left" | "center" | "right" | undefined)[]; rows: string[][] };

const BULLET = /^(\s*)[-*•]\s+(.*)$/;
const HEADING = /^(?:#{1,6}\s+(.+)|\*\*([^*]+)\*\*:?)$/;
const TABLE_SEP = /^\s*\|?\s*:?-+:?\s*(\|\s*:?-+:?\s*)+\|?\s*$|^\s*\|\s*:?-+:?\s*\|?\s*$/;

function cells(line: string): string[] {
  let t = line.trim();
  if (t.startsWith("|")) t = t.slice(1);
  if (t.endsWith("|") && !t.endsWith("\\|")) t = t.slice(0, -1);
  return t.split(/(?<!\\)\|/).map((c) => c.replace(/\\\|/g, "|").trim());
}

const FENCE =/^(\s*)(`{3,}|~{3,})(.*)$/;

export function blocks(md: string): Block[] {
  const out: Block[] = [];
  let fence: { marker: string; indent: number; lang: string | null; lines: string[] } | null = null;
  const lines = md.replace(/\r/g, "").split("\n");
  for (let n = 0; n < lines.length; n++) {
    const raw = lines[n];
    if (fence) {
      const close = FENCE.exec(raw);
      if (close && close[2][0] === fence.marker[0] && close[2].length >= fence.marker.length && !close[3].trim()) {
        out.push({ kind: "pre", lang: fence.lang, text: fence.lines.join("\n") });
        fence = null;
      } else {
        // Drop the fence's own indent, as when it sits under a bullet.
        const lead = raw.length - raw.trimStart().length;
        fence.lines.push(raw.slice(Math.min(lead, fence.indent)));
      }
      continue;
    }
    const open = FENCE.exec(raw);
    if (open && !(open[2][0] === "`" && open[3].includes("`"))) {
      fence = { marker: open[2], indent: open[1].length, lang: languageNamed(open[3]), lines: [] };
      continue;
    }
    const line = raw.trimEnd();
    if (!line.trim()) continue;
    // A table is a header row with pipes, then a |---|---| separator row.
    if (line.includes("|") && n + 1 < lines.length && TABLE_SEP.test(lines[n + 1])) {
      const head = cells(line);
      const align = cells(lines[n + 1]).map((c) =>
        c.startsWith(":") ? (c.endsWith(":") ? "center" : "left") : c.endsWith(":") ? "right" : undefined,
      );
      const rows: string[][] = [];
      for (n += 2; n < lines.length && lines[n].trim() && lines[n].includes("|"); n++) rows.push(cells(lines[n]));
      n--;
      out.push({ kind: "table", head, align, rows });
      continue;
    }
    const b = BULLET.exec(line);
    if (b) {
      const prev = out[out.length - 1];
      const list = prev?.kind === "ul" ? prev : null;
      if (b[1].length >= 2 && list && list.items.length) {
        list.items[list.items.length - 1].sub.push(b[2]);
      } else if (list) {
        list.items.push({ text: b[2], sub: [] });
      } else {
        out.push({ kind: "ul", items: [{ text: b[2], sub: [] }] });
      }
      continue;
    }
    const h = HEADING.exec(line.trim());
    if (h) {
      out.push({ kind: "h", text: (h[1] ?? h[2]).trim() });
      continue;
    }
    out.push({ kind: "p", text: line.trim() });
  }
  // An unclosed fence runs to the end, as in GitHub's Markdown.
  if (fence) out.push({ kind: "pre", lang: fence.lang, text: fence.lines.join("\n") });
  return out;
}

export function Markdown({ text, className, plainLinks = false }: { text: string; className?: string; plainLinks?: boolean }) {
  return (
    <div className={className}>
      {blocks(text).map((b, i) => {
        if (b.kind === "h") return <h4 key={i}>{inline(b.text, `h${i}`, plainLinks)}</h4>;
        if (b.kind === "p") return <p key={i}>{inline(b.text, `p${i}`, plainLinks)}</p>;
        if (b.kind === "pre")
          return (
            <pre key={i} className={`${styles.pre} ${hl.hl}`}>
              <code dangerouslySetInnerHTML={{ __html: highlight(b.text, b.lang) }} />
            </pre>
          );
        if (b.kind === "table")
          return (
            <div key={i} className={styles.tableWrap}>
              <table className={styles.table}>
                <thead>
                  <tr>
                    {b.head.map((c, j) => (
                      <th key={j} style={{ textAlign: b.align[j] }}>
                        {inline(c, `t${i}-h${j}`, plainLinks)}
                      </th>
                    ))}
                  </tr>
                </thead>
                <tbody>
                  {b.rows.map((r, j) => (
                    <tr key={j}>
                      {b.head.map((_, k) => (
                        <td key={k} style={{ textAlign: b.align[k] }}>
                          {inline(r[k] ?? "", `t${i}-${j}-${k}`, plainLinks)}
                        </td>
                      ))}
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          );
        return (
          <ul key={i}>
            {b.items.map((it, j) => (
              <li key={j}>
                {inline(it.text, `l${i}-${j}`, plainLinks)}
                {it.sub.length > 0 && (
                  <ul>
                    {it.sub.map((s, k) => (
                      <li key={k}>{inline(s, `l${i}-${j}-${k}`, plainLinks)}</li>
                    ))}
                  </ul>
                )}
              </li>
            ))}
          </ul>
        );
      })}
    </div>
  );
}
