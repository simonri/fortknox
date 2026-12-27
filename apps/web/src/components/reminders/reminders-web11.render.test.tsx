// @vitest-environment jsdom
import { TooltipProvider } from "@fortknox/ui/components/tooltip-provider";
import {
  act,
  cleanup,
  fireEvent,
  render,
  renderHook,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import type { ReactElement, ReactNode } from "react";
import { IntlProvider } from "use-intl";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ReminderBatchDialog } from "@/components/reminders/ReminderBatchDialog";
import { usePendingReminderBatch } from "@/components/reminders/reminder-batch-client";
import { SendReminderDialog } from "@/components/reminders/SendReminderDialog";
import { TurnOnRemindersSheet } from "@/components/reminders/TurnOnRemindersSheet";
import { useInvoiceReminderLadder } from "@/components/reminders/use-invoice-reminder-ladder";
import sv from "@/messages/sv.json";

/**
 * Fortknox-only cases (Accounted has no test that renders these): what the daily batch's review, "Skicka påminnelse" and
 * the turn-on sheet ask the API for, in which order, and what they never send.
 */

const apiFetch = vi.hoisted(() => vi.fn());
vi.mock("@/lib/extensions/api-fetch", () => ({ apiFetch }));
const toast = vi.hoisted(() => vi.fn());
vi.mock("@fortknox/ui/hooks/use-toast", () => ({
  useToast: () => ({ toast }),
}));
const companyContext = vi.hoisted(() => ({
  company: { id: "co-1" },
  role: "owner",
}));
vi.mock("@/contexts/CompanyContext", () => ({
  useCompany: () => companyContext,
}));
const switches = vi.hoisted(() => ({ sending: true }));
vi.mock("@/lib/invoices/reminders-enabled", () => ({
  get REMINDERS_SENDING_ENABLED() {
    return switches.sending;
  },
}));
vi.mock("@/lib/branding/brand-context", () => ({
  useBranding: () => ({ appName: "Fortknox" }),
}));
vi.mock("@/lib/hooks/use-format", () => ({
  useFormat: () => ({ formatDateLong: (date: string) => `<${date}>` }),
}));
const invalidate = vi.hoisted(() => vi.fn());
vi.mock("@/lib/reference-data/invalidate", () => ({
  invalidateReferenceData: invalidate,
}));
vi.mock("@/components/auth/HrefLink", () => ({
  Link: ({ href, children }: { href: string; children: ReactNode }) => (
    <a href={href}>{children}</a>
  ),
}));

const batchText = sv.reminders;
const setup = sv.reminders_setup;

const json = (body: unknown, status = 200) =>
  new Response(JSON.stringify(body), { status });

let answers: Record<string, (body: never) => Response>;
/** Every write, in order. */
const writes = () =>
  apiFetch.mock.calls
    .filter(([, init]) => (init?.method ?? "GET") !== "GET")
    .map(([path, init]) => [
      `${init.method} ${path}`,
      init.body ? JSON.parse(init.body) : null,
    ]);
const reads = (path: string) =>
  apiFetch.mock.calls.filter(
    ([asked, init]) => asked === path && (init?.method ?? "GET") === "GET",
  );

beforeEach(() => {
  answers = {};
  companyContext.role = "owner";
  switches.sending = true;
  apiFetch.mockImplementation(
    async (path: string, init?: { method?: string; body?: string }) => {
      const key = `${init?.method ?? "GET"} ${path}`;
      const answer = answers[key];
      if (!answer) throw new Error(`unexpected ${key}`);
      return answer((init?.body ? JSON.parse(init.body) : null) as never);
    },
  );
});
afterEach(() => {
  cleanup();
  vi.resetAllMocks();
});

const Providers = ({ children }: { children: ReactNode }) => (
  <IntlProvider locale="sv" messages={sv} timeZone="Europe/Stockholm">
    <TooltipProvider>{children}</TooltipProvider>
  </IntlProvider>
);
const show = (ui: ReactElement) => render(ui, { wrapper: Providers });
const button = (name: string | RegExp) =>
  screen.getByRole("button", { name }) as HTMLButtonElement;
const settled = () => act(async () => {});

