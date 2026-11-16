/**
 * The dashboard shell's data (GET /dashboard/context, api.web_shell.dashboard) and the pathname-dependent decisions
 * Accounted's src/app/(dashboard)/layout.tsx made on the server. The API cannot see the SPA's route, so it answers the
 * data and `resolveDashboardShell` decides here, on every navigation, what the layout decided per request.
 */
import type {
  CompanyContextValue,
  ForeignCompanyEntry,
} from "@/contexts/CompanyContext";
import { INVITE_COOKIE_NAME } from "@/lib/auth/consume-invite-cookie";

export interface ExtensionNavItem {
  href: string;
  label: string;
  icon: string;
}

export interface DashboardNavData {
  companyName: string;
  entityType: string;
  paysSalaries: boolean;
  dimensionsEnabled: boolean;
  salesOrdersEnabled: boolean;
  quotesEnabled: boolean;
  hasWebshop: boolean;
  hasMileage: boolean;
  hasExpenseClaims: boolean;
  arkivEnabled: boolean;
  agentsEnabled: boolean;
  isSandbox: boolean;
  userName: string | null;
  userEmail: string | null;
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
    agent_panel?: unknown;
    trial_expired_ack?: Record<string, boolean>;
  } & Record<string, unknown>;
  /** getExtensionNavItems(): static, so every shell's sidebar carries it, with or without a company. */
  extensionNavItems: ExtensionNavItem[];
  companyContext: CompanyContextValue;
}

export interface NoCompanyContext extends DashboardContextBase {
  shell: "no_company";
  companyId: null;
}

export interface StaleCompanyContext extends DashboardContextBase {
  shell: "stale_company";
  companyId: string;
}

export interface CompanyDashboardContext extends DashboardContextBase {
  shell: "company";
  companyId: string;
  /** The company_settings row, or null when the company has none yet (or the read failed: see settingsError). */
  settings: Record<string, unknown> | null;
  /** The settings read failed: the reference-data seed gets `undefined` (not fetched) instead of `settings`. */
  settingsError: boolean;
  seed: { fiscalPeriods: unknown[]; cashAccounts: unknown[] };
  nav: DashboardNavData;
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

/**
 * Routes inside the dashboard group that must remain reachable when the
 * user has no active company. Keep in sync with the session gate's
 * no-company allowlist.
 */
export const NO_COMPANY_ALLOWED_PATHS = ["/settings/account"];

/** Account-level and byrå-cockpit routes: not company surfaces, so the home-domain signpost never replaces them. */
export const SIGNPOST_ALLOWED_PATHS = [
  "/settings/account",
  "/clients",
  "/byra",
];

export type DashboardShellDecision =
  | { kind: "bounce"; url: string }
  | { kind: "redirect"; to: "/byra" | "/onboarding" }
  | { kind: "render"; showSignpost: boolean };

/**
 * What the dashboard layout does for `pathname`: follow the brand-domain bounce, send a user without a company to
 * onboarding (a byrå member to the cockpit instead, except on cockpit and settings routes, where they get the
 * no-company shell), or render; a company homed on another domain renders the signpost instead of the page.
 */
export function resolveDashboardShell(
  context: DashboardContext,
  pathname: string,
): DashboardShellDecision {
  if (context.bounceUrl) return { kind: "bounce", url: context.bounceUrl };

  if (context.shell === "no_company") {
    const isNoCompanyAllowed = NO_COMPANY_ALLOWED_PATHS.some((p) =>
      pathname.startsWith(p),
    );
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
