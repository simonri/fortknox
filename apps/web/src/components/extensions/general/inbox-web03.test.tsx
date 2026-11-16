// @vitest-environment jsdom

import { TooltipProvider } from "@fortknox/ui/components/tooltip-provider";
import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import type { ReactNode } from "react";
import { IntlProvider } from "use-intl";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import sv from "@/messages/sv.json";

// The integrations_core.web.03 components that render without an unported owner: the pipeline bar, the three
// workspaces, the inbox skeleton, the Gmail door and its hunt line (ReceiptHuntStatus, ported early from web.05),
// the bulk-book dialog, the custom-domain dialog and the credit-note rail. Accounted had no tests of these
// components. The owners' stubs they read (tenancy's useBranding and useCompanySettings, documents' readsAsCredit,
// the calendar's data and PaymentCalendar) are mocked with the behavior the TS had; the router Link renders an
// anchor so the targets can be read.

const apiFetchMock = vi.hoisted(() => vi.fn());
vi.mock("@/lib/extensions/api-fetch", () => ({ apiFetch: apiFetchMock }));

const toastMock = vi.hoisted(() => vi.fn());
vi.mock("@fortknox/ui/hooks/use-toast", () => ({
  useToast: () => ({ toast: toastMock }),
  toast: toastMock,
}));

vi.mock("@tanstack/react-router", () => ({
  Link: ({
    to,
    hash,
    children,
    className,
  }: {
    to: string;
    hash?: string;
    children: ReactNode;
    className?: string;
  }) => (
    <a href={hash ? `${to}#${hash}` : to} className={className}>
      {children}
    </a>
  ),
}));

const companyRole = vi.hoisted(() => ({ role: "owner" as string }));
vi.mock("@/contexts/CompanyContext", () => ({
  useCompany: () => ({
    company: { id: "co-1", name: "AB" },
    role: companyRole.role,
  }),
}));
vi.mock("@/lib/branding/brand-context", () => ({
  useBranding: () => ({ appName: "Fortknox" }),
}));
const settings = vi.hoisted(() => ({ dimensions_enabled: false }));
vi.mock("@/lib/reference-data/hooks", () => ({
  useCompanySettings: () => ({
    settings,
    isLoading: false,
    error: false,
    updateSettings: () => {},
    refetch: async () => {},
  }),
}));
vi.mock("@/lib/documents/inbox-kind", () => ({
  // documents.api.03 readsAsCredit, as the TS wrote it.
  readsAsCredit: (
    extracted: {
      totals?: { subtotal?: unknown; vatAmount?: unknown; total?: unknown };
    } | null,
    options: { labelled: boolean },
  ) => {
    const isNegative = (v: unknown) =>
      typeof v === "number" && Number.isFinite(v) && v < 0;
    const totals = extracted?.totals;
    if (!totals) return false;
    if (isNegative(totals.subtotal) || isNegative(totals.vatAmount))
      return true;
    return options.labelled && isNegative(totals.total);
  },
}));
const calendarData = vi.hoisted(() => ({
  listCalendarInvoices: vi.fn(),
  listCalendarDeadlines: vi.fn(),
  listCalendarCustomers: vi.fn(),
  insertDeadline: vi.fn(),
  updateDeadlineCompletion: vi.fn(),
}));
vi.mock("@/extensions/general/calendar/lib/workspace-data", () => calendarData);
const calendarProps = vi.hoisted(() => ({
  last: null as null | Record<string, unknown>,
}));
vi.mock("@/extensions/general/calendar/components/PaymentCalendar", () => ({
  PaymentCalendar: (props: Record<string, unknown>) => {
    calendarProps.last = props;
    return (
      <div data-testid="payment-calendar">
        {(props.invoices as unknown[]).length}/
        {(props.deadlines as unknown[]).length}/
        {(props.customers as unknown[]).length}
      </div>
    );
  },
}));

