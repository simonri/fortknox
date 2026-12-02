import { describe, expect, it, vi } from "vitest";
import {
  type DashboardContext,
  hasPendingInviteCookie,
  resolveDashboardShell,
} from "./context";

// The route decisions Accounted's src/app/(dashboard)/layout.tsx made per request (it had no test of its own).

// The invoicer role's gates are auth's (lib/auth/invoicer-role.ts, stubbed until auth.api.04 lands): the guard is
// driven here by Accounted's rule, the invoicing-only role ('invoicer') opens only its own pages and is sent to
// /invoices from any other.
const invoicer = vi.hoisted(() => ({ calls: [] as (string | null)[] }));
vi.mock("@/lib/auth/invoicer-role", () => ({
  invoicerPageRedirect: (role: string | null | undefined, pathname: string) => {
    invoicer.calls.push(role ?? null);
    if (role !== "invoicer") return null;
    return pathname === "/invoices" || pathname.startsWith("/invoices/")
      ? null
      : "/invoices";
  },
}));

const companyContext = {
  company: null,
  role: null,
  companies: [],
  isTeamMember: false,
  team: null,
  byraTeam: null,
  foreignCompanies: [],
  isSandbox: false,
  capabilities: [],
  assistantAvailable: true,
  trialEndsAt: null,
  entitlementState: "none",
  trialExpiredAt: null,
};

const base = {
  user: { id: "u1", email: "a@b.se", fullName: null, isAnonymous: false },
  bounceUrl: null,
  assistantAvailable: true,
  appName: "Fortknox",
  hideAssistantFab: false,
  uiState: {},
  acceptance: { pending: [], analyticsConsent: null },
  extensionNavItems: [],
  companyContext,
  navGate: {
    entityType: "enskild_firma" as const,
    surface: { hidden: [], notForLegalForm: [] },
  },
};

const noCompany = (byra = false): DashboardContext => ({
  ...base,
  shell: "no_company",
  companyId: null,
  companyContext: {
    ...companyContext,
    byraTeam: byra ? { id: "t1", name: "Byrån", role: "owner" } : null,
  },
});

const company = (homed: boolean, role = "owner"): DashboardContext =>
  ({
    ...base,
    shell: "company",
    companyId: "c1",
    companyContext: { ...companyContext, role },
    activeCompanyHomed: homed,
  }) as unknown as DashboardContext;

describe("resolveDashboardShell", () => {
  it("follows the brand-domain bounce before anything else", () => {
    expect(
      resolveDashboardShell(
        { ...company(true), bounceUrl: "https://app.fortknox.example" },
        "/",
      ),
    ).toEqual({ kind: "bounce", url: "https://app.fortknox.example" });
  });

  it("sends a user without a company to onboarding", () => {
    expect(resolveDashboardShell(noCompany(), "/")).toEqual({
      kind: "redirect",
      to: "/onboarding",
    });
    expect(resolveDashboardShell(noCompany(), "/settings")).toEqual({
      kind: "redirect",
      to: "/onboarding",
    });
  });

  it("keeps /settings/account reachable without a company", () => {
    expect(resolveDashboardShell(noCompany(), "/settings/account")).toEqual({
      kind: "render",
      showSignpost: false,
    });
  });

  it("steers a byrå member to the cockpit, except on cockpit and settings routes", () => {
    expect(resolveDashboardShell(noCompany(true), "/invoices")).toEqual({
      kind: "redirect",
      to: "/byra",
    });
    for (const path of ["/byra", "/clients", "/clients/x", "/settings/team"]) {
      expect(resolveDashboardShell(noCompany(true), path)).toEqual({
        kind: "render",
        showSignpost: false,
      });
    }
  });

  it("renders the stale-company shell without a signpost", () => {
    expect(
      resolveDashboardShell(
        { ...base, shell: "stale_company", companyId: "gone" },
        "/invoices",
      ),
    ).toEqual({ kind: "render", showSignpost: false });
  });

  it("replaces company pages with the signpost when the company is homed elsewhere", () => {
    expect(resolveDashboardShell(company(false), "/invoices")).toEqual({
      kind: "render",
      showSignpost: true,
    });
    for (const path of ["/settings/account", "/clients", "/byra/x"]) {
      expect(resolveDashboardShell(company(false), path)).toEqual({
        kind: "render",
        showSignpost: false,
      });
    }
    expect(resolveDashboardShell(company(true), "/invoices")).toEqual({
      kind: "render",
      showSignpost: false,
    });
  });
});

// Port of the invoicer-guard cases of Accounted's src/app/(dashboard)/__tests__/request-context.test.ts: the layout
// sent an invoicer off a page outside its pages before the page read anything. The SPA decides it here, from the
// role the dashboard context read with the memberships (one read per context, not one per page).
describe("the invoicer guard of a page", () => {
  it("reads the role in the active company from the context's memberships, once per decision", () => {
    invoicer.calls.length = 0;
    resolveDashboardShell(company(true, "admin"), "/");
    expect(invoicer.calls).toEqual(["admin"]);
  });

  it("reads no role without a membership in the active company", () => {
    invoicer.calls.length = 0;
    resolveDashboardShell(noCompany(), "/settings/account");
    resolveDashboardShell(
      { ...base, shell: "stale_company", companyId: "gone" },
      "/",
    );
    expect(invoicer.calls).toEqual([]);
  });

  it("sends an invoicer on Hem to the invoices", () => {
    expect(resolveDashboardShell(company(true, "invoicer"), "/")).toEqual({
      kind: "redirect",
      to: "/invoices",
    });
  });

  it("leaves an invoicer on an invoicing page where it is", () => {
    expect(
      resolveDashboardShell(company(true, "invoicer"), "/invoices/abc"),
    ).toEqual({ kind: "render", showSignpost: false });
  });

  it("leaves every other role on the page", () => {
    for (const role of ["owner", "admin", "member", "viewer"]) {
      expect(resolveDashboardShell(company(true, role), "/")).toEqual({
        kind: "render",
        showSignpost: false,
      });
    }
  });
});

describe("hasPendingInviteCookie", () => {
  it("reads the pre-auth invite cookie, any value", () => {
    expect(hasPendingInviteCookie("a=1; gnubok-invite-token=abc")).toBe(true);
    expect(hasPendingInviteCookie("gnubok-invite-token=")).toBe(true);
    expect(hasPendingInviteCookie("a=1; gnubok-invite-tokens=abc")).toBe(false);
    expect(hasPendingInviteCookie("")).toBe(false);
  });
});
