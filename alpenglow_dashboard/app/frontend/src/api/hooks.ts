/* Polling data hooks on top of the A1 typed client.
 *
 * - useServices()  polls /api/services every 10s
 * - useOverview()  polls /api/overview every 30s
 * - useUpdates()   polls /api/updates every 30s (Updates view; shared here so
 *                  C3 doesn't reinvent the polling loop)
 *
 * All pause while the tab is hidden (document.hidden) and resume — with an
 * immediate refresh — when it becomes visible again, so we never poll a
 * background tab. Each hook exposes { data, error, loading, refresh }.
 */

import { useCallback, useEffect, useRef, useState } from "react";

import { api } from "./client";
import type {
  ProvingOverview,
  ProvingStackDetail,
  AgentRunDetail,
  Agents,
  AutoUpdates,
  CustomBuilds,
  CategoryInfo,
  Overview,
  SecuritySummary,
  ServiceSecurity,
  ServiceSummary,
  Updates,
} from "./types";

type Poll<T> = {
  data: T | null;
  error: Error | null;
  loading: boolean;
  /** Force an immediate re-fetch. */
  refresh: () => void;
};

/* Last-known data for the shell-level polls, kept in localStorage so a fresh
 * page load paints the sidebar, tiles and service links straight away while
 * the first fetch is still in flight; that fetch then replaces it. Only data
 * stored by this same build is used, so a contract change can't trip a view. */
const STORE_PREFIX = "ag.poll.";

function readStored<T>(key: string | undefined): T | null {
  if (!key) return null;
  try {
    const raw = localStorage.getItem(STORE_PREFIX + key);
    if (!raw) return null;
    const stored = JSON.parse(raw) as { build?: string; data?: T };
    return stored.build === __BUILD_ID__ && stored.data !== undefined ? stored.data : null;
  } catch {
    return null;
  }
}

function writeStored(key: string | undefined, value: unknown): void {
  if (!key) return;
  try {
    localStorage.setItem(STORE_PREFIX + key, JSON.stringify({ build: __BUILD_ID__, data: value }));
  } catch {
    /* storage full or blocked: the poll still works, just without a head start */
  }
}

function usePolling<T>(fetcher: () => Promise<T>, intervalMs: number, storeKey?: string): Poll<T> {
  const [data, setData] = useState<T | null>(() => readStored<T>(storeKey));
  const [error, setError] = useState<Error | null>(null);
  const [loading, setLoading] = useState(true);

  // Keep the latest fetcher without retriggering the effect on every render.
  const fetcherRef = useRef(fetcher);
  fetcherRef.current = fetcher;
  const storeKeyRef = useRef(storeKey);
  storeKeyRef.current = storeKey;

  const load = useCallback(async () => {
    try {
      const next = await fetcherRef.current();
      setData(next);
      setError(null);
      writeStored(storeKeyRef.current, next);
    } catch (e) {
      setError(e instanceof Error ? e : new Error(String(e)));
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    let timer: ReturnType<typeof setInterval> | null = null;

    const start = () => {
      if (timer !== null) return;
      timer = setInterval(load, intervalMs);
    };
    const stop = () => {
      if (timer !== null) {
        clearInterval(timer);
        timer = null;
      }
    };

    const onVisibility = () => {
      if (document.hidden) {
        stop();
      } else {
        void load(); // catch up immediately on return
        start();
      }
    };

    void load(); // initial fetch
    if (!document.hidden) start();
    document.addEventListener("visibilitychange", onVisibility);

    return () => {
      stop();
      document.removeEventListener("visibilitychange", onVisibility);
    };
    // A new fetcher (say, another run's id) fetches straight away, keeping
    // the old data on screen until the new data arrives.
  }, [load, intervalMs, fetcher]);

  return { data, error, loading, refresh: load };
}

/** /api/services, polled every 10s (paused while the tab is hidden). */
export function useServices(): Poll<ServiceSummary[]> {
  return usePolling(api.services, 10_000, "services");
}

/** /api/overview, polled every 30s (paused while the tab is hidden). */
export function useOverview(): Poll<Overview> {
  return usePolling(api.overview, 30_000, "overview");
}

/** /api/updates, polled every 30s (paused while the tab is hidden). */
export function useUpdates(): Poll<Updates> {
  return usePolling(api.updates, 30_000);
}

/** /api/categories, polled every 30s. Carries stored order/icons + live counts. */
export function useCategories(): Poll<CategoryInfo[]> {
  return usePolling(api.categories, 30_000, "categories");
}

/** /api/autoupdate, polled every 30s. */
export function useAutoUpdates(): Poll<AutoUpdates> {
  return usePolling(api.autoUpdates, 30_000);
}

/** /api/builds, polled every 30s (faster from the view while one rebuilds). */
export function useBuilds(): Poll<CustomBuilds> {
  return usePolling(api.builds, 30_000);
}

/** /api/services/{id}/security, polled every 60s (the scan runs nightly;
 *  Claude's verdict and replies land within minutes). */
export function useServiceSecurity(id: string): Poll<ServiceSecurity> {
  const fetcher = useCallback(() => api.serviceSecurity(id), [id]);
  return usePolling(fetcher, 60_000);
}

/** /api/security, polled every 60s: services with open findings and verdicts. */
export function useSecurity(): Poll<SecuritySummary> {
  return usePolling(api.security, 60_000);
}

/** /api/agents, polled every 10s: agents, limits and recent runs. A new
 *  filter fetches straight away. */
export function useAgents(agent: string | null, status: string | null): Poll<Agents> {
  const fetcher = useCallback(() => api.agents({ agent, status }), [agent, status]);
  const poll = usePolling(fetcher, 10_000);
  const { refresh } = poll;
  const first = useRef(true);
  useEffect(() => {
    if (first.current) {
      first.current = false;
      return;
    }
    void refresh();
  }, [agent, status, refresh]);
  return poll;
}

/** /api/agents/runs/{id}, polled every 5s so a running run fills in. */
export function useAgentRun(id: string): Poll<AgentRunDetail> {
  const fetcher = useCallback(() => api.agentRun(id), [id]);
  return usePolling(fetcher, 5_000);
}

/** Proving stacks: every 10s, like Agents. */
export function useProving(): Poll<ProvingOverview> {
  return usePolling(api.proving, 10_000);
}

export function useProvingStack(name: string): Poll<ProvingStackDetail> {
  const fetcher = useCallback(() => api.provingStack(name), [name]);
  return usePolling(fetcher, 5_000);
}
