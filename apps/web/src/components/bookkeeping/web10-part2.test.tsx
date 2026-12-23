// @vitest-environment jsdom
import { TooltipProvider } from "@fortknox/ui/components/tooltip";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import type { ReactNode } from "react";
import { IntlProvider } from "use-intl";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  type CompanyContextValue,
  CompanyProvider,
} from "@/contexts/CompanyContext";
import type { TransitionSplitCandidate } from "@/lib/bokslut/assets/transition-split-service";
import { K3_RELIEF_RULES } from "@/lib/bokslut/k3-transition/transition";
import type { DeferredTaxSnapshot } from "@/lib/bokslut/tax-provision/deferred-tax-service";
import sv from "@/messages/sv.json";
import { DeferredTaxCard } from "./year-end/DeferredTaxCard";
import { K3TransitionCard } from "./year-end/K3TransitionCard";
import { LossCarryforwardRegister } from "./year-end/LossCarryforwardRegister";
import {
  manualDifferencesOf,
  manualDraft,
} from "./year-end/ManualDifferencesEditor";
import { TransitionSplitDialog } from "./year-end/TransitionSplitDialog";

/** Fortknox-only cases: Accounted has no tests of these year-end cards. */

type Call = { method: string; path: string; body: unknown };
type Reply = { status?: number; json: unknown };
const api = vi.hoisted(() => ({
  calls: [] as Call[],
  replies: {} as Record<string, Reply>,
}));
vi.mock("@/lib/extensions/api-fetch", async (importOriginal) => ({
  ...(await importOriginal<object>()),
  apiFetch: async (
    path: string,
    init: { method?: string; body?: string } = {},
  ) => {
    const method = init.method ?? "GET";
    api.calls.push({
      method,
      path,
      body: init.body ? JSON.parse(init.body) : undefined,
    });
    const reply = api.replies[`${method} ${path}`];
    if (!reply) throw new Error(`no reply for ${method} ${path}`);
    return new Response(JSON.stringify(reply.json), {
      status: reply.status ?? 200,
    });
  },
}));

const company = (role: "owner" | "viewer") =>
  ({
    company: { id: "c1", name: "Acme AB", entity_type: "aktiebolag" },
    role,
    companies: [],
    isTeamMember: false,
    team: null,
    isSandbox: false,
    capabilities: [],
    assistantAvailable: true,
  }) as unknown as CompanyContextValue;

function show(node: ReactNode, role: "owner" | "viewer" = "owner") {
  return render(
    <IntlProvider locale="sv" messages={sv} timeZone="Europe/Stockholm">
      <CompanyProvider value={company(role)}>
        <TooltipProvider>{node}</TooltipProvider>
      </CompanyProvider>
    </IntlProvider>,
  );
}

const button = (name: string | RegExp) =>
  screen.getByRole<HTMLButtonElement>("button", { name });
const type = (label: string | RegExp, value: string) =>
  fireEvent.change(screen.getByLabelText(label), { target: { value } });
const writes = () => api.calls.filter((c) => c.method !== "GET");
const refusal = (message: string) => ({
  status: 400,
  json: { error: { code: "X", message, message_en: message } },
});

beforeEach(() => {
  api.calls.length = 0;
  api.replies = {};
});
afterEach(cleanup);

describe("manualDifferencesOf", () => {
  it("rounds to the öre and trims the name", () => {
    expect(
      manualDifferencesOf([
        {
          key: 1,
          label: " Avsättning ",
          nature: "liability",
          carrying: "1.005",
          tax: "0",
        },
      ]),
    ).toEqual([
      {
        label: "Avsättning",
        nature: "liability",
        carrying_amount: 1.01,
        tax_value: 0,
      },
    ]);
  });

  it("is null when a row lacks a name or an amount", () => {
    expect(manualDifferencesOf([manualDraft()])).toBeNull();
    expect(
      manualDifferencesOf([
        { key: 1, label: "A", nature: "asset", carrying: "10", tax: "" },
      ]),
    ).toBeNull();
    expect(manualDifferencesOf([])).toEqual([]);
  });
});