const { InboxPipeline, INBOX_PIPE_STAGES } = await import("./InboxPipeline");
const { default: CloudBackupWorkspace } = await import(
  "./CloudBackupWorkspace"
);
const { default: EnableBankingWorkspace } = await import(
  "./EnableBankingWorkspace"
);
const { default: CalendarWorkspace } = await import("./CalendarWorkspace");
const { default: InvoiceInboxSkeleton } = await import(
  "./InvoiceInboxSkeleton"
);
const { ReceiptHuntStatus } = await import("./ReceiptHuntStatus");
const { InboxMailDoor } = await import("./InboxMailDoor");
const { default: BulkBookInboxDialog } = await import("./BulkBookInboxDialog");
const { default: InboxCustomDomainDialog } = await import(
  "./InboxCustomDomainDialog"
);
const { InboxCreditNotePanel } = await import("./InboxCreditNotePanel");
const { WORKSPACES } = await import(
  "@/lib/extensions/_generated/workspace-map"
);

function intl(node: ReactNode) {
  return (
    <IntlProvider locale="sv" messages={sv} timeZone="Europe/Stockholm">
      <TooltipProvider>{node}</TooltipProvider>
    </IntlProvider>
  );
}

function json(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "content-type": "application/json" },
  });
}

const WS_PROPS = { userId: "u-1" };

beforeEach(() => {
  apiFetchMock.mockReset();
  toastMock.mockReset();
  companyRole.role = "owner";
  settings.dimensions_enabled = false;
});
afterEach(() => cleanup());

describe("workspace map", () => {
  it("holds every general workspace, in Accounted's order (the API's _WORKSPACE_KEYS_ALL)", () => {
    expect(Object.keys(WORKSPACES)).toEqual([
      "general/calendar",
      "general/enable-banking",
      "general/arcim-migration",
      // integrations_core.web.05
      "general/tic",
      "general/cloud-backup",
      // integrations_core.web.04
      "general/invoice-inbox",
      // integrations_core.web.05: written when a config enables it
      "general/push-notifications",
    ]);
  });
});

describe("InboxPipeline", () => {
  it("renders the five stages with their counts, '–' for zero and the auto marker", () => {
    const onSelect = vi.fn();
    render(
      intl(
        <InboxPipeline
          counts={{ missing: 2, incoming: 0, parsed: 3, matched: 1, booked: 0 }}
          active="parsed"
          onSelect={onSelect}
        />,
      ),
    );
    expect(INBOX_PIPE_STAGES).toEqual([
      "missing",
      "incoming",
      "parsed",
      "matched",
      "booked",
    ]);
    const list = screen.getByRole("tablist", { name: "Steg i flödet" });
    const tabs = screen.getAllByRole("tab");
    expect(tabs.map((t) => t.textContent)).toEqual([
      "Saknas2",
      "Inkommetauto–",
      "Tolkatauto3",
      "Matchat1",
      "Bokfört–",
    ]);
    expect(list).toBeTruthy();
    expect(tabs[2]?.getAttribute("aria-selected")).toBe("true");
    expect(tabs[0]?.getAttribute("aria-selected")).toBe("false");
    // A missing count above zero reads in the warning tone.
    expect(tabs[0]?.querySelector(".text-warning")?.textContent).toBe("2");
    fireEvent.click(tabs[3] as HTMLElement);
    expect(onSelect).toHaveBeenCalledWith("matched");
  });

  it("keeps missing in the foreground tone when nothing is missing", () => {
    render(
      intl(
        <InboxPipeline
          counts={{ missing: 0, incoming: 0, parsed: 0, matched: 0, booked: 0 }}
          active={null}
          onSelect={() => {}}
        />,
      ),
    );
    expect(document.querySelector(".text-warning")).toBeNull();
  });
});

describe("pointer workspaces", () => {
  it("CloudBackupWorkspace points at the import page's cloud backup section", () => {
    render(<CloudBackupWorkspace {...WS_PROPS} />);
    expect(screen.getByText("Molnsynkronisering")).toBeTruthy();
    expect(
      screen
        .getByRole("link", { name: "Gå till säkerhetskopiering" })
        .getAttribute("href"),
    ).toBe("/import#cloud-backup");
  });

  it("EnableBankingWorkspace points at the banking settings", () => {
    render(<EnableBankingWorkspace {...WS_PROPS} />);
    expect(screen.getByText("Bankintegration (PSD2)")).toBeTruthy();
    expect(
      screen
        .getByRole("link", { name: "Gå till bankinställningar" })
        .getAttribute("href"),
    ).toBe("/settings/banking");
  });
});

