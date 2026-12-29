// @vitest-environment jsdom
import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
  within,
} from "@testing-library/react";
import type { ReactNode, SelectHTMLAttributes } from "react";
import { IntlProvider } from "use-intl";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import sv from "@/messages/sv.json";
import { ShareRegister } from "./ShareRegister";

/** corporate.web.03 (no Accounted test renders this component): the register, the preview before an entry, the stale refusal, the setup, people, classes, settings and the files. */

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
const saveSettingsInDialog = vi.hoisted(() => vi.fn());
vi.mock("@/components/settings/use-save-settings", () => ({
  saveSettingsInDialog,
}));
const access = vi.hoisted(() => ({ role: "owner", canWrite: true }));
vi.mock("@/lib/hooks/use-can-write", () => ({ useCanWrite: () => access }));
vi.mock("@/contexts/CompanyContext", () => ({ useCompany: () => access }));
// The kit's select and menu are Radix's, which jsdom cannot open: driven as native elements.
vi.mock("@/components/settings/SettingsRows", () => ({
  SettingsSelect: ({
    wrapperClassName: _wrapper,
    ...props
  }: SelectHTMLAttributes<HTMLSelectElement> & {
    wrapperClassName?: string;
  }) => <select {...props} />,
}));
vi.mock("@fortknox/ui/components/dropdown-menu", () => ({
  DropdownMenu: ({ children }: { children: ReactNode }) => <>{children}</>,
  DropdownMenuTrigger: ({ children }: { children: ReactNode }) => (
    <>{children}</>
  ),
  DropdownMenuContent: ({ children }: { children: ReactNode }) => (
    <>{children}</>
  ),
  DropdownMenuItem: ({
    children,
    onSelect,
  }: {
    children: ReactNode;
    onSelect: () => void;
  }) => (
    <button type="button" onClick={onSelect}>
      {children}
    </button>
  ),
}));
vi.mock("@/components/bolaget/BolagetHeader", () => ({
  BolagetHeader: ({
    action,
    toolbarEnd,
    asOf,
    onAsOfChange,
  }: {
    action?: ReactNode;
    toolbarEnd?: ReactNode;
    asOf: string;
    onAsOfChange: (value: string) => void;
  }) => (
    <header>
      <input
        aria-label="as of"
        value={asOf}
        onChange={(e) => onAsOfChange(e.target.value)}
      />
      {toolbarEnd}
      {action}
    </header>
  ),
}));
vi.mock("@/lib/dates/iso", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/lib/dates/iso")>()),
  todayIsoStockholm: () => "2026-11-18",
}));

const t = sv.bolaget_aktiebok;
const json = (body: unknown, status = 200) =>
  new Response(JSON.stringify(body), { status });
const plain = (el: Element | null) =>
  (el?.textContent ?? "").replace(/\s/g, " ");
const refused = (code: string, message: string) =>
  json({ error: { code, message, message_en: message } }, 409);

const shareClass = (code: string, votes: number, shares: number) => ({
  share_class_id: `class-${code}`,
  code,
  name: null,
  votes_per_share: votes,
  forbehall_samtycke: false,
  forbehall_forkop: false,
  forbehall_hembud: code === "A",
  forbehall_omvandling: false,
  forbehall_inlosen: false,
  forbehall_text: null,
  bolagsordning_reference: null,
  shares,
  votes: shares * votes,
});
const holder = (
  id: string,
  name: string,
  code: string,
  shares: number,
  start: number,
  votesPct: number,
) => ({
  party_id: id,
  name,
  kind: "person",
  identity: id === "p1" ? "XXXXXXXX-1234" : null,
  has_address: true,
  shares,
  votes: shares,
  capital_pct: shares / 10,
  votes_pct: votesPct,
  by_class: [{ share_class_id: `class-${code}`, code, shares }],
  ranges: [
    {
      range_start: start,
      range_end: start + shares - 1,
      share_class_id: `class-${code}`,
    },
  ],
  officer: id === "p1",
});
const entry = (n: number, over: Record<string, unknown> = {}) => ({
  share_register_event_id: `e${n}`,
  event_number: n,
  event_date: "2026-01-10",
  entered_at: "2026-01-10T10:00:00Z",
  kind: "bildande",
  text: `Post ${n}`,
  voided: false,
  aktiebrev_action: null,
  aktiebrev_number: null,
  ...over,
});
const person = (id: string, name: string) => ({
  party_id: id,
  name,
  kind: "person",
  org_number: null,
  personnummer_masked: "XXXXXXXX-1234",
  foreign_id_masked: null,
  birth_date: null,
  address: {
    line1: "Storgatan 1",
    line2: null,
    postal_code: "111 22",
    city: "Stockholm",
    country: "SE",
  },
  email: null,
});

