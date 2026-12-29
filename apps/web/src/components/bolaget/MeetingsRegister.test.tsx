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
import sv from "@/messages/sv.json";
import { MeetingsRegister } from "./MeetingsRegister";

/** corporate.web.02 (no Accounted test renders this component): the list, one meeting, and what each form sends. */

const apiFetch = vi.hoisted(() => vi.fn());
vi.mock("@/lib/extensions/api-fetch", () => ({ apiFetch }));
const openApiFile = vi.hoisted(() => vi.fn());
vi.mock("@/lib/bookkeeping/api-file", () => ({ openApiFile }));
const toast = vi.hoisted(() => vi.fn());
vi.mock("@fortknox/ui/hooks/use-toast", () => ({
  useToast: () => ({ toast }),
}));
const write = vi.hoisted(() => ({ canWrite: true }));
vi.mock("@/lib/hooks/use-can-write", () => ({ useCanWrite: () => write }));
const fiscal = vi.hoisted(() => ({
  periods: [
    {
      id: "fp24",
      name: null,
      period_start: "2024-01-01",
      period_end: "2024-12-31",
    },
    {
      id: "fp25",
      name: "2025",
      period_start: "2025-01-01",
      period_end: "2025-12-31",
    },
  ],
}));
vi.mock("@/lib/reference-data/hooks", () => ({
  useFiscalPeriods: () => fiscal,
}));
// The kit's select is Radix's, which jsdom cannot open: driven as a native select.
vi.mock("@/components/settings/SettingsRows", () => ({
  SettingsSelect: ({
    wrapperClassName: _wrapper,
    ...props
  }: SelectHTMLAttributes<HTMLSelectElement> & {
    wrapperClassName?: string;
  }) => <select {...props} />,
}));
vi.mock("@fortknox/ui/components/page-header", () => ({
  PageHeader: ({
    title,
    meta,
    action,
    parent,
  }: {
    title: ReactNode;
    meta?: ReactNode;
    action?: ReactNode;
    parent?: { label: string; onClick?: () => void };
  }) => (
    <header>
      {parent && (
        <button type="button" onClick={parent.onClick}>
          {parent.label}
        </button>
      )}
      <h1>{title}</h1>
      <p>{meta}</p>
      {action}
    </header>
  ),
}));
vi.mock("@/lib/dates/iso", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/lib/dates/iso")>()),
  todayIsoStockholm: () => "2026-10-30",
}));

const t = sv.bolaget_meetings;
const json = (body: unknown, status = 200) =>
  new Response(JSON.stringify(body), { status });
const plain = (el: Element) => (el.textContent ?? "").replace(/\s/g, " ");

const draft = {
  corporate_meeting_id: "m1",
  kind: "arsstamma",
  organ: "bolagsstamma",
  title: "Årsstämma 2026",
  sequence_number: 3,
  meeting_date: "2026-05-20",
  place: "Kontoret",
  is_digital: false,
  status: "draft",
  signing_pending: false,
  meeting_time: "10:00",
  chair: { party_id: "p1", name: "Anna Andersson" },
  secretary: null,
  adjusters: [],
  kallelse_date: null,
  kallelse_method: null,
  kallelse_window: { earliest: "2026-04-08", latest: "2026-05-06" },
  fiscal_period: { period_start: "2025-01-01", period_end: "2025-12-31" },
  voting_list: {
    as_of: "2026-05-20",
    total_shares: 1000,
    total_votes: 1000,
    holders: [
      {
        party_id: "p1",
        name: "Anna Andersson",
        shares: 600,
        votes: 6000,
        present: true,
        proxy_name: null,
      },
      {
        party_id: "p2",
        name: "Bo Berg",
        shares: 400,
        votes: 4000,
        present: false,
        proxy_name: "Cia Citron",
      },
    ],
  },
  attendees: [
    {
      party_id: null,
      name: "Rut Revisor",
      capacity: "revisor",
      present: true,
    },
    {
      party_id: "p3",
      name: "Vera Vd",
      capacity: "vd",
      present: true,
    },
  ],
  notes: null,
  signature_names: null,
  signed_document_id: null,
  decisions: [
    {
      corporate_decision_id: "d1",
      item_number: 1,
      kind: "utdelning",
      title: "Utdelning",
      text: null,
      text_rendered: "Stämman beslutade om utdelning.",
      payload: { total_amount: 50000 },
      outcome: "avslagen",
      votes_for: 600,
      votes_against: null,
      votes_abstained: null,
      reservations: null,
    },
  ],
  justering: "named",
  signers: [
    {
      party_id: "p1",
      name: "Anna Andersson",
      role_label: "ordförande",
      has_email: true,
    },
    {
      party_id: "p2",
      name: "Bo Berg",
      role_label: "justerare",
      has_email: false,
    },
  ],
  register_effects: {
    planned: [
      {
        action: "add",
        role: "styrelseledamot",
        name: "Bo Berg",
        date: "2026-05-20",
      },
    ],
    kept: [],
    applied: {
      added: [],
      ended: [
        { name: "Dan Dahl", role: "styrelseledamot", date: "2026-05-20" },
      ],
    },
  },
  warnings: [
    { code: "A", message_sv: "Första varningen", message_en: "First" },
    { code: "B", message_sv: "Andra varningen", message_en: "Second" },
  ],
  signing: null,
};

