// @vitest-environment jsdom
import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import type { AnchorHTMLAttributes, ReactElement } from "react";
import { IntlProvider } from "use-intl";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { InvoiceCollectionAvailability } from "@/components/collections/case-client";
import { usePendingCollectionsRun } from "@/components/collections/collections-run-client";
import { SendToCollectionDialog } from "@/components/collections/SendToCollectionDialog";
import { settlementsToastAction } from "@/components/collections/settlements-toast-action";
import type { CollectionReadinessView } from "@/lib/collections/invoice-collection";
import {
  bankCandidate,
  bankView,
  readinessView,
} from "@/lib/collections/readiness-fixtures";
import sv from "@/messages/sv.json";

/**
 * Fortknox-only cases (Accounted had no test that renders these invoicing.web.09 modules): what the handover dialog asks
 * before it sends and what it sends, the pending run less what was taken out, and the refused storno's way to Avräkningar.
 */

const apiFetch = vi.hoisted(() => vi.fn());
vi.mock("@/lib/extensions/api-fetch", () => ({ apiFetch }));
const toast = vi.hoisted(() => vi.fn());
vi.mock("@fortknox/ui/hooks/use-toast", () => ({
  useToast: () => ({ toast }),
}));
vi.mock("@/components/auth/HrefLink", () => ({
  Link: ({ children, ...rest }: AnchorHTMLAttributes<HTMLAnchorElement>) => (
    <a {...rest}>{children}</a>
  ),
}));
vi.mock("@/components/transactions/BankSyncNowButton", () => ({
  useBankSync: () => ({ hasBankSync: true, isBusy: false, syncAll: vi.fn() }),
}));

const json = (body: unknown, status = 200) =>
  new Response(JSON.stringify(body), { status });

beforeEach(() => {
  apiFetch.mockReset();
  toast.mockReset();
});
afterEach(cleanup);

describe("SendToCollectionDialog", () => {
  const words = {
    provider: "Acme Inkasso",
    providerOwner: "Acme Inkassos",
  };
  const t = (key: keyof typeof sv.collections) =>
    String(sv.collections[key])
      .replaceAll("{provider}", words.provider)
      .replaceAll("{number}", "1042");
  const availability = {
    start: "ready",
    enabled: true,
    capability: true,
    sandbox: false,
    obligations: false,
    displayName: "Acme Inkasso",
    markUrl: null,
    portalUrl: null,
    feeSummarySv: "Avgiften är 180 kr.",
    withdrawFreeDays: 14,
    connection: null,
  } as InvoiceCollectionAvailability;
  const onDone = vi.fn();
  const onOpenChange = vi.fn();

  function show(
    readiness: Partial<CollectionReadinessView>,
    post: () => Response = () =>
      json({ data: { case: { id: "case-1" }, registered: true } }),
    start: InvoiceCollectionAvailability["start"] = "ready",
  ) {
    apiFetch.mockImplementation(async (_path, init) =>
      init?.method === "POST"
        ? post()
        : json({ data: { readiness: readinessView(readiness) } }),
    );
    render(
      <IntlProvider locale="sv" messages={sv} timeZone="Europe/Stockholm">
        <SendToCollectionDialog
          invoiceId="inv-1"
          invoiceNumber="1042"
          currency="SEK"
          open
          onOpenChange={onOpenChange}
          availability={{ ...availability, start }}
          onDone={onDone}
        />
      </IntlProvider>,
    );
  }
  const button = (name: string) =>
    screen.findByRole<HTMLButtonElement>("button", { name });
  const reads = () =>
    apiFetch.mock.calls.filter(([, init]) => init?.method !== "POST");
  const posts = () =>
    apiFetch.mock.calls
      .filter(([, init]) => init?.method === "POST")
      .map(([path, init]) => ({ path, body: JSON.parse(init.body) }));

  beforeEach(() => {
    onDone.mockReset();
    onOpenChange.mockReset();
  });

  it("sends a clean invoice from the step the person picks, and hands the case back", async () => {
    show({});
    expect((await button(t("send_confirm_start"))).disabled).toBe(false);
    expect(screen.getByText(/^Kund AB · 1\s250 kr · förföll/)).toBeTruthy();
    fireEvent.click(screen.getAllByRole("radio")[1]!);
    fireEvent.click(await button(t("send_confirm")));
    await waitFor(() => expect(onDone).toHaveBeenCalledWith({ id: "case-1" }));
    expect(posts()).toEqual([
      {
        path: "/invoices/inv-1/collection",
        body: { start_step: "collection", expected_remaining: 1250 },
      },
    ]);
    expect(toast).toHaveBeenCalledWith({
      title: t("send_success_title"),
      description: t("send_success_body"),
    });
    expect(onOpenChange).toHaveBeenCalledWith(false);
  });

  it("waits for the attestations the facts call for and sends only those", async () => {
    show({
      deliveryAttestation: "imported",
      responseAttestation: "disputed",
      startSteps: ["reminder"],
    });
    const send = await button(t("send_confirm_start"));
    expect(send.disabled).toBe(true);
    expect(screen.queryAllByRole("radio")).toHaveLength(0);
    fireEvent.click(screen.getByLabelText(t("imported_attest")));
    expect(send.disabled).toBe(true);
    fireEvent.click(screen.getByLabelText(t("response_attest")));
    expect(send.disabled).toBe(false);
    fireEvent.click(send);
    await waitFor(() => expect(posts()).toHaveLength(1));
    expect(posts()[0]!.body).toEqual({
      start_step: "reminder",
      expected_remaining: 1250,
      imported_attested: true,
      response_attested: true,
    });
  });

  it("does not send while a bank row may be the payment, nor an invoice with a block", async () => {
    show({ bankCheck: bankView({ candidates: [bankCandidate("tx-1")] }) });
    const send = await button(t("send_confirm_start"));
    expect(send.disabled).toBe(true);
    fireEvent.click(await button(t("bank_check_dismiss")));
    expect(send.disabled).toBe(false);
    cleanup();

    show({
      eligible: false,
      blocks: [{ code: "debtor_missing_org_number" }],
    });
    expect((await button(t("send_confirm_start"))).disabled).toBe(true);
    expect(screen.getByText(t("send_checklist_heading"))).toBeTruthy();
    expect(
      screen
        .getAllByRole("link")
        .some((link) => link.getAttribute("href") === "/customers/cust-1"),
    ).toBe(true);
  });

  it("shows a refusal, and reads the invoice again when the facts changed", async () => {
    show({}, () =>
      json(
        { error: { code: "COLLECTION_REMAINING_CHANGED", message: "Ändrat" } },
        409,
      ),
    );
    fireEvent.click(await button(t("send_confirm_start")));
    await waitFor(() => expect(reads()).toHaveLength(2));
    expect(onDone).not.toHaveBeenCalled();
    expect(onOpenChange).not.toHaveBeenCalled();
  });

  it("leads to the activation, without reading the invoice or offering a send", async () => {
    show({}, undefined, "activate");
    expect(
      screen
        .getByRole("link", { name: t("activate_cta") })
        .getAttribute("href"),
    ).toBe("/settings/collections");
    expect(
      screen.queryByRole("button", { name: t("send_confirm") }),
    ).toBeNull();
    expect(apiFetch).not.toHaveBeenCalled();
  });
});

