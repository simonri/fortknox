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
import type { ComponentProps, ReactElement, ReactNode } from "react";
import { IntlProvider } from "use-intl";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { SystemdokumentationReport } from "@/lib/reports/systemdokumentation-types";
import sv from "@/messages/sv.json";
import type { TrialBalanceRow } from "@/types";
import { SkatteverketPanel } from "./SkatteverketPanel";
import { SystemdokumentationView } from "./SystemdokumentationView";
import { TrialBalanceChart } from "./TrialBalanceChart";

/**
 * reports.web.04 part 1 (no Accounted test renders these components): the momsdeklaration's Skatteverket panel, the
 * systemdokumentation and the trial balance chart.
 */

const apiFetch = vi.hoisted(() => vi.fn());
vi.mock("@/lib/extensions/api-fetch", () => ({ apiFetch }));
const state = vi.hoisted(() => ({
  canWrite: true,
  capability: true,
  enabled: new Set(["skatteverket"]),
  settings: null as null | { org_number: string | null; entity_type?: string },
  charts: [] as { account: string; net: number; name: string }[][],
}));
vi.mock("@/lib/hooks/use-can-write", () => ({ useCanWrite: () => state }));
vi.mock("@/lib/extensions/enabled-extensions", () => ({
  ENABLED_EXTENSION_IDS: state.enabled,
}));
vi.mock("@/contexts/CompanyContext", () => ({
  useCapability: () => state.capability,
  useCompanyOptional: () => ({ company: { entity_type: "aktiebolag" } }),
}));
vi.mock("@/lib/reference-data/hooks", () => ({
  useCompanySettings: () => ({ settings: state.settings }),
}));
vi.mock("@/components/billing/UpgradeNote", () => ({
  UpgradeNote: ({ children }: { children?: ReactNode }) => <p>{children}</p>,
}));
vi.mock("@/components/reports/ReportExportMenu", () => ({
  ReportExportMenu: ({
    items,
  }: {
    items: { format: string; href: string }[];
  }) =>
    items.map((item) => (
      <a key={item.format} href={item.href}>
        {item.format}
      </a>
    )),
}));
vi.mock("recharts", async (importOriginal) => ({
  ...(await importOriginal<typeof import("recharts")>()),
  ResponsiveContainer: ({ children }: { children: ReactNode }) => children,
  BarChart: ({ data }: { data: (typeof state.charts)[number] }) => {
    state.charts.push(data);
    return null;
  },
}));

const show = (element: ReactElement) =>
  render(
    <IntlProvider locale="sv" messages={sv} timeZone="Europe/Stockholm">
      <TooltipProvider>{element}</TooltipProvider>
    </IntlProvider>,
  );

const json = (body: unknown, status = 200) =>
  new Response(JSON.stringify(body), { status });

type Answer = () => Response;
/** Answers by "METHOD path", the query left out; every call is kept with it. */
let answers: Record<string, Answer>;
const EXT = "/extensions/ext/skatteverket";
const calls = (key: string) =>
  apiFetch.mock.calls.filter(
    ([url, init]) =>
      `${init?.method ?? "GET"} ${String(url).split("?")[0].replace(EXT, "")}` ===
      key,
  );

beforeEach(() => {
  state.canWrite = true;
  state.capability = true;
  state.settings = { org_number: "556012-5790", entity_type: "aktiebolag" };
  state.charts = [];
  answers = {
    "GET /status": () => json({ connected: true }),
    "GET /declaration/signing": () => json({ data: null }),
  };
  apiFetch.mockReset().mockImplementation(async (url: string, init) => {
    const key = `${init?.method ?? "GET"} ${url.split("?")[0].replace(EXT, "")}`;
    if (!answers[key]) throw new Error(`unanswered ${key}`);
    return answers[key]();
  });
  window.history.replaceState(null, "", "/reports/vat-declaration");
});
afterEach(cleanup);