describe("InvoiceInboxSkeleton", () => {
  it("renders the list pane's seven placeholder rows", () => {
    const { container } = render(<InvoiceInboxSkeleton />);
    expect(container.querySelectorAll("ul > li")).toHaveLength(7);
  });
});

describe("CalendarWorkspace", () => {
  it("loads invoices, deadlines and customers and hands them to the calendar", async () => {
    calendarData.listCalendarInvoices.mockResolvedValue([{ id: "i1" }]);
    calendarData.listCalendarDeadlines.mockResolvedValue([
      { id: "d1", is_completed: false },
      { id: "d2", is_completed: true },
    ]);
    calendarData.listCalendarCustomers.mockResolvedValue([]);
    render(<CalendarWorkspace {...WS_PROPS} />);
    expect((await screen.findByTestId("payment-calendar")).textContent).toBe(
      "1/2/0",
    );
    expect(toastMock).not.toHaveBeenCalled();
  });

  it("toasts 'Kunde inte hämta data' when a read fails and still renders the calendar", async () => {
    calendarData.listCalendarInvoices.mockRejectedValue(new Error("boom"));
    render(<CalendarWorkspace {...WS_PROPS} />);
    expect((await screen.findByTestId("payment-calendar")).textContent).toBe(
      "0/0/0",
    );
    expect(toastMock).toHaveBeenCalledWith({
      title: "Kunde inte hämta data",
      variant: "destructive",
    });
  });

  it("toggles a deadline's completion and refetches", async () => {
    calendarData.listCalendarInvoices.mockResolvedValue([]);
    calendarData.listCalendarDeadlines.mockResolvedValue([]);
    calendarData.listCalendarCustomers.mockResolvedValue([]);
    calendarData.updateDeadlineCompletion.mockResolvedValue(undefined);
    render(<CalendarWorkspace {...WS_PROPS} />);
    await screen.findByTestId("payment-calendar");
    const toggle = calendarProps.last?.onDeadlineToggle as (
      d: unknown,
    ) => Promise<void>;
    await act(() => toggle({ id: "d1", is_completed: true }));
    expect(calendarData.updateDeadlineCompletion).toHaveBeenCalledWith("d1", {
      is_completed: false,
      completed_at: null,
    });
    expect(toastMock).toHaveBeenCalledWith({ title: "Markerad som ej klar" });
    await waitFor(() =>
      expect(calendarData.listCalendarInvoices).toHaveBeenCalledTimes(2),
    );
  });

  it("creating a deadline that fails toasts and rethrows to the form", async () => {
    calendarData.listCalendarInvoices.mockResolvedValue([]);
    calendarData.listCalendarDeadlines.mockResolvedValue([]);
    calendarData.listCalendarCustomers.mockResolvedValue([]);
    const failure = new Error("nope");
    calendarData.insertDeadline.mockRejectedValue(failure);
    render(<CalendarWorkspace {...WS_PROPS} />);
    await screen.findByTestId("payment-calendar");
    const create = calendarProps.last?.onDeadlineCreate as (
      d: unknown,
    ) => Promise<void>;
    await expect(create({ title: "Moms" })).rejects.toBe(failure);
    expect(toastMock).toHaveBeenCalledWith({
      title: "Kunde inte skapa deadline",
      variant: "destructive",
    });
  });
});

const idleHunt = {
  hunt: vi.fn(async () => {}),
  stop: vi.fn(),
  hunting: false,
  stopping: false,
  progress: null,
  result: null,
};

