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
import type { ReactNode, SelectHTMLAttributes } from "react";
import { IntlProvider } from "use-intl";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import sv from "@/messages/sv.json";
import { BoardAndSignatories } from "./BoardAndSignatories";
import { BolagetOverview } from "./BolagetOverview";

/** corporate.web.01 (no Accounted test renders these components): the overview's lines, and the board page's writes. */

const apiFetch = vi.hoisted(() => vi.fn());
vi.mock("@/lib/extensions/api-fetch", () => ({ apiFetch }));
const toast = vi.hoisted(() => vi.fn());
vi.mock("@fortknox/ui/hooks/use-toast", () => ({
  useToast: () => ({ toast }),
}));
const write = vi.hoisted(() => ({ canWrite: true }));
vi.mock("@/lib/hooks/use-can-write", () => ({ useCanWrite: () => write }));
// The kit's SettingsSelect is a Radix select, which jsdom cannot open; it is driven as the native select whose props it takes.
vi.mock("@/components/settings/SettingsRows", () => ({
  SettingsSelect: (props: SelectHTMLAttributes<HTMLSelectElement>) => (
    <select {...props} />
  ),
}));
vi.mock("@/lib/dates/iso", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/lib/dates/iso")>()),
  todayIsoStockholm: () => "2026-10-30",
}));
vi.mock("@tanstack/react-router", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@tanstack/react-router")>()),
  Link: ({ to, children }: { to: string; children: ReactNode }) => (
    <a href={to}>{children}</a>
  ),
}));

const json = (body: unknown, status = 200) =>
  new Response(JSON.stringify(body), { status });
const plain = (el: Element) => (el.textContent ?? "").replace(/\s/g, " ");

async function show(node: ReactNode) {
  await act(async () => {
    render(
      <IntlProvider locale="sv" messages={sv} timeZone="Europe/Stockholm">
        <TooltipProvider>{node}</TooltipProvider>
      </IntlProvider>,
    );
  });
}

let answers: Record<string, () => Response>;
beforeEach(() => {
  vi.clearAllMocks();
  write.canWrite = true;
  apiFetch.mockImplementation(async (url: string, init?: RequestInit) => {
    const answer = answers[`${init?.method ?? "GET"} ${url}`];
    if (!answer) throw new Error(`unexpected ${init?.method ?? "GET"} ${url}`);
    return answer();
  });
});
afterEach(cleanup);

describe("BolagetOverview", () => {
  const ALL = { registers: true, money: true, agreements: true };
  beforeEach(() => {
    answers = {
      "GET /bolaget/share-register": () =>
        json({
          data: {
            register: {
              total_shares: 500,
              holders: [{}, {}],
              reconciliation: {
                status: "mismatch",
                register_shares: 500,
                settings_shares: 1000,
              },
            },
            roles: {
              signatory_rule: "Styrelsen",
              roles: [
                { name: "Anna", role: "styrelseledamot", active: true },
                { name: "Bo", role: "styrelsesuppleant", active: true },
              ],
            },
          },
        }),
      "GET /bolaget/meetings": () =>
        json({
          data: {
            meetings: [
              {
                corporate_meeting_id: "m",
                title: "Årsstämma",
                meeting_date: "2026-11-20",
                status: "draft",
              },
            ],
          },
        }),
      "GET /commitments": () =>
        json({
          data: { agreements: [{ status: "active" }], upcoming_payments: [] },
        }),
    };
  });

  it("gives each register one line that leads to its page", async () => {
    await show(<BolagetOverview access={ALL} />);
    const links = await screen.findAllByRole("link");
    expect(links.map((a) => a.getAttribute("href"))).toEqual([
      "/bolaget/aktiebok",
      "/bolaget/styrelse",
      "/bolaget/moten",
      "/bolaget/avtal",
      "/bolaget/avtal",
    ]);
    const hub = sv.bolaget_hub;
    expect(plain(links[0])).toContain(hub.row.owners);
    expect(plain(links[0])).toMatch(/500.*1.000/);
    expect(plain(links[1])).toContain("Anna");
    expect(plain(links[1])).not.toContain("Bo");
    expect(plain(links[2])).toContain("Årsstämma");
    expect(plain(links[3])).toContain(hub.payments_none);
  });

  it("reads only the halves that are open", async () => {
    await show(
      <BolagetOverview
        access={{ registers: false, money: false, agreements: true }}
      />,
    );
    expect(await screen.findAllByRole("link")).toHaveLength(2);
    expect(apiFetch.mock.calls.map(([url]) => url)).toEqual(["/commitments"]);
  });

  it("says that a part could not be read, and reads again on retry", async () => {
    const good = answers["GET /bolaget/meetings"];
    answers["GET /bolaget/meetings"] = () => json({}, 500);
    await show(<BolagetOverview access={ALL} />);
    expect(await screen.findByText(sv.bolaget_hub.load_failed)).toBeTruthy();
    expect(screen.queryByText("Årsstämma")).toBeNull();
    answers["GET /bolaget/meetings"] = good;
    fireEvent.click(screen.getByRole("button", { name: sv.common.retry }));
    expect(await screen.findByText("Årsstämma")).toBeTruthy();
    expect(screen.queryByText(sv.bolaget_hub.load_failed)).toBeNull();
  });
});

