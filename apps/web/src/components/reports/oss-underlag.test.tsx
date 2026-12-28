// @vitest-environment jsdom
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
import { isOssVatRate } from "@/lib/vat/oss-accounts";
import type {
  OssAccount,
  OssUnderlag,
} from "@/lib/webshop-orders/oss-underlag";
import en from "@/messages/en.json";
import sv from "@/messages/sv.json";
import { OssAccountsSection } from "./OssAccountsSection";
import { OssUnderlagView } from "./OssUnderlagView";

/** The OSS underlag and its accounts per country (no Accounted test renders them), over the network answered here. */

const apiFetch = vi.hoisted(() => vi.fn());
vi.mock("@/lib/extensions/api-fetch", () => ({ apiFetch }));
vi.mock("@/lib/api-base-url", () => ({
  apiUrl: (path: string) => `api:${path}`,
}));
vi.mock("@/components/auth/HrefLink", () => ({
  Link: ({ href, children }: { href: string; children: ReactNode }) => (
    <a href={href}>{children}</a>
  ),
}));
vi.mock("@/components/ui/help-popover", () => ({ HelpPopover: () => null }));
vi.mock("./ReportExportMenu", () => ({
  ReportExportMenu: ({ items }: { items: { href: string }[] }) => (
    <a href={items[0].href}>xlsx</a>
  ),
}));
/** Radix opens its list with pointer capture, which jsdom has not: the same choices as a native select. */
vi.mock("@fortknox/ui/components/select", async () => {
  const { Children, isValidElement } = await import("react");
  type Props = Record<string, any>;
  const SelectTrigger = (_props: Props) => null;
  const Pass = ({ children }: Props) => children;
  return {
    SelectTrigger,
    SelectContent: Pass,
    SelectValue: () => null,
    SelectItem: ({ value, children }: Props) => (
      <option value={value}>{children}</option>
    ),
    Select: ({ value, onValueChange, children }: Props) => {
      const parts = Children.toArray(children).filter((child) =>
        isValidElement<Props>(child),
      );
      const trigger = parts.find((part) => part.type === SelectTrigger);
      return (
        <select
          aria-label={trigger?.props["aria-label"]}
          value={value}
          onChange={(event) => onValueChange(event.target.value)}
        >
          {parts.filter((part) => part !== trigger)}
        </select>
      );
    },
  };
});

const json = (body: unknown, status = 200) =>
  new Response(JSON.stringify(body), { status });
const text = () => (document.body.textContent ?? "").replace(/\s/g, " ");

const show = (node: ReactNode, locale: "sv" | "en" = "sv") =>
  render(
    <IntlProvider
      locale={locale}
      messages={locale === "sv" ? sv : en}
      timeZone="Europe/Stockholm"
    >
      {node}
    </IntlProvider>,
  );

const underlag = (over: Partial<OssUnderlag> = {}): OssUnderlag => ({
  period: {
    year: 2026,
    quarter: 1,
    start: "2026-01-01",
    end: "2026-03-31",
    label: "2026 K1",
    deadline: "2026-04-30",
  },
  rows: [],
  corrections: [],
  totals: {
    net_eur: 0,
    vat_eur: 0,
    corrections_vat_eur: 0,
    net_sek: 0,
    vat_sek: 0,
    corrections_vat_sek: 0,
  },
  rates: [],
  ledger_vat_sek: 0,
  unaccounted: [],
  refund_vouchers: [],
  accounts: [],
  warnings: [],
  nil_return: false,
  ...over,
});

const row = (over: Partial<OssUnderlag["rows"][number]> = {}) => ({
  country: "DE",
  vat_rate: 19,
  net_eur: 1000,
  vat_eur: 190,
  net_sek: 11000,
  vat_sek: 2090,
  order_count: 2,
  voucher_count: 0,
  rate_mismatch: false,
  ...over,
});

const voucher = (over = {}) => ({
  journal_entry_id: "je1",
  voucher_series: "A",
  voucher_number: 7,
  entry_date: "2026-02-03",
  description: "Försäljning Spanien",
  net_sek: 1000,
  vat_sek: 210,
  ...over,
});

const account = (over: Partial<OssAccount> = {}): OssAccount => ({
  account_number: "3110",
  account_name: "Försäljning Tyskland",
  kind: "sales",
  country: "DE",
  vat_rate: 19,
  suggested_country: null,
  suggested_vat_rate: null,
  blocks_vouchers: false,
  ...over,
});

beforeEach(() => {
  vi.useFakeTimers({ toFake: ["Date"] });
  vi.setSystemTime(new Date("2026-05-15T10:00:00Z"));
  apiFetch.mockReset();
});
afterEach(() => {
  cleanup();
  vi.useRealTimers();
});