describe("usePendingCollectionsRun", () => {
  function Probe({ company, on }: { company: string | null; on: boolean }) {
    const { run } = usePendingCollectionsRun(company, on);
    return (
      <p>
        {run
          ? `${run.id}:${run.items.map((i) => i.invoice_id).join(",")}`
          : "none"}
      </p>
    );
  }
  const run = {
    data: {
      id: "op-1",
      params: { items: [{ invoice_id: "a" }, { invoice_id: "b" }] },
      removed_invoice_ids: ["b"],
    },
  };

  it("answers the run less the invoices taken out, and none again while disabled", async () => {
    apiFetch.mockImplementation(async () => json(run));
    const view = render(<Probe company="c-1" on />);
    expect(await screen.findByText("op-1:a")).toBeTruthy();
    expect(apiFetch.mock.calls[0]![0]).toBe("/collections/pending-run");
    view.rerender(<Probe company="c-1" on={false} />);
    expect(screen.getByText("none")).toBeTruthy();
  });

  it("reads nothing while disabled or without a company, and answers none on a failed read", async () => {
    apiFetch.mockImplementation(async () => json(run, 500));
    const view = render(<Probe company="c-1" on={false} />);
    view.rerender(<Probe company={null} on />);
    await Promise.resolve();
    expect(apiFetch).not.toHaveBeenCalled();
    view.rerender(<Probe company="c-1" on />);
    await waitFor(() => expect(apiFetch).toHaveBeenCalledTimes(1));
    expect(screen.getByText("none")).toBeTruthy();
  });
});

describe("settlementsToastAction", () => {
  it("leads a refused storno of a collected payment to Avräkningar, and nothing else", () => {
    const action = settlementsToastAction(
      { error: { code: "CANNOT_REVERSE_COLLECTED_PAYMENT" } },
      "Öppna Avräkningar",
    ) as unknown as ReactElement<{
      altText: string;
      children: ReactElement<{ href: string }>;
    }>;
    expect(action.props.altText).toBe("Öppna Avräkningar");
    expect(action.props.children.props.href).toBe("/invoices/settlements");
    expect(
      settlementsToastAction({ error: { code: "PERIOD_LOCKED" } }, "x"),
    ).toBeUndefined();
    expect(settlementsToastAction(null, "x")).toBeUndefined();
  });
});
