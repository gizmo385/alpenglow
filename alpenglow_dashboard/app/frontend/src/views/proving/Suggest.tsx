/* A text box that suggests as you type: names that start with what's typed
 * first, then ones that contain it, with the match marked. Arrow keys move,
 * Enter picks, Escape closes. Used for the never-link list and the link
 * picker. */

import { type ReactNode, useMemo, useState } from "react";
import css from "./suggest.module.css";

export interface SuggestItem {
  key: string;
  label: string;
  sub?: ReactNode;
  right?: ReactNode;
}

function rank(items: SuggestItem[], q: string, limit: number): SuggestItem[] {
  if (!q) return items.slice(0, limit);
  const lower = q.toLowerCase();
  const starts = items.filter((i) => i.label.toLowerCase().startsWith(lower));
  const has = items.filter((i) => !i.label.toLowerCase().startsWith(lower) && i.label.toLowerCase().includes(lower));
  return [...starts, ...has].slice(0, limit);
}

function Marked({ text, q }: { text: string; q: string }) {
  const at = q ? text.toLowerCase().indexOf(q.toLowerCase()) : -1;
  if (at < 0) return <>{text}</>;
  return (
    <>
      {text.slice(0, at)}
      <b className={css.hit}>{text.slice(at, at + q.length)}</b>
      {text.slice(at + q.length)}
    </>
  );
}

export function Suggest({
  items,
  onPick,
  placeholder,
  showAllOnFocus = false,
  allowFree = false,
  limit = 8,
  ariaLabel,
}: {
  items: SuggestItem[];
  onPick: (key: string) => void;
  placeholder: string;
  /** Open the list on focus, before anything is typed. */
  showAllOnFocus?: boolean;
  /** Enter with no match picks what was typed. */
  allowFree?: boolean;
  limit?: number;
  ariaLabel?: string;
}) {
  const [q, setQ] = useState("");
  const [open, setOpen] = useState(false);
  const [at, setAt] = useState(0);
  const shown = useMemo(() => rank(items, q.trim(), limit), [items, q, limit]);
  const visible = open && (q.trim() !== "" || showAllOnFocus);

  function pick(key: string) {
    onPick(key);
    setQ("");
    setAt(0);
  }

  return (
    <div className={css.wrap}>
      <input
        className={`input ${css.input}`}
        placeholder={placeholder}
        aria-label={ariaLabel ?? placeholder}
        autoComplete="off"
        value={q}
        onFocus={() => setOpen(true)}
        onBlur={() => setTimeout(() => setOpen(false), 120)}
        onChange={(e) => {
          setQ(e.target.value);
          setAt(0);
          setOpen(true);
        }}
        onKeyDown={(e) => {
          if (e.key === "ArrowDown" || e.key === "ArrowUp") {
            e.preventDefault();
            if (!shown.length) return;
            setAt((i) => (i + (e.key === "ArrowDown" ? 1 : shown.length - 1)) % shown.length);
          } else if (e.key === "Enter") {
            e.preventDefault();
            const hit = shown[at];
            if (hit && visible) pick(hit.key);
            else if (allowFree && q.trim()) pick(q.trim());
          } else if (e.key === "Escape") {
            setOpen(false);
          }
        }}
      />
      {visible && (
        <div className={css.menu} role="listbox">
          {shown.length === 0 ? (
            <div className={css.none}>{allowFree && q.trim() ? `Enter adds “${q.trim()}”` : "No matching service"}</div>
          ) : (
            shown.map((item, i) => (
              <button
                key={item.key}
                type="button"
                role="option"
                aria-selected={i === at}
                className={`${css.item} ${i === at ? css.itemOn : ""}`}
                onMouseEnter={() => setAt(i)}
                onMouseDown={(e) => {
                  e.preventDefault();
                  pick(item.key);
                }}
              >
                <span className={css.label}>
                  <span className={css.mono}>
                    <Marked text={item.label} q={q.trim()} />
                  </span>
                  {item.sub && <span className={css.sub}>{item.sub}</span>}
                </span>
                {item.right && <span className={css.right}>{item.right}</span>}
              </button>
            ))
          )}
        </div>
      )}
    </div>
  );
}