describe("DeferredTaxCard", () => {
  const PUT = "PUT /bookkeeping/fiscal-periods/p1/deferred-tax";
  const snapshot: DeferredTaxSnapshot = {
    rate: 0.206,
    closingDeficit: 50000,
    assessment: { loss_recognised: false, loss_reason: null, manual_items: [] },
    items: [
      {
        kind: "building",
        label: "Lager",
        carrying_amount: 100000,
        tax_value: 80000,
        temporary_difference: 20000,
        tax_rate: 0.206,
        deferred_tax: 4120,
      },
      {
        kind: "manual",
        label: "Garantiavsättning",
        carrying_amount: 0,
        tax_value: 0,
        temporary_difference: -1000,
        tax_rate: 0.206,
        deferred_tax: -206,
      },
    ],
    opening: 0,
    closing: 3914,
    change: 3914,
    needsInputs: false,
  };

  it("lists the differences and states the rate as a percentage", () => {
    show(
      <DeferredTaxCard periodId="p1" snapshot={snapshot} onSaved={vi.fn()} />,
    );
    expect(screen.getByText("Byggnad")).toBeTruthy();
    expect(screen.getByText("Garantiavsättning")).toBeTruthy();
    expect(screen.getByText(/\(20\.6\s%\)/)).toBeTruthy();
    expect(screen.queryByText(/inget underlag är sparat/)).toBeNull();
  });

  it("asks for the reason before it saves a recognised loss, then hands on the new dispositions", async () => {
    const onSaved = vi.fn();
    api.replies[PUT] = { json: { data: { proposals: [] } } };
    show(
      <DeferredTaxCard periodId="p1" snapshot={snapshot} onSaved={onSaved} />,
    );
    fireEvent.click(screen.getByRole("checkbox"));
    fireEvent.click(button("Spara och räkna om"));
    expect(
      screen.getByText(/^Fyll i namn och belopp för varje skillnad/),
    ).toBeTruthy();
    expect(api.calls).toEqual([]);

    type("Vad talar övertygande för det?", " Tecknade avtal ");
    fireEvent.click(button("Spara och räkna om"));
    await waitFor(() =>
      expect(onSaved).toHaveBeenCalledWith({ proposals: [] }),
    );
    expect(writes()).toEqual([
      {
        method: "PUT",
        path: "/bookkeeping/fiscal-periods/p1/deferred-tax",
        body: {
          loss_recognised: true,
          loss_reason: "Tecknade avtal",
          manual_items: [],
        },
      },
    ]);
  });

  it("shows a refusal and does not report a save", async () => {
    const onSaved = vi.fn();
    api.replies[PUT] = refusal("Året är låst.");
    show(
      <DeferredTaxCard
        periodId="p1"
        snapshot={{ ...snapshot, needsInputs: true }}
        onSaved={onSaved}
      />,
    );
    expect(screen.getByText(/inget underlag är sparat/)).toBeTruthy();
    fireEvent.click(button("Spara och räkna om"));
    expect(await screen.findByText("Året är låst.")).toBeTruthy();
    expect(onSaved).not.toHaveBeenCalled();
  });

  it("locks saving for a viewer", () => {
    show(
      <DeferredTaxCard periodId="p1" snapshot={snapshot} onSaved={vi.fn()} />,
      "viewer",
    );
    expect(button("Spara och räkna om").disabled).toBe(true);
  });
});

const ASSET: TransitionSplitCandidate = {
  asset_id: "a1",
  name: "Verkstad",
  category: "building",
  acquisition_date: "2020-01-01",
  status: "plain",
  cost: 1000000,
  accumulated: 100000,
  carrying_amount: 900000,
  months_used: 60,
  components: [],
} as TransitionSplitCandidate;