let answers: Record<string, () => Response>;
let meeting: Record<string, unknown>;
const calls = (method: string, url: string) =>
  apiFetch.mock.calls.filter(
    ([u, init]) => u === url && (init?.method ?? "GET") === method,
  );
const sent = (method: string, url: string) => {
  const found = calls(method, url);
  expect(found).toHaveLength(1);
  return JSON.parse(found[0][1].body);
};

async function show(id?: string) {
  window.history.replaceState(
    null,
    "",
    `/bolaget/moten${id ? `?id=${id}` : ""}`,
  );
  await act(async () => {
    render(
      <IntlProvider locale="sv" messages={sv} timeZone="Europe/Stockholm">
        <TooltipProvider>
          <MeetingsRegister />
        </TooltipProvider>
      </IntlProvider>,
    );
  });
}
const click = (name: string, scope: ReturnType<typeof within> = screen) =>
  act(async () => {
    fireEvent.click(scope.getByRole("button", { name }));
  });
const type = (label: string, value: string) =>
  fireEvent.change(screen.getByLabelText(label), { target: { value } });

beforeEach(() => {
  vi.clearAllMocks();
  write.canWrite = true;
  meeting = { ...draft };
  openApiFile.mockResolvedValue({ ok: true, filename: null });
  answers = {
    "GET /bolaget/meetings": () => json({ data: { meetings: [meeting] } }),
    "GET /bolaget/meetings/m1": () => json({ data: meeting }),
    "GET /signing/availability": () =>
      json({ data: { offered: true, available: false } }),
    "GET /bolaget/share-register": () =>
      json({
        data: {
          people: [
            { party_id: "p2", name: "Bo Berg" },
            { party_id: "p1", name: "Anna Andersson" },
          ],
        },
      }),
    "PATCH /bolaget/meetings/m1": () => json({ data: meeting }),
  };
  apiFetch.mockImplementation(async (url: string, init?: RequestInit) => {
    const answer = answers[`${init?.method ?? "GET"} ${url}`];
    if (!answer) throw new Error(`unexpected ${init?.method ?? "GET"} ${url}`);
    return answer();
  });
});
afterEach(cleanup);

