// @vitest-environment jsdom

import { TooltipProvider } from "@fortknox/ui/components/tooltip-provider";
import { QueryClientProvider } from "@tanstack/react-query";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { createTranslator, IntlProvider } from "use-intl";
import {
  afterEach,
  beforeAll,
  beforeEach,
  describe,
  expect,
  it,
  vi,
} from "vitest";
import {
  premiumRuleSentence,
  premiumRuleState,
} from "@/components/salary/premium-rules/ShiftPremiumRulesList";
import { ShiftPremiumRulesPanel } from "@/components/salary/premium-rules/ShiftPremiumRulesPanel";
import sv from "@/messages/sv.json";
import { makeQueryClient } from "@/providers/react-query";
import type { ShiftPremiumRule } from "@/types";

/** Fortknox's own cases; Accounted has no test that renders the rule list or its settings panel. */

const mocks = vi.hoisted(() => ({
  apiFetch: vi.fn(),
  toast: vi.fn(),
  role: "owner" as string | null,
}));
vi.mock("@/lib/extensions/api-fetch", () => ({ apiFetch: mocks.apiFetch }));
vi.mock("@fortknox/ui/hooks/use-toast", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@fortknox/ui/hooks/use-toast")>()),
  useToast: () => ({ toast: mocks.toast }),
}));
vi.mock("@/contexts/CompanyContext", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/contexts/CompanyContext")>()),
  useCompany: () => ({ role: mocks.role }),
}));
vi.mock("@/lib/reference-data/hooks", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/lib/reference-data/hooks")>()),
  useEmployees: () => ({
    employees: [{ id: "e1", first_name: "Anna", last_name: "Berg" }],
  }),
}));
vi.mock("@/lib/dates/iso", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/lib/dates/iso")>()),
  todayIsoStockholm: () => TODAY,
}));

const T = sv.premium_rules;
const TODAY = "2026-10-05";

function rule(overrides: Partial<ShiftPremiumRule> = {}): ShiftPremiumRule {
  return {
    id: "r1",
    company_id: "c1",
    name: "OB kväll",
    applies_to_all_employees: true,
    applies_to_employee_ids: [],
    day_of_week: [1, 2, 3, 4, 5],
    start_time: "18:00:00",
    end_time: "22:00:00",
    amount_form: "percent_of_hourly",
    premium_percent: 50,
    monthly_divisor: null,
    sek_per_hour: null,
    hourly_divisor: null,
    valid_from: "2026-01-01",
    valid_to: null,
    item_type: "ob_weekday_evening",
    priority: 0,
    is_active: true,
    created_at: "2026-01-01T00:00:00Z",
    updated_at: "2026-01-01T00:00:00Z",
    created_by: null,
    ...overrides,
  };
}

const t = createTranslator({
  locale: "sv",
  messages: sv,
  namespace: "premium_rules",
}) as unknown as Parameters<typeof premiumRuleSentence>[1];
const sentence = (overrides: Partial<ShiftPremiumRule>, lowerRest = true) =>
  premiumRuleSentence(rule(overrides), t, { today: TODAY, lowerRest }).replace(
    /\s/g,
    " ",
  );

describe("premiumRuleState", () => {
  it("is ended the day after its last date and ends soon within 31 days", () => {
    const state = (valid_to: string | null, is_active = true) =>
      premiumRuleState(rule({ valid_to, is_active }), TODAY);
    expect(state(null)).toBe("current");
    expect(state("2026-10-04")).toBe("ended");
    expect(state("2026-10-05")).toBe("ends_soon");
    expect(state("2026-11-05")).toBe("ends_soon");
    expect(state("2026-11-06")).toBe("current");
    expect(state("2026-10-04", false)).toBe("off");
  });
});