function page(register: Record<string, unknown> = {}, over = {}) {
  return {
    register: {
      as_of: "2026-11-18",
      is_avstamningsbolag: false,
      setup_completed_at: "2026-02-01T08:00:00Z",
      total_shares: 1000,
      total_votes: 1000,
      next_free_share_number: 1001,
      classes: [shareClass("A", 1, 600), shareClass("B", 1, 400)],
      holders: [
        holder("p1", "Anna Andersson", "A", 600, 1, 60),
        holder("p2", "Bo Berg", "B", 400, 601, 40),
      ],
      notes: [],
      reconciliation: {
        status: "match",
        register_shares: 1000,
        settings_shares: 1000,
        aktiekapital: 25000,
        kvotvarde: 25,
      },
      incomplete: { without_identity: 0, without_address: 0 },
      note_problems: [],
      events_count: 2,
      last_event_number: 2,
      ...register,
    },
    events: [
      entry(1),
      entry(2, {
        kind: "aktiebrev",
        aktiebrev_action: "issued",
        aktiebrev_number: "7",
      }),
    ],
    people: [person("p1", "Anna Andersson"), person("p2", "Bo Berg")],
    can_print_full_identity: true,
    ...over,
  };
}
const emptyPage = (settingsShares: number | null = 25000) =>
  page(
    {
      setup_completed_at: null,
      total_shares: 0,
      total_votes: 0,
      classes: [],
      holders: [],
      reconciliation: {
        status: "register_empty",
        register_shares: 0,
        settings_shares: settingsShares,
        aktiekapital: null,
        kvotvarde: null,
      },
      last_event_number: 0,
    },
    { events: [], people: [] },
  );

const previewOf = (over: Record<string, unknown> = {}) => ({
  kind: "overlatelse",
  kind_label: "Överlåtelse",
  event_date: "2026-11-18",
  occurred_on: null,
  register_in_use: true,
  completes_setup: false,
  share_class: "A",
  creates_share_class: null,
  range_start: 1,
  range_end: 100,
  share_count: 100,
  from_party_id: "p1",
  to: { party_id: "p2" },
  counterparty: null,
  transfer_reason: "kop",
  price_total: null,
  ratio: null,
  corrects_event_id: null,
  corrects_event_number: null,
  last_event_number: 2,
  matched_parties: [],
  total_shares_before: 1000,
  total_shares_after: 1000,
  holders_changed: [
    { party_id: "p1", new_party: false, shares_before: 600, shares_after: 500 },
    { party_id: "p2", new_party: false, shares_before: 400, shares_after: 500 },
  ],
  warnings: [],
  warning_codes: [],
  ...over,
});

let answers: Array<[string, () => Response | Promise<Response>]>;
/** The next matching request (method and start of the path) answers this. */
const answer = (key: string, make: () => Response | Promise<Response>) =>
  answers.unshift([key, make]);
const requests = (method: string, start: string) =>
  apiFetch.mock.calls.filter(
    ([path, init]) =>
      (init?.method ?? "GET") === method && String(path).startsWith(start),
  );
const sent = (method: string, start: string) =>
  requests(method, start).map(([, init]) => JSON.parse(init.body));

async function show(data: unknown = page()) {
  answer("GET /bolaget/share-register", () => json({ data }));
  render(
    <IntlProvider locale="sv" messages={sv} timeZone="Europe/Stockholm">
      <ShareRegister />
    </IntlProvider>,
  );
  await act(async () => {});
}
const click = async (
  name: string,
  scope = screen as Pick<typeof screen, "getByRole">,
) => {
  await act(async () => {
    fireEvent.click(scope.getByRole("button", { name }));
  });
};
const type = (label: string, value: string) =>
  fireEvent.change(within(screen.getByRole("dialog")).getByLabelText(label), {
    target: { value },
  });
const inDialog = () => within(screen.getByRole("dialog"));
const row = (text: string) =>
  within(screen.getAllByText(text)[0].closest("tr") as HTMLElement);