describe("ReminderBatchDialog", () => {
  const ITEMS = "/pending-operations/op-1/items";
  const COMMIT = "/pending-operations/op-1/commit";
  const item = (id: string, over: object = {}) => ({
    kind: "reminder",
    invoice_id: id,
    invoice_number: `F-${id}`,
    customer_name: `Kund ${id}`,
    recipient: `${id}@example.se`,
    due_date: "2026-12-01",
    level: 1,
    remaining_amount: 1000,
    currency: "SEK",
    bank: "fresh",
    ...over,
  });
  const view = (over: object = {}) => ({
    id: "op-1",
    status: "pending",
    created_at: "2026-12-20T06:45:00Z",
    batch_date: "2026-12-20",
    items: [item("1"), item("2", { bank: "stale", remaining_amount: 500 })],
    excluded: [
      {
        invoice_id: "9",
        invoice_number: "F-9",
        customer_name: "Utelämnad AB",
        due_date: "2026-11-01",
        reason: "no_email",
      },
    ],
    removed_invoice_ids: [],
    ...over,
  });
  const onOpenChange = vi.fn();
  const onCommitted = vi.fn();
  const dialog = async () => {
    show(
      <ReminderBatchDialog
        operationId="op-1"
        open
        onOpenChange={onOpenChange}
        onCommitted={onCommitted}
      />,
    );
    await screen.findByText(batchText.batch_excluded_heading);
  };
  const confirmButton = () =>
    screen
      .getAllByRole("button")
      .find((b) => /^Skicka/.test(b.textContent ?? "")) as
      | HTMLButtonElement
      | undefined;

  beforeEach(() => {
    answers[`GET ${ITEMS}`] = () => json({ data: view() });
    answers["GET /reminders/automatic"] = () =>
      json({
        data: { on: false, since: null, eligible: false, cleanStreak: 1 },
      });
  });

  it("takes the unticked invoices out before it approves, then says what was skipped", async () => {
    answers[`PATCH ${ITEMS}`] = () =>
      json({ data: view({ items: [item("1")], removed_invoice_ids: ["2"] }) });
    answers[`POST ${COMMIT}`] = () =>
      json({
        data: {
          batch_date: "2026-12-20",
          sent: [],
          skipped: [{ invoice_id: "1", reason: "paid", code: "paid" }],
          sent_count: 0,
          skipped_count: 1,
        },
      });
    await dialog();
    expect(screen.getByText(batchText.batch_bank_stale)).toBeTruthy();
    expect(screen.getByText("Utelämnad AB")).toBeTruthy();
    const boxes = screen.getAllByRole("checkbox");
    expect(boxes.map((b) => b.getAttribute("aria-checked"))).toEqual([
      "true",
      "true",
    ]);
    fireEvent.click(boxes[1]!);
    expect(writes()).toEqual([]);
    fireEvent.click(confirmButton()!);
    expect(await screen.findByText(batchText.batch_skip_paid)).toBeTruthy();
    expect(writes()).toEqual([
      [`PATCH ${ITEMS}`, { remove_invoice_ids: ["2"] }],
      [`POST ${COMMIT}`, null],
    ]);
    expect(onCommitted).toHaveBeenCalledTimes(1);
    expect(screen.getByText("F-1").getAttribute("href")).toBe("/invoices/1");
  });

  it("does not approve when the removal is refused", async () => {
    answers[`PATCH ${ITEMS}`] = () =>
      json({ error: { code: "X", message: "Gick inte" } }, 409);
    await dialog();
    fireEvent.click(screen.getAllByRole("checkbox")[0]!);
    fireEvent.click(confirmButton()!);
    await waitFor(() => expect(confirmButton()!.disabled).toBe(false));
    expect(writes().map(([key]) => key)).toEqual([`PATCH ${ITEMS}`]);
    expect(onCommitted).not.toHaveBeenCalled();
  });

  it("reads the batch again when the approval is refused", async () => {
    answers[`POST ${COMMIT}`] = () => {
      answers[`GET ${ITEMS}`] = () =>
        json({ data: view({ status: "rejected" }) });
      return json({ error: { code: "X", message: "Redan beslutad" } }, 409);
    };
    await dialog();
    fireEvent.click(confirmButton()!);
    expect(await screen.findByText(batchText.batch_not_pending)).toBeTruthy();
    expect(reads(ITEMS)).toHaveLength(2);
    expect(confirmButton()).toBeUndefined();
  });

  it("shows a member the batch without ticks or a send", async () => {
    companyContext.role = "member";
    await dialog();
    expect(screen.getByText(batchText.batch_admin_only)).toBeTruthy();
    expect(confirmButton()).toBeUndefined();
    for (const box of screen.getAllByRole("checkbox"))
      expect((box as HTMLButtonElement).disabled).toBe(true);
  });
});

describe("usePendingReminderBatch", () => {
  const PATH = "GET /reminders/pending-batch";
  const batch = { id: "op-1", items: [] };

  it("asks only when the worklist counted one, and answers null when it cannot be read", async () => {
    answers[PATH] = () => json({ data: batch });
    const { result, rerender } = renderHook(
      ({ enabled }) => usePendingReminderBatch("co-1", enabled),
      { initialProps: { enabled: false } },
    );
    await settled();
    expect(apiFetch).not.toHaveBeenCalled();
    rerender({ enabled: true });
    await waitFor(() => expect(result.current.batch).toEqual(batch));
    answers[PATH] = () => json({}, 500);
    await act(() => result.current.reload());
    expect(result.current.batch).toBeNull();
  });
});

