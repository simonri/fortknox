// @vitest-environment jsdom
/**
 * parties.web.04 (Accounted has no component test for these): the counterparty's open items, the Kvitta dialog and
 * the "also a supplier" line, against the API mocked at apiFetch.
 */
import {
  createMemoryHistory,
  createRootRoute,
  createRouter,
  RouterProvider,
} from "@tanstack/react-router";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import type { ReactElement } from "react";
import { IntlProvider } from "use-intl";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type {
  CounterpartyPayable,
  CounterpartyReceivable,
} from "@/lib/invoices/counterparty-setoff/open-items";
import type { Dossier } from "@/lib/parties/register";
import sv from "@/messages/sv.json";
import { CounterpartyOpenItems } from "./CounterpartyOpenItems";
import { CounterpartyRoleLink } from "./CounterpartyRoleLink";
import type {
  CounterpartyOpenItems as OpenItems,
  SetoffPreview,
} from "./counterparty-client";
import { regionName } from "./region-name";
import { payableLabel } from "./SetoffDialog";

const apiFetch = vi.hoisted(() => vi.fn());
const toast = vi.hoisted(() => vi.fn());
vi.mock("@/lib/extensions/api-fetch", () => ({ apiFetch }));
vi.mock("@fortknox/ui/hooks/use-toast", () => ({
  useToast: () => ({ toast }),
}));

const intl = (ui: ReactElement) => (
  <IntlProvider locale="sv" messages={sv} timeZone="Europe/Stockholm">
    {ui}
  </IntlProvider>
);
const text = (node: Element | null) =>
  (node?.textContent ?? "").replace(/\s/g, " ");

const receivable: CounterpartyReceivable = {
  invoice_id: "i1",
  customer_id: "c1",
  number: "1001",
  invoice_date: "2026-11-01",
  due_date: null,
  currency: "SEK",
  total: 5000,
  remaining_amount: 5000,
  status: "sent",
  setoff_eligible: true,
  ineligible_reason: null,
};
const payable: CounterpartyPayable = {
  supplier_invoice_id: "s1",
  supplier_id: "sup1",
  number: null,
  arrival_number: 7,
  invoice_date: "2026-11-02",
  due_date: null,
  currency: "SEK",
  total: 1388.5,
  remaining_amount: 1388.5,
  status: "approved",
  setoff_eligible: true,
  ineligible_reason: null,
};
const balance: OpenItems = {
  party: { party_id: "p1", name: "Kontorsvaror AB", org_number: null },
  customers: [{ customer_id: "c1", name: "Kontorsvaror AB" }],
  suppliers: [{ supplier_id: "sup1", name: "Kontorsvaror AB" }],
  receivables: [
    receivable,
    {
      ...receivable,
      invoice_id: "i2",
      number: "1002",
      setoff_eligible: false,
      ineligible_reason: "collection_open",
    },
  ],
  payables: [payable],
  totals: [
    {
      currency: "SEK",
      receivable: 10000,
      payable: 1388.5,
      net: 8611.5,
      direction: "they_pay",
    },
  ],
  setoffs: [],
  setoff_enabled: true,
};
const preview: SetoffPreview = {
  amount: 1388.5,
  setoff_date: "2026-12-22",
  invoice: {
    number: "1001",
    remaining_after: 3611.5,
    status_after: "partially_paid",
  },
  supplier_invoice: {
    number: null,
    arrival_number: 7,
    remaining_after: 0,
    status_after: "paid",
  },
  net: { direction: "they_pay", amount: 3611.5 },
  lines: [
    { account_number: "2440", debit_amount: 1388.5, credit_amount: 0 },
    { account_number: "1510", debit_amount: 0, credit_amount: 1388.5 },
  ],
};

const json = (body: unknown, status = 200) =>
  new Response(JSON.stringify(body), { status });
let openItems: () => Response;
let setoff: (body: Record<string, unknown>) => Response;
const posts = () =>
  apiFetch.mock.calls
    .filter(([path]) => (path as string).endsWith("/setoffs"))
    .map(([, init]) => JSON.parse(init.body as string));

