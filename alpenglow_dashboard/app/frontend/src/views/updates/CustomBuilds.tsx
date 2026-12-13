/* Custom builds: services whose compose file builds the image from a local
 * Dockerfile instead of pulling one (backend builds.py). They never show up in
 * the update queue above, since there is no upstream release to track, so they
 * get their own list with a Rebuild split button:
 *
 *   Rebuild                 docker compose build, then up -d
 *   Rebuild without cache   docker compose build --pull --no-cache, then up -d
 *
 * Busy state comes from the polled /api/builds (`rebuilding`), polled faster
 * while any rebuild runs. Caddy, Postgres and the dashboard itself ask for
 * confirmation first (409 from the backend), like Update does.
 */

import { useEffect, useRef, useState } from "react";
import { Link } from "react-router-dom";

import { api, ApiError } from "../../api/client";
import { useBuilds } from "../../api/hooks";
import type { CustomBuild } from "../../api/types";
import { Button, Card } from "../../components";
import { Icon } from "../../lib/icons";
import { relativeAgo } from "../../lib/format";
import { useToast } from "../../store/toast";
import styles from "./updates.module.css";

/** Where it's built from, as a /services path when it's inside the repo. */
function contextPath(b: CustomBuild): { path: string; outside?: string } {
  const c = b.context;
  if (c === "." || c === "./") return { path: `/services/${b.id}` };
  if (c.startsWith("/") || c.startsWith("~")) return { path: `/services/${b.id}`, outside: c };
  return { path: `/services/${b.id}/${c.replace(/^\.\//, "")}` };
}

/** [Rebuild | ▾] with "Rebuild without cache" in the dropdown. */
/** `offline`: the last poll failed, most likely while the dashboard restarts after rebuilding itself. */
function RebuildButton({
  build,
  offline,
  onRebuild,
}: {
  build: CustomBuild;
  offline: boolean;
  onRebuild: (noCache: boolean) => void;
}) {
  const [open, setOpen] = useState(false);
  const ref = useRef<HTMLDivElement>(null);

  useEffect(() => {
    if (!open) return;
    const close = (e: MouseEvent | KeyboardEvent) => {
      if (e instanceof KeyboardEvent ? e.key === "Escape" : !ref.current?.contains(e.target as Node))
        setOpen(false);
    };
    document.addEventListener("mousedown", close);
    document.addEventListener("keydown", close);
    return () => {
      document.removeEventListener("mousedown", close);
      document.removeEventListener("keydown", close);
    };
  }, [open]);

  if (build.rebuilding)
    return (
      <Button variant="primary" className={styles.pullBtn} disabled>
        <Icon name="spinner" size={13} className={styles.spin} />
        {offline
          ? "Waiting for the dashboard…"
          : build.rebuilding === "nocache"
            ? "Rebuilding (no cache)…"
            : "Rebuilding…"}
      </Button>
    );

  return (
    <div className={styles.split} ref={ref}>
      <Button
        variant="primary"
        className={`${styles.pullBtn} ${styles.splitMain}`}
        onClick={() => onRebuild(false)}
        title="Rebuild the image from its Dockerfile and recreate the container"
      >
        <Icon name="hammer" size={13} /> Rebuild
      </Button>
      <Button
        variant="primary"
        className={`${styles.pullBtn} ${styles.splitCaret}`}
        aria-haspopup="menu"
        aria-expanded={open}
        aria-label={`More rebuild options for ${build.name}`}
        onClick={() => setOpen((v) => !v)}
      >
        <Icon name="caret-down" size={12} weight="bold" />
      </Button>
      {open && (
        <div className={styles.splitMenu} role="menu">
          <button
            role="menuitem"
            className={styles.splitItem}
            onClick={() => {
              setOpen(false);
              onRebuild(false);
            }}
          >
            <Icon name="hammer" size={14} />
            <div>
              <div className={styles.splitItemTitle}>Rebuild</div>
              <div className={styles.splitItemNote}>Reuses cached layers. Fast.</div>
            </div>
          </button>
          <button
            role="menuitem"
            className={styles.splitItem}
            onClick={() => {
              setOpen(false);
              onRebuild(true);
            }}
          >
            <Icon name="arrows-clockwise" size={14} />
            <div>
              <div className={styles.splitItemTitle}>Rebuild without cache</div>
              <div className={styles.splitItemNote}>Pulls fresh base images and rebuilds every layer.</div>
            </div>
          </button>
        </div>
      )}
    </div>
  );
}