describe("useInvoiceReminderLadder", () => {
  it("promises nothing until read or on a failed read, and reads again per version", async () => {
    const path = "/reminders/ladder?invoice_id=inv-1";
    const ladder = { on: true, follows: true, days: [15, 30, 45] };
    answers[`GET ${path}`] = () => json({ data: ladder });
    const { result, rerender } = renderHook(
      ({ enabled, version }) =>
        useInvoiceReminderLadder("inv-1", enabled, version),
      {
        initialProps: { enabled: false, version: 0 },
        wrapper: Providers,
      },
    );
    await settled();
    expect(apiFetch).not.toHaveBeenCalled();
    rerender({ enabled: true, version: 0 });
    expect(result.current).toBeNull();
    await waitFor(() => expect(result.current).toEqual(ladder));
    answers[`GET ${path}`] = () => json({}, 500);
    rerender({ enabled: true, version: 1 });
    expect(result.current).toBeNull();
    await settled();
    expect(reads(path)).toHaveLength(2);
    expect(result.current).toBeNull();
  });
});

describe("SendReminderDialog", () => {
  const PREVIEW = "GET /reminders/preview?invoice_id=inv-1";
  const IMPORTED = "GET /reminders/invoice-imported?invoice_id=inv-1";
  const mail = (over: object = {}) => ({
    invoiceId: "inv-1",
    invoiceNumber: "F-1",
    level: 1,
    decision: { kind: "remind", level: 1 },
    subject: "Påminnelse F-1",
    html: "<p>Hej</p>",
    to: "kund@example.se",
    ...over,
  });
  const onSent = vi.fn();
  const dialog = () =>
    show(
      <SendReminderDialog
        open
        onOpenChange={vi.fn()}
        invoiceId="inv-1"
        canWrite
        onSent={onSent}
      />,
    );

  beforeEach(() => {
    answers[PREVIEW] = () => json({ data: mail() });
    answers[IMPORTED] = () => json({ data: { imported: false } });
  });

  it("asks nothing and shows nothing while sending is off", async () => {
    switches.sending = false;
    dialog();
    await settled();
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(apiFetch).not.toHaveBeenCalled();
  });

  it("warns about an imported invoice and shows the mail in an empty sandbox", async () => {
    answers[IMPORTED] = () => json({ data: { imported: true } });
    dialog();
    expect(
      await screen.findByText(setup.invoice_imported_warning),
    ).toBeTruthy();
    const frame = await screen.findByTitle(setup.preview_frame_title);
    expect(frame.getAttribute("sandbox")).toBe("");
    expect(frame.getAttribute("srcdoc")).toBe("<p>Hej</p>");
  });

  it("says why instead of sending when the policy would skip", async () => {
    answers[PREVIEW] = () =>
      json({ data: mail({ decision: { kind: "skip", reason: "not_due" } }) });
    dialog();
    expect(await screen.findByText(setup.skip_not_due)).toBeTruthy();
    expect(button(setup.invoice_send).disabled).toBe(true);
    expect(screen.queryByTitle(setup.preview_frame_title)).toBeNull();
  });

  it("sends past an old bank sync only once the person attests", async () => {
    answers["POST /reminders/send"] = (body: { bank_attested?: boolean }) =>
      json({
        data: {
          results: [
            body.bank_attested
              ? { invoice_id: "inv-1", status: "sent", level: 1 }
              : {
                  invoice_id: "inv-1",
                  status: "skipped",
                  reason: "bank_not_fresh",
                },
          ],
        },
      });
    dialog();
    await screen.findByTitle(setup.preview_frame_title);
    fireEvent.click(button(setup.invoice_send));
    expect(await screen.findByText(setup.skip_bank_not_fresh)).toBeTruthy();
    expect(onSent).not.toHaveBeenCalled();
    const box = screen.getByRole("checkbox");
    const retry = within(box.closest("div") as HTMLElement).getByRole(
      "button",
    ) as HTMLButtonElement;
    expect(retry.disabled).toBe(true);
    fireEvent.click(box);
    fireEvent.click(retry);
    await waitFor(() => expect(onSent).toHaveBeenCalledTimes(1));
    expect(writes()).toEqual([
      ["POST /reminders/send", { invoice_ids: ["inv-1"] }],
      ["POST /reminders/send", { invoice_ids: ["inv-1"], bank_attested: true }],
    ]);
    expect(screen.queryByText(setup.skip_bank_not_fresh)).toBeNull();
  });
});

