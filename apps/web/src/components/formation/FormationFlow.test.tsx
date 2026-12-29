// @vitest-environment jsdom
import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
  within,
} from "@testing-library/react";
import type { ReactNode } from "react";
import { IntlProvider } from "use-intl";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { FormationAnswers } from "@/lib/formation/answers";
import type { FormationView } from "@/lib/formation/store";
import sv from "@/messages/sv.json";
import { FormationFlow } from "./FormationFlow";

/** corporate.web.04 (no Accounted test renders the formation flow): the intro, the autosave, each step, the review, the package and the setup. */

const apiFetch = vi.hoisted(() => vi.fn());
vi.mock("@/lib/extensions/api-fetch", () => ({ apiFetch }));
const downloadFile = vi.hoisted(() => vi.fn());
vi.mock("@/lib/browser/download-file", () => ({
  downloadFile,
  RENDERED_DOWNLOAD_TIMEOUT_MS: 60_000,
}));
const toast = vi.hoisted(() => vi.fn());
vi.mock("@fortknox/ui/hooks/use-toast", () => ({
  useToast: () => ({ toast }),
}));
const router = vi.hoisted(() => ({ push: vi.fn(), refresh: vi.fn() }));
vi.mock("@/lib/navigation/app-router", () => ({ useAppRouter: () => router }));
vi.mock("@tanstack/react-router", () => ({
  Link: ({ to, children }: { to: string; children: ReactNode }) => (
    <a href={to}>{children}</a>
  ),
}));
const fetchCompanyLookup = vi.hoisted(() => vi.fn());
vi.mock("@/lib/company-lookup/fetch-company-lookup", () => ({
  fetchCompanyLookup,
}));
vi.mock("@/lib/dates/iso", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/lib/dates/iso")>()),
  todayIsoStockholm: () => "2026-11-18",
}));

const t = sv.formation;
const json = (body: unknown, status = 200) =>
  new Response(JSON.stringify(body), { status });

// Published Skatteverket test personnummer (open-data list).
const ANSWERS: FormationAnswers = {
  version: 1,
  names: ["Testbolaget Nord AB", "Nordtest AB"],
  description:
    "konsultverksamhet inom systemutveckling och drift av webbtjänster",
  seat: "Stockholm",
  address: {
    co: "",
    street: "Testgatan 1",
    postalCode: "11122",
    city: "Stockholm",
  },
  companyEmail: "",
  contact: {
    name: "Test Testsson",
    email: "test@example.se",
    phone: "+46701234567",
  },
  capital: { amount: 25_000, shares: 500 },
  parties: [
    {
      id: "a",
      type: "person",
      name: "Test Testsson",
      personnummer: "195001182046",
      email: "",
      shares: 500,
      roles: ["ledamot"],
    },
    {
      id: "b",
      type: "person",
      name: "Deputy Person",
      personnummer: "201212121212",
      email: "",
      shares: 0,
      roles: ["suppleant"],
    },
  ],
  signatoryRule: "board",
  auditor: { has: false, name: "" },
  fiscalYearStartMonth: 1,
  extendFirstYear: false,
  noticeByEmail: true,
  bank: "svea",
  tax: {
    expectedTurnover: null,
    expectedProfit: null,
    ownerSalary: "later",
    vatPeriod: "quarter",
  },
};

const view = (
  answers: Partial<FormationAnswers> = {},
  over: Partial<FormationView> = {},
): FormationView => ({
  id: "f1",
  status: "draft",
  answers: { ...ANSWERS, ...answers },
  ready: false,
  submittedAt: null,
  deedDate: null,
  companyId: null,
  setUpAt: null,
  ...over,
});

const show = (
  initial: FormationView | null,
  props: { ticEnabled?: boolean; shareholderAgreement?: boolean } = {},
) =>
  render(
    <IntlProvider locale="sv" messages={sv} timeZone="Europe/Stockholm">
      <FormationFlow
        initial={initial}
        ticEnabled={props.ticEnabled ?? false}
        shareholderAgreement={props.shareholderAgreement ?? false}
      />
    </IntlProvider>,
  );