export function CustomBuilds() {
  const { data, error, refresh } = useBuilds();
  const toast = useToast();
  const builds = data?.builds ?? [];
  const anyRebuilding = builds.some((b) => b.rebuilding);

  useEffect(() => {
    if (!anyRebuilding) return;
    const timer = setInterval(refresh, 1500);
    return () => clearInterval(timer);
  }, [anyRebuilding, refresh]);

  async function rebuild(b: CustomBuild, noCache: boolean, confirm = false): Promise<void> {
    try {
      await api.rebuild(b.id, { noCache, confirm });
      toast(noCache ? `Rebuilding ${b.name} without cache…` : `Rebuilding ${b.name}…`);
      refresh();
    } catch (e) {
      if (e instanceof ApiError && e.status === 409 && !confirm && e.detail.includes("confirm")) {
        const ok = window.confirm(
          `Rebuilding ${b.name} recreates its containers and may interrupt service. Rebuild anyway?`,
        );
        if (ok) return rebuild(b, noCache, true);
        return;
      }
      toast(`Could not rebuild ${b.name}: ${e instanceof ApiError ? e.detail : String(e)}`);
    }
  }

  if (builds.length === 0) return null;

  return (
    <section className={styles.autoSection}>
      <div className={styles.autoHead}>
        <h2 className={styles.autoTitle}>Custom builds</h2>
        <span className={styles.autoMode}>
          {builds.length} service{builds.length === 1 ? "" : "s"} built from a Dockerfile on the server · not
          tracked for releases
        </span>
      </div>
      <Card className={styles.tableCard}>
        <table className="table">
          <thead>
            <tr>
              <th>Service</th>
              <th>Build context</th>
              <th>Base images</th>
              <th>Last built</th>
              <th className={styles.actionCol}>Action</th>
            </tr>
          </thead>
          <tbody>
            {builds.map((b) => {
              const ctx = contextPath(b);
              return (
                <tr key={b.id}>
                  <td>
                    <div className={styles.svcCell}>
                      <Icon name={b.icon} size={15} className={styles.svcIcon} />
                      <Link className={`${styles.svcName} ${styles.svcLink}`} to={`/services/${b.id}`}>
                        {b.name}
                      </Link>
                    </div>
                  </td>
                  <td className={`${styles.mono} ${styles.image}`}>
                    {ctx.path}
                    {ctx.outside && <div className={styles.rebuilt}>{ctx.outside}</div>}
                  </td>
                  <td className={`${styles.mono} ${styles.image}`}>
                    {b.bases.length > 0 ? b.bases.map((base) => <div key={base}>{base}</div>) : "—"}
                  </td>
                  <td className={styles.released}>{b.builtAt ? relativeAgo(b.builtAt) : "—"}</td>
                  <td>
                    <div className={styles.actionCell}>
                      <RebuildButton
                        build={b}
                        offline={error !== null}
                        onRebuild={(noCache) => void rebuild(b, noCache)}
                      />
                    </div>
                    {!b.rebuilding && b.rebuildError && (
                      <div className={styles.updateError} title={b.rebuildError}>
                        <Icon name="warning" size={13} /> Rebuild failed: {b.rebuildError}
                      </div>
                    )}
                  </td>
                </tr>
              );
            })}
          </tbody>
        </table>
      </Card>
    </section>
  );
}
