// @vitest-environment jsdom
/**
 * The dashboard's tab title (Accounted's src/app/(dashboard)/layout.tsx generateMetadata, crm#1279; Accounted had no
 * test of it): `<company_name> · <appName>` from the active company's settings, nothing for a company without a name.
 */
import { cleanup, renderHook } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";
import { dashboardTabTitle, useDashboardTabTitle } from "./tab-title";

afterEach(cleanup);

describe("dashboardTabTitle", () => {
  it("names the company, then the app", () => {
    expect(
      dashboardTabTitle({ company_name: "Acme Konsult AB" }, "Fortknox"),
    ).toBe("Acme Konsult AB · Fortknox");
  });

  it("trims the company name", () => {
    expect(dashboardTabTitle({ company_name: "  Acme AB \n" }, "Siffra")).toBe(
      "Acme AB · Siffra",
    );
  });

  it.each([
    ["no settings row", null],
    ["no name", { company_name: null }],
    ["a blank name", { company_name: "   " }],
  ])("gives no title for %s", (_case, settings) => {
    expect(dashboardTabTitle(settings, "Fortknox")).toBeNull();
  });
});

describe("useDashboardTabTitle", () => {
  it("sets the title while mounted and puts the root's back on unmount", () => {
    document.title = "Fortknox";
    const { unmount, rerender } = renderHook(
      ({ title }: { title: string | null }) => useDashboardTabTitle(title),
      { initialProps: { title: "Acme AB · Fortknox" as string | null } },
    );
    expect(document.title).toBe("Acme AB · Fortknox");
    rerender({ title: "Beta AB · Fortknox" });
    expect(document.title).toBe("Beta AB · Fortknox");
    unmount();
    expect(document.title).toBe("Fortknox");
  });

  it("leaves the root's title alone for a company without a name", () => {
    document.title = "Fortknox";
    const { unmount } = renderHook(() => useDashboardTabTitle(null));
    expect(document.title).toBe("Fortknox");
    unmount();
    expect(document.title).toBe("Fortknox");
  });
});
