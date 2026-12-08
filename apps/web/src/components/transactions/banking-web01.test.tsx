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
  it("renders the status bar, the three toolbar controls and a header plus six table rows", () => {
    // The kit's top bar reads the common catalog (web_shell.delta.02).
    const { container } = render(
      <IntlProvider locale="sv" messages={sv}>
        <TransactionsLoading />
      </IntlProvider>,
    );
    const header = container.querySelector(".page-header");
    expect(header).not.toBeNull();
    // Title and the pill split-button placeholder.
    expect(header?.querySelector(".h-4.w-44")).not.toBeNull();
    expect(header?.querySelector(".h-9.w-32.rounded-full")).not.toBeNull();

    const toolbar = container.querySelector(
      ".flex.flex-wrap.items-center.gap-2",
    );
    expect(toolbar?.children).toHaveLength(3);
    expect(toolbar?.children[1]?.className).toContain("flex-1");

    const table = toolbar?.nextElementSibling;
    expect(table?.querySelector(".h-10.border-b")).not.toBeNull();
    expect(table?.querySelectorAll(".py-3.last\\:border-b-0")).toHaveLength(6);
  });
});
