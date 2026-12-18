/* Touch gestures for the mobile nav drawer.
 *
 *  • Closed: a swipe that starts within EDGE px of the left edge pulls the
 *    drawer out under the finger. Let go past halfway (or flick) to open it.
 *  • Open: a leftward swipe anywhere on the drawer or backdrop pushes it back.
 *
 * The opening swipe is only offered where `edgeSwipe` is true (the shell passes
 * the home page). Elsewhere a swipe from the left edge belongs to the browser:
 * once there is history, iOS (also in an installed web app) runs its own
 * back-swipe from that edge, and the two would fire together.
 *
 * Only active at the drawer breakpoint, or while the side rail (useSideRail)
 * has turned the sidebar into a drawer at any width. A gesture is only claimed once it is
 * clearly horizontal, so vertical scrolling is untouched, and a touch that
 * starts inside sideways-scrolling content (tables, code, diffs) is left to
 * that content. While dragging, the drawer and backdrop are moved with inline
 * styles so React does not re-render on every touchmove. */

import { useEffect, useRef } from "react";
import type { RefObject } from "react";

const EDGE = 32; // px from the left edge where an opening swipe may start
const LOCK = 10; // px of travel before we decide horizontal vs vertical
const FLICK = 0.35; // px/ms: a quick flick settles in its direction
const SETTLE_MS = 240; // a touch longer than the 0.22s CSS transition
const MQ = "(max-width: 820px)";

type Options = {
  open: boolean;
  setOpen: (open: boolean) => void;
  /** Whether a swipe from the left edge may open the drawer here. */
  edgeSwipe: boolean;
  drawerRef: RefObject<HTMLElement | null>;
  backdropRef: RefObject<HTMLElement | null>;
};

type Gesture = {
  startX: number;
  startY: number;
  fromOpen: boolean;
  dragging: boolean;
  width: number;
  lastX: number;
  lastT: number;
  velocity: number;
};

/** True when `el` or an ancestor scrolls sideways and has room to do so. */
function inHorizontalScroller(el: Element | null): boolean {
  for (let n = el; n && n !== document.body; n = n.parentElement) {
    if (n.scrollWidth > n.clientWidth + 1) {
      const ox = getComputedStyle(n).overflowX;
      if (ox === "auto" || ox === "scroll") return true;
    }
  }
  return false;
}

export function useDrawerSwipe({ open, setOpen, edgeSwipe, drawerRef, backdropRef }: Options) {
  const openRef = useRef(open);
  openRef.current = open;
  const setOpenRef = useRef(setOpen);
  setOpenRef.current = setOpen;
  const edgeRef = useRef(edgeSwipe);
  edgeRef.current = edgeSwipe;

  useEffect(() => {
    const mq = window.matchMedia(MQ);
    let g: Gesture | null = null;
    let settleTimer: number | undefined;

    const clearInline = () => {
      const d = drawerRef.current;
      const b = backdropRef.current;
      if (d) {
        d.style.transition = "";
        d.style.transform = "";
        d.style.boxShadow = "";
      }
      if (b) {
        b.style.transition = "";
        b.style.opacity = "";
        b.style.pointerEvents = "";
      }
    };

    const paint = (offset: number, width: number) => {
      const d = drawerRef.current;
      const b = backdropRef.current;
      if (d) d.style.transform = `translateX(${offset}px)`;
      if (b) {
        b.style.opacity = String(1 + offset / width);
        b.style.pointerEvents = "auto";
      }
    };

    const onStart = (e: TouchEvent) => {
      g = null;
      const drawerMode =
        mq.matches || document.documentElement.classList.contains("side-rail");
      if (!drawerMode || e.touches.length !== 1) return;
      const t = e.touches[0];
      const fromOpen = openRef.current;
      if (!fromOpen && (!edgeRef.current || t.clientX > EDGE)) return;
      if (!fromOpen && inHorizontalScroller(e.target as Element)) return;
      const width = drawerRef.current?.offsetWidth ?? 0;
      if (!width) return;
      g = {
        startX: t.clientX,
        startY: t.clientY,
        fromOpen,
        dragging: false,
        width,
        lastX: t.clientX,
        lastT: e.timeStamp,
        velocity: 0,
      };
    };

    const onMove = (e: TouchEvent) => {
      if (!g) return;
      const t = e.touches[0];
      const dx = t.clientX - g.startX;
      const dy = t.clientY - g.startY;

      if (!g.dragging) {
        if (Math.abs(dx) < LOCK && Math.abs(dy) < LOCK) return;
        const horizontal = Math.abs(dx) > Math.abs(dy) * 1.2;
        const rightWay = g.fromOpen ? dx < 0 : dx > 0;
        if (!horizontal || !rightWay) {
          g = null; // a scroll or the wrong direction: not ours
          return;
        }
        g.dragging = true;
        window.clearTimeout(settleTimer);
        const d = drawerRef.current;
        const b = backdropRef.current;
        if (d) {
          d.style.transition = "none";
          d.style.boxShadow = "var(--shadow-lg)";
        }
        if (b) b.style.transition = "none";
      }

      e.preventDefault(); // keep the page from scrolling under the drag
      const dt = e.timeStamp - g.lastT;
      if (dt > 0) g.velocity = (t.clientX - g.lastX) / dt;
      g.lastX = t.clientX;
      g.lastT = e.timeStamp;

      const raw = g.fromOpen ? dx : dx - g.width;
      paint(Math.max(-g.width, Math.min(0, raw)), g.width);
    };

    const onEnd = () => {
      if (!g || !g.dragging) {
        g = null;
        return;
      }
      const { fromOpen, width, lastX, startX, velocity } = g;
      g = null;
      const raw = fromOpen ? lastX - startX : lastX - startX - width;
      const progress = 1 + Math.max(-width, Math.min(0, raw)) / width;
      let willOpen = progress > 0.5;
      if (velocity > FLICK) willOpen = true;
      else if (velocity < -FLICK) willOpen = false;

      // Animate from where the finger left it to the resting spot, then hand
      // control back to the CSS classes.
      const d = drawerRef.current;
      const b = backdropRef.current;
      if (d) {
        d.style.transition = "";
        d.style.transform = willOpen ? "translateX(0)" : "translateX(-100%)";
        d.style.boxShadow = willOpen ? "var(--shadow-lg)" : "none";
      }
      if (b) {
        b.style.transition = "";
        b.style.opacity = willOpen ? "1" : "0";
      }
      setOpenRef.current(willOpen);
      settleTimer = window.setTimeout(clearInline, SETTLE_MS);
    };

    window.addEventListener("touchstart", onStart, { passive: true });
    window.addEventListener("touchmove", onMove, { passive: false });
    window.addEventListener("touchend", onEnd);
    window.addEventListener("touchcancel", onEnd);
    return () => {
      window.removeEventListener("touchstart", onStart);
      window.removeEventListener("touchmove", onMove);
      window.removeEventListener("touchend", onEnd);
      window.removeEventListener("touchcancel", onEnd);
      window.clearTimeout(settleTimer);
      clearInline();
    };
  }, [drawerRef, backdropRef]);
}