describe("OssUnderlagView", () => {
  const answer = (over: Partial<OssUnderlag> = {}) =>
    apiFetch.mockImplementation(async () => json({ data: underlag(over) }));

  it("opens on the last finished quarter and exports the picked one", async () => {
    answer({ nil_return: true });
    show(<OssUnderlagView />);
    expect(apiFetch).toHaveBeenLastCalledWith(
      "/webshop-orders/oss-underlag?year=2026&quarter=1",
    );
    fireEvent.change(screen.getByLabelText("Kvartal"), {
      target: { value: "4" },
    });
    fireEvent.change(screen.getByLabelText("År"), {
      target: { value: "2025" },
    });
    expect(apiFetch).toHaveBeenLastCalledWith(
      "/webshop-orders/oss-underlag?year=2025&quarter=4",
    );
    expect(screen.getByText("xlsx").getAttribute("href")).toBe(
      "api:/webshop-orders/oss-underlag/xlsx?year=2025&quarter=4",
    );
    await screen.findByText(/Lämna ändå en nolldeklaration/);
  });

  it("opens on last year's fourth quarter in January, and offers no year before 2021", async () => {
    vi.setSystemTime(new Date("2024-01-10T10:00:00Z"));
    answer({ nil_return: true });
    show(<OssUnderlagView />);
    expect(apiFetch).toHaveBeenCalledWith(
      "/webshop-orders/oss-underlag?year=2023&quarter=4",
    );
    const years = within(screen.getByLabelText("År")).getAllByRole("option");
    expect(years.map((option) => option.textContent)).toEqual([
      "2024",
      "2023",
      "2022",
      "2021",
    ]);
    await screen.findByText(/nolldeklaration/);
  });

  it("shows the quarter per country and rate in euro, its corrections and its reconciliation", async () => {
    answer({
      rows: [
        row(),
        row({ country: "FI", vat_rate: 25.5, rate_mismatch: true }),
      ],
      corrections: [
        {
          country: "ES",
          period: { year: 2025, quarter: 4, label: "2025 K4" },
          vat_eur: -9,
          vat_sek: -99,
          refund_count: 1,
          voucher_count: 0,
        },
      ],
      totals: {
        net_eur: 2000,
        vat_eur: 380,
        corrections_vat_eur: -9,
        net_sek: 22000,
        vat_sek: 4180,
        corrections_vat_sek: -99,
      },
      ledger_vat_sek: 4081,
      rates: [
        {
          currency: "SEK",
          for_date: "2026-03-31",
          rate: 11.0123,
          rate_date: "2026-03-31",
          unavailable: false,
        },
        {
          currency: "DKK",
          for_date: "2026-03-31",
          rate: null,
          rate_date: null,
          unavailable: false,
        },
      ],
      warnings: [
        {
          code: "vat_rate_mismatch",
          message_sv: "Momsen stämmer inte med satsen.",
          message_en: "The VAT does not match the rate.",
          order_numbers: [],
        },
      ],
    });
    show(<OssUnderlagView />);
    await screen.findByText("Per land och momssats");
    expect(screen.getByText("Tyskland (DE)")).toBeTruthy();
    expect(
      within(screen.getByText("Finland (FI)")).getByText("Kontrollera momsen"),
    ).toBeTruthy();
    expect(text()).toContain("25,5 %");
    expect(text()).toContain("1 000,00 €");
    expect(text()).toContain("Spanien (ES)2025 K4−9,00 €");
    expect(text()).toContain("Momsen stämmer inte med satsen.");
    expect(text()).toContain("OSS senast 30 apr. 2026");
    expect(text()).toContain("11,0123 SEK per euro");
    expect(text()).toContain("ECB:s kurs för DKK den");
    expect(text()).toMatch(/kvartalet: 4 081(,00)? kr\. I underlaget: 4 081/);
    // Shown beside its rows, so nothing is missing from the underlag.
    expect(screen.queryByText("Saknas i underlaget")).toBeNull();
    expect(screen.queryByText(/finns inte med i underlaget, se/)).toBeNull();
  });

  it("never calls an empty underlag with something left outside a nil return", async () => {
    answer({
      unaccounted: [voucher()],
      refund_vouchers: [
        voucher({ journal_entry_id: "je2", voucher_number: 8 }),
      ],
      warnings: [
        {
          code: "orders_unbooked",
          message_sv: "Två ordrar är inte bokförda.",
          message_en: "Two orders are not booked.",
          order_numbers: ["1001", "1002"],
        },
        {
          code: "refund_vouchers_netted",
          message_sv: "Återbetalningarna är avräknade.",
          message_en: "The refunds are netted.",
          order_numbers: [],
        },
      ],
    });
    show(<OssUnderlagView />);
    await screen.findByText(/Lämna ingen nolldeklaration/);
    expect(text()).toContain("Allt på OSS-kontona finns inte med");
    expect(text()).toContain("Två ordrar är inte bokförda.");
    expect(text()).toContain("Ordrar: 1001, 1002");
    expect(screen.getAllByText("Återbetalningarna är avräknade.")).toHaveLength(
      1,
    );
    expect(screen.getByText("A7").getAttribute("href")).toBe(
      "/bookkeeping/je1",
    );
    expect(screen.getByText("A8").getAttribute("href")).toBe(
      "/bookkeeping/je2",
    );
  });

  it("shows a dash while an ECB rate is missing, which alone leaves nothing out", async () => {
    answer({
      rows: [row({ net_eur: null, vat_eur: null })],
      totals: {
        net_eur: null,
        vat_eur: null,
        corrections_vat_eur: 0,
        net_sek: 11000,
        vat_sek: 2090,
        corrections_vat_sek: 0,
      },
      warnings: [
        {
          code: "rate_unavailable",
          message_sv: "Kursen saknas.",
          message_en: "The rate is missing.",
          order_numbers: [],
        },
      ],
    });
    show(<OssUnderlagView />, "en");
    await screen.findByText("The rate is missing.");
    expect(screen.getByText("Germany (DE)")).toBeTruthy();
    expect(screen.getAllByText("-")).toHaveLength(6);
    expect(screen.queryByText(en.oss_underlag.attn_incomplete)).toBeNull();
  });

  it("says why it could not load and asks again", async () => {
    apiFetch.mockRejectedValueOnce(new TypeError("offline"));
    show(<OssUnderlagView />);
    await screen.findByText(
      "Underlaget till OSS-deklarationen kunde inte hämtas.",
    );
    apiFetch.mockResolvedValueOnce(
      json(
        { error: { code: "X", message: "Kvartalet är för långt fram." } },
        400,
      ),
    );
    fireEvent.click(screen.getByRole("button", { name: "Försök igen" }));
    await screen.findByText("Kvartalet är för långt fram.");
    answer({ nil_return: true });
    fireEvent.click(screen.getByRole("button", { name: "Försök igen" }));
    await screen.findByText(/Lämna ändå en nolldeklaration/);
  });

  it("never paints a late answer over the quarter picked since", async () => {
    let late: (response: Response) => void = () => {};
    apiFetch.mockReturnValueOnce(
      new Promise<Response>((resolve) => {
        late = resolve;
      }),
    );
    show(<OssUnderlagView />);
    answer({ nil_return: true });
    fireEvent.change(screen.getByLabelText("Kvartal"), {
      target: { value: "2" },
    });
    await screen.findByText(/Lämna ändå en nolldeklaration/);
    late(json({ data: underlag({ rows: [row()] }) }));
    await new Promise((resolve) => setTimeout(resolve, 20));
    expect(screen.queryByText("Tyskland (DE)")).toBeNull();
    expect(screen.getByText(/Lämna ändå en nolldeklaration/)).toBeTruthy();
  });

  it("reads the underlag again when the accounts are saved", async () => {
    apiFetch.mockImplementation(async (path: string) =>
      path.startsWith("/webshop-orders")
        ? json({ data: underlag({ accounts: [account()] }) })
        : json({ data: {} }),
    );
    show(<OssUnderlagView />);
    fireEvent.change(
      await screen.findByLabelText("Momssats i procent för konto 3110"),
      { target: { value: "7" } },
    );
    fireEvent.click(screen.getByRole("button", { name: "Spara" }));
    await waitFor(() => expect(apiFetch).toHaveBeenCalledTimes(3));
    expect(apiFetch.mock.calls.map(([path]) => path)).toEqual([
      "/webshop-orders/oss-underlag?year=2026&quarter=1",
      "/bookkeeping/accounts/oss-countries",
      "/webshop-orders/oss-underlag?year=2026&quarter=1",
    ]);
    await screen.findByLabelText("Momssats i procent för konto 3110");
  });
});

