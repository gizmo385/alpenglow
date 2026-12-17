/* prompt.md, in a light markdown editor: the text is edited as it is (line
 * breaks and all, so the diff only shows what changed), with headings,
 * bold, inline code and lists styled, and a small toolbar. CodeMirror. */

import { type ReactNode, useEffect, useRef, useState } from "react";
import { defaultKeymap, history, historyKeymap, indentWithTab } from "@codemirror/commands";
import { markdown } from "@codemirror/lang-markdown";
import { HighlightStyle, syntaxHighlighting } from "@codemirror/language";
import { EditorSelection, EditorState } from "@codemirror/state";
import {
  Decoration,
  type DecorationSet,
  EditorView,
  GutterMarker,
  ViewPlugin,
  type ViewUpdate,
  gutterLineClass,
  keymap,
  lineNumbers,
  placeholder,
} from "@codemirror/view";
import { RangeSetBuilder } from "@codemirror/state";
import { tags } from "@lezer/highlight";
import { Markdown } from "../../lib/markdown";
import styles from "./edit.module.css";

const look = HighlightStyle.define([
  { tag: tags.heading1, fontSize: "1.25em", fontWeight: "600", color: "var(--color-text)" },
  { tag: tags.heading2, fontSize: "1.12em", fontWeight: "600", color: "var(--color-text)" },
  { tag: [tags.heading3, tags.heading4, tags.heading5, tags.heading6], fontWeight: "600" },
  { tag: tags.strong, fontWeight: "650", color: "var(--color-text)" },
  { tag: tags.emphasis, fontStyle: "italic" },
  // Inline code as a quiet chip; its backticks are dimmed with the other marks.
  {
    tag: tags.monospace,
    fontFamily: "var(--font-mono)",
    fontSize: "0.86em",
    color: "var(--color-neutral-100)",
    backgroundColor: "color-mix(in srgb, var(--color-neutral-700) 45%, transparent)",
    borderRadius: "4px",
    padding: "1px 3px",
  },
  { tag: tags.link, color: "var(--color-accent-400)", textDecoration: "underline" },
  { tag: tags.url, color: "var(--color-neutral-500)" },
  // Marks (backticks, list dashes, **) recede behind the text.
  { tag: [tags.processingInstruction, tags.meta, tags.quote], color: "var(--color-neutral-600)" },
]);

const theme = EditorView.theme(
  {
    "&": { color: "var(--color-neutral-200)", backgroundColor: "transparent", fontSize: "15px" },
    ".cm-content": { fontFamily: "var(--font-body)", lineHeight: "26px", padding: "16px 0", caretColor: "var(--color-text)" },
    ".cm-line": { padding: "0 24px 0 8px" },
    // A gap above each list item and heading, so the items read apart.
    ".cm-line.item": { paddingTop: "8px" },
    ".cm-gutters": { backgroundColor: "transparent", border: "none", color: "var(--color-neutral-700)" },
    // Same line height as the text, so each number sits on its line.
    ".cm-lineNumbers .cm-gutterElement": {
      fontFamily: "var(--font-mono)", fontSize: "12px", lineHeight: "26px", padding: "0 6px 0 12px",
    },
    ".cm-lineNumbers .cm-gutterElement.item": { paddingTop: "8px" },
    ".cm-activeLine": { backgroundColor: "color-mix(in srgb, var(--color-accent) 6%, transparent)" },
    ".cm-selectionBackground, &.cm-focused .cm-selectionBackground, ::selection": {
      backgroundColor: "color-mix(in srgb, var(--color-accent) 30%, transparent) !important",
    },
    "&.cm-focused": { outline: "none" },
    ".cm-line.changed": { backgroundColor: "color-mix(in srgb, var(--color-accent) 12%, transparent)", boxShadow: "inset 3px 0 0 var(--color-accent)" },
  },
  { dark: true },
);