const click = async (name: string | RegExp) => {
  await act(async () => {
    fireEvent.click(screen.getByRole("button", { name }));
  });
};
const type = (label: string, value: string) =>
  fireEvent.change(screen.getByLabelText(label), { target: { value } });
const plain = () => (document.body.textContent ?? "").replace(/\s/g, " ");
const tab = (name: string) => new RegExp(`^\\d${name}`);
const lastBody = () => JSON.parse(apiFetch.mock.lastCall?.[1].body as string);
const saved = (): FormationAnswers => lastBody().answers;
const autosave = () =>
  act(async () => {
    await vi.advanceTimersByTimeAsync(700);
  });

beforeEach(() => {
  vi.useFakeTimers();
  window.scrollTo = vi.fn() as unknown as typeof window.scrollTo;
  // The server echoes the answers with every typed personnummer sealed.
  apiFetch.mockImplementation(async (_url: string, init: { body: string }) => {
    const answers = JSON.parse(init.body).answers as FormationAnswers;
    return json({
      data: view({
        ...answers,
        parties: (answers?.parties ?? []).map((p) =>
          p.type === "person"
            ? { ...p, personnummer: "", personnummerLast4: "2046" }
            : p,
        ),
      }),
    });
  });
});
afterEach(() => {
  cleanup();
  vi.useRealTimers();
  vi.resetAllMocks();
});

describe("the intro", () => {
  it("creates the formation and opens on the first step", async () => {
    apiFetch.mockResolvedValue(json({ data: view({ names: [""] }) }));
    show(null);
    expect(screen.getByText(t.intro.price)).toBeTruthy();
    await click(t.intro.start);
    expect(apiFetch.mock.calls[0]?.slice(0, 2)).toEqual([
      "/formation",
      {
        method: "POST",
        body: "{}",
        headers: { "Content-Type": "application/json" },
      },
    ]);
    expect(screen.getByText(t.step_sub.company)).toBeTruthy();
  });

  it("says why it could not start", async () => {
    apiFetch.mockResolvedValue(
      json(
        { error: { code: "X", message: "Gick inte.", message_en: "No." } },
        409,
      ),
    );
    show(null);
    await click(t.intro.start);
    expect(screen.getByText("Gick inte.")).toBeTruthy();
    expect(screen.getByRole("button", { name: t.intro.start })).toBeTruthy();
  });
});

describe("the autosave", () => {
  it("saves once, 700 ms after the last change, keeping what was typed", async () => {
    show(view());
    type(t.company.city_label, "Uppsal");
    await act(async () => {
      await vi.advanceTimersByTimeAsync(699);
    });
    expect(apiFetch).not.toHaveBeenCalled();
    type(t.company.city_label, "Uppsala");
    await autosave();
    expect(apiFetch).toHaveBeenCalledTimes(1);
    expect(apiFetch.mock.calls[0]?.[0]).toBe("/formation/f1");
    expect(apiFetch.mock.calls[0]?.[1].method).toBe("PUT");
    expect(saved().address.city).toBe("Uppsala");
    expect(screen.getByText(t.saved)).toBeTruthy();
    // The typed personnummer stays in the field, now with its sealed marker.
    await click(tab(t.step.owners));
    const pnr = screen.getByLabelText(
      t.owners.personnummer_label,
    ) as HTMLInputElement;
    expect(pnr.value).toBe("195001182046");
    expect(pnr.placeholder).toBe("Sparat, slutar på 2046");
  });

  it("says when a save failed", async () => {
    apiFetch.mockRejectedValue(new TypeError("Failed to fetch"));
    show(view());
    type(t.company.city_label, "Uppsala");
    await autosave();
    expect(screen.getByText(t.save_failed)).toBeTruthy();
  });

  it("saves at once when the step changes", async () => {
    show(view());
    type(t.company.city_label, "Uppsala");
    await click(t.next);
    expect(saved().address.city).toBe("Uppsala");
    expect(screen.getByText(t.step_sub.owners)).toBeTruthy();
  });
});