describe("K3TransitionCard", () => {
  const LOAD = "GET /bookkeeping/k3-transition?fiscal_period_id=p1";
  const year = {
    fiscal_period_id: "p1",
    framework: "k3",
    framework_source: "manual",
    framework_confirmed: true,
    open: true,
  };
  const transition = {
    id: "t1",
    fiscal_period_id: "p1",
    deferred_tax_relief: true,
    relief_rules: ["35.22"],
    changed_principles: "Komponenter",
    journal_entry_id: null,
    opening_deferred_tax: 0,
    deferred_tax_items: [],
    committed_at: null,
  };
  const loads = (over: object) => {
    api.replies[LOAD] = {
      json: {
        data: {
          transition: null,
          committed: false,
          period: { id: "p1", name: "2026" },
          assets: [],
          year,
          ...over,
        },
      },
    };
  };

  it("copies the nine relief rules, 35.27 left to its own choice", () => {
    expect(K3_RELIEF_RULES.map((rule) => rule.code)).toEqual([
      "35.21",
      "35.22",
      "35.23",
      "35.24",
      "35.25",
      "35.26",
      "35.28",
      "35.29",
      "35.34",
    ]);
    for (const rule of K3_RELIEF_RULES)
      expect(rule.label).toContain(`(punkt ${rule.code})`);
  });

  it("renders nothing for a K2 year", async () => {
    loads({ year: { ...year, framework: "k2" } });
    const { container } = show(<K3TransitionCard periodId="p1" />);
    await waitFor(() => expect(container.textContent).toBe(""));
    expect(container.querySelector("*")).toBeNull();
  });

  it("says where a committed or elsewhere started transition stands", async () => {
    loads({ transition, committed: true });
    show(<K3TransitionCard periodId="p1" />);
    expect(
      await screen.findByText("Övergången till K3 är bokförd."),
    ).toBeTruthy();
    cleanup();
    loads({
      transition: { ...transition, fiscal_period_id: "p0" },
      period: { id: "p0", name: "2025" },
    });
    show(<K3TransitionCard periodId="p1" />);
    expect(
      await screen.findByText("Övergången till K3 är påbörjad för 2025."),
    ).toBeTruthy();
  });

  it("offers a retry when the first load fails", async () => {
    api.replies[LOAD] = refusal("Något gick fel");
    show(<K3TransitionCard periodId="p1" />);
    expect(await screen.findByText("Något gick fel")).toBeTruthy();
    loads({});
    fireEvent.click(screen.getByRole("button"));
    expect(await screen.findByText(/är det här övergångsåret/)).toBeTruthy();
  });

  it("starts the transition on the year shown", async () => {
    loads({});
    api.replies["POST /bookkeeping/k3-transition"] = {
      status: 201,
      json: { data: transition },
    };
    show(<K3TransitionCard periodId="p1" />);
    const start = await screen.findByRole("button", {
      name: "Påbörja övergången för det här året",
    });
    loads({ transition });
    fireEvent.click(start);
    expect(await screen.findByText("Tillämpade lättnadsregler")).toBeTruthy();
    expect(writes()).toEqual([
      {
        method: "POST",
        path: "/bookkeeping/k3-transition",
        body: { fiscal_period_id: "p1" },
      },
    ]);
  });

  it("previews the adjustments and posts them only after the confirmation", async () => {
    loads({ transition, assets: [ASSET] });
    api.replies["POST /bookkeeping/k3-transition/preview"] = {
      json: {
        data: {
          transition_date: "2026-01-01",
          equity_account: "2091",
          lines: [
            {
              account_number: "1630",
              debit_amount: 1000,
              credit_amount: 0,
              line_description: "Leasing",
            },
            {
              account_number: "2091",
              debit_amount: 0,
              credit_amount: 1000,
              line_description: "Leasing",
            },
          ],
          warnings: ["Kontrollera 1630."],
        },
      },
    };
    api.replies["POST /bookkeeping/k3-transition/commit"] = {
      json: { data: { transition } },
    };
    show(<K3TransitionCard periodId="p1" />);
    expect(await screen.findByText("En plan för hela tillgången")).toBeTruthy();
    expect(button("Bokför övergången").disabled).toBe(true);

    fireEvent.click(button("Lägg till justering"));
    type("Konto", "163");
    type("Belopp", "1000");
    type("Beskrivning", " Leasing ");
    fireEvent.click(button("Förhandsgranska verifikationen"));
    expect(
      screen.getByText(/^Ange konto, belopp och beskrivning/),
    ).toBeTruthy();
    expect(writes()).toEqual([]);

    type("Konto", "1630");
    fireEvent.click(button("Förhandsgranska verifikationen"));
    expect(await screen.findByText("Kontrollera 1630.")).toBeTruthy();
    const input = {
      adjustments: [
        { account_number: "1630", amount: 1000, description: "Leasing" },
      ],
      loss_carryforward: null,
      manual_items: [],
    };
    expect(writes().at(-1)?.body).toEqual(input);

    await waitFor(() =>
      expect(button("Bokför övergången").disabled).toBe(false),
    );
    fireEvent.click(button("Bokför övergången"));
    const dialog = await screen.findByRole("dialog");
    expect(dialog.textContent).toContain("daterad 2026-01-01");
    expect(dialog.textContent).toContain("mot 2091");
    expect(writes()).toHaveLength(1);
    loads({ transition, committed: true });
    fireEvent.click(
      within(dialog).getByRole("button", { name: "Bokför övergången" }),
    );
    expect(
      await screen.findByText("Övergången till K3 är bokförd."),
    ).toBeTruthy();
    expect(writes().at(-1)).toEqual({
      method: "POST",
      path: "/bookkeeping/k3-transition/commit",
      body: input,
    });
  });

  it("saves the note facts, and keeps the transition while an asset is split", async () => {
    loads({
      transition,
      assets: [{ ...ASSET, status: "split", components: [{}, {}] }],
    });
    api.replies["PATCH /bookkeeping/k3-transition"] = {
      json: { data: transition },
    };
    show(<K3TransitionCard periodId="p1" />);
    expect(await screen.findByText("Uppdelad på 2 komponenter")).toBeTruthy();
    expect(button("Ändra")).toBeTruthy();
    expect(button("Ta bort övergången").disabled).toBe(true);
    fireEvent.click(screen.getByRole("checkbox", { name: /punkt 35\.34/ }));
    fireEvent.click(button("Spara upplysningarna"));
    await waitFor(() =>
      expect(writes()).toEqual([
        {
          method: "PATCH",
          path: "/bookkeeping/k3-transition",
          body: {
            relief_rules: ["35.22", "35.34"],
            changed_principles: "Komponenter",
          },
        },
      ]),
    );
  });
});

