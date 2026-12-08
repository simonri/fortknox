import { isRedirect } from "@tanstack/react-router";
import { describe, expect, it } from "vitest";
import {
  NAV_V2_COMPANY,
  NAV_V2_TOP,
  type NavV2Item,
} from "@/components/dashboard/nav-v2";
import {
  areaItems,
  NAV_V3_AREAS,
  resolveNavPlace,
} from "@/components/dashboard/nav-v3";
import { Route as ReconciliationRoute } from "@/routes/_app/reconciliation";

/**
 * Konton is the one account list (product decision 2026-10-18): the
 * Avstämning list left the menu, and its address keeps working for the
 * bookmarks, Att göra rows, notices and checklist links that carry it. The
 * bare /reconciliation lands on Konton with its query string; with ?account=
 * it still opens that account's reconciliation.
 *
 * Fortknox: Accounted's src/lib/navigation/__tests__/reconciliation-redirect.test.ts (web_shell.delta.03). The
 * next.config.ts redirect it read is the /reconciliation route's beforeLoad, so the first case drives that. The menus
 * are reports' (nav-v2 NAV_V2_TOP/NAV_V2_COMPANY, nav-v3; reports.web.02/07), empty stubs until reports lands: those
 * two cases are `it.fails` (needs_stub) and must pass, with the mark removed, once the trees are ported.
 */

type BeforeLoad = (ctx: { location: { searchStr: string } }) => unknown;

/** Where the route sends a visit with this query string, or null when it renders the page. */
function redirectOf(
  searchStr: string,
): { href: string; replace: unknown } | null {
  try {
    (ReconciliationRoute.options.beforeLoad as unknown as BeforeLoad)({
      location: { searchStr },
    });
  } catch (thrown) {
    if (isRedirect(thrown))
      return {
        href: String(thrown.options.href),
        replace: thrown.options.replace,
      };
    throw thrown;
  }
  return null;
}

describe("/reconciliation after the Konton merge", () => {
  it("redirects the bare address to Konton, temporarily, unless an account is named", () => {
    // Temporary: a replace from the route, as Next's `permanent: false`.
    expect(redirectOf("")).toEqual({ href: "/accounts", replace: true });
    // No `has` condition: every bare visit redirects, ?autorun=1 included
    // (the query string is forwarded to the destination).
    expect(redirectOf("?autorun=1")).toEqual({
      href: "/accounts?autorun=1",
      replace: true,
    });
    expect(redirectOf("?account=1930")).toBeNull();
    expect(redirectOf("?account=1930&autorun=1")).toBeNull();
    // Next only counts the key as present when its value is truthy: an empty
    // account still redirects; a repeated key is an array, which is truthy.
    expect(redirectOf("?account=")).toEqual({
      href: "/accounts?account=",
      replace: true,
    });
    expect(redirectOf("?account")).toEqual({
      href: "/accounts?account",
      replace: true,
    });
    expect(redirectOf("?account=&account=1930")).toBeNull();
  });

  it.fails("keeps one Konton entry in both menus and no Avstämning list entry (needs_stub reports.web.02/07)", () => {
    const sidebar = (items: NavV2Item[]) =>
      items.flatMap((item) => [
        item.href,
        ...(item.sub ?? []).map((s) => s.href),
      ]);
    const assistantMap = sidebar([...NAV_V2_TOP, ...NAV_V2_COMPANY]);
    const shell = NAV_V3_AREAS.flatMap(areaItems).map((item) => item.href);
    for (const hrefs of [assistantMap, shell]) {
      expect(hrefs.filter((href) => href === "/accounts")).toHaveLength(1);
      expect(hrefs).not.toContain("/reconciliation");
    }
  });

  it.fails("lights the Konton row while one account is being reconciled (needs_stub reports.web.07)", () => {
    expect(resolveNavPlace("/reconciliation", "account=1930")).toEqual({
      area: "money",
      href: "/accounts",
    });
  });
});