beforeEach(() => {
  answers = [];
  Object.assign(access, { role: "owner", canWrite: true });
  apiFetch.mockImplementation(async (path: string, init?: RequestInit) => {
    const key = `${init?.method ?? "GET"} ${path}`;
    const hit = answers.find(([start]) => key.startsWith(start));
    if (!hit) throw new Error(`no answer for ${key}`);
    return hit[1]();
  });
  downloadFile.mockResolvedValue({ ok: true });
  saveSettingsInDialog.mockResolvedValue(null);
});
afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

describe("the register", () => {
  it("lists the holders with their numbers, the classes and the history, newest first", async () => {
    await show();
    const anna = plain(screen.getAllByText("Anna Andersson")[0].closest("tr"));
    expect(anna).toContain("XXXXXXXX-1234");
    expect(anna).toContain("60,00 %");
    expect(anna).toContain("1-600");
    expect(plain(screen.getAllByText("Bo Berg")[0].closest("tr"))).toContain(
      t.identity_missing,
    );
    expect(plain(screen.getByText(t.total_row).closest("tr"))).toContain(
      "1 000100,00 %100,00 %",
    );
    const texts = screen.getAllByText(/^Post \d$/).map((e) => e.textContent);
    expect(texts).toEqual(["Post 2", "Post 1"]);
  });

  it("reads the register as of the chosen day, and drops the answer for a day it has left", async () => {
    await show();
    let late: (r: Response) => void = () => {};
    answer(
      "GET /bolaget/share-register?as_of=2026-01-01",
      () =>
        new Promise<Response>((resolve) => {
          late = resolve;
        }),
    );
    answer("GET /bolaget/share-register?as_of=2026-02-02", () =>
      json({ data: page({ total_shares: 222 }) }),
    );
    fireEvent.change(screen.getByLabelText("as of"), {
      target: { value: "2026-01-01" },
    });
    await act(async () => {
      fireEvent.change(screen.getByLabelText("as of"), {
        target: { value: "2026-02-02" },
      });
    });
    await act(async () => {
      late(json({ data: page({ total_shares: 111 }) }));
    });
    const total = plain(screen.getByText(t.total_row).closest("tr"));
    expect(total).toContain("222");
    expect(total).not.toContain("111");
  });

  it("says when it could not be read, and reads again on retry", async () => {
    answer("GET /bolaget/share-register", () => json({}, 500));
    render(
      <IntlProvider locale="sv" messages={sv} timeZone="Europe/Stockholm">
        <ShareRegister />
      </IntlProvider>,
    );
    expect(await screen.findByText(t.load_failed)).toBeTruthy();
    answer("GET /bolaget/share-register", () => json({ data: page() }));
    await act(async () => {
      fireEvent.click(
        within(screen.getByRole("alert")).getAllByRole("button")[0],
      );
    });
    expect(screen.getAllByText("Anna Andersson").length).toBeGreaterThan(0);
  });

  it("gives a member no way in, and says why", async () => {
    access.role = "member";
    await show();
    expect(screen.queryByRole("button", { name: t.new_event })).toBeNull();
    expect(screen.queryByRole("button", { name: t.correct })).toBeNull();
    expect(screen.queryByRole("button", { name: t.edit_details })).toBeNull();
    expect(screen.getByText(t.member_note)).toBeTruthy();
  });
});