describe("the list of meetings", () => {
  it("shows each meeting with its number, place and status, and opens one into the address", async () => {
    await show();
    const row = screen.getAllByRole("row")[1];
    expect(plain(row)).toContain(t.kind_arsstamma);
    expect(plain(row)).toContain("Kontoret");
    expect(plain(row)).toContain(t.status_draft);
    await act(async () => {
      fireEvent.click(row);
    });
    expect(window.location.search).toBe("?id=m1");
    expect(screen.getByRole("heading", { level: 1 }).textContent).toBe(
      "Årsstämma 2026",
    );
    await click(t.title);
    expect(window.location.search).toBe("");
    expect(screen.getAllByRole("row")).toHaveLength(2);
  });

  it("shows a pending signing over the stored status", async () => {
    meeting = { ...draft, status: "held", signing_pending: true };
    await show();
    expect(screen.getByText(t.status_signing)).toBeTruthy();
    expect(screen.queryByText(t.status_held)).toBeNull();
  });

  it("says a failed read in the page and reads again on retry", async () => {
    const ok = answers["GET /bolaget/meetings"];
    answers["GET /bolaget/meetings"] = () => json({}, 500);
    await show();
    expect(screen.getByText(t.load_failed)).toBeTruthy();
    answers["GET /bolaget/meetings"] = ok;
    await click(sv.common.retry);
    expect(screen.getAllByRole("row")).toHaveLength(2);
  });

  it("returns to the list when the linked meeting is gone", async () => {
    answers["GET /bolaget/meetings/m1"] = () => json({}, 404);
    await show("m1");
    expect(screen.getByText(t.meeting_gone)).toBeTruthy();
    expect(window.location.search).toBe("");
  });

  it("hides the new meeting from a viewer", async () => {
    write.canWrite = false;
    await show();
    expect(screen.queryByRole("button", { name: t.new_meeting })).toBeNull();
  });

  it("creates an årsstämma for the latest fiscal year and opens it", async () => {
    answers["POST /bolaget/meetings"] = () =>
      json(
        {
          data: { corporate_meeting_id: "m1" },
          warnings: [{ message_sv: "Se över", message_en: "Check" }],
        },
        201,
      );
    await show();
    await click(t.new_meeting);
    type(t.field_place, "  Lund ");
    await click(t.create_meeting);
    expect(sent("POST", "/bolaget/meetings")).toEqual({
      kind: "arsstamma",
      meeting_date: "2026-10-30",
      fiscal_period_id: "fp25",
      place: "Lund",
    });
    expect(toast).toHaveBeenCalledWith({
      title: t.warnings_title,
      description: "Se över",
    });
    expect(window.location.search).toBe("?id=m1");
  });

  it("sends the organ, and no year or place, for a per capsulam decision", async () => {
    answers["POST /bolaget/meetings"] = () =>
      json({ data: { corporate_meeting_id: "m1" } }, 201);
    await show();
    await click(t.new_meeting);
    type(t.field_kind, "per_capsulam");
    type(t.field_organ, "styrelse");
    expect(screen.queryByLabelText(t.field_place)).toBeNull();
    await click(t.create_meeting);
    expect(sent("POST", "/bolaget/meetings")).toEqual({
      kind: "per_capsulam",
      meeting_date: "2026-10-30",
      organ: "styrelse",
    });
  });
});

