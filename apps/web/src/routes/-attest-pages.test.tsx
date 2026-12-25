// @vitest-environment jsdom
import { QueryClientProvider } from "@tanstack/react-query";
import {
  createMemoryHistory,
  createRootRoute,
  createRoute,
  createRouter,
  type RouteComponent,
  RouterProvider,
} from "@tanstack/react-router";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import { IntlProvider } from "use-intl";
import { afterEach, describe, expect, it, vi } from "vitest";
import en from "@/messages/en.json";
import sv from "@/messages/sv.json";
import { makeQueryClient } from "@/providers/react-query";
import { Route as LinkRoute } from "@/routes/attest/$token";
import { Route as BatchRoute } from "@/routes/attest/lista/$token";
import { routeTree } from "@/routeTree.gen";

/**
 * purchasing.web.05 (no Accounted test renders these pages): the attest mails' links without a login. Accounted
 * resolved the token in a server component; here the page reads GET /attest/{token} or /attest/lista/{token}.
 */

const apiFetch = vi.hoisted(() => vi.fn());
vi.mock("@/lib/extensions/api-fetch", () => ({ apiFetch }));

window.scrollTo = () => {};

const json = (body: unknown, status = 200) =>
  new Response(JSON.stringify(body), { status });

function open(path: string) {
  const root = createRootRoute({
    errorComponent: () => <p>Något gick fel</p>,
  });
  const at = (url: "/attest/$token" | "/attest/lista/$token") =>
    createRoute({
      getParentRoute: () => root,
      path: url,
      component: (url === "/attest/$token" ? LinkRoute : BatchRoute).options
        .component as RouteComponent,
    });
  const router = createRouter({
    routeTree: root.addChildren([
      at("/attest/$token"),
      at("/attest/lista/$token"),
    ]),
    history: createMemoryHistory({ initialEntries: [path] }),
  });
  return render(
    <QueryClientProvider client={makeQueryClient()}>
      <IntlProvider locale="sv" messages={sv} timeZone="Europe/Stockholm">
        <RouterProvider router={router as never} />
      </IntlProvider>
    </QueryClientProvider>,
  );
}

const link = {
  company_name: "Bygg AB",
  attester_name: "Bosse Backup",
  invoice: {
    supplier_name: "Byggvaror AB",
    supplier_invoice_number: "F-1",
    arrival_number: 7,
    invoice_date: "2026-11-01",
    due_date: "2026-12-01",
    total: 30000,
    currency: "SEK",
    has_document: true,
  },
  registered_by: "Cilla",
  state: "open",
  may_approve: true,
  may_reject: true,
  reason: null,
  approved_names: [],
  remaining_names: [],
  mode: "any",
  stage: null,
  acts_for_name: null,
  expires_at: "2026-11-14T09:00:00Z",
};

const view = (id: string, extra: object = {}) => ({
  ...link.invoice,
  id,
  overdue: false,
  registered_by: null,
  state: "open",
  may_approve: true,
  may_reject: true,
  reason: null,
  stage: null,
  acts_for_name: null,
  ...extra,
});

const batch = {
  company_name: "Bygg AB",
  attester_name: "Bosse Backup",
  kind: "request",
  expires_at: "2026-11-14T09:00:00Z",
  invoices: [view("inv-1"), view("inv-2", { supplier_name: "Elfirman AB" })],
};

afterEach(() => {
  cleanup();
  apiFetch.mockReset();
  vi.restoreAllMocks();
});

const sentBody = () => {
  const call = apiFetch.mock.calls.find(([, init]) => init?.method === "POST");
  return { path: call?.[0], body: JSON.parse(call?.[1].body) };
};

describe("the attest pages' routes", () => {
  it("are public routes, outside the signed-in app, never indexed", () => {
    const router = createRouter({ routeTree });
    for (const [path, route] of [
      ["/attest/$token", LinkRoute],
      ["/attest/lista/$token", BatchRoute],
    ] as const) {
      expect(router.routesByPath[path].id).toBe(path);
      const head = route.options.head as unknown as (ctx: object) => {
        meta: object[];
      };
      expect(head({ matches: [] }).meta).toContainEqual({
        name: "robots",
        content: "noindex, nofollow",
      });
    }
  });

  it("titles the list page in the reader's language", () => {
    const head = BatchRoute.options.head as unknown as (ctx: object) => {
      meta: object[];
    };
    for (const [locale, messages] of [
      ["sv", sv],
      ["en", en],
    ] as const) {
      expect(
        head({ matches: [{ loaderData: { locale, messages } }] }).meta,
      ).toContainEqual({ title: messages.attest_batch_page.meta_title });
    }
  });
});