describe("premiumRuleSentence", () => {
  it("reads name, days and window, amount and validity", () => {
    expect(sentence({})).toBe(
      "OB kväll · Mån-fre 18:00 till 22:00 · 50 % av timlönen · från 2026-01-01",
    );
  });

  it("collapses runs of days, lists the rest and names every day and the holidays", () => {
    const days = (day_of_week: number[], lowerRest = true) =>
      sentence({ day_of_week }, lowerRest).split(" · ")[1];
    expect(days([7, 1, 2, 4, 6])).toBe(
      "Mån-tis, tor, lör-sön 18:00 till 22:00",
    );
    expect(days([1, 3], false)).toBe("Mån, Ons 18:00 till 22:00");
    expect(days([1, 2, 3, 4, 5, 6, 7])).toBe("Alla dagar 18:00 till 22:00");
    expect(sentence({ item_type: "ob_holiday" }).split(" · ")[1]).toBe(
      "Helgdagar 18:00 till 22:00",
    );
  });

  it("leaves the window out of a whole day", () => {
    expect(
      sentence({ start_time: "00:00:00", end_time: "00:00" }).split(" · ")[1],
    ).toBe("Mån-fre");
  });

  it("states each amount form", () => {
    const amount = (overrides: Partial<ShiftPremiumRule>) =>
      sentence(overrides).split(" · ")[2];
    expect(amount({ premium_percent: 33.5, hourly_divisor: 166 })).toBe(
      "33,5 % av timlönen (månadslönen / 166)",
    );
    expect(
      amount({ amount_form: "monthly_divisor", monthly_divisor: 480 }),
    ).toBe("Månadslönen / 480 per timme");
    expect(
      amount({ amount_form: "sek_per_hour", sek_per_hour: 27.59 }),
    ).toMatch(/^27,59 (kr|SEK) per timme$/);
  });

  it("states the end unless the chip does, the named employees and the switched-off state", () => {
    const tail = (overrides: Partial<ShiftPremiumRule>) =>
      sentence(overrides).split(" · ").slice(3);
    expect(tail({ valid_to: "2026-12-31" })).toEqual([
      "2026-01-01 till 2026-12-31",
    ]);
    expect(tail({ valid_from: null, valid_to: "2026-12-31" })).toEqual([
      "till 2026-12-31",
    ]);
    expect(tail({ valid_to: "2026-10-31" })).toEqual(["från 2026-01-01"]);
    expect(tail({ valid_from: null })).toEqual([]);
    expect(
      tail({
        applies_to_all_employees: false,
        applies_to_employee_ids: ["e1", "e2"],
        is_active: false,
      }),
    ).toEqual(["från 2026-01-01", "2 anställda", "avstängd"]);
  });
});

const json = (body: unknown, status = 200) =>
  new Response(JSON.stringify(body), { status });
const listed = (...rules: ShiftPremiumRule[]) => json({ data: rules });
const REFUSAL = {
  error: {
    code: "SOME_REFUSAL",
    message: "Regeln kunde inte sparas.",
    message_en: "The rule could not be saved.",
  },
};
const LIST_PATH = "/salary/premium-rules?include_inactive=true";
const calls = () =>
  mocks.apiFetch.mock.calls.map(([path, init]) => [
    init?.method ?? "GET",
    path,
    ...(init?.body ? [JSON.parse(init.body)] : []),
  ]);

function mount() {
  render(
    <IntlProvider locale="sv" messages={sv} timeZone="Europe/Stockholm">
      <QueryClientProvider client={makeQueryClient()}>
        <TooltipProvider>
          <ShiftPremiumRulesPanel />
        </TooltipProvider>
      </QueryClientProvider>
    </IntlProvider>,
  );
}

async function pick(name: string, item: string) {
  fireEvent.keyDown(
    await screen.findByRole("button", {
      name: T.row_menu.replace("{name}", name),
    }),
    { key: "Enter" },
  );
  fireEvent.click(await screen.findByRole("menuitem", { name: item }));
}