describe("ReceiptHuntStatus", () => {
  it("says the run started, then how many were fetched while it runs", () => {
    const { rerender } = render(
      intl(<ReceiptHuntStatus hunt={{ ...idleHunt, hunting: true }} />),
    );
    expect(screen.getByRole("status").textContent).toBe(
      "Letar i mejlen. En omgång kan ta ett par minuter.",
    );
    rerender(
      intl(
        <ReceiptHuntStatus
          hunt={{
            ...idleHunt,
            hunting: true,
            progress: { fetched: 2 } as never,
          }}
        />,
      ),
    );
    expect(screen.getByRole("status").textContent).toBe(
      "Letar vidare. 2 underlag hämtade hittills.",
    );
  });

  it("links to billing when the company lacks the AI capability", () => {
    render(intl(<ReceiptHuntStatus hunt={idleHunt} blocked />));
    expect(screen.getByRole("status").textContent).toBe(
      "Att leta i mejlen kräver ett abonnemang. Uppgradera",
    );
    expect(
      screen.getByRole("link", { name: "Uppgradera" }).getAttribute("href"),
    ).toBe("/settings/billing");
  });

  it("reports a finished run and a busy one in the attention tone", () => {
    const { rerender } = render(
      intl(
        <ReceiptHuntStatus
          hunt={{
            ...idleHunt,
            result: { kind: "finished", fetched: 1, proposed: 0, remaining: 3 },
          }}
        />,
      ),
    );
    const status = screen.getByRole("status");
    expect(status.textContent).toBe(
      "1 underlag hämtat. 3 köp kvar att leta efter.",
    );
    expect(status.className).not.toContain("text-attn");
    rerender(
      intl(
        <ReceiptHuntStatus
          hunt={{
            ...idleHunt,
            result: { kind: "busy", fetched: 0, proposed: 0 },
          }}
        />,
      ),
    );
    expect(screen.getByRole("status").textContent).toBe(
      "Kvittojakten letar redan i det här företaget. Vänta tills den är klar.",
    );
    expect(screen.getByRole("status").className).toContain("text-attn");
    rerender(
      intl(
        <ReceiptHuntStatus
          hunt={{
            ...idleHunt,
            result: { kind: "finished", fetched: 0, proposed: 0, remaining: 0 },
          }}
        />,
      ),
    );
    expect(screen.getByRole("status").textContent).toBe(
      "Inga nya underlag i mejlen.",
    );
  });
});

describe("InboxMailDoor", () => {
  const view = (connections: unknown[]) =>
    ({ connections, configured: true, connectEnabled: true }) as never;

  it("without a mailbox says it is not connected and links to connect", () => {
    render(intl(<InboxMailDoor view={view([])} hunt={idleHunt} hasAi />));
    expect(screen.getByText("Inte kopplad")).toBeTruthy();
    expect(
      screen
        .getByRole("link", {
          name: "Koppla Gmail under Inställningar > Kopplingar > Gmail",
        })
        .getAttribute("href"),
    ).toBe("/settings/mail");
    expect(screen.queryByRole("button")).toBeNull();
  });

  it("lists mailboxes, links a reconnect, and searches only with an active mailbox and AI", () => {
    const connections = [
      {
        id: "c1",
        provider: "gmail",
        emailAddress: "a@example.se",
        scopeLabel: null,
        status: "active",
        lastSearchedAt: null,
        lastErrorCode: null,
      },
      {
        id: "c2",
        provider: "gmail",
        emailAddress: "b@example.se",
        scopeLabel: null,
        status: "needs_reconsent",
        lastSearchedAt: null,
        lastErrorCode: null,
      },
    ];
    const hunt = { ...idleHunt, hunt: vi.fn(async () => {}) };
    const { rerender } = render(
      intl(<InboxMailDoor view={view(connections)} hunt={hunt} hasAi />),
    );
    expect(screen.getByText("a@example.se")).toBeTruthy();
    expect(screen.getByText("Inte genomsökt än")).toBeTruthy();
    expect(
      screen
        .getByRole("link", { name: "Behöver kopplas igen" })
        .getAttribute("href"),
    ).toBe("/settings/mail");
    const button = screen.getByRole("button", { name: "Leta i mejlen" });
    fireEvent.click(button);
    expect(hunt.hunt).toHaveBeenCalledTimes(1);
    rerender(
      intl(
        <InboxMailDoor view={view(connections)} hunt={hunt} hasAi={false} />,
      ),
    );
    expect(
      (
        screen.getByRole("button", {
          name: "Leta i mejlen",
        }) as HTMLButtonElement
      ).disabled,
    ).toBe(true);
    rerender(
      intl(<InboxMailDoor view={view([connections[1]])} hunt={hunt} hasAi />),
    );
    expect(
      (
        screen.getByRole("button", {
          name: "Leta i mejlen",
        }) as HTMLButtonElement
      ).disabled,
    ).toBe(true);
  });
});