describe("TransitionSplitDialog", () => {
  const PUT = "PUT /assets/a1/transition-split";

  it("sends each component, land without a useful life", async () => {
    const onSaved = vi.fn();
    const onOpenChange = vi.fn();
    api.replies[PUT] = { json: { data: {} } };
    show(
      <TransitionSplitDialog
        asset={ASSET}
        open
        onOpenChange={onOpenChange}
        onSaved={onSaved}
      />,
    );
    const names = screen.getAllByLabelText("Komponent");
    const amounts = screen.getAllByLabelText("Redovisat värde");
    const lives = screen.getAllByLabelText("Nyttjandeperiod, månader");
    fireEvent.change(names[0], { target: { value: "Stomme" } });
    fireEvent.change(amounts[0], { target: { value: "700000" } });
    fireEvent.click(button("Spara uppdelningen"));
    expect(screen.getByText("Övergången kunde inte sparas.")).toBeTruthy();
    expect(api.calls).toEqual([]);

    fireEvent.change(lives[0], { target: { value: "600" } });
    fireEvent.change(names[1], { target: { value: "Tomt" } });
    fireEvent.change(amounts[1], { target: { value: "200000" } });
    fireEvent.click(screen.getAllByRole("checkbox")[1]);
    fireEvent.click(button("Spara uppdelningen"));
    await waitFor(() => expect(onOpenChange).toHaveBeenCalledWith(false));
    expect(onSaved).toHaveBeenCalledOnce();
    expect(writes()[0].body).toEqual({
      components: [
        {
          name: "Stomme",
          carrying_amount: 700000,
          useful_life_months: 600,
          salvage_value: 0,
        },
        {
          name: "Tomt",
          carrying_amount: 200000,
          useful_life_months: null,
          salvage_value: 0,
        },
      ],
    });
  });

  it("undoes a split by sending no components", async () => {
    api.replies[PUT] = { json: { data: {} } };
    show(
      <TransitionSplitDialog
        asset={{
          ...ASSET,
          status: "split",
          components: [
            {
              name: "Tak",
              carrying_amount: 900000,
              useful_life_months: 300,
              salvage_value: 0,
            },
          ],
        }}
        open
        onOpenChange={vi.fn()}
        onSaved={vi.fn()}
      />,
    );
    expect(screen.getByLabelText<HTMLInputElement>("Komponent").value).toBe(
      "Tak",
    );
    fireEvent.click(button("Ångra uppdelningen"));
    await waitFor(() => expect(writes()[0]?.body).toEqual({ components: [] }));
  });
});