describe("ShiftPremiumRulesPanel", () => {
  beforeAll(() => {
    vi.stubGlobal(
      "ResizeObserver",
      class {
        observe() {}
        unobserve() {}
        disconnect() {}
      },
    );
    Element.prototype.scrollIntoView = () => {};
  });
  beforeEach(() => {
    mocks.apiFetch.mockReset();
    mocks.toast.mockReset();
    mocks.role = "owner";
  });
  afterEach(cleanup);

  it("lists current rules by name before ended and switched-off ones, with the chip on the one ending", async () => {
    mocks.apiFetch.mockResolvedValueOnce(
      listed(
        rule({ id: "1", name: "Avstängd", is_active: false }),
        rule({ id: "2", name: "Övertid", valid_to: "2026-10-31" }),
        rule({ id: "3", name: "Avslutad", valid_to: "2026-09-30" }),
        rule({ id: "4", name: "Natt" }),
      ),
    );
    mount();
    const rows = await screen.findAllByRole("listitem");
    expect(rows.map((row) => row.textContent?.split(" · ")[0])).toEqual([
      "Natt",
      "Övertid",
      "Avslutad",
      "Avstängd",
    ]);
    expect(rows.map((row) => row.textContent?.includes("Slutar "))).toEqual([
      false,
      true,
      false,
      false,
    ]);
    expect(within(rows[1]).getByText("Slutar 2026-10-31")).toBeTruthy();
    expect(calls()).toEqual([["GET", LIST_PATH]]);
  });

  it("shows a viewer the rules without any action", async () => {
    mocks.role = "viewer";
    mocks.apiFetch.mockResolvedValueOnce(listed(rule()));
    mount();
    await screen.findByRole("listitem");
    expect(screen.queryByRole("button", { name: T.new })).toBeNull();
    expect(screen.queryByRole("button", { name: /^Fler val/ })).toBeNull();
  });

  it("creates a rule from the empty state; a refusal stays in the dialog", async () => {
    mocks.apiFetch
      .mockResolvedValueOnce(listed())
      .mockResolvedValueOnce(json(REFUSAL, 409))
      .mockResolvedValueOnce(json({ data: rule() }, 201))
      .mockResolvedValueOnce(listed(rule()));
    mount();
    expect(await screen.findByText(T.empty_title)).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: T.new }));
    fireEvent.change(screen.getByLabelText(T.field_name), {
      target: { value: "OB kväll" },
    });
    fireEvent.change(
      screen.getByPlaceholderText(T.amount_placeholder_percent_of_hourly),
      { target: { value: "50" } },
    );
    const save = () =>
      fireEvent.click(screen.getByRole("button", { name: T.save }));
    save();
    expect(await screen.findByText(REFUSAL.error.message)).toBeTruthy();
    save();
    expect(await screen.findByRole("listitem")).toBeTruthy();
    expect(screen.queryByRole("dialog")).toBeNull();
    const [, refused, created, reloaded] = calls();
    expect(created).toEqual(refused);
    expect(created).toEqual([
      "POST",
      "/salary/premium-rules",
      expect.objectContaining({ name: "OB kväll", premium_percent: 50 }),
    ]);
    expect(reloaded).toEqual(["GET", LIST_PATH]);
  });

  it("edits a rule from its own values", async () => {
    mocks.apiFetch
      .mockResolvedValueOnce(listed(rule()))
      .mockResolvedValueOnce(json({ data: rule() }))
      .mockResolvedValueOnce(listed(rule({ name: "OB sen kväll" })));
    mount();
    await pick("OB kväll", T.edit);
    const name = await screen.findByLabelText<HTMLInputElement>(T.field_name);
    expect(name.value).toBe("OB kväll");
    fireEvent.change(name, { target: { value: "OB sen kväll" } });
    fireEvent.click(screen.getByRole("button", { name: T.save }));
    expect(await screen.findByText(/^OB sen kväll · /)).toBeTruthy();
    expect(calls()[1]).toEqual([
      "PATCH",
      "/salary/premium-rules/r1",
      expect.objectContaining({ name: "OB sen kväll", start_time: "18:00" }),
    ]);
  });

  it("switches a rule off, and toasts a refusal", async () => {
    mocks.apiFetch
      .mockResolvedValueOnce(listed(rule()))
      .mockResolvedValueOnce(json(REFUSAL, 409))
      .mockResolvedValueOnce(listed(rule()));
    mount();
    await pick("OB kväll", T.switch_off);
    await waitFor(() => expect(mocks.apiFetch).toHaveBeenCalledTimes(3));
    expect(calls()[1]).toEqual([
      "PATCH",
      "/salary/premium-rules/r1",
      { is_active: false },
    ]);
    expect(mocks.toast).toHaveBeenCalledWith({
      title: REFUSAL.error.message,
      variant: "destructive",
    });
  });

  it("asks before deleting and says when the rule was switched off instead", async () => {
    mocks.apiFetch
      .mockResolvedValueOnce(listed(rule()))
      .mockResolvedValueOnce(json({ data: { deactivated: true } }))
      .mockResolvedValueOnce(listed(rule({ is_active: false })));
    mount();
    await pick("OB kväll", T.delete);
    expect(await screen.findByText(T.delete_title)).toBeTruthy();
    expect(mocks.apiFetch).toHaveBeenCalledTimes(1);
    fireEvent.click(screen.getByRole("button", { name: T.delete }));
    expect(await screen.findByText(/ · avstängd$/)).toBeTruthy();
    expect(calls()[1]).toEqual(["DELETE", "/salary/premium-rules/r1"]);
    expect(mocks.toast).toHaveBeenCalledWith({ title: T.deactivated_instead });
  });

  it("replaces the rows with a retry when the first read fails", async () => {
    mocks.apiFetch
      .mockResolvedValueOnce(json({}, 500))
      .mockResolvedValueOnce(listed(rule()));
    mount();
    expect(await screen.findByText(T.load_failed)).toBeTruthy();
    expect(screen.queryByRole("button", { name: T.new })).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: T.retry }));
    expect(await screen.findByRole("listitem")).toBeTruthy();
    expect(screen.queryByText(T.load_failed)).toBeNull();
  });

  it("keeps rules already on screen, without actions, when a later read fails", async () => {
    mocks.apiFetch
      .mockResolvedValueOnce(listed(rule()))
      .mockResolvedValueOnce(json({ data: rule() }))
      .mockResolvedValueOnce(json({}, 500));
    mount();
    await pick("OB kväll", T.switch_off);
    expect(await screen.findByText(T.load_failed)).toBeTruthy();
    expect(screen.getByRole("listitem")).toBeTruthy();
    expect(screen.queryByRole("button", { name: /^Fler val/ })).toBeNull();
  });
});