describe("BulkBookInboxDialog", () => {
  const item = (over: Record<string, unknown>) => ({
    id: "x",
    matched_transaction_id: null,
    created_journal_entry_id: null,
    created_supplier_invoice_id: null,
    matched_transaction_journal_entry_id: null,
    extracted_data: null,
    ...over,
  });

  it("counts only bookable items and says why the rest are skipped", () => {
    render(
      intl(
        <BulkBookInboxDialog
          open
          onOpenChange={() => {}}
          onSuccess={() => {}}
          items={[
            item({ id: "a", matched_transaction_id: "t1" }),
            item({ id: "b" }),
            item({
              id: "c",
              matched_transaction_id: "t3",
              created_journal_entry_id: "je",
            }),
            item({
              id: "d",
              matched_transaction_id: "t4",
              matched_transaction_journal_entry_id: "je2",
            }),
          ]}
        />,
      ),
    );
    expect(
      screen.getByRole("heading", { name: "Bokför 1 underlag" }),
    ).toBeTruthy();
    expect(
      screen.getByText(
        "Hoppas över: 1 saknar matchad transaktion · 2 redan bokförda.",
      ),
    ).toBeTruthy();
    // No category yet: the submit stays disabled.
    expect(
      (
        screen.getByRole("button", {
          name: "Bokför 1 underlag",
        }) as HTMLButtonElement
      ).disabled,
    ).toBe(true);
  });

  it("splits the underlag total per currency", () => {
    render(
      intl(
        <BulkBookInboxDialog
          open
          onOpenChange={() => {}}
          onSuccess={() => {}}
          items={[
            item({
              id: "a",
              matched_transaction_id: "t1",
              extracted_data: {
                invoice: { currency: "SEK" },
                totals: { total: 100 },
              },
            }),
            item({
              id: "b",
              matched_transaction_id: "t2",
              extracted_data: {
                invoice: { currency: "EUR" },
                totals: { total: 50 },
              },
            }),
          ]}
        />,
      ),
    );
    expect(screen.getByText("Summa per valuta")).toBeTruthy();
    expect(screen.getByText("SEK")).toBeTruthy();
    expect(screen.getByText("EUR")).toBeTruthy();
  });
});

describe("InboxCustomDomainDialog", () => {
  const domain = {
    id: "dom-1",
    company_id: "co-1",
    domain: "faktura.bolag.se",
    status: "pending",
    resend_domain_id: "r1",
    dns_records: [
      {
        record: "MX",
        name: "faktura.bolag.se",
        value: "inbound.example",
        type: "MX",
        ttl: "Auto",
        status: "pending",
        priority: 10,
      },
    ],
    verified_at: null,
    last_checked_at: null,
    created_at: "",
    updated_at: "",
  };

  it("reads the domain from the API and lists the DNS records to publish", async () => {
    apiFetchMock.mockResolvedValue(json({ data: domain }));
    render(intl(<InboxCustomDomainDialog open onOpenChange={() => {}} />));
    expect(await screen.findByText("inbound.example")).toBeTruthy();
    expect(apiFetchMock).toHaveBeenCalledWith(
      "/extensions/ext/invoice-inbox/inbox/domain",
    );
    expect(screen.getByText("Väntar på DNS")).toBeTruthy();
  });

  it("claims a domain with the typed name and toasts the success", async () => {
    apiFetchMock
      .mockResolvedValueOnce(json({ data: null }))
      .mockResolvedValueOnce(json({ data: domain }));
    render(intl(<InboxCustomDomainDialog open onOpenChange={() => {}} />));
    const input = await screen.findByPlaceholderText("faktura.dittbolag.se");
    fireEvent.change(input, { target: { value: "faktura.bolag.se" } });
    fireEvent.click(screen.getByRole("button", { name: "Lägg till" }));
    await waitFor(() =>
      expect(toastMock).toHaveBeenCalledWith(
        expect.objectContaining({ title: "Domän tillagd" }),
      ),
    );
    expect(apiFetchMock).toHaveBeenLastCalledWith(
      "/extensions/ext/invoice-inbox/inbox/domain",
      {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ domain: "faktura.bolag.se" }),
      },
    );
  });

  it("offers a retry when the read fails, and no claim to a member", async () => {
    apiFetchMock.mockResolvedValueOnce(json({ error: "x" }, 500));
    render(intl(<InboxCustomDomainDialog open onOpenChange={() => {}} />));
    expect(
      await screen.findByText("Kunde inte läsa in domäninställningen."),
    ).toBeTruthy();
    cleanup();
    companyRole.role = "member";
    apiFetchMock.mockResolvedValueOnce(json({ data: null }));
    render(intl(<InboxCustomDomainDialog open onOpenChange={() => {}} />));
    expect(
      await screen.findByText(
        "Endast en administratör eller ägare kan lägga till en domän.",
      ),
    ).toBeTruthy();
  });
});