describe("an entry", () => {
  async function previewTransfer() {
    await click(t.new_event);
    type(t.field_from, "p1");
    type(t.field_to, "p2");
    type(t.field_share_count, "100");
    fireEvent.change(document.getElementById("sr-share_class_code")!, {
      target: { value: "A" },
    });
    await click(t.preview);
  }

  it("says at the fields what is missing, and sends nothing", async () => {
    await show();
    await click(t.new_event);
    type(t.field_share_count, "25.000");
    await click(t.preview);
    expect(inDialog().getByText(t.err_whole_number)).toBeTruthy();
    expect(inDialog().getAllByText(t.err_choose)).toHaveLength(2);
    expect(requests("POST", "/bolaget/share-register/events")).toHaveLength(0);
  });

  it("is previewed, and written exactly as previewed with the last entry it saw", async () => {
    await show();
    answer("POST /bolaget/share-register/events", () =>
      json({ data: previewOf() }),
    );
    await previewTransfer();
    const dialog = plain(screen.getByRole("dialog"));
    expect(dialog).toContain("Anna Andersson: 600 aktier före, 500 efter.");
    expect(dialog).toContain("nummer 1-100");
    expect(dialog).toContain("Förs in som nr 3.");
    const body = {
      kind: "overlatelse",
      share_class_code: "A",
      from_party_id: "p1",
      to_party_id: "p2",
      share_count: 100,
      transfer_reason: "kop",
    };
    await click(t.confirm_event);
    expect(
      requests("POST", "/bolaget/share-register/events").map(([p]) => p),
    ).toEqual([
      "/bolaget/share-register/events?dry_run=true",
      "/bolaget/share-register/events",
    ]);
    expect(sent("POST", "/bolaget/share-register/events")).toEqual([
      body,
      { ...body, expected_last_event_number: 2 },
    ]);
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(requests("GET", "/bolaget/share-register")).toHaveLength(2);
  });

  it("goes back to the form over the register read again when another entry got in between", async () => {
    await show();
    answer("POST /bolaget/share-register/events", () =>
      refused("SHARE_REGISTER_STALE", "Aktieboken har ändrats."),
    );
    answer("POST /bolaget/share-register/events?dry_run=true", () =>
      json({ data: previewOf() }),
    );
    await previewTransfer();
    await click(t.confirm_event);
    expect(inDialog().getByLabelText(t.field_share_count)).toHaveProperty(
      "value",
      "100",
    );
    expect(inDialog().getByRole("alert").textContent).toBeTruthy();
    expect(requests("GET", "/bolaget/share-register")).toHaveLength(2);
  });

  it("keeps the preview when the write gets no answer", async () => {
    await show();
    answer("POST /bolaget/share-register/events", () => {
      throw new TypeError("offline");
    });
    answer("POST /bolaget/share-register/events?dry_run=true", () =>
      json({ data: previewOf() }),
    );
    await previewTransfer();
    await click(t.confirm_event);
    expect(inDialog().getByRole("alert").textContent).toBe(t.unreachable_write);
    expect(inDialog().getByText(t.preview_title)).toBeTruthy();
  });

  it("previews again for somebody else when a typed name matched a person on file", async () => {
    await show();
    answer("POST /bolaget/share-register/events", () =>
      json({
        data: previewOf({
          matched_parties: [{ field: "to", party_id: "p2", name: "Bo Berg" }],
          warnings: ["Bo Berg finns redan.", "Hembud gäller."],
          warning_codes: ["BOLAGET_PARTY_MATCHED_EXISTING", "OTHER"],
        }),
      }),
    );
    await click(t.new_event);
    type(t.field_from, "p1");
    type(t.field_to, "__new");
    type(t.field_name, "Bo Berg");
    type(t.field_share_count, "100");
    await click(t.preview);
    expect(screen.queryByText("Bo Berg finns redan.")).toBeNull();
    expect(screen.getByText("Hembud gäller.")).toBeTruthy();
    await click(t.matched_other);
    const bodies = sent("POST", "/bolaget/share-register/events");
    expect(bodies[0]).not.toHaveProperty("to_is_new");
    expect(bodies[1]).toMatchObject({ to_name: "Bo Berg", to_is_new: true });
    await click(t.new_despite_match_undo);
    expect(
      sent("POST", "/bolaget/share-register/events")[2],
    ).not.toHaveProperty("to_is_new");
  });

  it("voids an entry with a rättelse opened from it, which needs a reason", async () => {
    await show();
    answer("POST /bolaget/share-register/events", () =>
      json({
        data: previewOf({
          kind: "rattelse",
          corrects_event_number: 1,
          holders_changed: [],
        }),
      }),
    );
    await click(t.correct, row("Post 1"));
    expect(plain(screen.getByRole("dialog"))).toContain(
      "Rätta anteckning nr 1",
    );
    await click(t.preview);
    expect(inDialog().getByText(t.err_text_required)).toBeTruthy();
    type(t.field_correct_reason, "Fel antal");
    await click(t.preview);
    expect(sent("POST", "/bolaget/share-register/events")).toEqual([
      { kind: "rattelse", note: "Fel antal", corrects_event_id: "e1" },
    ]);
    expect(plain(screen.getByRole("dialog"))).toContain(
      'anteckning nr 1 stryks. Den lyder: "Post 1"',
    );
  });

  it("goes back to today before an entry is made", async () => {
    await show();
    await act(async () => {
      fireEvent.change(screen.getByLabelText("as of"), {
        target: { value: "2026-01-01" },
      });
    });
    await click(t.new_event);
    expect(screen.getByLabelText("as of")).toHaveProperty("value", "");
    expect(requests("GET", "/bolaget/share-register").at(-1)?.[0]).toBe(
      "/bolaget/share-register",
    );
  });
});

