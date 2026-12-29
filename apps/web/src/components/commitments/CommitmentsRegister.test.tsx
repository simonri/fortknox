// @vitest-environment jsdom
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
import type { ReactNode, SelectHTMLAttributes } from "react";
import { IntlProvider } from "use-intl";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type {
  AgreementView,
  GroupLinkView,
  ObligationView,
  SecurityView,
} from "@/lib/commitments/types";
import sv from "@/messages/sv.json";
import {
  agreementBody,
  groupLinkBody,
  securityBody,
} from "./CommitmentDialogs";
import { CommitmentsRegister } from "./CommitmentsRegister";

/** corporate.web.03 (no Accounted test renders these components): what the page lists, and the bodies its drawers send. */

const apiFetch = vi.hoisted(() => vi.fn());
vi.mock("@/lib/extensions/api-fetch", () => ({ apiFetch }));
const toast = vi.hoisted(() => vi.fn());
vi.mock("@fortknox/ui/hooks/use-toast", () => ({
  useToast: () => ({ toast }),
}));
const access = vi.hoisted(() => ({ canWrite: true }));
vi.mock("@/lib/hooks/use-can-write", () => ({ useCanWrite: () => access }));
const param = vi.hoisted(() => ({ open: null as (() => void) | null }));
vi.mock("@/components/ui/open-on-param", () => ({
  OpenOnParam: ({
    param: name,
    onOpen,
  }: {
    param: string;
    onOpen: () => void;
  }) => {
    param.open = name === "new" ? onOpen : null;
    return null;
  },
}));
// The kit's select is Radix's, which jsdom cannot open: driven as a native element.
vi.mock("@/components/settings/SettingsRows", () => ({
  SettingsSelect: (props: SelectHTMLAttributes<HTMLSelectElement>) => (
    <select {...props} />
  ),
}));
vi.mock("@/components/bolaget/BolagetHeader", () => ({
  BolagetHeader: ({ title, action }: { title: string; action?: ReactNode }) => (
    <header>
      <h1>{title}</h1>
      {action}
    </header>
  ),
}));

const t = sv.bolaget_commitments;
const json = (body: unknown, status = 200) =>
  new Response(JSON.stringify(body), { status });
const plain = (el: Element | null) =>
  (el?.textContent ?? "").replace(/\s/g, " ");

const agreement = (over: Partial<AgreementView>): AgreementView => ({
  agreement_id: "a1",
  kind: "rental",
  origin: "manual",
  title: "Hyresavtal kontor",
  status: "active",
  counterparty_party_id: null,
  counterparty_name: null,
  starts_on: null,
  ends_on: null,
  notice_months: null,
  renewal_terms: null,
  amount: null,
  currency: "SEK",
  period: null,
  first_due_on: null,
  principal: null,
  interest_rate: null,
  document_id: null,
  source_document_id: null,
  notes: null,
  next_payment: null,
  notice_deadline: null,
  end_deadline: null,
  ...over,
});
const payment = (over: Partial<ObligationView>): ObligationView => ({
  obligation_id: "o1",
  agreement_id: "a1",
  agreement_title: "Hyresavtal kontor",
  kind: "rental",
  due_on: "2026-12-01",
  amount: 10417,
  currency: "SEK",
  direction: "out",
  status: "expected",
  amount_is_estimate: false,
  transaction_id: null,
  ...over,
});
const security: SecurityView = {
  security_id: "s1",
  kind: "foretagsinteckning",
  pledged: true,
  description: "Inteckning för checkkredit",
  amount: 500000,
  in_favour_of_party_id: null,
  in_favour_of_name: "Banken AB",
  for_group_company: false,
  agreement_id: "a2",
  valid_from: "2026-01-01",
  valid_to: null,
  document_id: null,
  notes: null,
};
const parent: GroupLinkView = {
  group_link_id: "g1",
  relation: "parent",
  counterparty_name: "Moder AB",
  counterparty_org_number: "556000-0001",
  counterparty_registered_office: "Uppsala",
  party_id: null,
  ownership_percent: 91.5,
  voting_percent: null,
  valid_from: null,
  valid_to: "2027-06-30",
  bas_account: null,
  linked_company_id: null,
  notes: null,
};
const rent = agreement({
  counterparty_name: "Hyresvärden AB",
  amount: 10417,
  period: "monthly",
  first_due_on: "2026-12-01",
  next_payment: {
    due_on: "2026-11-01",
    amount: 10417,
    currency: "SEK",
    status: "missed",
    direction: "out",
  },
  notice_deadline: { due_date: "2027-03-31", title: "Säg upp" },
  end_deadline: { due_date: "2028-01-01", title: "Slut" },
});
const loan = agreement({
  agreement_id: "a2",
  kind: "loan",
  origin: "derived",
  title: "Banklån",
});
const ended = agreement({
  agreement_id: "a3",
  title: "Gammal lokal",
  status: "ended",
  ends_on: "2025-12-31",
});
const overview = (over: Record<string, unknown> = {}) => ({
  today: "2026-11-18",
  agreements: [rent, loan, ended],
  upcoming_payments: [
    payment({ obligation_id: "o2" }),
    payment({ due_on: "2026-11-01", status: "missed" }),
  ],
  securities: [security],
  note_texts: {
    securities_pledged: "500 000 kr.",
    contingent_liabilities: null,
  },
  group_links: [parent],
  group_structure_applies: true,
  ...over,
});