type PanelProps = ComponentProps<typeof SkatteverketPanel>;
const panel = (props: Partial<PanelProps> = {}) => (
  <SkatteverketPanel
    periodType="quarterly"
    year={2026}
    period={2}
    hasData
    localBlocked={false}
    actions={<span>egna åtgärder</span>}
    help={<span>hjälp</span>}
    {...props}
  />
);
const submitButton = () =>
  screen.findByRole<HTMLButtonElement>("button", {
    name: "Skicka till Skatteverket",
  });
const choose = async (item: RegExp) => {
  fireEvent.keyDown(
    await screen.findByRole("button", { name: "Fler åtgärder" }),
    { key: "Enter" },
  );
  fireEvent.click(await screen.findByRole("menuitem", { name: item }));
};
const query = (key: string) =>
  Object.fromEntries(
    new URLSearchParams(String(calls(key)[0][0]).split("?")[1]),
  );

describe("SkatteverketPanel", () => {
  it("leaves the step its own actions when direct filing is not in the build", async () => {
    // The build decides once, when the module loads.
    vi.resetModules();
    state.enabled.delete("skatteverket");
    try {
      const { SkatteverketPanel: CorePanel } = await import(
        "./SkatteverketPanel"
      );
      const props = panel().props as PanelProps;
      const { container } = show(<CorePanel {...props} />);
      expect(container.textContent).toBe("egna åtgärderhjälp");
      cleanup();
      expect(
        show(<CorePanel {...props} actions={null} help={null} />).container
          .textContent,
      ).toBe("");
      expect(apiFetch).not.toHaveBeenCalled();
    } finally {
      state.enabled.add("skatteverket");
    }
  });

  it("keeps the action on screen, disabled, without the capability", async () => {
    state.capability = false;
    show(panel());
    expect((await submitButton()).disabled).toBe(true);
    expect(
      screen.getByText(
        "Direktinlämning till Skatteverket kräver ett abonnemang.",
      ),
    ).toBeTruthy();
    expect(calls("GET /declaration/signing")).toEqual([]);
  });

  it("offers BankID when not connected, and says what a failed connect said", async () => {
    answers["GET /status"] = () => json({ connected: false });
    window.history.replaceState(
      null,
      "",
      "/reports/vat-declaration?skv_error=Avbruten%20inloggning&x=1",
    );
    show(panel());
    const connect = await screen.findByRole<HTMLButtonElement>("button", {
      name: "Anslut med BankID",
    });
    expect(connect.disabled).toBe(false);
    expect(screen.getByRole("alert").textContent).toBe("Avbruten inloggning");
    expect(window.location.search).toBe("?x=1");
  });

  it("does not let a viewer connect or submit", async () => {
    state.canWrite = false;
    show(panel());
    expect((await submitButton()).disabled).toBe(true);
    cleanup();
    answers["GET /status"] = () => json({ connected: false });
    show(panel());
    expect(
      (
        await screen.findByRole<HTMLButtonElement>("button", {
          name: "Anslut med BankID",
        })
      ).disabled,
    ).toBe(true);
  });

  it("blocks the filing on the local gate and says where the errors are", async () => {
    show(panel({ localBlocked: true }));
    expect((await submitButton()).disabled).toBe(true);
    expect(
      screen.getByText(
        "Åtgärda felen under steg 1, Kontrollera, innan du skickar in.",
      ),
    ).toBeTruthy();
  });

  it("files the räkenskapsår's end year for helårsmoms and shows the signing link", async () => {
    answers["POST /declaration/submit"] = () =>
      json({
        data: {
          signeringsLank: "https://skv.example/sign",
          kontrollResultat: {
            resultat: [
              { kod: "W1", status: "WARNING", beskrivning: "Ovanligt belopp" },
            ],
          },
        },
      });
    show(
      panel({
        periodType: "yearly",
        period: 1,
        fiscalPeriodId: "fp1",
        fiscalYearEnd: { year: 2025, month: 6 },
      }),
    );
    fireEvent.click(await submitButton());
    const link = await screen.findByRole("link", {
      name: sv.skv_signing.sign_action,
    });
    expect(link.getAttribute("href")).toBe("https://skv.example/sign");
    expect(JSON.parse(calls("POST /declaration/submit")[0][1].body)).toEqual({
      periodType: "yearly",
      year: 2025,
      period: 1,
      fiscalPeriodId: "fp1",
    });
    expect(query("GET /declaration/signing")).toEqual({
      redovisningsperiod: "202506",
    });
    expect(screen.getByText("Ovanligt belopp")).toBeTruthy();
    expect(
      screen.getByText(/^Deklarationen är kontrollerad, sparad och låst\./),
    ).toBeTruthy();
  });

  it("points at the lock-only retry when the draft was saved but not locked", async () => {
    answers["POST /declaration/submit"] = () =>
      json(
        { error: "Låsningen nekades.", stage: "lock", draft_saved: true },
        502,
      );
    show(panel());
    fireEvent.click(await submitButton());
    expect((await screen.findByRole("alert")).textContent).toMatch(
      / Nytt försök görs med "Lås och signera" under Fler åtgärder\.$/,
    );
  });

  it("lists Skatteverket's errors when the validation stopped the filing", async () => {
    answers["POST /declaration/submit"] = () =>
      json(
        {
          stage: "validation",
          kontrollResultat: {
            resultat: [
              {
                kod: "E7",
                status: "ERROR",
                beskrivning: "Summan stämmer inte",
              },
            ],
          },
        },
        422,
      );
    show(panel());
    fireEvent.click(await submitButton());
    expect(await screen.findByText("Summan stämmer inte")).toBeTruthy();
    expect(screen.getByText("E7")).toBeTruthy();
    expect(
      screen.getByText(
        "Valideringsfelen ovan måste åtgärdas innan deklarationen kan lämnas in.",
      ),
    ).toBeTruthy();
  });

  it("offers a new BankID session once an answer says the old one is gone", async () => {
    answers["POST /declaration/validate"] = () =>
      json({ error: "Sessionen är slut", code: "SESSION_EXPIRED" }, 401);
    show(panel());
    await choose(/^Validera/);
    expect((await screen.findByRole("alert")).textContent).toBe(
      "Sessionen är slut",
    );
    expect(
      screen.getByRole("button", { name: "Förnya med BankID" }),
    ).toBeTruthy();
  });

  it("renders the text of a nested refusal, never the object", async () => {
    answers["POST /declaration/draft"] = () =>
      json({ error: { code: "X", message: "Du har läsbehörighet." } }, 403);
    show(panel());
    await choose(/^Spara utkast/);
    expect((await screen.findByRole("alert")).textContent).toBe(
      "Du har läsbehörighet.",
    );
  });

  it("says that Skatteverket's silence only covers the arithmetic", async () => {
    answers["POST /declaration/validate"] = () => json({ data: {} });
    show(panel());
    await choose(/^Validera/);
    expect(
      await screen.findByText(
        "Skatteverket har inga tekniska invändningar mot deklarationen. Kontrollera siffrorna i förhandsgranskningen innan du skickar in.",
      ),
    ).toBeTruthy();
  });

  it("asks for the period under the company's 12-digit number", async () => {
    answers["PUT /declaration/lock"] = () =>
      json({ data: { signeringsLank: "https://skv.example/lock" } });
    show(panel());
    await choose(/^Lås och signera/);
    await screen.findByRole("link", { name: sv.skv_signing.sign_action });
    expect(query("PUT /declaration/lock")).toEqual({
      redovisare: "165560125790",
      redovisningsperiod: "202606",
    });
  });

  it.each([
    [null, /^Organisationsnummer saknas\. Ange det under Inställningar/],
    ["850101-1234", /^Ogiltigt organisationsnummer: numret passar inte/],
  ])("refuses to ask with the number %s", async (org_number, text) => {
    state.settings = { org_number };
    show(panel());
    await choose(/^Hämta utkast/);
    expect((await screen.findByRole("alert")).textContent).toMatch(text);
    expect(calls("GET /declaration/draft")).toEqual([]);
  });

  it("reads the saved draft's lock and sum", async () => {
    answers["GET /declaration/draft"] = () =>
      json({ data: { locked: true, momsuppgift: { summaMoms: 1234 } } });
    show(panel());
    await choose(/^Hämta utkast/);
    const text = (
      await screen.findByText(/^Sparat utkast hittades/)
    ).textContent?.replace(/\s/g, " ");
    expect(text).toMatch(/^Sparat utkast hittades \(låst\), summaMoms = 1 234/);
  });

  it("tells the owner when a decision or a kvittens is found", async () => {
    const onFilingConfirmed = vi.fn();
    answers["GET /declaration/decided"] = () =>
      json({ data: { beslutadTidpunkt: "2026-08-20T10:00:00Z" } });
    show(panel({ onFilingConfirmed }));
    await choose(/^Hämta beslut/);
    expect(
      await screen.findByText("Beslut hittades (beslutad 2026-08-20)"),
    ).toBeTruthy();
    expect(onFilingConfirmed).toHaveBeenCalledTimes(1);
    expect(query("GET /declaration/decided")).toEqual({
      redovisare: "165560125790",
      redovisningsperiod: "202606",
      periodType: "quarterly",
      year: "2026",
      period: "2",
    });
  });

  it("looks for the kvittens when the user comes back from signing", async () => {
    answers["GET /declaration/signing"] = () =>
      json({ data: { signeringsLank: "https://skv.example/stored" } });
    answers["GET /declaration/submitted"] = () => json({ data: null });
    const onFilingConfirmed = vi.fn();
    show(panel({ onFilingConfirmed }));
    await submitButton();
    await screen.findByRole("link", { name: sv.skv_signing.sign_action });
    const comeBack = () =>
      act(async () => {
        document.dispatchEvent(new Event("visibilitychange"));
      });
    await comeBack();
    await waitFor(() =>
      expect(calls("GET /declaration/submitted")).toHaveLength(1),
    );
    // Nothing found is no news on the way back.
    expect(screen.queryByText(/^Ingen inlämnad deklaration/)).toBeNull();

    answers["GET /declaration/submitted"] = () =>
      json({ data: { kvittensnummer: "KV-1" } });
    await comeBack();
    expect(await screen.findByText("KV-1")).toBeTruthy();
    expect(onFilingConfirmed).toHaveBeenCalledTimes(1);
    await comeBack();
    expect(calls("GET /declaration/submitted")).toHaveLength(2);
  });

  it("never shows one period's result under another", async () => {
    answers["POST /declaration/submit"] = () =>
      json({ data: { signeringsLank: "https://skv.example/q2" } });
    const { rerender } = show(panel());
    fireEvent.click(await submitButton());
    await screen.findByRole("link", { name: sv.skv_signing.sign_action });
    rerender(
      <IntlProvider locale="sv" messages={sv} timeZone="Europe/Stockholm">
        <TooltipProvider>{panel({ period: 3 })}</TooltipProvider>
      </IntlProvider>,
    );
    expect(
      screen.queryByRole("link", { name: sv.skv_signing.sign_action }),
    ).toBeNull();
    expect(screen.queryByText(/^Deklarationen är kontrollerad/)).toBeNull();
  });

  it("deletes the draft and disconnects only after a yes", async () => {
    answers["DELETE /declaration/draft"] = () =>
      new Response(null, { status: 204 });
    answers["POST /disconnect"] = () => json({ success: true });
    show(panel());
    await choose(/^Radera utkast/);
    expect(
      await screen.findByText("Radera utkastet hos Skatteverket?"),
    ).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "Avbryt" }));
    await waitFor(() =>
      expect(
        screen.queryByText("Radera utkastet hos Skatteverket?"),
      ).toBeNull(),
    );
    expect(calls("DELETE /declaration/draft")).toEqual([]);
    await choose(/^Radera utkast/);
    await screen.findByText("Radera utkastet hos Skatteverket?");
    fireEvent.click(screen.getByRole("button", { name: "Radera utkast" }));
    expect(
      await screen.findByText("Utkastet har raderats från Eget utrymme"),
    ).toBeTruthy();

    await choose(/^Koppla bort Skatteverket/);
    fireEvent.click(await screen.findByRole("button", { name: "Koppla bort" }));
    expect(
      await screen.findByRole("button", { name: "Anslut med BankID" }),
    ).toBeTruthy();
    expect(calls("POST /disconnect")).toHaveLength(1);
  });
});

