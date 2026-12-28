// @vitest-environment jsdom
import { readFileSync } from "node:fs";
import path from "node:path";
import { TooltipProvider } from "@fortknox/ui/components/tooltip-provider";
import {
  act,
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
import type {
  Ink3Field,
  Ink3Inputs,
  Ink3Underlag,
} from "@/lib/reports/ink3/types";
import en from "@/messages/en.json";
import sv from "@/messages/sv.json";
import { INK3UnderlagView } from "./INK3UnderlagView";

/** reports.web.07 (no Accounted test renders it): the INK3 underlag of an ideell förening, over the pinned field table. */

const apiFetch = vi.hoisted(() => vi.fn());
vi.mock("@/lib/extensions/api-fetch", () => ({ apiFetch }));
vi.mock("@/lib/api-base-url", () => ({
  apiUrl: (url: string) => `api:${url}`,
}));
const state = vi.hoisted(() => ({ canWrite: true }));
vi.mock("@/components/ui/viewer-lock", () => ({
  useViewerLock: () => ({
    canWrite: state.canWrite,
    lockedTitle: state.canWrite ? undefined : "läsbehörighet",
  }),
}));
vi.mock("@/components/ui/account-number", () => ({
  AccountNumber: ({ number }: { number: string }) => <span>{number}</span>,
}));
vi.mock("./ReportExportMenu", () => ({
  ReportExportMenu: ({
    items,
    children,
  }: {
    items: { format: string; href: string }[];
    children?: ReactNode;
  }) => (
    <div>
      {items.map((item) => (
        <a key={item.format} href={item.href}>
          {item.format}
        </a>
      ))}
      {children}
    </div>
  ),
}));

const TABLE = JSON.parse(
  readFileSync(
    path.resolve(
      __dirname,
      "../../../../../services/api/src/api/reports/ink3/field_table_2026P4.json",
    ),
    "utf8",
  ),
) as { fields: Ink3Field[] };

const SUMS = new Set(["8663", "8763", "8685", "8785", "8695", "8795"]);
const KNOWN: Record<string, Partial<Ink3Field>> = {
  "8730": {
    value: 1_250_000,
    computed: 1_250_000,
    accounts: [
      {
        accountNumber: "1930",
        accountName: "Företagskonto",
        amount: 1_250_000,
        treatment: null,
      },
    ],
  },
  "8653": { value: 120_000, computed: 120_000 },
  "8673": {
    value: 0,
    computed: 0,
    needsInput: true,
    needsInputReason: "shared_account",
  },
  "8663": { value: 18_000, computed: 18_000 },
};

const FIELDS = TABLE.fields.map(
  (field): Ink3Field => ({
    ...field,
    value: null,
    computed: null,
    source: field.blankett === "INK3R" ? "books" : "input",
    overridable: !SUMS.has(field.code),
    needsInput: false,
    needsInputReason: null,
    accounts: [],
    ...KNOWN[field.code],
  }),
);

const UNDERLAG: Ink3Underlag = {
  fiscalYear: {
    id: "p1",
    name: "2026",
    start: "2026-01-01",
    end: "2026-12-31",
    isClosed: true,
  },
  beskattningsperiod: "2026P4",
  fieldTable: { beskattningsperiod: "2026P4", files: [] },
  companyInfo: { companyName: "Testföreningen", orgNumber: "8020012345" },
  allmannyttig: null,
  sufApplicable: false,
  fields: FIELDS,
  filing: {},
  accounts: [
    {
      accountNumber: "3010",
      accountName: "Försäljning",
      ruta: "6.4",
      amount: 120_000,
      treatment: null,
    },
  ],
  totals: {
    totalAssets: 1_250_000,
    totalEquityLiabilities: 1_249_999,
    bookkeepingResult: 18_000,
    taxableResult: 0,
    taxableSurplus: 0,
  },
  complete: false,
  warnings: ["Ange om föreningen är allmännyttig."],
};
const NOTHING: Ink3Inputs = {
  allmannyttig: null,
  accountTreatments: {},
  fieldOverrides: {},
};

const json = (body: unknown, status = 200) =>
  new Response(JSON.stringify(body), { status });
const plain = (text: string | null | undefined) =>
  (text ?? "").replace(/\s/g, " ").replace(/\u2212/g, "-");
const page = () => plain(document.body.textContent);

/** Answers the two reads, and a save as the API does: the inputs as they are stored. */
function answers(inputs: Ink3Inputs, underlag: Ink3Underlag = UNDERLAG) {
  apiFetch.mockImplementation(async (url: string, init?: RequestInit) => {
    if (init?.method === "PUT") {
      const body = JSON.parse(init.body as string);
      return json({
        data: {
          allmannyttig: body.allmannyttig,
          accountTreatments: body.account_treatments,
          fieldOverrides: body.field_overrides,
        },
      });
    }
    return json({ data: url.includes("/inputs") ? inputs : underlag });
  });
}
const saves = () =>
  apiFetch.mock.calls.filter(([, init]) => init?.method === "PUT");
const saved = (index = 0) => JSON.parse(saves()[index][1].body);
const reads = () =>
  apiFetch.mock.calls.filter(([, init]) => !init).map(([url]) => url as string);

const view = (locale: "sv" | "en" = "sv", periodId = "p1") => (
  <IntlProvider
    locale={locale}
    messages={locale === "sv" ? sv : en}
    timeZone="Europe/Stockholm"
  >
    <TooltipProvider>
      <INK3UnderlagView periodId={periodId} />
    </TooltipProvider>
  </IntlProvider>
);
async function show(locale: "sv" | "en" = "sv") {
  const shown = render(view(locale));
  await screen.findByRole("tablist");
  return shown;
}

const button = (name: string) => screen.getByRole("button", { name });
const field = (name: string) =>
  screen.getByRole("textbox", { name }) as HTMLInputElement;
const type = (name: string, value: string) =>
  fireEvent.change(field(name), { target: { value } });
const save = () => act(async () => void fireEvent.click(button("Spara")));
const rowOf = (code: string) =>
  screen
    .getAllByRole("row")
    .find((row) => within(row).queryByText(code) !== null) as HTMLElement;

beforeEach(() => {
  state.canWrite = true;
  Element.prototype.scrollIntoView = vi.fn();
  answers(NOTHING);
});
afterEach(() => {
  cleanup();
  apiFetch.mockReset();
});

describe("INK3UnderlagView", () => {
  it("shows the year, the figures, the totals and what to check", async () => {
    await show();
    expect(reads()).toEqual([
      "/reports/ink3?period_id=p1",
      "/reports/ink3/inputs?period_id=p1",
    ]);
    expect(page()).toContain(
      "Testföreningen · 2026 · Beskattningsperiod 2026P4 · Org.nr 802001-2345",
    );
    expect(page()).toContain("1 sak att kontrollera");
    expect(page()).toContain("Ange om föreningen är allmännyttig.");
    expect(page()).toContain("Summa tillgångar1 250 000");
    expect(page()).toContain("Summa eget kapital och skulder1 249 999");
    expect(plain(rowOf("8730").textContent)).toContain("1 250 000");
    // The taxable box waits for the user's figure; the sum follows its parts and offers no pencil.
    const incomeRow = (start: string) =>
      screen
        .getAllByRole("row")
        .find((row) => plain(row.textContent).startsWith(start)) as HTMLElement;
    expect(plain(incomeRow("6.4+").textContent)).toBe(
      "6.4+Nettoomsättning120 000 krAnge belopp0 kr",
    );
    const result = incomeRow("6.20");
    expect(plain(result.textContent)).toContain("18 000");
    expect(within(result).queryByRole("button")).toBeNull();
    expect(within(rowOf("8695")).queryByRole("textbox")).toBeNull();
    expect(screen.getByText("pdf").getAttribute("href")).toBe(
      "api:/reports/ink3?period_id=p1&format=pdf",
    );
    expect(screen.queryByRole("button", { name: "Spara" })).toBeNull();
  });

  it("opens the accounts behind a ruta", async () => {
    await show();
    expect(page()).not.toContain("Företagskonto");
    const toggle = button("Visa konton för ruta 5.11");
    expect(toggle.getAttribute("aria-expanded")).toBe("false");
    fireEvent.click(toggle);
    expect(page()).toContain("1930 Företagskonto1 250 000");
    fireEvent.click(button("Dölj konton för ruta 5.11"));
    expect(page()).not.toContain("Företagskonto");
  });

  it("saves the statement, a treatment and an override, then reads the underlag again", async () => {
    await show();
    fireEvent.click(screen.getByRole("tab", { name: "Ja" }));
    fireEvent.keyDown(
      screen.getByRole("combobox", { name: "Behandling 3010" }),
      { key: "Enter" },
    );
    fireEvent.keyDown(
      await screen.findByRole("option", { name: "Skattepliktig" }),
      { key: "Enter" },
    );
    // A pencil opens the box on the computed figure.
    fireEvent.click(button("Ändra beloppet i ruta 5.11"));
    expect(field("Ändra beloppet i ruta 5.11").value).toBe("1250000");
    expect(plain(rowOf("8730").textContent)).toContain("Ändrat");
    type("Ändra beloppet i ruta 5.11", "\u22121 250\u00a0001");
    type("Ändra beloppet i ruta 7.5d", " 300 ");
    await save();
    expect(saves()[0][0]).toBe("/reports/ink3/inputs?period_id=p1");
    expect(saved()).toEqual({
      allmannyttig: true,
      account_treatments: { "3010": "taxable" },
      field_overrides: { "8730": -1250001, "8689": 300 },
    });
    await waitFor(() => expect(reads()).toHaveLength(4));
  });

  it("takes an override, a treatment and an answer back", async () => {
    answers({
      allmannyttig: false,
      accountTreatments: { "3010": "shared" },
      fieldOverrides: { "8730": 7, "8689": 300, gone: 1 },
    });
    await show();
    expect(field("Ändra beloppet i ruta 5.11").value).toBe("7");
    fireEvent.click(button("Använd beräknat belopp i ruta 5.11"));
    expect(plain(rowOf("8730").textContent)).toContain("1 250 000");
    type("Ändra beloppet i ruta 7.5d", "");
    fireEvent.click(screen.getByRole("tab", { name: "Inte angett" }));
    fireEvent.keyDown(
      screen.getByRole("combobox", { name: "Behandling 3010" }),
      { key: "Enter" },
    );
    fireEvent.keyDown(
      await screen.findByRole("option", { name: "Inte angett" }),
      { key: "Enter" },
    );
    await save();
    expect(saved()).toEqual({
      allmannyttig: null,
      account_treatments: {},
      field_overrides: {},
    });
  });

  it("discards what was typed", async () => {
    await show();
    type("Ändra beloppet i ruta 7.5d", "300");
    fireEvent.click(button("Ångra"));
    expect(field("Ändra beloppet i ruta 7.5d").value).toBe("");
    expect(screen.queryByRole("button", { name: "Spara" })).toBeNull();
    expect(saves()).toEqual([]);
    // An emptied box is no change either.
    type("Ändra beloppet i ruta 7.5d", "300");
    type("Ändra beloppet i ruta 7.5d", "");
    expect(screen.queryByRole("button", { name: "Spara" })).toBeNull();
  });

  it("refuses öre and letters before anything is sent", async () => {
    await show();
    type("Ändra beloppet i ruta 7.5d", "12,50");
    await save();
    expect(screen.getByRole("alert").textContent).toBe(
      "Ange ett belopp i hela kronor.",
    );
    expect(
      field("Ändra beloppet i ruta 7.5d").getAttribute("aria-invalid"),
    ).toBe("true");
    expect(saves()).toEqual([]);
    type("Ändra beloppet i ruta 7.5d", "13");
    await save();
    expect(saved().field_overrides).toEqual({ "8689": 13 });
    expect(screen.queryByRole("alert")).toBeNull();
  });

  it("asks for the särskild uppgift only of an allmännyttig förening", async () => {
    await show();
    const none = "Särskild uppgift lämnas bara om föreningen är allmännyttig.";
    expect(page()).toContain(none);
    fireEvent.click(screen.getByRole("tab", { name: "Ja" }));
    expect(page()).not.toContain(none);
    expect(page()).toContain("Uthyrd yta i procent8614");
    expect(page()).toContain("Uthyrd yta i kvadratmeter8615");
    fireEvent.click(screen.getByRole("checkbox", { name: "Idrott" }));
    fireEvent.click(screen.getByRole("checkbox", { name: "Kultur" }));
    fireEvent.click(screen.getByRole("checkbox", { name: "Kultur" }));
    type("Annan likvärdig verksamhet, beskrivning", " Scouting ");
    type("Ändra beloppet i ruta 8614", "40");
    await save();
    expect(saved().field_overrides).toEqual({
      "8822": true,
      "8620": "Scouting",
      "8614": 40,
    });
    type("Annan likvärdig verksamhet, beskrivning", "  ");
    await save();
    expect(saves()[1][1].body).not.toContain("8620");
  });

  it("says why a save failed and keeps what was typed", async () => {
    await show();
    type("Ändra beloppet i ruta 7.5d", "300");
    apiFetch.mockResolvedValueOnce(
      json({ error: { code: "X", message: "Året går inte att ändra" } }, 409),
    );
    await save();
    expect(screen.getByRole("alert").textContent).toBe(
      "Året går inte att ändra",
    );
    apiFetch.mockRejectedValueOnce(new Error("offline"));
    await save();
    expect(screen.getByRole("alert").textContent).toBe(
      "Kunde inte spara underlaget.",
    );
    expect(field("Ändra beloppet i ruta 7.5d").value).toBe("300");
  });

  it("locks the save for a viewer", async () => {
    state.canWrite = false;
    await show();
    type("Ändra beloppet i ruta 7.5d", "300");
    expect((button("Spara") as HTMLButtonElement).disabled).toBe(true);
    expect(button("Spara").getAttribute("title")).toBe("läsbehörighet");
  });

  it("offers a new try when either read fails", async () => {
    apiFetch.mockImplementation(async (url: string) =>
      url.includes("/inputs")
        ? json({ error: { code: "X", message: "Inputs nekade" } }, 500)
        : json({ data: UNDERLAG }),
    );
    render(view());
    await screen.findByText("Inputs nekade");
    apiFetch.mockRejectedValue(new Error("offline"));
    fireEvent.click(screen.getByRole("button", { name: /Försök igen/ }));
    await screen.findByText("Kunde inte hämta INK3-underlaget.");
    answers(NOTHING);
    fireEvent.click(screen.getByRole("button", { name: /Försök igen/ }));
    await screen.findByRole("tablist");
  });

  it("drops the answer of a year that is no longer chosen", async () => {
    let late: (response: Response) => void = () => {};
    apiFetch.mockImplementation((url: string) => {
      if (url === "/reports/ink3?period_id=p1") {
        return new Promise<Response>((resolve) => {
          late = resolve;
        });
      }
      const year = { ...UNDERLAG, beskattningsperiod: "2027P4" };
      return Promise.resolve(
        json({ data: url.includes("/inputs") ? NOTHING : year }),
      );
    });
    const { rerender } = render(view());
    rerender(view("sv", "p2"));
    await screen.findByRole("tablist");
    await act(async () => late(json({ data: UNDERLAG })));
    expect(page()).toContain("Beskattningsperiod 2027P4");
  });

  it("keeps Skatteverket's labels Swedish in English", async () => {
    await show("en");
    expect(page()).toContain("Tax period 2026P4");
    expect(plain(rowOf("8730").textContent)).toContain("Kassa och bank");
    expect(page()).toContain("Total assets");
  });
});