let answers: Record<string, () => Response>;
const requests = (method: string) =>
  apiFetch.mock.calls
    .filter(([, init]) => (init?.method ?? "GET") === method)
    .map(([path, init]) => [path, init?.body ? JSON.parse(init.body) : null]);

async function show() {
  render(
    <IntlProvider locale="sv" messages={sv} timeZone="Europe/Stockholm">
      <TooltipProvider>
        <CommitmentsRegister />
      </TooltipProvider>
    </IntlProvider>,
  );
  await waitFor(() =>
    expect(
      document.querySelectorAll("[data-skeleton], .animate-pulse").length,
    ).toBe(0),
  );
  await act(async () => {});
}
const click = async (el: Element) => {
  await act(async () => {
    fireEvent.click(el);
  });
};
const press = (name: string) => click(screen.getByRole("button", { name }));
const type = (label: string, value: string) =>
  fireEvent.change(
    screen.getByLabelText(new RegExp(`^${label.replace(/[()]/g, "\\$&")}`)),
    {
      target: { value },
    },
  );
const rowOf = (text: string, index = 0) => {
  const row = screen.getAllByText(text)[index]?.closest("tr");
  if (!row) throw new Error(`no row for ${text}`);
  return row;
};

beforeEach(() => {
  vi.clearAllMocks();
  access.canWrite = true;
  param.open = null;
  answers = { "GET /commitments": () => json({ data: overview() }) };
  apiFetch.mockImplementation(
    async (path: string, init?: { method?: string }) => {
      const key = `${init?.method ?? "GET"} ${path}`;
      const answer = answers[key];
      if (!answer) throw new Error(`unexpected ${key}`);
      return answer();
    },
  );
});
afterEach(cleanup);

