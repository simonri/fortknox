// @vitest-environment jsdom
import { createRouter } from "@tanstack/react-router";
import { cleanup, render, screen } from "@testing-library/react";
import { Suspense } from "react";
import { IntlProvider } from "use-intl";
import { afterEach, describe, expect, it, vi } from "vitest";
import sv from "@/messages/sv.json";
import { Route as BankingSettingsRoute } from "@/routes/_app/settings/banking";
import { routeTree } from "@/routeTree.gen";
import { TransactionsLoading } from "./TransactionsLoading";

// banking.web.01 (no Accounted test covers these files): the /settings/banking page route and the /transactions
// loading skeleton. The banking section's own behaviour is covered by
// components/settings/sections/account-api-banking-sections.test.tsx.

// The section reads the router, the company and the extension registry; the route only has to mount it.
vi.mock("@/components/settings/sections/BankingSettingsContent", () => ({
  BankingSettingsContent: () => <div data-testid="banking-settings-content" />,
}));

afterEach(cleanup);

describe("/settings/banking", () => {
  it("is routed (the settings layout's ?tab=banking target and the connections rail land here)", () => {
    const router = createRouter({ routeTree });
    expect(Object.keys(router.routesByPath)).toContain("/settings/banking");
  });

  it("renders BankingSettingsContent", async () => {
    const Page = BankingSettingsRoute.options.component;
    expect(Page).toBeDefined();
    if (!Page) return;
    // The router code-splits the route component; load the split chunk first.
    await Page.preload?.();
    render(
      <Suspense>
        <Page />
      </Suspense>,
    );
    expect(await screen.findByTestId("banking-settings-content")).toBeDefined();
  });
});

describe("TransactionsLoading", () => {
  it("is the shared register page silhouette, faded in late", () => {
    // The kit's top bar reads the common catalog (web_shell.delta.02).
    const { container } = render(
      <IntlProvider locale="sv" messages={sv}>
        <TransactionsLoading />
      </IntlProvider>,
    );
    const skeleton = container.firstElementChild;
    expect(skeleton?.className).toContain("animate-late");
    expect(skeleton?.getAttribute("aria-busy")).toBe("true");
    expect(skeleton?.querySelector(".page-header .h-4.w-40")).not.toBeNull();
    // Toolbar, table head and six 44px rows.
    expect(skeleton?.querySelectorAll(".flex-wrap .h-8")).toHaveLength(3);
    expect(skeleton?.querySelectorAll(".h-11.border-b-hairline")).toHaveLength(
      6,
    );
  });
});
