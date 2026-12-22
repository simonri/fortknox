// @vitest-environment jsdom
/**
 * parties.web.04 (Accounted has no component test for these): the duplicate merge and the edit dialog on the
 * customer card, against the API mocked at apiFetch.
 */
import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import type { ReactElement } from "react";
import { IntlProvider } from "use-intl";
import {
  afterEach,
  beforeAll,
  beforeEach,
  describe,
  expect,
  it,
  vi,
} from "vitest";
import type { CustomerMergeResult } from "@/lib/customers/merge-customers";
import sv from "@/messages/sv.json";
import { CustomerMergeDialog } from "./CustomerMergeDialog";
import { EditCustomerDialog } from "./EditCustomerDialog";

const apiFetch = vi.hoisted(() => vi.fn());
const toast = vi.hoisted(() => vi.fn());
const fetchCustomer = vi.hoisted(() => vi.fn());
const invalidateReferenceData = vi.hoisted(() => vi.fn());
vi.mock("@/lib/extensions/api-fetch", () => ({ apiFetch }));
vi.mock("@fortknox/ui/hooks/use-toast", () => ({
  useToast: () => ({ toast }),
}));
vi.mock("@/lib/reference-data/fetchers", () => ({ fetchCustomer }));
vi.mock("@/lib/reference-data/invalidate", () => ({ invalidateReferenceData }));
vi.mock("@/lib/reference-data/hooks", () => ({
  useCustomers: () => ({
    customers: [
      { id: "c1", name: "Anna Andersson", customer_number: "1001" },
      { id: "c2", name: "Anna Anderson", customer_number: "1002" },
    ],
    isLoading: false,
  }),
}));
vi.mock("./CustomerForm", () => ({
  default: ({
    onSubmit,
    initialData,
  }: {
    onSubmit: (data: unknown) => Promise<void>;
    initialData: { name: string };
  }) => (
    <button
      type="button"
      onClick={() => void onSubmit({ name: `${initialData.name} AB` })}
    >
      Spara {initialData.name}
    </button>
  ),
}));

const show = (ui: ReactElement) =>
  render(
    <IntlProvider locale="sv" messages={sv}>
      {ui}
    </IntlProvider>,
  );
const json = (body: unknown, status = 200) =>
  new Response(JSON.stringify(body), { status });
const refusal = json.bind(null, {
  error: {
    code: "X",
    message: "Kunden är arkiverad.",
    message_en: "Archived.",
  },
});

beforeAll(() => {
  Element.prototype.scrollIntoView = () => {};
});
beforeEach(() => {
  for (const mock of [apiFetch, toast, fetchCustomer, invalidateReferenceData])
    mock.mockReset();
});
afterEach(cleanup);

describe("CustomerMergeDialog", () => {
  const result = (survivor: string): CustomerMergeResult => ({
    survivor: { customer_id: survivor, name: survivor, customer_number: null },
    merged: [],
    totals: {
      invoices: 2,
      sales_orders: 1,
      recurring_invoice_schedules: 0,
      deadlines: 0,
    },
  });
  const bodies = () =>
    apiFetch.mock.calls.map(([path, init]) => [path, JSON.parse(init.body)]);
  const confirm = () =>
    screen.getByRole("button", { name: "Slå ihop" }) as HTMLButtonElement;
  const open = () => {
    const onMerged = vi.fn();
    show(
      <CustomerMergeDialog
        open
        onOpenChange={() => {}}
        subject={{ id: "c1", name: "Anna Andersson", customer_number: "1001" }}
        onMerged={onMerged}
      />,
    );
    return onMerged;
  };
  const pickOther = () => {
    const input = screen.getByRole("combobox");
    fireEvent.focus(input);
    const options = screen.getAllByRole("option");
    // The customer itself is not among its duplicates.
    expect(options.map((o) => o.textContent).join()).not.toContain(
      "Anna Andersson",
    );
    fireEvent.mouseDown(options[options.length - 1]);
  };

  it("previews, lets the user keep the other card, and merges what the preview showed", async () => {
    apiFetch.mockImplementation(async (_path, init) =>
      json({ data: result(JSON.parse(init.body).survivor_customer_id) }),
    );
    const onMerged = open();
    expect(confirm().disabled).toBe(true);
    expect(apiFetch).not.toHaveBeenCalled();
    pickOther();
    expect(
      await screen.findByText(/flyttas 2 fakturor, 1 kundorder/),
    ).toBeTruthy();
    fireEvent.click(screen.getByRole("radio", { name: "Behåll" }));
    await waitFor(() => expect(apiFetch).toHaveBeenCalledTimes(2));
    await waitFor(() => expect(confirm().disabled).toBe(false));
    fireEvent.click(confirm());
    await waitFor(() => expect(onMerged).toHaveBeenCalledWith(result("c2")));
    const body = (survivor: string, merged: string, dry_run: boolean) => [
      "/customers/merge",
      {
        survivor_customer_id: survivor,
        merged_customer_ids: [merged],
        dry_run,
      },
    ];
    expect(bodies()).toEqual([
      body("c1", "c2", true),
      body("c2", "c1", true),
      body("c2", "c1", false),
    ]);
  });

  it("shows the server's refusal and cannot be confirmed", async () => {
    apiFetch.mockImplementation(async () => refusal(409));
    const onMerged = open();
    pickOther();
    expect(await screen.findByText("Kunden är arkiverad.")).toBeTruthy();
    expect(confirm().disabled).toBe(true);
    expect(onMerged).not.toHaveBeenCalled();
  });
});

