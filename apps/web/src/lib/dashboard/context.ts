/**
 * The dashboard shell's data (GET /dashboard/context, api.web_shell.dashboard) and the pathname-dependent decisions
 * Accounted's src/app/(dashboard)/layout.tsx made on the server. The API cannot see the SPA's route, so it answers the
 * data and `resolveDashboardShell` decides here, on every navigation, what the layout decided per request.
 */
import type { PaletteNavGate } from "@/components/common/CommandPalette";
import type {
  CompanyContextValue,
  ForeignCompanyEntry,
} from "@/contexts/CompanyContext";
import { INVITE_COOKIE_NAME } from "@/lib/auth/consume-invite-cookie";
import { invoicerPageRedirect } from "@/lib/auth/invoicer-role";
import type { CashAccountWithBank } from "@/lib/cash-accounts/labels";
import { isNoCompanyDashboardPath } from "@/lib/company/no-company-routes";
import type { AcceptanceState } from "@/lib/legal/acceptance";
import type { CapabilitySurface } from "@/lib/modules/capabilities";
import type { AgentPanelState, FiscalPeriod } from "@/types";

export interface ExtensionNavItem {
  href: string;
  label: string;
  icon: string;
}

/** The sidebar's own props (DashboardNav); its gates are the context's navGate. */
export interface DashboardNavData {
  isSandbox: boolean;
  userName: string | null;
  userEmail: string | null;
}

/** The navGate of the shells without an active company: an enskild firma's surface, nothing else on. */
export interface WithoutCompanyNavGate {
  entityType: "enskild_firma";
  surface: CapabilitySurface;
}

interface DashboardContextBase {
  user: {
    id: string;
    email: string | null;
    fullName: string | null;
    isAnonymous: boolean;
  };
  /** Invite-only brand host and the session has no tie to the brand: go to the canonical app URL. */
  bounceUrl: string | null;
  assistantAvailable: boolean;
  /** The platform app name (getBranding().appName), the sidebar's name when no company is active. */
  appName: string;
  hideAssistantFab: boolean;
  uiState: {
    agent_panel?: AgentPanelState;
    trial_expired_ack?: Record<string, boolean>;
    /** The person's favourite menu rows, handed to the sidebar of every shell. */
    nav_favorites?: unknown;
    support_fab_hidden?: boolean;
  } & Record<string, unknown>;
  /** Which legal documents the person still has to accept, and their analytics choice (lib/legal/acceptance.ts). */
  acceptance: AcceptanceState;
  /** getExtensionNavItems(): static, so every shell's sidebar carries it, with or without a company. */
  extensionNavItems: ExtensionNavItem[];
  companyContext: CompanyContextValue;
}

export interface NoCompanyContext extends DashboardContextBase {
  shell: "no_company";
  companyId: null;
  navGate: WithoutCompanyNavGate;
}

export interface StaleCompanyContext extends DashboardContextBase {
  shell: "stale_company";
  companyId: string;
  navGate: WithoutCompanyNavGate;
}

export interface CompanyDashboardContext extends DashboardContextBase {
  shell: "company";
  companyId: string;
  /** The company_settings row, or null when the company has none yet (or the read failed: see settingsError). */
  settings: Record<string, unknown> | null;
  /** The settings read failed: the reference-data seed gets `undefined` (not fetched) instead of `settings`. */
  settingsError: boolean;
  /** null: the read failed, so the key is not seeded (an empty list would stand as the answer until a reload). */
  seed: {
    fiscalPeriods: FiscalPeriod[] | null;
    cashAccounts: CashAccountWithBank[] | null;
  };
  nav: DashboardNavData;
  /** The menu's gates, resolved once: the sidebar and the command palette are handed the same object. */
  navGate: PaletteNavGate;
  /** The one-time Discord invite above the sidebar's user menu. */
  showDiscordInvite: boolean;
  agentIdentity: {
    displayName: string | null;
    avatarId: string | null;
    isVerified: boolean;
  };
  activeCompanyHomed: boolean;
  signpost: {
    activeCompanyName: string;
    homedCompanies: { id: string; name: string }[];
    foreignCompanies: ForeignCompanyEntry[];
  };
  trialDialog: { state: string; initialAcknowledged: boolean };
  analytics: {
    user: {
      userId: string;
      email: string | null;
      fullName: string | null;
      role: string;
    };
    identityHash: string | null;
    company: {
      id: string;
      name: string;
      entityType: string;
      accountingFramework: string | null;
      paysSalaries: boolean;
      trialEndsAt: string | null;
      capabilities: string[];
    };
  };
}

export type DashboardContext =
  | NoCompanyContext
  | StaleCompanyContext
  | CompanyDashboardContext;

/** Account-level and byrå-cockpit routes: not company surfaces, so the home-domain signpost never replaces them. */
export const SIGNPOST_ALLOWED_PATHS = [
  "/settings/account",
  "/clients",
  "/byra",
];

export type DashboardShellDecision =
  | { kind: "bounce"; url: string }
  | { kind: "redirect"; to: string }
  | { kind: "render"; showSignpost: boolean };

/**
 * What the dashboard layout does for `pathname`: follow the brand-domain bounce, send a user without a company to
 * onboarding (a byrå member to the cockpit instead, except on cockpit and settings routes, where they get the
 * no-company shell), send the invoicing-only role to the invoices from a page outside its pages, or render; a
 * company homed on another domain renders the signpost instead of the page.
 */
export function resolveDashboardShell(
  context: DashboardContext,
  pathname: string,
): DashboardShellDecision {
  if (context.bounceUrl) return { kind: "bounce", url: context.bounceUrl };

  if (context.shell === "no_company") {
    // Dashboard pages that stay reachable without an active company (Profil
    // and the delete-account page): the same list the session gate lets through.
    const isNoCompanyAllowed = isNoCompanyDashboardPath(pathname);
    const isByraMember = !!context.companyContext.byraTeam;
    const isByraShellPath =
      pathname.startsWith("/byra") ||
      pathname.startsWith("/clients") ||
      pathname.startsWith("/settings");
    if (!isNoCompanyAllowed && !(isByraMember && isByraShellPath)) {
      return { kind: "redirect", to: isByraMember ? "/byra" : "/onboarding" };
    }
    return { kind: "render", showSignpost: false };
  }

  if (context.shell === "stale_company") {
    return { kind: "render", showSignpost: false };
  }

  // The invoicing-only role opens only the invoicing pages
  // (lib/auth/invoicer-role.ts); every other page sends it to the invoices.
  const invoicerRedirect = invoicerPageRedirect(
    context.companyContext.role,
    pathname,
  );
  if (invoicerRedirect) return { kind: "redirect", to: invoicerRedirect };

  return {
    kind: "render",
    showSignpost:
      !context.activeCompanyHomed &&
      !SIGNPOST_ALLOWED_PATHS.some((p) => pathname.startsWith(p)),
  };
}

/** Whether the pre-auth invite cookie (auth's gnubok-invite-token, set on the web origin) is present: the layout
 *  read `cookies().get(INVITE_COOKIE_NAME)?.value != null`, so any value counts. */
export function hasPendingInviteCookie(
  cookieHeader: string = typeof document !== "undefined" ? document.cookie : "",
): boolean {
  return cookieHeader
    .split(";")
    .some((part) => part.trim().startsWith(`${INVITE_COOKIE_NAME}=`));
}