describe("one meeting", () => {
  it("shows the decisions, the röstlängd's sums, the effects, the signers and the warnings", async () => {
    await show("m1");
    const text = plain(document.body);
    expect(text).toContain("§ 1 Utdelning");
    expect(text).toContain(t.outcome_avslagen);
    expect(text).toContain("Stämman beslutade om utdelning.");
    expect(
      plain(screen.getByText(t.total_row).closest("tr") as HTMLElement),
    ).toBe(`${t.total_row}1 00010 000`);
    expect(text).toContain("Cia Citron");
    expect(text).toContain("Dan Dahl");
    expect(text).toContain("Anna Andersson, ordförande");
    expect(text).toContain("Första varningen");
    expect(text).toContain("Andra varningen");
  });

  it("offers no change to a viewer or on signed minutes", async () => {
    write.canWrite = false;
    await show("m1");
    expect(screen.queryByRole("button", { name: t.add_decision })).toBeNull();
    expect(screen.queryByRole("button", { name: t.hold })).toBeNull();
    cleanup();
    write.canWrite = true;
    meeting = {
      ...draft,
      status: "signed",
      signature_names: "Anna Andersson",
      signed_document_id: "doc1",
    };
    await show("m1");
    expect(screen.queryByRole("button", { name: t.add_decision })).toBeNull();
    expect(screen.queryByRole("button", { name: t.delete_meeting })).toBeNull();
    expect(screen.queryByText("Första varningen")).toBeNull();
    fireEvent.click(screen.getByRole("link", { name: t.signed_copy }));
    expect(openApiFile).toHaveBeenCalledWith("/documents/doc1/inline", {
      newTab: true,
    });
  });

  it("opens the minutes' PDF, and says why when it is refused", async () => {
    openApiFile.mockResolvedValue({ ok: false, status: 500, body: null });
    await show("m1");
    await act(async () => {
      fireEvent.click(screen.getByRole("link", { name: t.pdf }));
    });
    expect(openApiFile).toHaveBeenCalledWith("/bolaget/meetings/m1/pdf", {
      newTab: true,
    });
    expect(toast).toHaveBeenCalledWith(
      expect.objectContaining({
        title: sv.reports.pdf_download_failed_title,
        variant: "destructive",
      }),
    );
  });

  it("marks presence in the röstlängd and among the attendees", async () => {
    await show("m1");
    const row = screen.getByText("Bo Berg", { selector: "td" }).closest("tr");
    await act(async () => {
      fireEvent.click(within(row as HTMLElement).getByRole("checkbox"));
    });
    expect(sent("PATCH", "/bolaget/meetings/m1")).toEqual({
      presence: [{ party_id: "p2", present: true }],
    });
    apiFetch.mockClear();
    await act(async () => {
      fireEvent.click(screen.getByRole("checkbox", { name: /Vera Vd/ }));
    });
    expect(sent("PATCH", "/bolaget/meetings/m1")).toEqual({
      attendees: [
        draft.attendees[0],
        { ...draft.attendees[1], present: false },
      ],
    });
  });

  it("holds the meeting from its day on, never ahead of it", async () => {
    answers["POST /bolaget/meetings/m1/hold"] = () => json({ data: {} });
    meeting = { ...draft, meeting_date: "2026-10-31" };
    await show("m1");
    const button = screen.getByRole("button", { name: t.hold });
    expect((button as HTMLButtonElement).disabled).toBe(true);
    cleanup();
    meeting = { ...draft, meeting_date: "2026-10-30" };
    await show("m1");
    await click(t.hold);
    const dialog = screen.getByRole("dialog");
    expect(plain(dialog)).toContain(
      plain({ textContent: t.hold_description_agm } as Element),
    );
    await click(t.hold, within(dialog));
    await waitFor(() =>
      expect(calls("POST", "/bolaget/meetings/m1/hold")).toHaveLength(1),
    );
    expect(toast).toHaveBeenCalledWith({ title: t.held });
  });

  it("deletes a draft and returns to the list", async () => {
    answers["DELETE /bolaget/meetings/m1"] = () => json({ data: {} });
    await show("m1");
    await click(t.delete_meeting);
    await click(t.delete_meeting, within(screen.getByRole("dialog")));
    await waitFor(() => expect(window.location.search).toBe(""));
    expect(calls("DELETE", "/bolaget/meetings/m1")).toHaveLength(1);
  });

  it("saves the meeting's facts, a new secretary by name and the chosen adjusters", async () => {
    await show("m1");
    await click(t.edit, within(section(t.section_meeting)));
    type(t.field_secretary, "__new");
    fireEvent.change(screen.getByPlaceholderText(t.field_name), {
      target: { value: " Siv Sund " },
    });
    fireEvent.click(screen.getByRole("checkbox", { name: "Bo Berg" }));
    type(t.field_kallelse_date, "2026-04-20");
    await click(t.save);
    expect(sent("PATCH", "/bolaget/meetings/m1")).toEqual({
      meeting_date: "2026-05-20",
      meeting_time: "10:00",
      place: "Kontoret",
      is_digital: false,
      kallelse_date: "2026-04-20",
      kallelse_method: null,
      notes: null,
      adjuster_party_ids: ["p2"],
      chair_party_id: "p1",
      secretary_party_id: null,
      secretary_name: "Siv Sund",
    });
  });
});

const section = (heading: string) =>
  screen
    .getByRole("heading", { name: heading })
    .closest("section") as HTMLElement;

