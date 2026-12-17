/* prompt.md, in a light markdown editor: the text is edited as it is (line
 * breaks and all, so the diff only shows what changed), with headings,
 * bold, inline code and lists styled, and a small toolbar. CodeMirror. */

import { type ReactNode, useEffect, useRef } from "react";
import { defaultKeymap, history, historyKeymap, indentWithTab } from "@codemirror/commands";
import { markdown } from "@codemirror/lang-markdown";
import { HighlightStyle, syntaxHighlighting } from "@codemirror/language";
import { EditorSelection, EditorState } from "@codemirror/state";
import { Decoration, type DecorationSet, EditorView, ViewPlugin, type ViewUpdate, keymap, lineNumbers, placeholder } from "@codemirror/view";
import { RangeSetBuilder } from "@codemirror/state";
import { tags } from "@lezer/highlight";
import styles from "./edit.module.css";

const look = HighlightStyle.define([
  { tag: tags.heading1, fontSize: "1.25em", fontWeight: "600", color: "var(--color-text)" },
  { tag: tags.heading2, fontSize: "1.12em", fontWeight: "600", color: "var(--color-text)" },
  { tag: [tags.heading3, tags.heading4, tags.heading5, tags.heading6], fontWeight: "600" },
  { tag: tags.strong, fontWeight: "650", color: "var(--color-text)" },
  { tag: tags.emphasis, fontStyle: "italic" },
  { tag: tags.monospace, fontFamily: "var(--font-mono)", fontSize: "0.9em", color: "var(--color-accent-300)" },
  { tag: tags.link, color: "var(--color-accent-400)", textDecoration: "underline" },
  { tag: tags.url, color: "var(--color-neutral-500)" },
  { tag: [tags.processingInstruction, tags.meta, tags.list, tags.quote], color: "var(--color-neutral-500)" },
]);

const theme = EditorView.theme(
  {
    "&": { color: "var(--color-neutral-200)", backgroundColor: "transparent", fontSize: "15px" },
    ".cm-content": { fontFamily: "var(--font-body)", lineHeight: "1.65", padding: "14px 0", caretColor: "var(--color-text)" },
    ".cm-gutters": { backgroundColor: "transparent", border: "none", color: "var(--color-neutral-700)" },
    ".cm-lineNumbers .cm-gutterElement": { fontFamily: "var(--font-mono)", fontSize: "12px", padding: "0 12px 0 10px" },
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
    <button type="button" className={styles.toolBtn} title={title} onMouseDown={(e) => e.preventDefault()}
      onClick={() => view.current && run(view.current)}>
      {label}
    </button>
  );

  return (
    <div className={styles.promptWrap}>
      <div className={styles.toolbar}>
        {tool(<b>B</b>, "Bold", (v) => wrap(v, "**"))}
        {tool(<i>I</i>, "Italic", (v) => wrap(v, "_"))}
        {tool(<span className={styles.mono}>`code`</span>, "Inline code", (v) => wrap(v, "`"))}
        {tool("List", "Bulleted list", (v) => prefixLines(v, "- "))}
        {tool("Heading", "Heading", (v) => prefixLines(v, "## "))}
      </div>
      <div ref={host} className={styles.prompt} />
    </div>
  );
}
