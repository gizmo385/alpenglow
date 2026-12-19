/* Side status column (iPhone Duo and similar).
 *
 * On the iPhone Duo, iOS moves the clock, signal and battery out of the top
 * bar and into a narrow column down one side of the screen (about 84pt, on the
 * right when held normally), folded and unfolded alike. An installed web app
 * that opts in with `viewport-fit=cover` is laid out under that column and
 * told its width through env(safe-area-inset-right); without the opt-in iOS
 * just leaves the column empty beside the page.
 *
 * This hook measures the side insets with a probe element and reports a rail
 * when one side is clearly deeper than the other: at least MIN_DEPTH, and
 * MIN_SKEW more than the opposite side. That leaves out a notched iPhone held
 * sideways, whose two side insets are about the same, and Safari, where the
 * column holds Safari's own buttons and env() stays at 0.
 *
 * While a rail is reported, <html> carries the `side-rail` class and the
 * `--rail-w` property, which the shell uses to put its navigation there.
 *
 * For testing in a desktop browser, `?rail=84` (or `?rail=84-left`) fakes a
 * column of that width; it is kept in sessionStorage until `?rail=0`. */

import { useEffect, useLayoutEffect, useState } from "react";

const MIN_DEPTH = 56;
const MIN_SKEW = 32;
const FAKE_KEY = "alpenglow.fakeRail";

export type SideRail = { side: "left" | "right"; width: number } | null;

function readFake(): SideRail {
  const param = new URLSearchParams(window.location.search).get("rail");
  if (param !== null) {
    if (param === "0" || param === "") sessionStorage.removeItem(FAKE_KEY);
    else sessionStorage.setItem(FAKE_KEY, param);
  }
  const raw = sessionStorage.getItem(FAKE_KEY);
  if (!raw) return null;
  const m = /^(\d+)(?:-(left|right))?$/.exec(raw);
  if (!m) return null;
  return { width: Number(m[1]), side: (m[2] as "left" | "right") ?? "right" };
}

function measure(probe: HTMLElement): SideRail {
  const fake = readFake();
  if (fake) return fake;
  const cs = getComputedStyle(probe);
  const left = parseFloat(cs.paddingLeft) || 0;
  const right = parseFloat(cs.paddingRight) || 0;
  if (right >= MIN_DEPTH && right - left >= MIN_SKEW) return { side: "right", width: right };
  if (left >= MIN_DEPTH && left - right >= MIN_SKEW) return { side: "left", width: left };
  return null;
}

function applyToRoot(rail: SideRail) {
  const root = document.documentElement;
  root.classList.toggle("side-rail", rail !== null);
  root.classList.toggle("side-rail-left", rail?.side === "left");
  if (rail) root.style.setProperty("--rail-w", `${rail.width}px`);
  else root.style.removeProperty("--rail-w");
}

export function useSideRail(): SideRail {
  const [rail, setRail] = useState<SideRail>(null);

  // Layout effect + a synchronous first read, so a wide screen with a rail
  // never paints the fixed sidebar first and then slides it away.
  useLayoutEffect(() => {
    const probe = document.createElement("div");
    probe.setAttribute("aria-hidden", "true");
    probe.dataset.sideRailProbe = "";
    probe.style.cssText =
      "position:fixed;top:0;left:0;width:0;height:0;visibility:hidden;pointer-events:none;" +
      "padding-left:env(safe-area-inset-left,0px);padding-right:env(safe-area-inset-right,0px);";
    document.body.appendChild(probe);
    const first = measure(probe);
    applyToRoot(first);
    setRail(first);

    // iOS doesn't always say when the column changes: a cold launch can lay
    // out once with the insets still 0, and coming back from the background
    // or turning the phone can move the column without a resize event in
    // the end state. So watch the probe itself: its padding *is* the insets,
    // and a ResizeObserver on its border box fires whenever they change.
    // The window events and the late re-reads are a backstop.
    let frame = 0;
    const timers = new Set<number>();
    const read = () => {
      const next = measure(probe);
      setRail((prev) =>
        prev?.side === next?.side && prev?.width === next?.width ? prev : next,
      );
    };
    const update = () => {
      cancelAnimationFrame(frame);
      frame = requestAnimationFrame(read);
      for (const ms of [150, 500, 1200]) {
        const t = window.setTimeout(() => {
          timers.delete(t);
          read();
        }, ms);
        timers.add(t);
      }
    };
    const onVisible = () => {
      if (document.visibilityState === "visible") update();
    };

    const ro = new ResizeObserver(() => {
      cancelAnimationFrame(frame);
      frame = requestAnimationFrame(read);
    });
    ro.observe(probe, { box: "border-box" });
    const orient = window.screen?.orientation;
    window.addEventListener("resize", update);
    window.addEventListener("orientationchange", update);
    window.addEventListener("pageshow", update);
    document.addEventListener("visibilitychange", onVisible);
    window.visualViewport?.addEventListener("resize", update);
    orient?.addEventListener("change", update);
    update();
    return () => {
      ro.disconnect();
      cancelAnimationFrame(frame);
      timers.forEach((t) => window.clearTimeout(t));
      window.removeEventListener("resize", update);
      window.removeEventListener("orientationchange", update);
      window.removeEventListener("pageshow", update);
      document.removeEventListener("visibilitychange", onVisible);
      window.visualViewport?.removeEventListener("resize", update);
      orient?.removeEventListener("change", update);
      probe.remove();
    };
  }, []);

  useEffect(() => applyToRoot(rail), [rail]);

  return rail;
}