describe("the steps", () => {
  it("holds an empty field's error back until Fortsätt, and shows a typed one's", async () => {
    show(view({ seat: "", address: { ...ANSWERS.address, postalCode: "" } }));
    expect(screen.queryByText(t.issues.seat_missing)).toBeNull();
    type(t.company.postal_code_label, "12");
    expect(screen.getByText(t.issues.postal_code_invalid)).toBeTruthy();
    await click(t.next);
    expect(screen.getByText(t.issues.seat_missing)).toBeTruthy();
    expect(screen.getByText(t.step_sub.company)).toBeTruthy();
  });

  it("takes up to four name proposals and removes one", async () => {
    show(view());
    await click(t.company.name_add);
    await click(t.company.name_add);
    expect(
      screen.queryByRole("button", { name: t.company.name_add }),
    ).toBeNull();
    type("Förslag 4", "Fjärde AB");
    await click(t.company.name_remove.replace("{n}", "3"));
    await autosave();
    expect(saved().names).toEqual([
      "Testbolaget Nord AB",
      "Nordtest AB",
      "Fjärde AB",
    ]);
  });

  it("gives a new owner the shares left and splits them evenly", async () => {
    show(view());
    await click(tab(t.step.owners));
    const shares = () => saved().parties.map((p) => [p.type, p.name, p.shares]);
    fireEvent.change(
      screen.getAllByLabelText(t.owners.owner_shares_label)[1] as HTMLElement,
      { target: { value: "300" } },
    );
    await click(t.owners.add_company);
    await autosave();
    expect(shares()).toEqual([
      ["person", "Test Testsson", 300],
      ["person", "Deputy Person", 0],
      ["company", "", 200],
    ]);
    // With no shares left the new person is a ledamot only, so the board step has them (as in Accounted).
    await click(t.owners.add_person);
    expect(screen.getAllByText(t.owners.person_owner)).toHaveLength(1);
    fireEvent.change(
      screen.getAllByLabelText(t.owners.owner_shares_label)[0] as HTMLElement,
      { target: { value: "501" } },
    );
    await click(t.owners.split_evenly);
    await autosave();
    // The odd share goes to the first founder.
    expect(shares().map((s) => s[2])).toEqual([251, 0, 250, 0]);
    expect(plain()).toContain("50,1 %");
    expect(plain()).toContain("501 av 501 aktier fördelade");
  });

  it("keeps the roles of one person consistent", async () => {
    show(view());
    await click(tab(t.step.board));
    const chips = (name: string) =>
      within(screen.getByRole("group", { name: `Roller för ${name}` }));
    const chair = () =>
      chips("Test Testsson")
        .getByText(t.board.role_ordforande)
        .closest("button") as HTMLButtonElement;
    // A chair needs two members.
    expect(chair().disabled).toBe(true);
    expect(screen.queryByText(t.board.signatory_two)).toBeNull();
    fireEvent.click(chips("Deputy Person").getByText(t.board.role_ledamot));
    await autosave();
    expect(saved().parties[1]).toMatchObject({ roles: ["ledamot"] });
    expect(screen.getByText(t.board.signatory_two)).toBeTruthy();
    fireEvent.click(chair());
    await autosave();
    expect(saved().parties[0]).toMatchObject({
      roles: ["ledamot", "ordforande"],
    });
    // Leaving the board takes the chair along.
    fireEvent.click(chips("Test Testsson").getByText(t.board.role_ledamot));
    await autosave();
    expect(saved().parties[0]).toMatchObject({ roles: [] });
  });

  it("starts another fiscal year in July until a month is chosen", async () => {
    show(view());
    await click(tab(t.step.details));
    fireEvent.click(screen.getByText(t.details.fiscal_other));
    const month = screen.getByLabelText(
      t.details.fiscal_start_label,
    ) as HTMLSelectElement;
    expect(month.value).toBe("7");
    fireEvent.change(month, { target: { value: "5" } });
    fireEvent.click(screen.getByText(t.details.bank_nordea));
    fireEvent.click(screen.getByText(t.details.extend_label));
    await autosave();
    expect(saved()).toMatchObject({
      fiscalYearStartMonth: 5,
      bank: "nordea",
      extendFirstYear: true,
    });
  });
});

