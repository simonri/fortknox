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
import { PortStub } from "@/lib/port-stub";

/**
 * The /inkorg half of Accounted's src/app/(dashboard)/__tests__/inbox-routes.test.ts on the web: what the route
 * does with GET /inkorg/page's answer (the answer itself per case is services/api's test_inkorg_page_route.py).
 * A company whose inbox is the new page gets the page; without the extension neither page exists; every other
 * company is sent to the workspace (the workspace route's own cases wait for workspace.web.01).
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

// needs_stub: the workspace's address /e/general/invoice-inbox is the workspace module's route
// (src/app/(dashboard)/e/[sector]/[slug]/page.tsx, workspace.web.01; stubs/web_shell.csv). These are the inbox-routes
// cases that ask it, with the TS's scenarios and expected values; they run once the route lands.
const NEW_PAGE = "/inkorg";
const WORKSPACE = "/e/general/invoice-inbox";
type Shown =
  | "new inbox"
  | "workspace"
  | "paywall"
  | "sandbox lock"
  | "not found";
type Answer = { shown: Shown } | { to: string };

async function request(_address: string): Promise<Answer> {
  throw new PortStub("src/app/(dashboard)/e/[sector]/[slug]/page.tsx:default");
}

async function follow(
  _start: string,
): Promise<{ trail: string[]; shown: Shown }> {
  throw new PortStub("src/app/(dashboard)/e/[sector]/[slug]/page.tsx:default");
}

const BOTH = [true, false] as const;
const EVERY_CASE = BOTH.flatMap((inRollout) =>
  BOTH.flatMap((extensionExists) =>
    BOTH.flatMap((sandbox) =>
      BOTH.map((capability) => ({
        inRollout,
        extensionExists,
        sandbox,
        capability,
      })),
    ),
  ),
);

function inboxOf({
  inRollout,
  extensionExists,
  sandbox,
}: (typeof EVERY_CASE)[number]): { address: string; shown: Shown } {
  if (!extensionExists)
    return { address: inRollout ? "either" : WORKSPACE, shown: "not found" };
  if (sandbox) return { address: WORKSPACE, shown: "sandbox lock" };
  return inRollout
    ? { address: NEW_PAGE, shown: "new inbox" }
    : { address: WORKSPACE, shown: "workspace" };
}

describe.skip("the workspace address (needs_stub workspace.web.01)", () => {
  it.each(EVERY_CASE)(
    "a request for the workspace arrives after at most one redirect, at the company's inbox: %o",
    async (facts) => {
      const { trail, shown } = await follow(WORKSPACE);
      const inbox = inboxOf(facts);
      expect(trail.length).toBeLessThanOrEqual(2);
      expect(shown).toBe(inbox.shown);
      expect(trail[trail.length - 1]).toBe(
        inbox.address === "either" ? WORKSPACE : inbox.address,
      );
      expect(new Set(trail).size).toBe(trail.length);
    },
  );

  it.each(EVERY_CASE)(
    "the two addresses never redirect to each other: %o",
    async () => {
      const fromNewPage = await request(NEW_PAGE);
      const fromWorkspace = await request(WORKSPACE);
      expect("to" in fromNewPage && "to" in fromWorkspace).toBe(false);
    },
  );

  it("redirects to /inkorg for a company whose inbox is the new page", async () => {
    expect(await request(WORKSPACE)).toEqual({ to: "/inkorg" });
  });

  it("carries the document to open, the view and the way back, and drops every other parameter", async () => {
    expect(await request(`${WORKSPACE}?fokus=item-1`)).toEqual({
      to: "/inkorg?fokus=item-1",
    });
    expect(
      await request(`${WORKSPACE}?utm_source=mail&view=missing&item=item-9`),
    ).toEqual({ to: "/inkorg?view=missing" });
    expect(
      await request(
        `${WORKSPACE}?tillbaka=%2Fatt-bokfora%3Ffilter%3Datt-matcha&fokus=item-1&fokus=item-2&ref=x`,
      ),
    ).toEqual({
      to: "/inkorg?fokus=item-1&tillbaka=%2Fatt-bokfora%3Ffilter%3Datt-matcha",
    });
    expect(await follow(`${WORKSPACE}?fokus=item-1`)).toEqual({
      trail: [`${WORKSPACE}?fokus=item-1`, "/inkorg?fokus=item-1"],
      shown: "new inbox",
    });
  });

  it("still sends a signed-out visitor to the login page first", async () => {
    expect(await request(WORKSPACE)).toEqual({ to: "/login" });
  });

  it("leaves another extension's workspace where it is, and asks nothing about the inbox for it", async () => {
    expect(await request("/e/general/arcim-migration?fokus=item-1")).toEqual({
      shown: "workspace",
    });
  });

  it("the workspace opens without a capability read, on any plan, whatever its address carries", async () => {
    expect(await request(`${WORKSPACE}?fokus=item-1`)).toEqual({
      shown: "workspace",
    });
  });

  it("no company is no rollout: the workspace opens", async () => {
    expect(await request(WORKSPACE)).toEqual({ shown: "workspace" });
  });

  it("a company in the rollout that the new page sends back stays on the workspace", async () => {
    expect(await follow(NEW_PAGE)).toEqual({
      trail: [NEW_PAGE, WORKSPACE],
      shown: "sandbox lock",
    });
    expect(await follow(WORKSPACE)).toEqual({
      trail: [WORKSPACE],
      shown: "sandbox lock",
    });
  });

  it("a company in the rollout without the AI capability: the workspace leads to the new page", async () => {
    expect(await follow(WORKSPACE)).toEqual({
      trail: [WORKSPACE, NEW_PAGE],
      shown: "new inbox",
    });
  });
});
