/* Navigation rail for a side status column (see lib/useSideRail).
 *
 * Fills the column iOS keeps for the clock and battery on the iPhone Duo. The
 * system draws its status icons at the top of the column, so the buttons are
 * stacked from the bottom up, where the thumb is: the five pages (with the
 * same badges as the sidebar), then search and the menu that opens the full
 * sidebar (categories, host) as a drawer. While the rail is up the shell
 * drops its top bar, and on a wide screen the fixed sidebar too. */

import {
  ArrowsClockwiseIcon,
  FlaskIcon,
  ListIcon,
  MagnifyingGlassIcon,
  RobotIcon,
  ShieldIcon,
  SquaresFourIcon,
} from "@phosphor-icons/react";
import type { ComponentType } from "react";
import { NavLink } from "react-router-dom";

import { useData } from "../store/data";
import { OPEN_PALETTE_EVENT } from "./CommandPalette";
import styles from "./SideRail.module.css";

type IconType = ComponentType<{ size?: number; weight?: "regular" | "fill" }>;

type Item = {
  to: string;
  label: string;
  icon: IconType;
  end?: boolean;
  badge?: number;
  hot?: boolean;
};

export function SideRail({
  side,
  navOpen,
  onMenu,
}: {
  side: "left" | "right";
  navOpen: boolean;
  onMenu: () => void;
}) {
  const { services, overview } = useData();
  const updateCount = services.filter((s) => s.latestVersion).length;
  const actNow = overview?.updates.security?.actNow ?? 0;

  const items: Item[] = [
    { to: "/", label: "Overview", icon: SquaresFourIcon, end: true },
    { to: "/updates", label: "Updates", icon: ArrowsClockwiseIcon, badge: updateCount },
    { to: "/security", label: "Security", icon: ShieldIcon, badge: actNow, hot: true },
    { to: "/agents", label: "Agents", icon: RobotIcon },
    { to: "/proving", label: "Proving", icon: FlaskIcon },
  ];

  return (
    <nav
      className={`${styles.rail} ${side === "left" ? styles.left : ""}`}
      aria-label="Pages"
    >
      <div className={styles.stack}>
        {items.map(({ to, label, icon: Glyph, end, badge, hot }) => (
          <NavLink
            key={to}
            to={to}
            end={end}
            className={({ isActive }) => `${styles.btn} ${isActive ? styles.active : ""}`}
            aria-label={badge ? `${label} (${badge})` : label}
            title={label}
          >
            {({ isActive }) => (
              <>
                <Glyph size={22} weight={isActive ? "fill" : "regular"} />
                {badge ? (
                  <span className={`${styles.badge} ${hot ? styles.badgeHot : ""}`}>
                    {badge > 99 ? "99+" : badge}
                  </span>
                ) : null}
              </>
            )}
          </NavLink>
        ))}

        <span className={styles.rule} aria-hidden="true" />

        <button
          type="button"
          className={styles.btn}
          onClick={() => window.dispatchEvent(new Event(OPEN_PALETTE_EVENT))}
          aria-label="Search services"
          title="Search services"
        >
          <MagnifyingGlassIcon size={22} />
        </button>
        <button
          type="button"
          className={styles.btn}
          onClick={onMenu}
          aria-label="Open navigation"
          aria-expanded={navOpen}
          title="Menu"
        >
          <ListIcon size={22} />
        </button>
      </div>
    </nav>
  );
}