const REPORT = {
  generated_at: "2026-12-01T10:00:00Z",
  app_version: null,
  system: { name: "Fortknox" },
  period: { name: "2026" },
  kontoplan: { standard: "BAS 2026", accounts: [{}, {}] },
  delsystem: [
    { label: "Fakturering", active: true },
    { label: "Löner", active: false },
  ],
  verifikationsserier: {
    per_source_type: [
      { series: "B", series_label: "Kundfakturor" },
      { series: "A", series_label: "Övrigt" },
      { series: "A", series_label: "Övrigt" },
    ],
  },
  rattelse_och_las: { lock_date: null },
  behorigheter: { members: [{}], api_keys: [] },
  integrationer: [{ label: "Skatteverket", active: false }],
} as unknown as SystemdokumentationReport;

describe("SystemdokumentationView", () => {
  it("sums up the document: what is active, and each series once in order", async () => {
    answers["GET /reports/systemdokumentation"] = () => json({ data: REPORT });
    show(<SystemdokumentationView periodId="p 1" />);
    await screen.findByText("Fakturering");
    const value = (label: string) =>
      screen.getByText(label).nextElementSibling?.textContent;
    expect(value(sv.systemdokumentation.row_series)).toBe(
      "A Övrigt, B Kundfakturor",
    );
    expect(value(sv.systemdokumentation.row_lock)).toBe(
      sv.systemdokumentation.no_lock_date,
    );
    expect(value(sv.systemdokumentation.row_integrations)).toBe("-");
    expect(value(sv.systemdokumentation.row_system)).toContain(
      sv.systemdokumentation.version_unknown,
    );
    expect(screen.getByRole("link", { name: "pdf" }).getAttribute("href")).toBe(
      "/reports/systemdokumentation?period_id=p%201&format=pdf",
    );
  });

  it("asks again after a failure", async () => {
    answers["GET /reports/systemdokumentation"] = () => {
      throw new Error("offline");
    };
    show(<SystemdokumentationView periodId="p1" />);
    expect(
      await screen.findByText(sv.systemdokumentation.load_failed),
    ).toBeTruthy();
    answers["GET /reports/systemdokumentation"] = () => json({ data: REPORT });
    fireEvent.click(screen.getByRole("button"));
    expect(await screen.findByText("Fakturering")).toBeTruthy();
  });
});

describe("TrialBalanceChart", () => {
  const row = (account: string, debit: number, credit: number) =>
    ({
      account_number: account,
      account_name: `Konto ${account}`,
      closing_debit: debit,
      closing_credit: credit,
    }) as TrialBalanceRow;

  it("draws the ten largest net balances, whichever side they are on", () => {
    show(
      <TrialBalanceChart
        rows={[
          ...Array.from({ length: 10 }, (_, i) => row(`30${10 + i}`, i + 1, 0)),
          row("1930", 100.1, 0.2),
          row("2440", 0, 500),
        ]}
      />,
    );
    expect(screen.getByText("Topp 10 konton (nettosaldo)")).toBeTruthy();
    const [data] = state.charts;
    expect(data.map((d) => d.account)).toEqual([
      "2440",
      "1930",
      ...["19", "18", "17", "16", "15", "14", "13", "12"].map((n) => `30${n}`),
    ]);
    expect(data[0].net).toBe(-500);
    expect(data[1]).toEqual({
      account: "1930",
      name: "1930 Konto 1930",
      net: 99.9,
    });
  });

  it("draws nothing without rows", () => {
    expect(show(<TrialBalanceChart rows={[]} />).container.textContent).toBe(
      "",
    );
  });
});
