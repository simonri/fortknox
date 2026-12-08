import type { ReactNode } from "react";
import type { PaletteNavGate } from "@/components/common/CommandPalette";
import type {
  ExtensionNavItem,
  WithoutCompanyNavGate,
} from "@/lib/dashboard/context";
import { markPortStub } from "@/lib/port-stub";

/** The props the dashboard layout passes (DashboardNav.tsx at the f55bc8614 pin). */
export interface DashboardNavProps {
  /** The menu's gates as the layout resolved them; the command palette is handed the same object. */
  navGate: PaletteNavGate | WithoutCompanyNavGate;
  isSandbox?: boolean;
  extensionNavItems?: ExtensionNavItem[];
  userName?: string | null;
  userEmail?: string | null;
  showDiscordInvite?: boolean;
  /** The person's favourite menu rows (ui_state.nav_favorites). */
  navFavorites?: unknown;
  /** The page (<main>): the shell's panel holds the area sidebar and the page. */
  children: ReactNode;
}

/**
 * Stub of Accounted's src/components/dashboard/DashboardNav.tsx (reports.web.01), mounted by the dashboard shell
 * (web_shell.web.01, around the page since web_shell.delta.01): renders the page it wraps, without the rail and
 * the sidebar, until the owner ports it.
 */
export default function DashboardNav({ children }: DashboardNavProps) {
  markPortStub("src/components/dashboard/DashboardNav.tsx:default");
  return <>{children}</>;
}