describe("TurnOnRemindersSheet", () => {
  const pick = (id: string) => ({
    invoice_id: id,
    invoice_number: `F-${id}`,
    customer_name: `Kund ${id}`,
    recipient: `${id}@example.se`,
    due_date: "2026-11-01",
    overdue_days: 40,
    remaining_amount: 1000,
    currency: "SEK",
  });
  const overview = (over: object = {}) => ({
    available: true,
    enabled: false,
    enabledAt: null,
    collectionsConnected: false,
    offerableCount: 2,
    schedule: { days: [15, 30, 45] },
    overdueCount: 2,
    pickable: [pick("1"), pick("2")],
    pickableTruncated: false,
    automatic: { on: false, since: null, eligible: false, cleanStreak: 0 },
    ...over,
  });
  const onChanged = vi.fn();
  const sheet = () =>
    show(
      <TurnOnRemindersSheet
        open
        onOpenChange={vi.fn()}
        onChanged={onChanged}
      />,
    );

  beforeEach(() => {
    answers["GET /reminders/overview"] = () => json({ data: overview() });
    answers["GET /reminders/preview?level=1"] = () =>
      json({ error: { code: "REMINDER_NO_INVOICE_TO_PREVIEW" } }, 404);
    answers["PUT /settings"] = () => {
      answers["GET /reminders/overview"] = () =>
        json({
          data: overview({ enabled: true, enabledAt: "2026-12-27T10:00:00Z" }),
        });
      return json({ data: {} });
    };
    answers["POST /reminders/send"] = () =>
      json({
        data: { results: [{ invoice_id: "1", status: "sent", level: 1 }] },
      });
  });

  it("turns reminders on first, then reminds only the picked invoices", async () => {
    sheet();
    const boxes = await screen.findAllByRole("checkbox");
    expect(boxes.every((b) => b.getAttribute("aria-checked") === "false")).toBe(
      true,
    );
    expect(await screen.findByText(setup.preview_no_invoice)).toBeTruthy();
    fireEvent.click(boxes[0]!);
    expect(screen.queryByRole("button", { name: setup.turn_on })).toBeNull();
    fireEvent.click(button(/skicka/i));
    await waitFor(() => expect(writes()).toHaveLength(2));
    expect(writes()).toEqual([
      [
        "PUT /settings",
        {
          send_invoice_reminders: true,
          reminder_days_level_1: 15,
          reminder_days_level_2: 30,
          reminder_days_level_3: 45,
        },
      ],
      ["POST /reminders/send", { invoice_ids: ["1"] }],
    ]);
    expect(await screen.findByText("Kund 1 · F-1")).toBeTruthy();
    expect(onChanged).toHaveBeenCalledWith(
      expect.objectContaining({ enabled: true }),
    );
    expect(invalidate).toHaveBeenCalledWith("company_settings");
  });

  it("refuses days that do not rise, and sends nothing when the save is refused", async () => {
    answers["PUT /settings"] = () =>
      json({ error: { code: "X", message: "Nej" } }, 403);
    sheet();
    const [first] = await screen.findAllByRole("spinbutton");
    fireEvent.change(first!, { target: { value: "30" } });
    expect(button(setup.turn_on).disabled).toBe(true);
    fireEvent.change(first!, { target: { value: "10" } });
    fireEvent.click(screen.getAllByRole("checkbox")[0]!);
    fireEvent.click(button(/skicka/i));
    await waitFor(() =>
      expect(toast).toHaveBeenCalledWith(
        expect.objectContaining({ title: setup.save_failed }),
      ),
    );
    expect(writes().map(([key]) => key)).toEqual(["PUT /settings"]);
    expect(onChanged).not.toHaveBeenCalled();
  });

  it("lets a member send a pick but not turn reminders on", async () => {
    companyContext.role = "member";
    sheet();
    const boxes = await screen.findAllByRole("checkbox");
    expect(screen.getByText(setup.admin_only)).toBeTruthy();
    expect(screen.queryByRole("button", { name: setup.turn_on })).toBeNull();
    fireEvent.click(boxes[0]!);
    fireEvent.click(button(/skicka/i));
    await waitFor(() =>
      expect(writes()).toEqual([
        ["POST /reminders/send", { invoice_ids: ["1"] }],
      ]),
    );
  });

  it("turns reminders off only after the confirmation", async () => {
    answers["GET /reminders/overview"] = () =>
      json({ data: overview({ enabled: true, pickable: [] }) });
    answers["PUT /settings"] = () => json({ data: {} });
    sheet();
    expect(await screen.findByText(setup.status_on_undated)).toBeTruthy();
    fireEvent.click(button(setup.turn_off));
    expect(writes()).toEqual([]);
    const confirm = await screen.findByText(setup.turn_off_confirm_title);
    fireEvent.click(
      within(
        confirm.closest('[role="dialog"],[role="alertdialog"]') as HTMLElement,
      ).getByRole("button", { name: setup.turn_off_confirm }),
    );
    await waitFor(() =>
      expect(writes()).toEqual([
        ["PUT /settings", { send_invoice_reminders: false }],
      ]),
    );
  });
});