describe("the page", () => {
  it("folds an agreement's payments into one line and adds its dates inside a year", async () => {
    await show();
    const table = screen.getByText(t.upcoming_heading).closest("section");
    const rows = [...(table?.querySelectorAll("tbody tr") ?? [])].map(plain);
    expect(rows).toHaveLength(2);
    expect(rows[0]).toContain(`${t.payment_missed} · +1 till`);
    expect(rows[0]).toContain("10 417");
    // The end date is more than a year away: only the notice day shows.
    expect(rows[1]).toContain(t.upcoming_notice);
  });

  it("groups the active agreements by kind and leaves out the columns no row fills", async () => {
    await show();
    const section = screen
      .getByRole("heading", { name: t.agreements_heading, level: 2 })
      .closest("section") as HTMLElement;
    const heads = [...section.querySelectorAll("th")].map(plain);
    expect(heads).toEqual([
      t.col_agreement,
      t.col_counterparty,
      t.col_amount,
      t.col_next_payment,
      t.col_notice,
    ]);
    const rows = [...section.querySelectorAll("tbody tr")].map(plain);
    expect(rows.map((r) => r.slice(0, 7))).toEqual([
      t.kind.rental.slice(0, 7),
      "Hyresav",
      t.kind.loan,
      "Banklån",
    ]);
    expect(rows[1]).toContain("10 417 kr/mån");
    expect(rows[1]).toContain("Uteblev ");
    expect(within(section).getByLabelText(t.origin_derived)).toBeTruthy();
    await click(within(section).getByText(t.view_ended));
    expect(within(section).getByText("Gammal lokal")).toBeTruthy();
    expect(within(section).queryByText("Banklån")).toBeNull();
    expect([...section.querySelectorAll("th")].map(plain)).toEqual([
      t.col_agreement,
      t.col_ends,
    ]);
  });

  it("shows the securities with the note texts, and the group", async () => {
    await show();
    const row = plain(rowOf("Inteckning för checkkredit"));
    expect(row).toContain(t.security_kind.foretagsinteckning);
    expect(row).toContain("500 000");
    expect(row).toContain("från ");
    expect(
      screen.getByText(
        "Ställda säkerheter i årsredovisningen idag: 500 000 kr.",
      ),
    ).toBeTruthy();
    expect(
      screen.getByText("Eventualförpliktelser i årsredovisningen idag: Inga."),
    ).toBeTruthy();
    const group = plain(rowOf("Moder AB"));
    expect(group).toContain(t.relation.parent);
    expect(group).toContain("91.5 %");
    expect(group).toContain("till ");
  });

  it("leaves out Kommande and the group when neither applies, and says what is empty", async () => {
    answers["GET /commitments"] = () =>
      json({
        data: overview({
          agreements: [],
          upcoming_payments: [],
          securities: [],
          group_links: [],
          group_structure_applies: false,
        }),
      });
    await show();
    expect(screen.queryByText(t.upcoming_heading)).toBeNull();
    expect(screen.queryByText(t.group_heading)).toBeNull();
    expect(screen.getByText(t.agreements_empty_title)).toBeTruthy();
    expect(screen.getByText(t.securities_empty)).toBeTruthy();
  });

  it("gives a viewer no way in", async () => {
    access.canWrite = false;
    await show();
    expect(param.open).toBeNull();
    for (const name of [t.agreement_add, t.security_add, t.group_add])
      expect(screen.queryByRole("button", { name })).toBeNull();
    await click(rowOf("Inteckning för checkkredit"));
    await click(rowOf("Moder AB"));
    await click(rowOf("Hyresavtal kontor", 2));
    expect(screen.queryByRole("dialog")).toBeNull();
  });

  it("says a failed load in the page, and loads again", async () => {
    answers["GET /commitments"] = () => {
      throw new TypeError("offline");
    };
    await show();
    expect(screen.getByText(t.load_failed)).toBeTruthy();
    answers["GET /commitments"] = () => json({ data: overview() });
    await click(screen.getAllByRole("button").at(-1) as Element);
    expect(screen.getByText("Banklån")).toBeTruthy();
    expect(toast).not.toHaveBeenCalled();
  });

  it("opens the new agreement drawer from ?new", async () => {
    await show();
    act(() => param.open?.());
    expect(screen.getByRole("dialog").textContent).toContain(t.agreement_add);
  });
});

describe("an agreement", () => {
  it("is created with what was typed, and the page loads again", async () => {
    answers["POST /commitments/agreements"] = () => json({ data: {} }, 201);
    await show();
    await press(t.agreement_add);
    const create = screen.getByRole("button", { name: t.agreement_create });
    expect(create).toHaveProperty("disabled", true);
    type(t.field_title, " Lån hos banken ");
    type(t.field_kind, "loan");
    type(t.field_amount, "1 250,50");
    type(t.field_period, "monthly");
    type(t.field_principal, "100 000");
    type(t.field_interest_rate, "4,25");
    type(t.field_notice_months, "3");
    await click(create);
    expect(requests("POST")).toEqual([
      [
        "/commitments/agreements",
        {
          kind: "loan",
          title: "Lån hos banken",
          counterparty_name: null,
          starts_on: null,
          ends_on: null,
          notice_months: 3,
          renewal_terms: null,
          amount: 1250.5,
          period: "monthly",
          first_due_on: null,
          principal: 100000,
          interest_rate: 4.25,
          notes: null,
        },
      ],
    ]);
    expect(toast).toHaveBeenCalledWith({ title: t.agreement_created });
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(requests("GET")).toHaveLength(2);
  });

  it("sends nothing for an amount that does not parse", async () => {
    await show();
    await press(t.agreement_add);
    type(t.field_title, "Lokal");
    type(t.field_amount, "tolv");
    await press(t.agreement_create);
    expect(requests("POST")).toEqual([]);
    expect(toast).toHaveBeenCalledWith({
      title: t.invalid_numbers,
      variant: "destructive",
    });
  });

  it("is changed from its row, and a refusal keeps the drawer with the message", async () => {
    answers["PATCH /commitments/agreements/a1"] = () =>
      json(
        {
          error: {
            code: "X",
            message: "Avtalet är låst.",
            message_en: "Locked.",
          },
        },
        409,
      );
    await show();
    await click(rowOf("Hyresavtal kontor", 2));
    expect(
      screen.getByLabelText(new RegExp(`^${t.field_title}`)),
    ).toHaveProperty("value", "Hyresavtal kontor");
    await press(t.save);
    expect(requests("PATCH")[0]?.[1]).toMatchObject({
      amount: 10417,
      period: "monthly",
      first_due_on: "2026-12-01",
    });
    expect(toast).toHaveBeenCalledWith({
      title: t.save_failed,
      description: "Avtalet är låst.",
      variant: "destructive",
    });
    expect(screen.getByRole("dialog")).toBeTruthy();
  });

  it("derived from the archive opens nothing", async () => {
    await show();
    await click(rowOf("Banklån"));
    expect(screen.queryByRole("dialog")).toBeNull();
  });

  it("is ended on the day chosen, today by default", async () => {
    answers["POST /commitments/agreements/a1/end"] = () => json({ data: {} });
    await show();
    await click(rowOf("Hyresavtal kontor", 2));
    await press(t.agreement_end);
    expect(screen.getByText("Avsluta Hyresavtal kontor?")).toBeTruthy();
    expect(screen.getByLabelText(t.field_ended_on)).toHaveProperty(
      "value",
      "2026-11-18",
    );
    type(t.field_ended_on, "2026-11-30");
    await press(t.agreement_end);
    expect(requests("POST")).toEqual([
      ["/commitments/agreements/a1/end", { ended_on: "2026-11-30" }],
    ]);
    expect(toast).toHaveBeenCalledWith({ title: t.agreement_ended });
  });
});

