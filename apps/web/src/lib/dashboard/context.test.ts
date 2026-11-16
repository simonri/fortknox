import { describe, expect, it } from "vitest";
import {
  type DashboardContext,
  hasPendingInviteCookie,
  resolveDashboardShell,
} from "./context";

// The route decisions Accounted's src/app/(dashboard)/layout.tsx made per request (it had no test of its own).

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
  extensionNavItems: [],
  companyContext,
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

const company = (homed: boolean): DashboardContext =>
  ({
    ...base,
    shell: "company",
    companyId: "c1",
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

describe("hasPendingInviteCookie", () => {
  it("reads the pre-auth invite cookie, any value", () => {
    expect(hasPendingInviteCookie("a=1; gnubok-invite-token=abc")).toBe(true);
    expect(hasPendingInviteCookie("gnubok-invite-token=")).toBe(true);
    expect(hasPendingInviteCookie("a=1; gnubok-invite-tokens=abc")).toBe(false);
    expect(hasPendingInviteCookie("")).toBe(false);
  });
});