describe("OssAccountsSection", () => {
  const rate = (number: string) =>
    screen.getByLabelText(
      `Momssats i procent för konto ${number}`,
    ) as HTMLInputElement;
  const country = (number: string) =>
    screen.getByLabelText(`Land för konto ${number}`) as HTMLSelectElement;
  const save = () =>
    screen.getByRole("button", { name: "Spara" }) as HTMLButtonElement;
  const sent = () => JSON.parse(apiFetch.mock.lastCall?.[1].body);

  it("opens with what each account's name states, and saves only what differs", async () => {
    const onSaved = vi.fn();
    apiFetch.mockResolvedValue(json({ data: {} }));
    show(
      <OssAccountsSection
        onSaved={onSaved}
        accounts={[
          account(),
          account({
            account_number: "3111",
            country: null,
            vat_rate: null,
            suggested_country: "FI",
            suggested_vat_rate: 25.5,
          }),
          account({
            account_number: "2614",
            kind: "vat",
            country: null,
            vat_rate: null,
          }),
        ]}
      />,
    );
    expect(country("3111").value).toBe("FI");
    expect(rate("3111").value).toBe("25,5");
    expect(screen.getAllByText("Förslag från kontonamnet")).toHaveLength(2);
    expect(text()).toContain("Följer försäljningen");
    fireEvent.change(country("2614"), { target: { value: "EU" } });
    fireEvent.click(save());
    await waitFor(() => expect(onSaved).toHaveBeenCalledOnce());
    expect(apiFetch.mock.lastCall?.[0]).toBe(
      "/bookkeeping/accounts/oss-countries",
    );
    expect(apiFetch.mock.lastCall?.[1].method).toBe("POST");
    expect(sent()).toEqual({
      accounts: [
        { account_number: "3111", country: "FI", vat_rate: 25.5 },
        { account_number: "2614", country: "EU" },
      ],
    });
  });

  it("offers the other EU countries, and every EU country to a VAT account only", () => {
    show(
      <OssAccountsSection
        onSaved={vi.fn()}
        accounts={[
          account(),
          account({ account_number: "2614", kind: "vat", vat_rate: null }),
        ]}
      />,
    );
    const values = (select: HTMLSelectElement) =>
      [...select.options].map((option) => option.value);
    expect(values(country("3110"))).toHaveLength(27);
    expect(values(country("3110"))).not.toContain("SE");
    expect(values(country("3110"))).not.toContain("EU");
    expect(values(country("2614"))).toContain("EU");
    const names = [...country("3110").options].slice(1).map((o) => o.text);
    expect(names[0]).toBe("Belgien");
    expect(names.at(-1)).toBe("Österrike");
  });

  it("does not save a sales account without a rate it can read", () => {
    show(<OssAccountsSection onSaved={vi.fn()} accounts={[account()]} />);
    expect(save().disabled).toBe(true);
    for (const typed of ["", "0", "100", "19,123", "nitton"]) {
      fireEvent.change(rate("3110"), { target: { value: typed } });
      expect(rate("3110").getAttribute("aria-invalid"), typed).toBe("true");
      expect(save().disabled, typed).toBe(true);
    }
    fireEvent.change(rate("3110"), { target: { value: "25.5" } });
    expect(rate("3110").getAttribute("aria-invalid")).toBeNull();
    expect(save().disabled).toBe(false);
  });

  it("clears an account's country and its rate with it", async () => {
    const onSaved = vi.fn();
    apiFetch.mockResolvedValue(json({ data: {} }));
    show(
      <OssAccountsSection
        onSaved={onSaved}
        accounts={[account({ blocks_vouchers: true })]}
      />,
    );
    expect(screen.getByText("Saknar land")).toBeTruthy();
    fireEvent.change(country("3110"), { target: { value: "none" } });
    expect(rate("3110").disabled).toBe(true);
    fireEvent.click(save());
    await waitFor(() => expect(onSaved).toHaveBeenCalled());
    expect(sent()).toEqual({
      accounts: [{ account_number: "3110", country: null, vat_rate: null }],
    });
  });

  it("says why a save failed until something changes", async () => {
    const onSaved = vi.fn();
    apiFetch.mockResolvedValueOnce(
      json({ error: { code: "X", message: "Kontot finns inte." } }, 400),
    );
    show(<OssAccountsSection onSaved={onSaved} accounts={[account()]} />);
    fireEvent.change(rate("3110"), { target: { value: "7" } });
    fireEvent.click(save());
    expect((await screen.findByRole("alert")).textContent).toBe(
      "Kontot finns inte.",
    );
    fireEvent.change(rate("3110"), { target: { value: "8" } });
    expect(screen.queryByRole("alert")).toBeNull();
    apiFetch.mockRejectedValueOnce(new TypeError("offline"));
    fireEvent.click(save());
    expect((await screen.findByRole("alert")).textContent).toBe(
      "Kontona kunde inte sparas.",
    );
    expect(onSaved).not.toHaveBeenCalled();
  });
});

describe("isOssVatRate", () => {
  it("takes a rate in percent of at most two decimals between 0 and 100", () => {
    for (const rate of [19, 25.5, 25.55, 2.1, 99.99])
      expect(isOssVatRate(rate), String(rate)).toBe(true);
    for (const rate of [0, 100, -5, 19.123, Number.NaN, "19", null])
      expect(isOssVatRate(rate), String(rate)).toBe(false);
  });
});
