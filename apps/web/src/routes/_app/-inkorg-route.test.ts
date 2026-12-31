import fs from "node:fs";
import path from "node:path";
import { describe, expect, it } from "vitest";
import { LEGACY_INBOX_HREF } from "@/lib/inkorg/flag";
import {
  type InkorgPageAnswer,
  inkorgRouteOutcome,
  type NotNewInboxReason,
  readInkorgPageAnswer,
} from "@/lib/inkorg/page-route";

/**
 * The /inkorg half of Accounted's src/app/(dashboard)/__tests__/inbox-routes.test.ts on the web: what the route
 * does with GET /inkorg/page's answer (the answer itself per case is services/api's test_inkorg_page_route.py).
 * A company whose inbox is the new page gets the page; without the extension neither page exists; every other
 * company is sent to the workspace. The cases that walk both addresses are test_extension_page_route.py, and what the
 * workspace's route draws is -extension-workspace-route.test.tsx.
 */
const STARTABLE = {
  supplier_invoices: true,
  expenses: false,
  sole_trader: true,
  cash_method: false,
};

function answer(why: NotNewInboxReason | null): InkorgPageAnswer {
  return why === null
    ? { why, startable: STARTABLE, owner_account: "2018" }
    : { why, startable: null, owner_account: null };
}

describe("/inkorg acts on the rule's answer", () => {
  it("renders the new page with what the company may start", () => {
    expect(inkorgRouteOutcome(answer(null))).toEqual({
      kind: "page",
      startable: {
        supplierInvoices: true,
        expenses: false,
        soleTrader: true,
        cashMethod: false,
      },
      ownerAccount: "2018",
    });
  });

  it("without the extension says not found itself", () => {
    expect(inkorgRouteOutcome(answer("no_extension"))).toEqual({
      kind: "not_found",
    });
  });

  it.each(["outside_rollout", "sandbox_lock", "no_capability"] as const)(
    "sends a company whose inbox is the workspace (%s) to the workspace",
    (why) => {
      expect(inkorgRouteOutcome(answer(why))).toEqual({
        kind: "redirect",
        href: LEGACY_INBOX_HREF,
      });
      expect(LEGACY_INBOX_HREF).toBe("/e/general/invoice-inbox");
    },
  );

  it("wires the outcome into the route: not found, a replacing redirect, else the page, with the loading silhouette", () => {
    const src = fs.readFileSync(path.resolve(__dirname, "inkorg.tsx"), "utf8");
    expect(src).toContain(
      'if (outcome.kind === "not_found") throw notFound();',
    );
    expect(src).toContain("<Navigate to={outcome.href} replace />");
    expect(src).toContain("pendingComponent: InkorgLoading");
    expect(src).toContain('apiFetch("/inkorg/page"');
  });

  it("no company is no rollout: /inkorg redirects to the workspace", async () => {
    const res = new Response(
      JSON.stringify({
        error: { code: "COMPANY_CONTEXT_MISSING", message: "x" },
      }),
      { status: 400 },
    );
    expect(inkorgRouteOutcome(await readInkorgPageAnswer(res))).toEqual({
      kind: "redirect",
      href: LEGACY_INBOX_HREF,
    });
    // Any other failed read is no answer: the route's error boundary, as a thrown server page.
    await expect(
      readInkorgPageAnswer(new Response("{}", { status: 500 })),
    ).rejects.toThrow("GET /inkorg/page answered 500");
  });
});
