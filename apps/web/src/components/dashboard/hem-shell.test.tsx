// @vitest-environment jsdom
/** Hem's shell, its notice line and the route shell's branch (no Accounted test renders them). */
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { IntlProvider } from "use-intl";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { Notice } from "@/lib/notices/types";
import sv from "@/messages/sv.json";
import DashboardContent from "./DashboardContent";
import { DashboardRouteShell } from "./DashboardRouteShell";
import { HemNotices } from "./HemNotices";

const mocks = vi.hoisted(() => ({
  pathname: "/",
  signOut: vi.fn(async () => undefined),
  apiFetch: vi.fn(async () => new Response("{}")),
}));
vi.mock("@/lib/navigation/use-search-params", () => ({
  usePathname: () => mocks.pathname,
}));
vi.mock("@/lib/auth/session-client", () => ({
  signOutAndNavigate: mocks.signOut,
}));
vi.mock("@/lib/extensions/api-fetch", () => ({ apiFetch: mocks.apiFetch }));
const logout = () => {};
const getAccessToken = async () => undefined;
vi.mock("@/providers/auth", () => ({
  useAuth: () => ({ getAccessToken, logout }),
}));
vi.mock("@tanstack/react-router", () => ({
  Link: ({ to, ...props }: { to: string }) => <a href={to} {...props} />,
}));

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

const t = sv.notices as Record<string, string>;
const hint: Notice = {
  id: "other_account_hint",
  category: "other_account_hint",
  severity: "warning",
  messageKey: "other_account_hint",
  actionKey: "other_account_hint_action",
  actionHref: "/login",
};
const noYear: Notice = {
  id: "no_fiscal_year",
  category: "no_fiscal_year",
  severity: "error",
  messageKey: "no_fiscal_year",
  actionKey: "no_fiscal_year_action",
  actionHref: "/settings/bookkeeping",
};
const show = (notices: Notice[]) =>
  render(
    <IntlProvider locale="sv" messages={sv}>
      <DashboardContent
        notices={<HemNotices notices={notices} />}
        panes={<p>Panelen</p>}
      />
    </IntlProvider>,
  );

describe("Hem's notice line", () => {
  it("shows the first notice, and the rest behind +N till", () => {
    show([noYear, hint]);
    expect(screen.getByText("Panelen")).toBeTruthy();
    expect(screen.queryByText(t.other_account_hint_action)).toBeNull();
    fireEvent.click(screen.getByText("+1 till"));
    expect(screen.getByText(t.other_account_hint_action)).toBeTruthy();
  });

  it("signs out to the login page from the wrong-account hint", () => {
    show([hint]);
    fireEvent.click(screen.getByText(t.other_account_hint_action));
    expect(mocks.signOut).toHaveBeenCalledWith(
      getAccessToken,
      logout,
      "/login",
    );
  });

  it("hides a dismissed notice at once and stores it by id", () => {
    show([noYear]);
    fireEvent.click(screen.getByText(t.dismiss));
    expect(screen.queryByText(t.no_fiscal_year_action)).toBeNull();
    expect(mocks.apiFetch).toHaveBeenCalledWith(
      "/notices/dismiss",
      expect.objectContaining({
        method: "POST",
        body: JSON.stringify({ notice_id: "no_fiscal_year" }),
      }),
    );
  });
});

describe("DashboardRouteShell", () => {
  it.each([
    ["/onboarding/books", "Akten"],
    ["/onboarding/books/bank", "Akten"],
    ["/onboarding/bookshelf", "Skalet"],
    ["/", "Skalet"],
  ])("%s shows %s", (pathname, shown) => {
    mocks.pathname = pathname;
    const { container } = render(
      <DashboardRouteShell onboarding="Akten">Skalet</DashboardRouteShell>,
    );
    expect(container.textContent).toBe(shown);
  });
});