describe("a security and a group company", () => {
  it("writes a security, linked to one of the loans", async () => {
    answers["POST /commitments/securities"] = () => json({ data: {} }, 201);
    await show();
    await press(t.security_add);
    type(t.field_description, "Borgen för dotterbolaget");
    fireEvent.change(document.getElementById("security-kind") as Element, {
      target: { value: "borgen" },
    });
    type(t.field_security_amount, "250 000");
    type(t.field_for_group_company, "true");
    const loans = screen.getByLabelText(t.field_loan) as HTMLSelectElement;
    expect([...loans.options].map((o) => o.text)).toEqual([
      t.loan_none,
      "Banklån",
    ]);
    type(t.field_loan, "a2");
    await press(t.security_create);
    expect(requests("POST")).toEqual([
      [
        "/commitments/securities",
        {
          kind: "borgen",
          description: "Borgen för dotterbolaget",
          amount: 250000,
          in_favour_of_name: null,
          for_group_company: true,
          agreement_id: "a2",
          valid_from: null,
          valid_to: null,
          notes: null,
        },
      ],
    ]);
    expect(toast).toHaveBeenCalledWith({ title: t.security_created });
  });

  it("changes a security and a group company from their rows", async () => {
    answers["PATCH /commitments/securities/s1"] = () => json({ data: {} });
    answers["PATCH /commitments/group-links/g1"] = () => json({ data: {} });
    await show();
    await click(rowOf("Inteckning för checkkredit"));
    type(t.field_valid_to, "2026-12-31");
    await press(t.save);
    expect(toast).toHaveBeenLastCalledWith({ title: t.security_updated });
    await click(rowOf("Moder AB"));
    type(t.field_votes, "95,5");
    await press(t.save);
    expect(toast).toHaveBeenLastCalledWith({ title: t.group_updated });
    expect(requests("PATCH").map(([path]) => path)).toEqual([
      "/commitments/securities/s1",
      "/commitments/group-links/g1",
    ]);
    expect(requests("PATCH")[0]?.[1]).toMatchObject({
      amount: 500000,
      valid_to: "2026-12-31",
    });
    expect(requests("PATCH")[1]?.[1]).toEqual({
      relation: "parent",
      counterparty_name: "Moder AB",
      counterparty_org_number: "556000-0001",
      counterparty_registered_office: "Uppsala",
      ownership_percent: 91.5,
      voting_percent: 95.5,
      valid_from: null,
      valid_to: "2027-06-30",
      bas_account: null,
      notes: null,
    });
  });
});

describe("the request bodies", () => {
  const form = {
    kind: "rental",
    title: "Lokal",
    counterparty_name: "",
    starts_on: "",
    ends_on: "",
    notice_months: "",
    renewal_terms: "",
    amount: "",
    period: "monthly",
    first_due_on: "2026-12-01",
    principal: "100",
    interest_rate: "5",
    notes: "",
  };

  it("drops the schedule without an amount, and the loan terms of anything but a loan", () => {
    expect(agreementBody(form)).toMatchObject({
      amount: null,
      period: null,
      first_due_on: null,
      principal: null,
      interest_rate: null,
    });
  });

  it("is null when a number does not parse", () => {
    expect(agreementBody({ ...form, notice_months: "x" })).toBeNull();
    expect(agreementBody({ ...form, interest_rate: "x" })).toBeNull();
    expect(securityBody({ amount: "-1" })).toBeNull();
    expect(securityBody({ amount: "" })).toBeNull();
    expect(
      groupLinkBody({ ownership_percent: "x", voting_percent: "" }),
    ).toBeNull();
  });
});
