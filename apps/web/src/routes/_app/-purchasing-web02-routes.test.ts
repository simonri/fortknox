import { createRouter, isRedirect } from "@tanstack/react-router";
import { describe, expect, it } from "vitest";
import { routeTree } from "@/routeTree.gen";
import { Route as NewSupplierInvoiceRoute } from "./supplier-invoices/new";

/**
 * purchasing.web.02's pages (Accounted's src/app/(dashboard)/supplier-invoices/{page,[id]/page,new/page,
 * payment-files/page}.tsx). Accounted had no tests for them; these pin the /new redirect's allowlist and that every
 * page is in the route tree with its route-level loading state.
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

describe("/supplier-invoices/new", () => {
  const beforeLoad = NewSupplierInvoiceRoute.options.beforeLoad;

  it("opens the registration modal on the list page", () => {
    expect(redirectHref(beforeLoad)).toBe("/supplier-invoices?new=1");
  });

  it("forwards inbox_item_id and nothing else", () => {
    expect(
      redirectHref(beforeLoad, "?inbox_item_id=item-1&foo=bar&new=0"),
    ).toBe("/supplier-invoices?new=1&inbox_item_id=item-1");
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

describe("route tree", () => {
  const router = createRouter({ routeTree });

  it.each([
    "/supplier-invoices",
    "/supplier-invoices/$id",
    "/supplier-invoices/new",
    "/supplier-invoices/payment-files",
  ])("%s is routed", (path) => {
    expect(Object.keys(router.routesByPath)).toContain(path);
  });

  it.each([
    "/supplier-invoices",
    "/supplier-invoices/$id",
    "/supplier-invoices/payment-files",
  ])("%s has a route-level loading state (loading.tsx)", (path) => {
    const route = router.routesByPath[
      path as keyof typeof router.routesByPath
    ] as { options: { pendingComponent?: unknown } };
    expect(route.options.pendingComponent).toBeTypeOf("function");
  });

  it("matches /supplier-invoices/payment-files to the history page, not the detail page", () => {
    const matches = router.matchRoutes("/supplier-invoices/payment-files");
    expect(matches.at(-1)?.routeId).toBe(
      "/_app/supplier-invoices/payment-files",
    );
  });
});