describe("BoardAndSignatories", () => {
  const t = sv.bolaget_roles;
  const role = {
    company_role_id: "r1",
    party_id: "p1",
    name: "Anna Andersson",
    kind: "person",
    identity: null,
    role: "styrelseledamot",
    role_label: "Styrelseledamot",
    valid_from: "2025-01-01",
    valid_to: null,
    active: true,
    source: "person",
    registered_at: null,
  };
  const owner = {
    party_id: "p1",
    name: "Anna Andersson",
    kind: "person",
    votes_pct: 100,
    capital_pct: 100,
    extent: "mer än 75 %",
  };
  const body = (path: string) => {
    const [, init] = apiFetch.mock.calls.find(
      ([url, init]) => url === path && init?.method === "POST",
    ) as [string, RequestInit];
    return JSON.parse(init.body as string);
  };
  beforeEach(() => {
    answers = {
      "GET /bolaget/roles": () =>
        json({
          data: {
            as_of: "2026-10-30",
            signatory_rule: "Styrelsen",
            roles: [
              role,
              {
                ...role,
                company_role_id: "r2",
                name: "Bo Avgången",
                party_id: "p2",
                active: false,
                valid_to: "2025-12-31",
              },
              {
                ...role,
                company_role_id: "r3",
                role: "verklig_huvudman",
              },
            ],
            signatory_rules: [],
          },
        }),
      "GET /bolaget/beneficial-owners": () =>
        json({
          data: {
            proposal: {
              as_of: "2026-10-30",
              owners: [owner],
              indirect: [],
              conclusion: "owners_identified",
            },
            confirmed: [],
            assessments: [],
            differs: true,
            filing_url: "https://bolagsverket.se",
          },
        }),
      "POST /bolaget/roles": () => json({ data: {} }, 201),
      "POST /bolaget/roles/r1/end": () => json({ data: {} }),
      "POST /bolaget/signatory-rules": () => json({ data: {} }, 201),
      "POST /bolaget/beneficial-owners/assessments": () =>
        json({ data: {} }, 201),
    };
  });
  const button = (name: string) => screen.getByRole("button", { name });

  it("lists the sitting roles, the ended ones on request, and never the beneficial owners among them", async () => {
    await show(<BoardAndSignatories />);
    expect(await screen.findByText(t.attn_bo_first)).toBeTruthy();
    expect(screen.getAllByRole("row")).toHaveLength(2);
    expect(screen.queryByText("Bo Avgången")).toBeNull();
    fireEvent.click(button(t.show_ended));
    expect(screen.getAllByRole("row")).toHaveLength(3);
    expect(screen.getByText("Bo Avgången")).toBeTruthy();
  });

  it("adds a role for a person already in the registers", async () => {
    await show(<BoardAndSignatories />);
    await screen.findByText(t.attn_bo_first);
    fireEvent.click(button(t.add_role));
    fireEvent.change(screen.getByLabelText(t.col_role), {
      target: { value: "vd" },
    });
    await act(async () => {
      fireEvent.click(button(t.add_role_submit));
    });
    expect(body("/bolaget/roles")).toEqual({
      role: "vd",
      valid_from: "2026-10-30",
      party_id: "p1",
    });
    expect(toast).toHaveBeenCalledWith({ title: t.role_added });
  });

  it("adds a role for a new company with its organisation number", async () => {
    await show(<BoardAndSignatories />);
    await screen.findByText(t.attn_bo_first);
    fireEvent.click(button(t.add_role));
    const set = (label: string, value: string) =>
      fireEvent.change(screen.getAllByLabelText(label).at(-1) as HTMLElement, {
        target: { value },
      });
    set(t.col_name, "__new");
    set(t.field_kind, "company");
    set(t.field_name, " Revision AB ");
    set(t.field_org_number, "559538-6219");
    set(t.col_role, "revisor");
    await act(async () => {
      fireEvent.click(button(t.add_role_submit));
    });
    expect(body("/bolaget/roles")).toEqual({
      role: "revisor",
      valid_from: "2026-10-30",
      name: "Revision AB",
      kind: "company",
      org_number: "559538-6219",
    });
  });

  it("ends a role on its last day", async () => {
    await show(<BoardAndSignatories />);
    await screen.findByText(t.attn_bo_first);
    fireEvent.click(button(t.end_role));
    fireEvent.change(screen.getByLabelText(t.field_last_day), {
      target: { value: "2026-10-15" },
    });
    await act(async () => {
      fireEvent.click(button(t.end_role));
    });
    await waitFor(() =>
      expect(body("/bolaget/roles/r1/end")).toEqual({ valid_to: "2026-10-15" }),
    );
  });

  it("changes the firmateckning from a date, and says why a refused one failed", async () => {
    answers["POST /bolaget/signatory-rules"] = () =>
      json({ error: { code: "X", message: "Nekat", message_en: "No" } }, 400);
    await show(<BoardAndSignatories />);
    await screen.findByText(t.attn_bo_first);
    fireEvent.click(button(t.change_rule));
    fireEvent.change(screen.getByLabelText(t.field_rule_text), {
      target: { value: "Två i förening" },
    });
    await act(async () => {
      fireEvent.click(button(t.save));
    });
    expect(body("/bolaget/signatory-rules")).toEqual({
      rule_text: "Två i förening",
      valid_from: "2026-10-30",
    });
    expect(toast).toHaveBeenCalledWith(
      expect.objectContaining({ title: t.rule_failed, variant: "destructive" }),
    );
    expect(screen.getByLabelText(t.field_rule_text)).toBeTruthy();
  });

  it("records the proposed beneficial owners once confirmed", async () => {
    await show(<BoardAndSignatories />);
    await screen.findByText(t.attn_bo_first);
    fireEvent.click(button(t.bo_confirm));
    const confirm = (
      await screen.findAllByRole("button", { name: t.bo_confirm })
    ).at(-1) as HTMLElement;
    await act(async () => {
      fireEvent.click(confirm);
    });
    await waitFor(() =>
      expect(body("/bolaget/beneficial-owners/assessments")).toEqual({
        assessed_on: "2026-10-30",
        conclusion: "owners_identified",
        owners: [{ party_id: "p1" }],
        family_aggregation_checked: false,
        family_note: null,
        control_agreements: false,
        control_note: null,
      }),
    );
  });

  it("keeps the roles when the beneficial owners fail, and offers nothing to write to a reader", async () => {
    write.canWrite = false;
    answers["GET /bolaget/beneficial-owners"] = () => json({}, 500);
    await show(<BoardAndSignatories />);
    expect(await screen.findByText(t.bo_load_failed)).toBeTruthy();
    expect(screen.getByText("Anna Andersson")).toBeTruthy();
    for (const name of [t.add_role, t.end_role, t.change_rule, t.bo_confirm])
      expect(screen.queryByRole("button", { name })).toBeNull();
  });
});
