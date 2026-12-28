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
} from "@testing-library/react";
import type { ReactElement, ReactNode } from "react";
import { IntlProvider } from "use-intl";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { CustomerAutogiroSection } from "@/components/invoices/autogiro/CustomerAutogiroSection";
import { SendOrderSection } from "@/components/invoices/send-order/SendOrderSection";
import { CountryAccountRulesForm } from "@/components/orders/CountryAccountRulesForm";
import { AutomaticRemindersControl } from "@/components/reminders/AutomaticRemindersControl";
import { CustomerRemindersExclusion } from "@/components/reminders/CustomerRemindersExclusion";
import {
  RemindersOfferRow,
  useInvoiceListReminders,
} from "@/components/reminders/InvoiceListReminders";
import sv from "@/messages/sv.json";
import type { CompanySettings } from "@/types";

/**
 * Fortknox-only cases (Accounted has no test that renders these): what the customer card's Autogiro and reminder rows,
 * the send order, the accounts per country, the automatic reminders and the invoice list's offer ask the API for, and
 * what they hold back until the answer is known.
 */

const apiFetch = vi.hoisted(() => vi.fn());
vi.mock("@/lib/extensions/api-fetch", () => ({
  apiFetch,
  apiFetcher: apiFetch,
}));
const toast = vi.hoisted(() => vi.fn());
vi.mock("@fortknox/ui/hooks/use-toast", () => ({
  useToast: () => ({ toast }),
}));
const companyContext = vi.hoisted(() => ({
  company: { id: "co-1" },
  role: "owner",
  rollout: true,
}));
vi.mock("@/contexts/CompanyContext", () => ({
  useCompany: () => companyContext,
  useSendOrderSetupEnabled: () => companyContext.rollout,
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
const updateSettings = vi.hoisted(() => vi.fn());
vi.mock("@/lib/reference-data/hooks", () => ({
  useCompanySettings: () => ({ updateSettings }),
}));
const saveSettings = vi.hoisted(() => vi.fn());
vi.mock("@/components/settings/use-save-settings", () => ({
  useSaveSettings: () => saveSettings,
}));
vi.mock("@/components/auth/HrefLink", () => ({
  Link: ({ href, children }: { href: string; children: ReactNode }) => (
    <a href={href}>{children}</a>
  ),
}));
const panelRequest = vi.hoisted(() => vi.fn());
vi.mock("@/lib/browser/panel-request", () => ({ panelRequest }));

const autogiro = sv.autogiro;
const order = sv.invoice_send_order;
const reminders = sv.reminders_setup;
const orders = sv.webshop_orders;

const json = (body: unknown, status = 200) =>
  new Response(JSON.stringify(body), { status });

let answers: Record<string, () => Response>;
const calls = (key: string) =>
  apiFetch.mock.calls
    .filter(([path, init]) => `${init?.method ?? "GET"} ${path}` === key)
    .map(([, init]) => (init?.body ? JSON.parse(init.body) : null));

beforeEach(() => {
  answers = {};
  companyContext.role = "owner";
  companyContext.rollout = true;
  switches.sending = true;
  saveSettings.mockResolvedValue({});
  apiFetch.mockImplementation(
    async (path: string, init?: { method?: string }) => {
      const key = `${init?.method ?? "GET"} ${path}`;
      const answer = answers[key];
      if (!answer) throw new Error(`unexpected ${key}`);
      return answer();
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
const button = (name: string) =>
  screen.getByRole("button", { name }) as HTMLButtonElement;
const settled = () => act(async () => {});

describe("CustomerAutogiroSection", () => {
  const READ = "GET /invoices/autogiro/mandates?customer_id=cust-1";
  const mandate = {
    id: "m-1",
    payer_number: "1007",
    status: "active",
    status_text: null,
  };
  const card = (canWrite = true) =>
    show(<CustomerAutogiroSection customerId="cust-1" canWrite={canWrite} />);

  it("renders nothing outside the rollout without a mandate, nor when the read fails", async () => {
    answers[READ] = () =>
      json({ data: { enabled: false, settings_ready: false, mandates: [] } });
    const first = card();
    await settled();
    expect(calls(READ)).toHaveLength(1);
    expect(first.container.innerHTML).toBe("");
    cleanup();
    answers[READ] = () => json({}, 500);
    const second = card();
    await settled();
    expect(second.container.innerHTML).toBe("");
  });

  it("adds an existing mandate and reads the card again", async () => {
    let mandates: unknown[] = [];
    answers[READ] = () =>
      json({ data: { enabled: true, settings_ready: true, mandates } });
    answers["POST /invoices/autogiro/mandates"] = () => {
      mandates = [mandate];
      return json({ data: { mandate } });
    };
    card();
    fireEvent.change(
      await screen.findByLabelText(autogiro.customer_add_label),
      {
        target: { value: " 1007 " },
      },
    );
    fireEvent.click(button(autogiro.customer_add_action));
    await screen.findByText("1007");
    expect(calls("POST /invoices/autogiro/mandates")).toEqual([
      { customer_id: "cust-1", payer_number: "1007" },
    ]);
    expect(toast).toHaveBeenCalledWith({
      title: autogiro.customer_added,
      description: autogiro.customer_added_description,
    });
    expect(button(autogiro.mandate_cancel)).toBeTruthy();
    expect(screen.queryByLabelText(autogiro.customer_add_label)).toBeNull();
  });

  it("offers a new mandate beside a cancelled one, which has no Makulera", async () => {
    answers[READ] = () =>
      json({
        data: {
          enabled: true,
          settings_ready: true,
          mandates: [{ ...mandate, status: "cancelled" }],
        },
      });
    card();
    expect(
      await screen.findByText(autogiro.mandate_status_cancelled),
    ).toBeTruthy();
    expect(screen.queryByText(autogiro.mandate_cancel)).toBeNull();
    expect(screen.getByLabelText(autogiro.customer_add_label)).toBeTruthy();
  });

  it("points at the agreement until it is filled in, and gives a reader no form", async () => {
    answers[READ] = () =>
      json({ data: { enabled: true, settings_ready: false, mandates: [] } });
    card();
    expect(
      await screen.findByText(autogiro.customer_settings_missing, {
        exact: false,
      }),
    ).toBeTruthy();
    expect(screen.queryByLabelText(autogiro.customer_add_label)).toBeNull();
    cleanup();
    answers[READ] = () =>
      json({
        data: { enabled: true, settings_ready: true, mandates: [mandate] },
      });
    card(false);
    await screen.findByText("1007");
    expect(screen.queryByText(autogiro.mandate_cancel)).toBeNull();
  });
});

describe("SendOrderSection", () => {
  const section = (saved: string[] | null = null) =>
    show(
      <SendOrderSection
        settings={{ invoice_send_order: saved } as unknown as CompanySettings}
      />,
    );
  beforeEach(() => {
    answers["GET /settings/peppol"] = () =>
      json({
        data: {
          transport: { available: true },
          access: { send_enabled: true },
        },
      });
    answers["GET /digital-mailboxes"] = () =>
      json({
        data: {
          providers: {
            kivra: {
              available: { send: true },
              connection: { send_state: "active" },
            },
          },
        },
      });
  });
  const use = (way: string) => order.use_way.replace("{way}", way);
  const move = (way: string) => order.move.replace("{way}", way);

  it("reads nothing and shows nothing outside the rollout without a saved order", async () => {
    companyContext.rollout = false;
    const view = section();
    await settled();
    expect(apiFetch).not.toHaveBeenCalled();
    expect(view.container.innerHTML).toBe("");
  });

  it("shows nothing when email is the only way", async () => {
    answers["GET /settings/peppol"] = () => json({}, 404);
    answers["GET /digital-mailboxes"] = () => json({}, 404);
    const view = section();
    await settled();
    expect(apiFetch).toHaveBeenCalledTimes(2);
    expect(view.container.innerHTML).toBe("");
  });

  it("saves a switched-off way at once, and Ångra restores that no order was stored", async () => {
    section();
    expect(await screen.findByText(order.always)).toBeTruthy();
    fireEvent.click(screen.getByRole("switch", { name: use("Kivra") }));
    await waitFor(() => expect(toast).toHaveBeenCalledTimes(1));
    expect(saveSettings.mock.calls).toEqual([
      [
        { invoice_send_order: ["peppol", "email"] },
        { failedTitle: order.save_failed },
      ],
    ]);
    expect(updateSettings).toHaveBeenCalledWith({
      invoice_send_order: ["peppol", "email"],
    });
    const { title, action } = toast.mock.calls[0]![0];
    expect(title).toBe(order.saved_toast);
    await act(async () => action.props.onClick());
    expect(saveSettings.mock.calls[1]![0]).toEqual({
      invoice_send_order: null,
    });
    expect(
      screen
        .getByRole("switch", { name: use("Kivra") })
        .getAttribute("aria-checked"),
    ).toBe("true");
  });

  it("moves a way with the arrow keys, and puts the stored order back when the save fails", async () => {
    section(["peppol", "kivra", "email"]);
    fireEvent.keyDown(
      await screen.findByRole("button", { name: move("Kivra") }),
      {
        key: "ArrowUp",
      },
    );
    await settled();
    expect(saveSettings.mock.calls[0]![0]).toEqual({
      invoice_send_order: ["kivra", "peppol", "email"],
    });
    saveSettings.mockResolvedValue(null);
    fireEvent.click(
      screen.getByRole("switch", { name: use(order.way_peppol) }),
    );
    await settled();
    expect(toast).toHaveBeenCalledTimes(1);
    expect(
      screen
        .getByRole("switch", { name: use(order.way_peppol) })
        .getAttribute("aria-checked"),
    ).toBe("true");
  });

  it("locks the list for a member", async () => {
    companyContext.role = "member";
    section();
    const kivra = (await screen.findByRole("switch", {
      name: use("Kivra"),
    })) as HTMLButtonElement;
    expect(kivra.disabled).toBe(true);
  });
});

describe("CountryAccountRulesForm", () => {
  const SAVE = "PUT /webshop-orders/settings";
  const NORWAY = {
    country: "NO",
    vat_rate: 25,
    mode: "accounts",
    revenue_account: "3105",
    vat_account: null,
  };
  const form = () =>
    show(<CountryAccountRulesForm platform="shopify" storeScope="a b.se" />);
  const stored = (rules: unknown[]) =>
    panelRequest.mockResolvedValue({
      ok: true,
      data: { data: rules.length ? [{ country_account_rules: rules }] : [] },
    });

  it("offers no presets, rows or save on a failed read, only the retry", async () => {
    panelRequest.mockResolvedValue({ ok: false, reason: "timeout" });
    form();
    expect(
      await screen.findByText(orders.country_rules_load_failed),
    ).toBeTruthy();
    expect(screen.getAllByRole("button")).toHaveLength(1);
    expect(panelRequest.mock.calls[0]![0].url).toMatch(
      /\/webshop-orders\/settings\?platform=shopify&store_scope=a%20b\.se$/,
    );
    expect(panelRequest.mock.calls[0]![0].url).not.toContain("/api/webshop");
    stored([]);
    fireEvent.click(button(sv.common.retry));
    expect(
      await screen.findByText(orders.country_rules_preset_oss),
    ).toBeTruthy();
  });

  it("saves a preset's rules and then hides the save", async () => {
    stored([]);
    answers[SAVE] = () =>
      json({
        data: { country_account_rules: calls(SAVE)[0]!.country_account_rules },
      });
    form();
    await screen.findByText(orders.country_rules_preset_no_oss);
    expect(screen.queryByText(orders.country_rules_save)).toBeNull();
    fireEvent.click(button(orders.country_rules_preset_no_oss));
    fireEvent.click(button(orders.country_rules_save));
    await waitFor(() =>
      expect(toast).toHaveBeenCalledWith({ title: orders.country_rules_saved }),
    );
    const [body] = calls(SAVE);
    expect(body).toMatchObject({ platform: "shopify", store_scope: "a b.se" });
    expect(body.country_account_rules[0]).toEqual({
      country: "EU",
      vat_rate: null,
      mode: "swedish",
    });
    expect(screen.queryByText(orders.country_rules_save)).toBeNull();
  });

  it("holds the save until a rate with VAT has its VAT account, and shows the refusal on its row", async () => {
    stored([{ ...NORWAY, vat_account: "2611" }]);
    answers[SAVE] = () =>
      json(
        {
          error: {
            code: "WEBSHOP_COUNTRY_RULES_INVALID",
            details: {
              problems: [
                { index: 0, field: "vat_account", code: "vat_account_class" },
              ],
            },
          },
        },
        400,
      );
    form();
    const label = "Norge · 25 %";
    const vat = await screen.findByLabelText(
      orders.country_rules_vat_aria.replace("{country}", label),
    );
    fireEvent.change(vat, { target: { value: "" } });
    expect(button(orders.country_rules_save).disabled).toBe(true);
    fireEvent.change(vat, { target: { value: "3000" } });
    fireEvent.click(button(orders.country_rules_save));
    expect(
      await screen.findByText(orders.country_rules_problem_vat_account_class),
    ).toBeTruthy();
    expect(toast).toHaveBeenCalledWith({
      title: orders.country_rules_save_invalid,
      variant: "destructive",
    });
    expect(calls(SAVE)[0].country_account_rules).toEqual([
      { ...NORWAY, vat_account: "3000" },
    ]);
    fireEvent.change(vat, { target: { value: "2990" } });
    expect(
      screen.queryByText(orders.country_rules_problem_vat_account_class),
    ).toBeNull();
  });

  it("refuses a second row for the same destination and rate", async () => {
    stored([
      {
        country: "EU",
        vat_rate: null,
        mode: "accounts",
        revenue_account: "3107",
        vat_account: "2670",
      },
    ]);
    form();
    await screen.findByText(orders.country_rules_add);
    expect(button(orders.country_rules_add).disabled).toBe(true);
  });
});

describe("AutomaticRemindersControl", () => {
  const eligible = { on: false, since: null, eligible: true, cleanStreak: 3 };
  const AUTOMATIC = "/reminders/automatic";

  it("turns on only after the confirmation", async () => {
    const onChanged = vi.fn();
    const on = { ...eligible, on: true, since: "2026-12-20T09:00:00Z" };
    answers[`POST ${AUTOMATIC}`] = () => json({ data: on });
    show(<AutomaticRemindersControl state={eligible} onChanged={onChanged} />);
    fireEvent.click(button(reminders.automatic_turn_on));
    expect(
      await screen.findByText(reminders.automatic_confirm_title),
    ).toBeTruthy();
    expect(apiFetch).not.toHaveBeenCalled();
    fireEvent.click(button(reminders.automatic_turn_on));
    await waitFor(() => expect(onChanged).toHaveBeenCalledWith(on));
    expect(calls(`POST ${AUTOMATIC}`)).toEqual([{ enabled: true }]);
  });

  it("turns off without asking, and says why when it is refused", async () => {
    answers[`POST ${AUTOMATIC}`] = () =>
      json({ error: { code: "X", message: "Det gick inte." } }, 400);
    show(
      <AutomaticRemindersControl
        state={{ ...eligible, on: true, since: "2026-12-20" }}
      />,
    );
    expect(screen.getByText(/<2026-12-20>/)).toBeTruthy();
    fireEvent.click(button(reminders.automatic_turn_off));
    expect(await screen.findByText("Det gick inte.")).toBeTruthy();
    expect(calls(`POST ${AUTOMATIC}`)).toEqual([{ enabled: false }]);
  });

  it("offers it after a batch only to an owner or administrator when it may be offered", async () => {
    answers[`GET ${AUTOMATIC}`] = () => json({ data: eligible });
    show(<AutomaticRemindersControl offerOnly />);
    expect(await screen.findByText(reminders.automatic_turn_on)).toBeTruthy();
    cleanup();
    companyContext.role = "member";
    const member = show(<AutomaticRemindersControl offerOnly />);
    await settled();
    expect(member.container.innerHTML).toBe("");
    cleanup();
    companyContext.role = "owner";
    answers[`GET ${AUTOMATIC}`] = () =>
      json({ data: { ...eligible, eligible: false, cleanStreak: 1 } });
    const early = show(<AutomaticRemindersControl offerOnly />);
    await settled();
    expect(early.container.innerHTML).toBe("");
  });
});

describe("CustomerRemindersExclusion", () => {
  const PATCH = "PATCH /customers/cust-1/reminders-exclusion";
  const row = (onSaved = vi.fn()) =>
    show(
      <CustomerRemindersExclusion
        customerId="cust-1"
        excluded={false}
        canWrite
        onSaved={onSaved}
      />,
    );

  it("renders nothing while the product switch is off", () => {
    switches.sending = false;
    expect(row().container.innerHTML).toBe("");
  });

  it("saves the flag and hands back what the server stored", async () => {
    const onSaved = vi.fn();
    answers[PATCH] = () =>
      json({ data: { id: "cust-1", reminders_excluded: true } });
    row(onSaved);
    fireEvent.click(screen.getByRole("switch"));
    await waitFor(() => expect(onSaved).toHaveBeenCalledWith(true));
    expect(calls(PATCH)).toEqual([{ excluded: true }]);
    expect(toast).toHaveBeenCalledWith({
      title: reminders.customer_excluded_on,
    });
  });

  it("says why a refused save changed nothing", async () => {
    const onSaved = vi.fn();
    answers[PATCH] = () =>
      json({ error: { code: "X", message: "Nej tack." } }, 403);
    row(onSaved);
    fireEvent.click(screen.getByRole("switch"));
    await waitFor(() =>
      expect(toast).toHaveBeenCalledWith({
        title: reminders.save_failed,
        description: "Nej tack.",
        variant: "destructive",
      }),
    );
    expect(onSaved).not.toHaveBeenCalled();
  });
});

describe("useInvoiceListReminders", () => {
  const SUMMARY = "GET /reminders/overview?view=summary";
  const DISMISSAL = "GET /reminders/offer-dismissal";
  const summary = {
    available: true,
    enabled: false,
    enabledAt: null,
    collectionsConnected: false,
    offerableCount: 2,
  };
  const list = (active = true) =>
    renderHook(() => useInvoiceListReminders(active), { wrapper: Providers });

  it("reads nothing while the product switch is off or the list is loading", async () => {
    list(false);
    switches.sending = false;
    list(true);
    await settled();
    expect(apiFetch).not.toHaveBeenCalled();
  });

  it("offers the overdue invoices until this user dismisses it", async () => {
    answers[SUMMARY] = () => json({ data: summary });
    answers[DISMISSAL] = () => json({ data: { dismissed: false } });
    answers["POST /notices/dismiss"] = () => json({}, 404);
    const { result } = list();
    await waitFor(() => expect(result.current.offerShown).toBe(true));
    expect(result.current.offerCount).toBe(2);
    act(() => result.current.dismiss());
    expect(result.current.offerShown).toBe(false);
    expect(calls("POST /notices/dismiss")).toEqual([
      { notice_id: "reminders_turn_on_offer" },
    ]);
    expect(calls(SUMMARY)).toHaveLength(1);
  });

  it("keeps a dismissed offer away, and shows it when the dismissal cannot be read", async () => {
    answers[SUMMARY] = () => json({ data: summary });
    answers[DISMISSAL] = () => json({ data: { dismissed: true } });
    const dismissed = list();
    await waitFor(() => expect(dismissed.result.current.entry).toBe("offer"));
    expect(dismissed.result.current.offerShown).toBe(false);
    answers[DISMISSAL] = () => json({}, 500);
    const unread = list();
    await waitFor(() => expect(unread.result.current.offerShown).toBe(true));
  });

  it("shows the status control when reminders are on, without reading the dismissal", async () => {
    answers[SUMMARY] = () => json({ data: { ...summary, enabled: true } });
    const { result } = list();
    await waitFor(() => expect(result.current.entry).toBe("status"));
    expect(calls(DISMISSAL)).toHaveLength(0);
    act(() => result.current.openSheet());
    expect(result.current.sheet.open).toBe(true);
  });

  it("puts the count and both ways out in the offer row", () => {
    const onOpen = vi.fn();
    const onDismiss = vi.fn();
    show(<RemindersOfferRow count={2} onOpen={onOpen} onDismiss={onDismiss} />);
    expect(screen.getByText(/^2 förfallna fakturor/)).toBeTruthy();
    fireEvent.click(button(reminders.offer_action));
    fireEvent.click(button(reminders.offer_dismiss));
    expect(onOpen).toHaveBeenCalledTimes(1);
    expect(onDismiss).toHaveBeenCalledTimes(1);
  });
});