/** Lines not in the saved prompt get the changed highlight. */
function changedLines(original: { current: Set<string> }) {
  const mark = Decoration.line({ class: "changed" });
  const build = (view: EditorView): DecorationSet => {
    const b = new RangeSetBuilder<Decoration>();
    for (const { from, to } of view.visibleRanges) {
      for (let pos = from; pos <= to; ) {
        const line = view.state.doc.lineAt(pos);
        if (!original.current.has(line.text)) b.add(line.from, line.from, mark);
        pos = line.to + 1;
      }
    }
    return b.finish();
  };
  return ViewPlugin.fromClass(
    class {
      decorations: DecorationSet;
      constructor(view: EditorView) {
        this.decorations = build(view);
      }
      update(u: ViewUpdate) {
        if (u.docChanged || u.viewportChanged) this.decorations = build(u.view);
      }
    },
    { decorations: (v) => v.decorations },
  );
}

const ITEM = /^(\s*[-*+] |\s*\d+\. |#{1,6} )/;

/** A gap above each list item and heading that follows other text, in the
 * text and its line number alike. Only looks: the file keeps its lines. */
const itemSpacing = ViewPlugin.fromClass(
  class {
    decorations: DecorationSet;
    constructor(view: EditorView) {
      this.decorations = this.build(view);
    }
    update(u: ViewUpdate) {
      if (u.docChanged || u.viewportChanged) this.decorations = this.build(u.view);
    }
    build(view: EditorView): DecorationSet {
      const mark = Decoration.line({ class: "item" });
      const b = new RangeSetBuilder<Decoration>();
      const doc = view.state.doc;
      for (const { from, to } of view.visibleRanges) {
        for (let pos = from; pos <= to; ) {
          const line = doc.lineAt(pos);
          if (line.number > 1 && ITEM.test(line.text) && doc.line(line.number - 1).text.trim() !== "") {
            b.add(line.from, line.from, mark);
          }
          pos = line.to + 1;
        }
      }
      return b.finish();
    }
  },
  { decorations: (v) => v.decorations },
);

const itemGutter = gutterLineClass.compute(["doc"], (state) => {
  const b = new RangeSetBuilder<GutterMarker>();
  const marker = new (class extends GutterMarker {
    elementClass = "item";
  })();
  for (let n = 2; n <= state.doc.lines; n++) {
    const line = state.doc.line(n);
    if (ITEM.test(line.text) && state.doc.line(n - 1).text.trim() !== "") b.add(line.from, line.from, marker);
  }
  return b.finish();
});

/** prompt.md wraps its lines by hand. For the preview, join a line onto the
 * one before when it continues the same paragraph or list item, as Markdown
 * does, so it reads as running text. Code fences are left as they are. */
export function unwrap(text: string): string {
  const out: string[] = [];
  let fenced = false;
  for (const line of text.split("\n")) {
    if (line.trimStart().startsWith("```")) {
      fenced = !fenced;
      out.push(line);
      continue;
    }
    const prev = out.length ? out[out.length - 1] : "";
    const continues =
      !fenced && line.trim() !== "" && prev.trim() !== "" && !prev.trimStart().startsWith("```") &&
      !ITEM.test(line) && !line.trimStart().startsWith("|") && !/^\s*\*\*[^*]+\*\*\s*$/.test(prev);
    if (continues) out[out.length - 1] = `${prev.trimEnd()} ${line.trim()}`;
    else out.push(line);
  }
  return out.join("\n");
}

/** Wrap the selection in ``mark`` (or unwrap it), or prefix the lines. */
function wrap(view: EditorView, before: string, after = before) {
  view.dispatch(
    view.state.changeByRange((range) => {
      const text = view.state.sliceDoc(range.from, range.to);
      const outer = view.state.sliceDoc(range.from - before.length, range.to + after.length);
      if (outer.startsWith(before) && outer.endsWith(after) && outer.length >= before.length + after.length) {
        return {
          changes: [
            { from: range.from - before.length, to: range.from, insert: "" },
            { from: range.to, to: range.to + after.length, insert: "" },
          ],
          range: EditorSelection.range(range.from - before.length, range.to - before.length),
        };
      }
      return {
        changes: { from: range.from, to: range.to, insert: before + text + after },
        range: EditorSelection.range(range.from + before.length, range.to + before.length),
      };
    }),
  );
  view.focus();
}

function prefixLines(view: EditorView, prefix: string) {
  const { state } = view;
  const changes = [];
  const seen = new Set<number>();
  for (const r of state.selection.ranges) {
    for (let pos = r.from; pos <= r.to; ) {
      const line = state.doc.lineAt(pos);
      if (!seen.has(line.number)) {
        seen.add(line.number);
        changes.push(line.text.startsWith(prefix) ? { from: line.from, to: line.from + prefix.length, insert: "" } : { from: line.from, insert: prefix });
      }
      pos = line.to + 1;
    }
  }
  view.dispatch({ changes });
  view.focus();
}

export function PromptEditor({ value, original, onChange }: { value: string; original: string; onChange: (v: string) => void }) {
  const host = useRef<HTMLDivElement>(null);
  const view = useRef<EditorView | null>(null);
  const [preview, setPreview] = useState(false);
  const onChangeRef = useRef(onChange);
  onChangeRef.current = onChange;
  const originalLines = useRef(new Set(original.split("\n")));
  originalLines.current = new Set(original.split("\n"));

  useEffect(() => {
    if (!host.current) return;
    const v = new EditorView({
      parent: host.current,
      state: EditorState.create({
        doc: value,
        extensions: [
          lineNumbers(),
          history(),
          keymap.of([...defaultKeymap, ...historyKeymap, indentWithTab]),
          markdown(),
          syntaxHighlighting(look),
          theme,
          EditorView.lineWrapping,
          changedLines(originalLines),
          itemSpacing,
          itemGutter,
          placeholder("Instructions for the agent, added to Claude Code's system prompt."),
          EditorView.updateListener.of((u) => {
            if (u.docChanged) onChangeRef.current(u.state.doc.toString());
          }),
        ],
      }),
    });
    view.current = v;
    return () => v.destroy();
    // The editor owns the text once made; outside changes come through the effect below.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  useEffect(() => {
    const v = view.current;
    if (v && v.state.doc.toString() !== value) {
      v.dispatch({ changes: { from: 0, to: v.state.doc.length, insert: value } });
    }
  }, [value]);

  const tool = (label: ReactNode, title: string, run: (v: EditorView) => void) => (
    <button type="button" className={styles.toolBtn} title={title} disabled={preview} onMouseDown={(e) => e.preventDefault()}
      onClick={() => view.current && run(view.current)}>
      {label}
    </button>
  );

  return (
    <div className={styles.promptWrap}>
      <div className={styles.toolbar}>
        <div className={styles.modeSwitch} role="tablist">
          <button type="button" role="tab" aria-selected={!preview} className={!preview ? styles.modeOn : ""}
            onClick={() => setPreview(false)}>Edit</button>
          <button type="button" role="tab" aria-selected={preview} className={preview ? styles.modeOn : ""}
            onClick={() => setPreview(true)}>Preview</button>
        </div>
        <span className={styles.toolSep} />
        {tool(<b>B</b>, "Bold", (v) => wrap(v, "**"))}
        {tool(<i>I</i>, "Italic", (v) => wrap(v, "_"))}
        {tool(<span className={styles.mono}>`code`</span>, "Inline code", (v) => wrap(v, "`"))}
        {tool("List", "Bulleted list", (v) => prefixLines(v, "- "))}
        {tool("Heading", "Heading", (v) => prefixLines(v, "## "))}
      </div>
      <div ref={host} className={styles.prompt} hidden={preview} />
      {preview && <Markdown text={unwrap(value)} className={styles.promptPreview} />}
    </div>
  );
}