describe("the review", () => {
  it("reads the answers back with who controls the company", async () => {
    show(view());
    await click(tab(t.step.review));
    const text = plain();
    expect(text).toContain("25 000 kr, 500 aktier (50 kr / aktie)");
    expect(text).toContain("Test Testsson (100 %)");
    expect(text).toContain("1 ledamot, 1 suppleant");
    expect(text).toContain(t.review.calendar_year);
    expect(text).toContain("Dokumenten för Testbolaget Nord AB");
  });

  it("names what is missing and leads to its step", async () => {
    const [owner] = ANSWERS.parties;
    show(view({ parties: owner ? [owner] : [] }));
    await click(tab(t.step.review));
    expect(plain()).toContain("En sak behöver ändras");
    expect(
      screen.queryByRole("button", { name: t.review.show_documents }),
    ).toBeNull();
    await click(`${t.review.step_board}: ${t.issues.deputy_required}`);
    expect(screen.getByText(t.step_sub.board)).toBeTruthy();
  });

  it("saves, then opens the package once the server calls it ready", async () => {
    apiFetch.mockResolvedValue(json({ data: view({}, { ready: true }) }));
    show(view());
    type(t.company.city_label, "Uppsala");
    await click(tab(t.step.review));
    await click(t.review.show_documents);
    expect(screen.getByText(t.package.sub)).toBeTruthy();
  });
});