describe("LossCarryforwardRegister", () => {
  const LIST = "GET /bookkeeping/tax-loss-carryforwards";
  const PROPOSAL =
    "GET /bookkeeping/tax-loss-carryforwards/proposal?fiscal_period_id=p1";
  const row = {
    tax_loss_carryforward_id: "l0",
    fiscal_period_id: "p0",
    fiscal_period: { name: "2025", period_start: "", period_end: "" },
    fiscal_year: 2025,
    brought_forward: 0,
    source: "manual",
    result_before_deficit: null,
    group_contributions_received: 0,
    amount_block_reduction: 0,
    amount_block_manual: false,
    group_block_reduction: 0,
    group_block_manual: false,
    deductible: 0,
    taxable_result: null,
    carried_forward: null,
    ownership_change: null,
    group_block_active: false,
    note: null,
    document_id: null,
    tax_assessment_notice_id: null,
    warnings: [
      {
        code: "recompute_differs",
        message_sv: "Spara året igen",
        message_en: "Save again",
      },
    ],
  };
  const candidate = (source: string, amount: number | null) => ({
    source,
    amount,
    fiscal_period_id: "p0",
    fiscal_period_name: "2025",
  });
  const loads = (over: object = {}, years: object[] = [row]) => {
    api.replies[LIST] = { json: { data: { tax_loss_carryforwards: years } } };
    api.replies[PROPOSAL] = {
      json: {
        data: {
          fiscal_period: {
            id: "p1",
            name: "2026",
            period_start: "",
            period_end: "",
          },
          previous_fiscal_period: null,
          existing: null,
          candidates: [
            candidate("computed", 125000.5),
            {
              ...candidate("tax_assessment", null),
              tax_assessment_notice_id: "n1",
              decision_date: "2026-08-10",
            },
          ],
          result_before_deficit: -2000,
          ...over,
        },
      },
    };
  };
  const value = (label: string | RegExp) =>
    screen.getByLabelText<HTMLInputElement>(label).value;

  it("lists the years with their warnings and starts the new year from the roll-forward", async () => {
    loads();
    show(<LossCarryforwardRegister periodId="p1" onSaved={vi.fn()} />);
    expect(await screen.findByText("2025: Spara året igen")).toBeTruthy();
    expect(screen.getAllByText("Ej angivet")).toHaveLength(2);
    expect(value(/4\.14 a/)).toBe("125000,50");
    expect(screen.getByText("Föregående år i registret")).toBeTruthy();
  });

  it("calculates as a dry run, then saves the year and refreshes the tax adjustments", async () => {
    const onSaved = vi.fn();
    loads();
    const year = {
      ...row,
      tax_loss_carryforward_id: null,
      deductible: 125000.5,
      carried_forward: 127000.5,
      warnings: [],
    };
    api.replies["POST /bookkeeping/tax-loss-carryforwards?dry_run=true"] = {
      json: { data: year },
    };
    api.replies["POST /bookkeeping/tax-loss-carryforwards"] = {
      json: { data: year },
    };
    show(<LossCarryforwardRegister periodId="p1" onSaved={onSaved} />);
    fireEvent.click(
      await screen.findByRole("button", { name: /^Hämta från bokslutet/ }),
    );
    expect(value("Resultat före underskottsavdrag")).toBe("-2000,00");
    fireEvent.click(button("Beräkna"));
    expect(await screen.findByText("Dras av i år")).toBeTruthy();
    expect(onSaved).not.toHaveBeenCalled();

    fireEvent.click(button("Spara året"));
    await waitFor(() => expect(onSaved).toHaveBeenCalledOnce());
    const [dry, saved] = writes();
    expect(dry.path).toBe("/bookkeeping/tax-loss-carryforwards?dry_run=true");
    expect(saved.path).toBe("/bookkeeping/tax-loss-carryforwards");
    expect(saved.body).toEqual({
      fiscal_period_id: "p1",
      brought_forward: 125000.5,
      source: "computed",
      result_before_deficit: -2000,
      group_contributions_received: 0,
      amount_block_reduction: null,
      group_block_reduction: null,
      ownership_change: null,
      note: null,
      document_id: null,
      tax_assessment_notice_id: null,
    });
    expect(dry.body).toEqual(saved.body);
  });

  it("keeps the slutskattebesked as the source while its amount is typed", async () => {
    loads();
    api.replies["POST /bookkeeping/tax-loss-carryforwards?dry_run=true"] =
      refusal("Nej");
    show(<LossCarryforwardRegister periodId="p1" onSaved={vi.fn()} />);
    fireEvent.click(
      await screen.findByRole("button", { name: /^Slutskattebesked 2025/ }),
    );
    type(/4\.14 a/, "abc");
    fireEvent.click(button("Beräkna"));
    expect(screen.getByText(/^Ange belopp i kronor/)).toBeTruthy();
    expect(writes()).toEqual([]);
    type(/4\.14 a/, "90 000");
    fireEvent.click(button("Beräkna"));
    expect(await screen.findByText("Nej")).toBeTruthy();
    expect(writes()[0].body).toMatchObject({
      brought_forward: 90000,
      source: "tax_assessment",
      tax_assessment_notice_id: "n1",
    });
  });

  it("opens a saved year with its ownership change and sends both blocks", async () => {
    loads({
      existing: {
        ...row,
        fiscal_period_id: "p1",
        brought_forward: 1000,
        document_id: "d1",
        warnings: [],
        group_block_active: true,
        ownership_change: {
          date: "2026-03-01",
          source: "manual",
          amount_block: true,
          acquisition_cost: 100,
          capital_contributions: 0,
          group_block: true,
          group_block_last_year: 2031,
          amount_block_limit: 300,
        },
      },
    });
    api.replies["POST /bookkeeping/tax-loss-carryforwards?dry_run=true"] =
      refusal("Nej");
    show(<LossCarryforwardRegister periodId="p1" onSaved={vi.fn()} />);
    expect(await screen.findByText("Gräns enligt beloppsspärren")).toBeTruthy();
    type("Mottagna koncernbidrag som spärren gäller", "50");
    fireEvent.click(button("Beräkna"));
    await screen.findByText("Nej");
    expect(writes()[0].body).toMatchObject({
      document_id: "d1",
      group_contributions_received: 50,
      ownership_change: {
        date: "2026-03-01",
        amount_block: true,
        acquisition_cost: 100,
        capital_contributions: 0,
        group_block: true,
        group_block_last_year: 2031,
      },
    });
  });

  it("gives a viewer the register without the buttons", async () => {
    loads({}, []);
    show(
      <LossCarryforwardRegister periodId="p1" onSaved={vi.fn()} />,
      "viewer",
    );
    expect(await screen.findByText("Inga år i registret än.")).toBeTruthy();
    expect(screen.queryByRole("button", { name: "Spara året" })).toBeNull();
    expect(screen.getByLabelText<HTMLInputElement>(/4\.14 a/).disabled).toBe(
      true,
    );
  });
});