describe("InboxCreditNotePanel", () => {
  const invoice = {
    supplier_invoice_id: "si-1",
    supplier_invoice_number: "F-100",
    arrival_number: 7,
    supplier_id: "s-1",
    supplier_name: "Leverantör AB",
    invoice_date: "2026-10-01",
    status: "registered",
    currency: "SEK",
    total: 1250,
  };

  it("names the matched invoice and offers to credit it", async () => {
    apiFetchMock.mockResolvedValueOnce(
      json({
        data: {
          credit_target: {
            status: "matched",
            matched_on: "invoice_number",
            invoice,
            candidates: [],
            credit_total: 1250,
          },
        },
      }),
    );
    render(
      intl(
        <InboxCreditNotePanel
          itemId="item-1"
          extracted={{ totals: { total: 1250 } }}
          onCredited={() => {}}
          onFieldsUpdated={() => {}}
        />,
      ),
    );
    expect(
      await screen.findByRole("button", { name: "Kreditera faktura F-100" }),
    ).toBeTruthy();
    expect(apiFetchMock).toHaveBeenCalledWith(
      "/extensions/ext/invoice-inbox/items/item-1/credit-target",
    );
    expect(screen.getByText("Det är ingen kreditfaktura")).toBeTruthy();
  });

  it("shows the negative-amount hint instead of the way out, and the failure line", async () => {
    apiFetchMock.mockResolvedValueOnce(json({ error: "x" }, 500));
    render(
      intl(
        <InboxCreditNotePanel
          itemId="item-1"
          extracted={{ totals: { subtotal: -100, total: -125 } }}
          onCredited={() => {}}
          onFieldsUpdated={() => {}}
        />,
      ),
    );
    expect(
      await screen.findByText("Kunde inte ta fram fakturan som krediteras."),
    ).toBeTruthy();
    expect(
      screen.getByText(
        "Beloppen är negativa: rätta dem bland fälten om det är en vanlig faktura.",
      ),
    ).toBeTruthy();
  });

  it("'not a credit note' patches the reading and hands back the new one", async () => {
    apiFetchMock
      .mockResolvedValueOnce(
        json({
          data: {
            credit_target: {
              status: "none",
              matched_on: null,
              invoice: null,
              candidates: [],
              credit_total: null,
            },
          },
        }),
      )
      .mockResolvedValueOnce(
        json({
          data: { extracted_data: { documentKind: "supplier_invoice" } },
        }),
      );
    const onFieldsUpdated = vi.fn();
    render(
      intl(
        <InboxCreditNotePanel
          itemId="item-1"
          extracted={null}
          onCredited={() => {}}
          onFieldsUpdated={onFieldsUpdated}
        />,
      ),
    );
    await screen.findByText(sv.inbox_workspace.credit_note_none);
    fireEvent.click(
      screen.getByRole("button", { name: "Det är ingen kreditfaktura" }),
    );
    await waitFor(() =>
      expect(onFieldsUpdated).toHaveBeenCalledWith({
        documentKind: "supplier_invoice",
      }),
    );
    expect(apiFetchMock).toHaveBeenLastCalledWith(
      "/extensions/ext/invoice-inbox/items/item-1/fields",
      {
        method: "PATCH",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ documentKind: "supplier_invoice" }),
      },
    );
  });
});