describe("the setup", () => {
  it("starts an empty register with one owner of every share, dated when they were issued", async () => {
    await show(emptyPage());
    expect(screen.queryByRole("button", { name: t.new_event })).toBeNull();
    answer("POST /bolaget/share-register/events", () =>
      json({
        data: previewOf({
          kind: "bildande",
          register_in_use: false,
          event_date: "2026-01-10",
          to: { name: "Anna" },
          holders_changed: [
            {
              party_id: null,
              new_party: true,
              shares_before: 0,
              shares_after: 25000,
            },
          ],
          last_event_number: 0,
        }),
      }),
    );
    await click(t.quick_action);
    expect(inDialog().getByLabelText(t.field_share_count)).toHaveProperty(
      "value",
      "25000",
    );
    type(t.quick_owner, "Anna");
    await click(t.preview);
    expect(inDialog().getByText(t.err_date_required)).toBeTruthy();
    type(t.quick_date, "2026-01-10");
    fireEvent.click(inDialog().getByRole("checkbox"));
    await click(t.preview);
    expect(sent("POST", "/bolaget/share-register/events")).toEqual([
      {
        kind: "bildande",
        event_date: "2026-01-10",
        completes_setup: true,
        to_name: "Anna",
        to_kind: "person",
        share_count: 25000,
      },
    ]);
    const dialog = plain(screen.getByRole("dialog"));
    expect(dialog).toContain("Anna: 0 aktier före, 25 000 efter.");
    expect(dialog).toContain("Daterad 2026-01-10, införd idag 2026-11-18.");
  });

  it("takes the register into use after a dry run, against the entry it showed", async () => {
    await show(page({ setup_completed_at: null }));
    answer("POST /bolaget/share-register/setup", () => json({ data: {} }));
    answer("POST /bolaget/share-register/setup?dry_run=true", () =>
      json({
        data: {
          total_shares: 1000,
          holders: 2,
          last_event_number: 2,
          warnings: ["Kontrollera."],
        },
      }),
    );
    await act(async () => {
      fireEvent.click(
        screen.getAllByRole("button", { name: t.setup_action })[0],
      );
    });
    expect(plain(screen.getByRole("dialog"))).toContain("1 000 aktier");
    expect(inDialog().getByText("Kontrollera.")).toBeTruthy();
    await click(t.setup_confirm);
    expect(sent("POST", "/bolaget/share-register/setup")).toEqual([
      {},
      { expected_last_event_number: 2 },
    ]);
    expect(screen.queryByRole("dialog")).toBeNull();
  });
});

