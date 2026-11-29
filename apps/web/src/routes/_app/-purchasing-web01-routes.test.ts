import { createRouter, isRedirect } from "@tanstack/react-router";
import { describe, expect, it } from "vitest";
import { routeTree } from "@/routeTree.gen";
import { Route as NewExpenseRoute } from "./expenses/new";
import { Route as PurchasesRoute } from "./purchases";

/**
 * purchasing.web.01's pages (Accounted's src/app/(dashboard)/{expenses,expenses/new,mileage,purchases}/page.tsx).
 * Accounted had no tests for them; these pin the two redirects' targets and that every page is in the route tree.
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

describe("/expenses/new", () => {
  const beforeLoad = NewExpenseRoute.options.beforeLoad;

  it("opens the supplier-invoice modal on the list page", () => {
    expect(redirectHref(beforeLoad)).toBe("/supplier-invoices?new=1");
  });

  it("forwards inbox_item_id and nothing else", () => {
    expect(
      redirectHref(beforeLoad, "?inbox_item_id=item-1&foo=bar&new=0"),
    ).toBe("/supplier-invoices?new=1&inbox_item_id=item-1");
  });

  it("keeps a numeric-looking id as the string it was sent", () => {
    expect(redirectHref(beforeLoad, "?inbox_item_id=0123")).toBe(
      "/supplier-invoices?new=1&inbox_item_id=0123",
    );
  });

  it("drops an empty or repeated inbox_item_id (Next's non-string param)", () => {
    expect(redirectHref(beforeLoad, "?inbox_item_id=")).toBe(
      "/supplier-invoices?new=1",
    );
    expect(redirectHref(beforeLoad, "?inbox_item_id=a&inbox_item_id=b")).toBe(
      "/supplier-invoices?new=1",
    );
  });
});

describe("/purchases", () => {
  it("redirects to the supplier-invoice list", () => {
    expect(redirectHref(PurchasesRoute.options.beforeLoad)).toBe(
      "/supplier-invoices",
    );
  });
});

describe("route tree", () => {
  const router = createRouter({ routeTree });

  it.each(["/expenses", "/expenses/new", "/mileage", "/purchases"])(
    "%s is routed",
    (path) => {
      expect(Object.keys(router.routesByPath)).toContain(path);
    },
  );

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