describe("the package", () => {
  const ready = (over: Partial<FormationView> = {}, answers = {}) =>
    view(answers, { ready: true, ...over });

  it("lists the shareholder agreement only for two founders and when it is on", () => {
    const two = {
      parties: ANSWERS.parties.map((p) => ({ ...p, shares: 250 })),
    };
    const agreement = () => screen.queryByText(t.documents.aktieagaravtal);
    show(ready(), { shareholderAgreement: true });
    expect(agreement()).toBeNull();
    cleanup();
    show(ready({}, two));
    expect(agreement()).toBeNull();
    cleanup();
    show(ready({}, two), { shareholderAgreement: true });
    expect(agreement()).toBeTruthy();
  });

  it("fetches a document on the click, and a refusal is a toast", async () => {
    downloadFile.mockResolvedValue({
      ok: false,
      reason: "server",
      message: "Svaren är inte klara.",
    });
    show(ready());
    const row = screen.getByText(t.documents.bolagsordning).closest("li");
    const word = within(row as HTMLElement).getByRole("link", { name: "Word" });
    expect(word.getAttribute("href")).toMatch(
      /\/formation\/f1\/documents\/bolagsordning\?format=docx$/,
    );
    // The link itself never loads: it could not carry the bearer token.
    await act(async () => {
      expect(fireEvent.click(word)).toBe(false);
    });
    expect(downloadFile.mock.calls[0]?.[0]).toMatchObject({
      url: word.getAttribute("href"),
      filename: "bolagsordning.docx",
      preferServerFilename: true,
    });
    expect(toast).toHaveBeenCalledWith({
      title: "Svaren är inte klara.",
      variant: "destructive",
    });
  });

  it("records the day the founders signed", async () => {
    apiFetch.mockResolvedValue(
      json({ data: ready({ status: "submitted", deedDate: "2026-11-10" }) }),
    );
    show(ready());
    type(t.package.deed_date_label, "2026-11-10");
    await click(t.package.mark_submitted);
    expect(apiFetch.mock.calls[0]?.[0]).toBe("/formation/f1/submitted");
    expect(lastBody()).toEqual({ deed_date: "2026-11-10" });
    expect(screen.getByText("Underskriven 2026-11-10.")).toBeTruthy();
  });

  it("refuses a number that is no organisationsnummer without a lookup", async () => {
    show(ready(), { ticEnabled: true });
    type(t.package.org_label, "559538-6218");
    await click(t.package.find);
    expect(screen.getByText(t.package.org_invalid)).toBeTruthy();
    expect(fetchCompanyLookup).not.toHaveBeenCalled();
  });

  it("sets the found company up once the owners are confirmed", async () => {
    const lookup = {
      companyName: "Nordtest AB",
      registrationDate: Date.UTC(2026, 10, 16),
    };
    fetchCompanyLookup.mockResolvedValue({ status: "found", result: lookup });
    apiFetch.mockResolvedValue(json({ data: { company_id: "c1" } }));
    show(ready(), { ticEnabled: true });
    type(t.package.org_label, "559538-6219");
    await click(t.package.find);
    expect(fetchCompanyLookup).toHaveBeenCalledWith("559538-6219", {
      ticEnabled: true,
    });
    const dialog = within(screen.getByRole("dialog"));
    expect(dialog.getByText("Sätt upp Nordtest AB")).toBeTruthy();
    expect(dialog.getByText("2026-11-16 - 2026-12-31")).toBeTruthy();
    const setUp = () =>
      dialog.getByRole("button", {
        name: t.package.set_up,
      }) as HTMLButtonElement;
    expect(setUp().disabled).toBe(true);
    fireEvent.click(dialog.getByRole("checkbox"));
    await act(async () => {
      fireEvent.click(setUp());
    });
    expect(apiFetch.mock.calls[0]?.[0]).toBe("/formation/f1/setup");
    expect(lastBody()).toEqual({
      org_number: "559538-6219",
      company_name: "Nordtest AB",
      registration_date: "2026-11-16",
      beneficial_owners_confirmed: true,
      lookup,
    });
    expect(router.push).toHaveBeenCalledWith("/");
    expect(router.refresh).toHaveBeenCalled();
  });

  it("asks for the name and the day when the lookup is off, and keeps a refused setup open", async () => {
    fetchCompanyLookup.mockResolvedValue({ status: "disabled" });
    apiFetch.mockResolvedValue(
      json(
        { error: { code: "X", message: "Finns redan.", message_en: "Taken." } },
        409,
      ),
    );
    show(ready({}, { extendFirstYear: true }));
    type(t.package.org_label, "5595386219");
    await click(t.package.find);
    expect(screen.getByText(t.package.org_lookup_off)).toBeTruthy();
    type(t.package.registered_name_label, "Nordtest AB");
    type(t.package.registration_date_label, "2026-11-12");
    await click(t.package.continue_setup);
    const dialog = within(screen.getByRole("dialog"));
    // The extended first year stays within 18 months.
    expect(dialog.getByText("2026-11-12 - 2027-12-31")).toBeTruthy();
    fireEvent.click(dialog.getByRole("checkbox"));
    await act(async () => {
      fireEvent.click(dialog.getByRole("button", { name: t.package.set_up }));
    });
    expect(lastBody()).toMatchObject({
      registration_date: "2026-11-12",
      lookup: null,
    });
    expect(dialog.getByText("Finns redan.")).toBeTruthy();
    expect(router.push).not.toHaveBeenCalled();
  });

  it("goes back to the answers", async () => {
    show(ready());
    await click(t.package.edit_answers);
    expect(screen.getByText(t.step_sub.company)).toBeTruthy();
  });

  it("opens Fortknox when the company is set up", () => {
    show(ready({ status: "set_up" }));
    expect(
      screen
        .getByRole("link", { name: t.package.open_accounted })
        .getAttribute("href"),
    ).toBe("/");
  });
});
