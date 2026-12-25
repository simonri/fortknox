import { createRouter, isRedirect } from "@tanstack/react-router";
import { describe, expect, it } from "vitest";
import { routeTree } from "@/routeTree.gen";
import { Route as PurchasesRoute } from "./purchases";

/**
 * purchasing.web.01's pages (Accounted's src/app/(dashboard)/{expenses,mileage}/page.tsx) and the /purchases redirect,
 * next.config's since f55bc8614, which also deleted /expenses/new. Accounted has no tests for them; these pin the
 * redirect's target and that every page is in the route tree.
 */

type BeforeLoad = (ctx: { location: { searchStr: string } }) => unknown;

function redirectHref(beforeLoad: unknown, searchStr = ""): string {
  try {
    (beforeLoad as BeforeLoad)({ location: { searchStr } });
  } catch (thrown) {
    if (isRedirect(thrown)) {
      expect(thrown.options.replace).toBe(true);
      return String(thrown.options.href);
    }
    throw thrown;
  }
  throw new Error("beforeLoad did not redirect");
}

describe("/purchases", () => {
  it("redirects to the supplier-invoice list", () => {
    expect(redirectHref(PurchasesRoute.options.beforeLoad)).toBe(
      "/supplier-invoices",
    );
  });

  it("forwards the query string", () => {
    expect(redirectHref(PurchasesRoute.options.beforeLoad, "?new=1")).toBe(
      "/supplier-invoices?new=1",
    );
  });
});

describe("route tree", () => {
  const router = createRouter({ routeTree });

  it.each(["/expenses", "/mileage", "/purchases"])("%s is routed", (path) => {
    expect(Object.keys(router.routesByPath)).toContain(path);
  });

  it("has no /expenses/new page (deleted at f55bc8614)", () => {
    expect(Object.keys(router.routesByPath)).not.toContain("/expenses/new");
  });

  it.each(["/expenses", "/mileage"])(
    "%s has a route-level loading state (loading.tsx)",
    (path) => {
      const route = router.routesByPath[
        path as keyof typeof router.routesByPath
      ] as { options: { pendingComponent?: unknown } };
      expect(route.options.pendingComponent).toBeTypeOf("function");
    },
  );
});