describe("/attest/$token", () => {
  it("says a link that opens nothing is no longer valid, with the way to sign in", async () => {
    apiFetch.mockResolvedValue(json({ error: { code: "NOT_FOUND" } }, 404));
    open("/attest/tok");
    expect(
      await screen.findByText("Länken är inte längre giltig"),
    ).toBeTruthy();
    expect(
      screen.getByRole("link", { name: "Logga in" }).getAttribute("href"),
    ).toBe("/login");
  });

  it("does not call a link used when the read failed", async () => {
    vi.spyOn(console, "error").mockImplementation(() => {});
    apiFetch.mockResolvedValue(json({}, 500));
    open("/attest/tok");
    expect(await screen.findByText("Något gick fel")).toBeTruthy();
    expect(screen.queryByText("Länken är inte längre giltig")).toBeNull();
  });

  it("approves through the token's route and opens the document on the API", async () => {
    apiFetch.mockResolvedValueOnce(json({ data: link }));
    const { container } = open("/attest/tok");
    const submit = await screen.findByRole("button", {
      name: sv.attest_link_page.submit_approve,
    });
    expect(apiFetch).toHaveBeenCalledWith("/attest/tok", { cache: "no-store" });
    expect(container.querySelector("iframe")?.getAttribute("src")).toMatch(
      /^https?:\/\/.+\/attest\/tok\/document$/,
    );
    apiFetch.mockResolvedValueOnce(
      json({
        data: { decision: "approved", attested: true, remaining_count: 0 },
      }),
    );
    fireEvent.click(submit);
    expect(
      await screen.findByText(sv.attest_link_page.done_attested_body),
    ).toBeTruthy();
    expect(sentBody()).toEqual({
      path: "/attest/tok/decision",
      body: { decision: "approve", comment: null },
    });
  });

  it("opens on Neka when the mail's reject button was used, and sends the comment", async () => {
    apiFetch.mockResolvedValueOnce(json({ data: link }));
    open("/attest/tok?beslut=neka");
    const comment = await screen.findByRole("textbox");
    fireEvent.change(comment, { target: { value: " Fel belopp " } });
    apiFetch.mockResolvedValueOnce(
      json({
        data: { decision: "rejected", attested: false, remaining_count: 0 },
      }),
    );
    fireEvent.click(
      screen.getByRole("button", { name: sv.attest_link_page.submit_reject }),
    );
    expect(
      await screen.findByText(sv.attest_link_page.done_rejected_title),
    ).toBeTruthy();
    expect(sentBody().body).toEqual({
      decision: "reject",
      comment: "Fel belopp",
    });
  });
});

describe("/attest/lista/$token", () => {
  it("says a used list link is no longer valid", async () => {
    apiFetch.mockResolvedValue(json({}, 404));
    open("/attest/lista/tok");
    expect(
      await screen.findByText(sv.attest_batch_page.gone_body),
    ).toBeTruthy();
  });

  it("approves the ticked invoices, rejects the one declined and shows how each went", async () => {
    apiFetch.mockResolvedValueOnce(json({ data: batch }));
    open("/attest/lista/tok");
    const [, declineSecond] = await screen.findAllByRole("button", {
      name: sv.attest_batch_page.reject,
    });
    fireEvent.click(declineSecond as HTMLElement);
    fireEvent.change(screen.getByRole("textbox"), {
      target: { value: "Dubblett" },
    });
    apiFetch.mockResolvedValueOnce(
      json({
        data: {
          results: [
            { invoice_id: "inv-1", ok: true, decision: "approved" },
            { invoice_id: "inv-2", ok: false, code: "INTERNAL_ERROR" },
          ],
          page: {
            ...batch,
            invoices: [
              view("inv-1", { state: "attested", may_approve: false }),
              batch.invoices[1],
            ],
          },
        },
      }),
    );
    const buttons = screen.getAllByRole("button");
    fireEvent.click(buttons[buttons.length - 1] as HTMLElement);
    expect(
      await screen.findByText(sv.attest_batch_page.done_title),
    ).toBeTruthy();
    expect(sentBody()).toEqual({
      path: "/attest/lista/tok/decisions",
      body: {
        decisions: [
          { invoice_id: "inv-1", decision: "approve" },
          { invoice_id: "inv-2", decision: "reject", comment: "Dubblett" },
        ],
      },
    });
    expect(screen.getByText(sv.attest_batch_page.state_attested)).toBeTruthy();
    // The one that failed is still open, and nothing is ticked for it again by itself.
    await waitFor(() =>
      expect(screen.getByRole("checkbox").getAttribute("aria-checked")).toBe(
        "false",
      ),
    );
  });
});