beforeEach(() => {
  openItems = () => json({ data: balance });
  setoff = (body) =>
    body.dry_run
      ? json({ data: preview })
      : json({ data: { setoff_id: "x" }, warnings: [] }, 201);
  toast.mockReset();
  apiFetch.mockReset();
  apiFetch.mockImplementation(async (path: string, init?: RequestInit) => {
    if (path === "/parties/p%2F1/open-items") return openItems();
    // The surviving party's id from the answer, not the one the dossier was opened for.
    if (path === "/parties/p1/setoffs" && init?.method === "POST")
      return setoff(JSON.parse(init.body as string));
    return json({}, 404);
  });
});
afterEach(cleanup);

const showItems = (canWrite = true, onChanged?: () => void) =>
  render(
    intl(
      <CounterpartyOpenItems
        partyId="p/1"
        canWrite={canWrite}
        reloadKey={0}
        onChanged={onChanged}
      />,
    ),
  );

describe("CounterpartyOpenItems", () => {
  it("shows the net, both sides, and why an invoice cannot be set off", async () => {
    const { container } = showItems();
    await screen.findByText("Öppna poster");
    expect(text(container)).toContain("Kontorsvaror AB betalar netto 8 611,50");
    expect(text(container)).toContain("1002 · hos inkasso");
    expect(text(container)).toContain("ankomstnr 7");
    expect(screen.getByRole("button", { name: "Kvitta" })).toBeTruthy();
  });

  it.each([
    ["a viewer", false, balance],
    ["the switch off", true, { ...balance, setoff_enabled: false }],
    [
      "nothing eligible on one side",
      true,
      {
        ...balance,
        payables: [{ ...payable, setoff_eligible: false }],
      },
    ],
  ])("offers no Kvitta with %s", async (_case, canWrite, items) => {
    openItems = () => json({ data: items });
    showItems(canWrite);
    await screen.findByText("Öppna poster");
    expect(screen.queryByRole("button", { name: "Kvitta" })).toBeNull();
  });

  it("is nothing for a counterparty with one role, or when the read fails", async () => {
    openItems = () => json({ data: { ...balance, suppliers: [] } });
    const one = showItems();
    await waitFor(() => expect(one.container.innerHTML).toBe(""));
    cleanup();
    openItems = () => json({ error: { code: "INTERNAL_ERROR" } }, 501);
    const failed = showItems();
    await waitFor(() => expect(failed.container.innerHTML).toBe(""));
  });

  it("keeps the history of a counterparty with one role left", async () => {
    openItems = () =>
      json({
        data: {
          ...balance,
          suppliers: [],
          receivables: [],
          payables: [],
          totals: [],
          setoffs: [
            {
              setoff_id: "x",
              setoff_date: "2026-11-03",
              amount: 100,
              status: "reversed",
              invoice_id: "i1",
              supplier_invoice_id: "s1",
              journal_entry_id: "j1",
              note: null,
            },
          ],
        },
      });
    const { container } = showItems();
    await screen.findByText("Kvittningar");
    expect(text(container)).toContain("Inga öppna fakturor.");
    expect(text(container)).toContain("Kvittning · återförd");
  });
});