describe("EditCustomerDialog", () => {
  const open = () => {
    const props = { onOpenChange: vi.fn(), onSaved: vi.fn() };
    show(<EditCustomerDialog customerId="c/1" open {...props} />);
    return props;
  };

  it("does not read the customer while closed", () => {
    show(
      <EditCustomerDialog
        customerId="c/1"
        open={false}
        onOpenChange={vi.fn()}
      />,
    );
    expect(fetchCustomer).not.toHaveBeenCalled();
  });

  it("edits the customer as read, then closes and refreshes the register", async () => {
    fetchCustomer.mockResolvedValue({ id: "c/1", name: "Anna" });
    apiFetch.mockImplementation(async () => json({ data: {} }));
    const props = open();
    fireEvent.click(await screen.findByRole("button", { name: "Spara Anna" }));
    await waitFor(() => expect(props.onSaved).toHaveBeenCalledTimes(1));
    expect(fetchCustomer).toHaveBeenCalledWith("c/1");
    expect(apiFetch).toHaveBeenCalledWith(
      "/customers/c%2F1",
      expect.objectContaining({
        method: "PATCH",
        body: JSON.stringify({ name: "Anna AB" }),
      }),
    );
    expect(props.onOpenChange).toHaveBeenCalledWith(false);
    expect(toast).toHaveBeenCalledWith({
      title: "Kund uppdaterad",
      description: "Anna AB",
    });
    expect(invalidateReferenceData).toHaveBeenCalledWith("ref:customers");
  });

  it("stays open with the server's reason when the update is refused", async () => {
    fetchCustomer.mockResolvedValue({ id: "c/1", name: "Anna" });
    apiFetch.mockImplementation(async () => refusal(409));
    const props = open();
    fireEvent.click(await screen.findByRole("button", { name: "Spara Anna" }));
    await waitFor(() =>
      expect(toast).toHaveBeenCalledWith({
        title: "Kunde inte uppdatera kund",
        description: "Kunden är arkiverad.",
        variant: "destructive",
      }),
    );
    expect(props.onOpenChange).not.toHaveBeenCalled();
    expect(props.onSaved).not.toHaveBeenCalled();
  });

  it("offers a retry when the read failed", async () => {
    fetchCustomer.mockResolvedValueOnce(null);
    fetchCustomer.mockResolvedValue({ id: "c/1", name: "Anna" });
    open();
    expect(await screen.findByText("Kunde inte ladda kund")).toBeTruthy();
    const retry = screen
      .getAllByRole("button")
      .find((b) => /försök/i.test(b.textContent ?? ""));
    fireEvent.click(retry as HTMLElement);
    expect(
      await screen.findByRole("button", { name: "Spara Anna" }),
    ).toBeTruthy();
  });
});
