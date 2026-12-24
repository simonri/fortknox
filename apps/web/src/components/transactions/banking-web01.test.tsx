// @vitest-environment jsdom
import { createRouter } from "@tanstack/react-router";
import { cleanup, render, screen } from "@testing-library/react";
import { Suspense } from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { Route as BankingSettingsRoute } from "@/routes/_app/settings/banking";
import { routeTree } from "@/routeTree.gen";

// banking.web.01 (no Accounted test covers it): the /settings/banking page route. The /transactions loading skeleton is
// covered by routes/_app/-transactions-route.test.tsx; the banking section's own behaviour is covered by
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