describe("SetoffDialog", () => {
  const openDialog = async (onChanged?: () => void) => {
    showItems(true, onChanged);
    fireEvent.click(await screen.findByRole("button", { name: "Kvitta" }));
    return screen.findByRole("dialog");
  };
  const book = () =>
    screen.getByRole("button", {
      name: "Bokför kvittningen",
    }) as HTMLButtonElement;

  it("previews the smaller remaining amount, then books it and reloads", async () => {
    const onChanged = vi.fn();
    const dialog = await openDialog(onChanged);
    const amount = screen.getByLabelText("Belopp att kvitta");
    expect((amount as HTMLInputElement).value).toBe("1388,5");
    // Only the eligible invoice is offered.
    expect(
      screen.getByLabelText("Kundfaktura").querySelectorAll("option"),
    ).toHaveLength(1);

    await waitFor(() => expect(book().disabled).toBe(false));
    expect(posts()).toHaveLength(1);
    expect(posts()[0]).toMatchObject({
      invoice_id: "i1",
      supplier_invoice_id: "s1",
      amount: 1388.5,
      dry_run: true,
    });
    expect(text(dialog)).toContain("Kundfaktura 1001 får 3 611,50");
    expect(text(dialog)).toContain(
      "Leverantörsfaktura ankomstnr 7 blir betald.",
    );
    expect(text(dialog)).toContain("24401 388,50");

    fireEvent.change(screen.getByLabelText(/Grund för kvittningen/), {
      target: { value: "  Avtal 12  " },
    });
    fireEvent.click(book());
    await waitFor(() => expect(onChanged).toHaveBeenCalledTimes(1));
    const booked = posts().at(-1);
    expect(booked).toMatchObject({ amount: 1388.5, note: "Avtal 12" });
    expect(booked.dry_run).toBeUndefined();
    expect(toast).toHaveBeenCalledWith(
      expect.objectContaining({ title: "Kvittningen är bokförd" }),
    );
    expect(screen.queryByRole("dialog")).toBeNull();
  });

  it("shows the server's reason and refuses to book when the preview is refused", async () => {
    setoff = () =>
      json({ error: { code: "X", message: "Perioden är låst." } }, 409);
    await openDialog();
    expect(await screen.findByText("Perioden är låst.")).toBeTruthy();
    expect(book().disabled).toBe(true);
  });

  it("previews a changed amount again, and never one that is not above zero", async () => {
    await openDialog();
    await waitFor(() => expect(book().disabled).toBe(false));
    const amount = screen.getByLabelText("Belopp att kvitta");
    fireEvent.change(amount, { target: { value: "500,25" } });
    expect(book().disabled).toBe(true);
    await waitFor(() => expect(posts()).toHaveLength(2));
    expect(posts()[1]).toMatchObject({ amount: 500.25, dry_run: true });
    await waitFor(() => expect(book().disabled).toBe(false));
    fireEvent.change(amount, { target: { value: "0" } });
    expect(book().disabled).toBe(true);
    expect(posts()).toHaveLength(2);
  });

  it("keeps the dialog open when the booking is refused", async () => {
    setoff = (body) =>
      body.dry_run
        ? json({ data: preview })
        : json({ error: { message: "Redan betald." } }, 409);
    await openDialog();
    await waitFor(() => expect(book().disabled).toBe(false));
    fireEvent.click(book());
    await waitFor(() =>
      expect(toast).toHaveBeenCalledWith({
        title: "Kvittningen kunde inte bokföras",
        description: "Redan betald.",
        variant: "destructive",
      }),
    );
    expect(screen.getByRole("dialog")).toBeTruthy();
  });
});

describe("CounterpartyRoleLink", () => {
  const dossier = (supplierId: string | null) =>
    ({
      party: { roles: { customerId: "c1", supplierId } },
    }) as unknown as Dossier;
  const showLink = (role: "customer" | "supplier", supplierId: string | null) =>
    render(
      intl(
        <RouterProvider
          router={
            createRouter({
              routeTree: createRootRoute({
                component: () => (
                  <div data-testid="root">
                    <CounterpartyRoleLink
                      partyId="p/1"
                      dossier={dossier(supplierId)}
                      role={role}
                    />
                  </div>
                ),
              }),
              history: createMemoryHistory({ initialEntries: ["/"] }),
            }) as never
          }
        />,
      ),
    );

  it("names the other role, the net, and links to the dossier", async () => {
    showLink("customer", "sup1");
    const link = await screen.findByRole("link", { name: "Visa motpart" });
    expect(link.getAttribute("href")).toBe("/parties?party=p%2F1");
    const root = screen.getByTestId("root");
    await waitFor(() =>
      expect(text(root)).toContain(
        "Även leverantör · Kontorsvaror AB betalar netto 8 611,50",
      ),
    );
    cleanup();
    showLink("supplier", "sup1");
    expect(await screen.findByText(/Även kund/)).toBeTruthy();
  });

  it("is nothing, and reads nothing, for a counterparty with one role", async () => {
    showLink("customer", null);
    expect((await screen.findByTestId("root")).innerHTML).toBe("");
    expect(apiFetch).not.toHaveBeenCalled();
  });
});

describe("labels", () => {
  it("names a supplier invoice by its number, else its arrival number", () => {
    expect(payableLabel({ number: "F-9", arrival_number: 7 }, "nr")).toBe(
      "F-9",
    );
    expect(payableLabel({ number: null, arrival_number: 7 }, "nr")).toBe(
      "nr 7",
    );
    expect(payableLabel({ number: null, arrival_number: null }, "nr")).toBe("");
  });

  it("names a region in the locale, else keeps the code", () => {
    expect(regionName("DE", "sv")).toBe("Tyskland");
    expect(regionName("not a code", "sv")).toBe("not a code");
  });
});