describe("a decision", () => {
  const url = "/bolaget/meetings/m1/decisions";
  beforeEach(() => {
    answers[`POST ${url}`] = () => json({ data: {} }, 201);
  });

  it("saves a dividend's terms as numbers, dates and nulls", async () => {
    await show("m1");
    await click(t.edit, within(section(t.section_decisions)));
    type(t.payload_total_amount, "75 000,50");
    type(t.payload_share_count, "1 000");
    type(t.payload_payment_date, "2026-06-01");
    await click(t.save);
    expect(sent("POST", url)).toEqual({
      corporate_decision_id: "d1",
      kind: "utdelning",
      title: "Utdelning",
      text: null,
      outcome: "avslagen",
      payload: {
        amount_per_share: null,
        share_count: 1000,
        total_amount: 75000.5,
        payment_date: "2026-06-01",
        share_class_code: null,
      },
      votes_for: 600,
      votes_against: null,
      votes_abstained: null,
      reservations: null,
    });
  });

  it("elects a board from the named rows only", async () => {
    await show("m1");
    await click(t.add_decision);
    type(t.field_decision_kind, "val_styrelse");
    await click(t.add_row);
    await click(t.add_row);
    fireEvent.change(screen.getAllByPlaceholderText(t.field_name)[0], {
      target: { value: "Bo Berg" },
    });
    fireEvent.change(
      screen.getAllByDisplayValue(sv.bolaget_roles.role_styrelseledamot)[0],
      { target: { value: "styrelseordforande" } },
    );
    await click(t.save);
    expect(sent("POST", url)).toMatchObject({
      kind: "val_styrelse",
      title: null,
      outcome: "bifallen",
      payload: {
        term: null,
        members: [
          { name: "Bo Berg", role: "styrelseordforande", party_id: null },
        ],
      },
    });
  });

  it("keeps the form when the API refuses", async () => {
    answers[`POST ${url}`] = () => json({}, 400);
    await show("m1");
    await click(t.add_decision);
    await click(t.save);
    expect(toast).toHaveBeenCalledWith(
      expect.objectContaining({ title: t.save_failed, variant: "destructive" }),
    );
    expect(screen.getByLabelText(t.field_decision_kind)).toBeTruthy();
  });

  it("removes a paragraph", async () => {
    answers[`DELETE ${url}/d1`] = () => {
      meeting = { ...draft, decisions: [] };
      return json({ data: {} });
    };
    await show("m1");
    await click(t.remove, within(section(t.section_decisions)));
    await click(t.remove, within(screen.getByRole("dialog")));
    await waitFor(() => expect(calls("DELETE", `${url}/d1`)).toHaveLength(1));
    expect(await screen.findByText(t.decisions_empty)).toBeTruthy();
  });
});

describe("the signing", () => {
  beforeEach(() => {
    meeting = { ...draft, status: "held" };
  });

  it("records minutes signed on paper, with the copy", async () => {
    answers["POST /bolaget/meetings/m1/sign"] = () => json({ data: {} });
    await show("m1");
    await click(t.sign);
    const file = new File(["x"], "protokoll.pdf", { type: "application/pdf" });
    fireEvent.change(screen.getByLabelText(t.field_signed_copy), {
      target: { files: [file] },
    });
    await click(t.sign, within(screen.getByRole("dialog")));
    const form = calls("POST", "/bolaget/meetings/m1/sign")[0][1]
      .body as FormData;
    expect(form.get("signed_on")).toBe("2026-10-30");
    expect(form.get("signature_names")).toBe("Anna Andersson, Bo Berg");
    expect((form.get("file") as File).name).toBe("protokoll.pdf");
    expect(toast).toHaveBeenCalledWith({ title: t.signed });
  });

  it("sends the minutes for BankID when it is available, and lists the links", async () => {
    answers["GET /signing/availability"] = () =>
      json({ data: { offered: true, available: true } });
    answers["POST /bolaget/meetings/m1/bankid"] = () =>
      json(
        {
          data: {
            signers: [
              { name: "Anna Andersson", url: "https://x.test/signera/a" },
              { name: "Bo Berg", url: null },
            ],
          },
        },
        201,
      );
    await show("m1");
    await click(t.sign);
    expect(plain(screen.getByRole("dialog"))).toContain(t.signer_no_email);
    await click(t.sign_bankid, within(screen.getByRole("dialog")));
    expect(calls("POST", "/bolaget/meetings/m1/bankid")).toHaveLength(1);
    const links = await screen.findAllByText(t.signer_link);
    expect(links.map((l) => l.getAttribute("href"))).toEqual([
      "https://x.test/signera/a",
    ]);
  });
});