describe("people, classes and settings", () => {
  it("sends a person's name only when it changed, and the typed identity", async () => {
    await show();
    answer("PATCH /bolaget/people/p1", () => json({ data: {} }));
    await click(t.edit_details, row("Anna Andersson"));
    await click(t.save);
    const unchanged = {
      address_line1: "Storgatan 1",
      address_line2: "",
      postal_code: "111 22",
      city: "Stockholm",
      country: "SE",
      email: "",
    };
    expect(sent("PATCH", "/bolaget/people/p1")).toEqual([unchanged]);
    expect(toast).toHaveBeenCalledWith({ title: t.person_saved });

    await click(t.edit_details, row("Anna Andersson"));
    type(t.field_name, " ");
    expect(inDialog().getByText(t.person_name_consequence)).toBeTruthy();
    await click(t.save);
    expect(inDialog().getByRole("alert").textContent).toBe(
      t.person_name_required,
    );
    type(t.field_name, "Anna Ek");
    type(t.field_personnummer, "19800101-1234");
    await click(t.save);
    expect(sent("PATCH", "/bolaget/people/p1")[1]).toEqual({
      ...unchanged,
      name: "Anna Ek",
      personnummer: "19800101-1234",
    });
  });

  it("confirms a change of votes per share with each holder's share before and after", async () => {
    await show();
    answer("PATCH /bolaget/share-classes/class-A", () => json({ data: {} }));
    await click(t.edit, row(t.forbehall_hembud));
    type(t.col_votes_per_share, "0");
    await click(t.save);
    expect(inDialog().getByText(t.class_invalid)).toBeTruthy();
    type(t.col_votes_per_share, "10");
    expect(inDialog().getByText(t.class_note_consequence)).toBeTruthy();
    await click(t.save);
    expect(requests("PATCH", "/bolaget/share-classes")).toHaveLength(0);
    const dialogs = screen.getAllByRole("dialog", { hidden: true });
    const confirm =
      screen.queryByRole("alertdialog") ?? dialogs[dialogs.length - 1];
    expect(plain(confirm)).toContain(
      "Anna Andersson: 60,00 % av rösterna före, 93,75 % efter.",
    );
    await click(t.save, within(confirm));
    expect(sent("PATCH", "/bolaget/share-classes")).toEqual([
      {
        name: null,
        votes_per_share: 10,
        forbehall_samtycke: false,
        forbehall_forkop: false,
        forbehall_hembud: true,
        forbehall_omvandling: false,
        forbehall_inlosen: false,
        forbehall_text: null,
        bolagsordning_reference: null,
      },
    ]);
  });

  it("adds a class with its code, and shows the answer's warnings", async () => {
    await show();
    answer("POST /bolaget/share-classes", () =>
      json({ data: {}, warnings: [{ message_sv: "Se 4 kap. 5 §." }] }, 201),
    );
    await click(t.class_add);
    type(t.field_class_code, " C ");
    await click(t.class_create);
    expect(sent("POST", "/bolaget/share-classes")[0]).toMatchObject({
      code: "C",
      votes_per_share: 1,
    });
    expect(toast).toHaveBeenCalledWith({
      title: t.class_saved,
      description: "Se 4 kap. 5 §.",
    });
  });

  it("fills in the settings with today's share total and a whole aktiekapital", async () => {
    await show(
      page({
        reconciliation: {
          status: "settings_empty",
          register_shares: 1000,
          settings_shares: null,
          aktiekapital: null,
          kvotvarde: null,
        },
      }),
    );
    await click(t.attn_settings_empty_action);
    type(t.field_aktiekapital, "25 000,50");
    await click(t.save);
    expect(inDialog().getByText(t.capital_invalid)).toBeTruthy();
    expect(saveSettingsInDialog).not.toHaveBeenCalled();
    type(t.field_aktiekapital, "25 000");
    saveSettingsInDialog.mockResolvedValueOnce("Nej.");
    await click(t.save);
    expect(saveSettingsInDialog).toHaveBeenCalledWith(
      { aktiekapital: 25000, antal_aktier: 1000 },
      "sv",
    );
    expect(inDialog().getByRole("alert").textContent).toBe("Nej.");
  });

  it("marks the company as an avstämningsbolag, whose register takes no entries", async () => {
    await show();
    answer("PATCH /bolaget/settings", () => json({ data: {} }));
    await click(
      t.avstamning_change,
      within(screen.getByText(t.avstamning_no, { exact: false })),
    );
    answer("GET /bolaget/share-register", () =>
      json({ data: page({ is_avstamningsbolag: true }) }),
    );
    await click(t.avstamning_confirm);
    expect(sent("PATCH", "/bolaget/settings")).toEqual([
      { is_avstamningsbolag: true },
    ]);
    expect(screen.queryByRole("button", { name: t.new_event })).toBeNull();
    expect(screen.getAllByText(t.attn_avstamning)).toHaveLength(2);
  });
});

describe("the files", () => {
  const urls = () =>
    downloadFile.mock.calls.map(([o]) =>
      String(o.url).replace(/^https?:\/\/[^/]+/, ""),
    );

  it("downloads the aktiebok, an extract and an aktiebrev as of the chosen day", async () => {
    await show();
    await act(async () => {
      fireEvent.change(screen.getByLabelText("as of"), {
        target: { value: "2026-03-31" },
      });
    });
    await click(t.export_pdf);
    await click(t.export_csv_history);
    await act(async () => {
      fireEvent.click(
        row("Anna Andersson").getByRole("link", { name: t.extract }),
      );
      fireEvent.click(
        row("Post 2").getByRole("link", { name: t.print_aktiebrev }),
      );
    });
    expect(urls()).toEqual([
      "/bolaget/aktiebok/export?format=pdf&as_of=2026-03-31",
      "/bolaget/aktiebok/export?format=csv&as_of=2026-03-31&view=history",
      "/bolaget/holders/p1/extract?as_of=2026-03-31",
      "/bolaget/aktiebrev/e2",
    ]);
  });

  it("says why a file was refused", async () => {
    await show();
    downloadFile.mockResolvedValueOnce({
      ok: false,
      reason: "server",
      message: "Stängt.",
    });
    await click(t.export_pdf);
    expect(toast).toHaveBeenCalledWith({
      title: "Stängt.",
      variant: "destructive",
    });
  });
});
