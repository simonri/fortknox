// @vitest-environment jsdom
// The cards Att göra embeds: what each answer sends to the API, and where the connection chips lead.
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
import { afterEach, describe, expect, it, vi } from "vitest";
import {
  type CompanyContextValue,
  CompanyProvider,
} from "@/contexts/CompanyContext";
import { CAPABILITY } from "@/lib/entitlements/keys";
import type { GrantPosting } from "@/lib/grants/types";
import { NO_AI_CONNECTION } from "@/lib/onboarding/ai-clients";
import type { OpenSuggestion } from "@/lib/suggestions/types";
import sv from "@/messages/sv.json";
import { GrantPostings } from "./GrantPostings";
import { KopplingarChips } from "./KopplingarChips";
import { SuggestionCards } from "./SuggestionCards";

const mocks = vi.hoisted(() => ({
  apiFetch: vi.fn(),
  refresh: vi.fn(),
  toast: vi.fn(),
}));
vi.mock("@/lib/extensions/api-fetch", () => ({ apiFetch: mocks.apiFetch }));
vi.mock("@/lib/navigation/app-router", () => ({
  useAppRouter: () => ({ refresh: mocks.refresh }),
}));
vi.mock("@fortknox/ui/hooks/use-toast", () => ({
  useToast: () => ({ toast: mocks.toast }),
}));
vi.mock("@/components/auth/HrefLink", () => ({
  Link: ({ href, children }: { href: string; children: ReactNode }) => (
    <a href={href}>{children}</a>
  ),
}));
vi.mock("@/lib/attribution/use-attribution", () => ({
  useAttribution: () => ({ format: () => "agent" }),
}));
vi.mock("@/components/skatteverket/ombud-appoint", () => ({
  useOmbudAppointWithToasts: () => ({
    appoint: vi.fn(),
    linking: false,
    checking: false,
  }),
}));

function show(node: ReactNode, role = "owner") {
  const company = { id: "c1", name: "Alfa AB" };
  const value: CompanyContextValue = {
    company,
    role,
    companies: [{ company, role }],
    isTeamMember: false,
    team: null,
    isSandbox: false,
    capabilities: [CAPABILITY.skatteverket],
    assistantAvailable: true,
    trialEndsAt: null,
    entitlementState: "paid",
    trialExpiredAt: null,
  };
  return render(
    <IntlProvider locale="sv" messages={sv} timeZone="Europe/Stockholm">
      <CompanyProvider value={value}>{node}</CompanyProvider>
    </IntlProvider>,
  );
}
const json = (body: unknown, status = 200) =>
  new Response(JSON.stringify(body), { status });
const calls = () =>
  mocks.apiFetch.mock.calls.map(([path, init]) => [
    path,
    init?.method,
    init?.body ? JSON.parse(init.body) : undefined,
  ]);
const press = (name: string) =>
  fireEvent.click(screen.getByRole("button", { name }));

afterEach(() => {
  cleanup();
  vi.resetAllMocks();
});

const suggestion: OpenSuggestion = {
  suggestion_id: "s1",
  pending_operation_id: "op1",
  detector: "d",
  suggestion_key: "enable_package:lager",
  operation_type: "enable_package",
  package_id: "lager",
  title: "Slå på Lager?",
  reason: null,
  created_at: "2026-05-01T00:00:00Z",
};

describe("SuggestionCards", () => {
  it("Ja approves the operation, drops the card and refreshes the menu", async () => {
    mocks.apiFetch.mockResolvedValue(json({ data: {} }));
    const onResolved = vi.fn();
    show(
      <SuggestionCards suggestions={[suggestion]} onResolved={onResolved} />,
    );
    press(sv.dashboard.suggestion_yes);
    await waitFor(() => expect(onResolved).toHaveBeenCalledWith(suggestion));
    expect(calls()).toEqual([
      ["/pending-operations/op1/commit", "POST", undefined],
    ]);
    expect(mocks.refresh).toHaveBeenCalled();
  });

  it.each([
    [sv.dashboard.suggestion_not_now, "Inte nu"],
    [sv.dashboard.suggestion_never, "Visa aldrig"],
  ])("%s rejects with the reason the database reads", async (label, reason) => {
    mocks.apiFetch.mockResolvedValue(json({ data: {} }));
    show(<SuggestionCards suggestions={[suggestion]} onResolved={vi.fn()} />);
    fireEvent.keyDown(
      screen.getByRole("button", { name: sv.common.more_options }),
      { key: "Enter" },
    );
    fireEvent.click(await screen.findByRole("menuitem", { name: label }));
    await waitFor(() =>
      expect(calls()).toEqual([
        [
          "/pending-operations/op1/reject",
          "POST",
          { rejection_category: "other", rejection_reason: reason },
        ],
      ]),
    );
    expect(mocks.refresh).not.toHaveBeenCalled();
  });

  it("a rule for automatic booking is confirmed before it is approved", async () => {
    mocks.apiFetch.mockResolvedValue(json({ data: {} }));
    show(
      <SuggestionCards
        suggestions={[{ ...suggestion, operation_type: "create_grant" }]}
        onResolved={vi.fn()}
      />,
    );
    press(sv.dashboard.suggestion_yes);
    const dialog = await screen.findByRole("dialog");
    expect(mocks.apiFetch).not.toHaveBeenCalled();
    fireEvent.click(
      within(dialog).getByRole("button", {
        name: sv.dashboard.suggestion_grant_confirm,
      }),
    );
    await waitFor(() => expect(mocks.apiFetch).toHaveBeenCalledTimes(1));
  });
});

const posting: GrantPosting = {
  use_id: "u1",
  grant_id: "g1",
  grant_version: 1,
  operation_type: "categorize_transaction",
  counterparty_label: "Telia",
  account_number: "6212",
  item_lines: [],
  amount_limit_sek: 500,
  grant_accepted_at: "2026-04-01",
  grant_revoked_at: null,
  pending_operation_id: null,
  transaction_id: "t1",
  supplier_invoice_id: null,
  inbox_item_id: null,
  journal_entry_id: "je1",
  voucher: "A12",
  entry_status: "posted",
  entry_date: "2026-05-02",
  amount_sek: 399,
  pattern_verified: true,
  committed_at: null,
  reviewed_at: null,
};
const review = { postings: [posting], paused: false, has_active_grants: true };

describe("GrantPostings", () => {
  it("Ångra undoes the bank line's booking after a confirmation", async () => {
    mocks.apiFetch.mockResolvedValue(json({ data: {} }));
    show(<GrantPostings review={review} />);
    press(sv.dashboard.grant_undo);
    fireEvent.click(
      within(await screen.findByRole("dialog")).getByRole("button", {
        name: sv.dashboard.grant_undo,
      }),
    );
    expect(
      await screen.findByText(sv.dashboard.grant_undone_chip),
    ).toBeTruthy();
    expect(calls()).toEqual([
      ["/transactions/t1/uncategorize", "POST", undefined],
    ]);
  });

  it("Återkalla stages the revocation and approves it", async () => {
    mocks.apiFetch.mockImplementation(async () =>
      json({ data: { operation_id: "op7" } }),
    );
    const onChanged = vi.fn();
    show(<GrantPostings review={review} onChanged={onChanged} />);
    press(sv.dashboard.grant_revoke);
    fireEvent.click(
      within(await screen.findByRole("dialog")).getByRole("button", {
        name: sv.dashboard.grant_revoke,
      }),
    );
    await waitFor(() => expect(onChanged).toHaveBeenCalled());
    expect(calls().map(([path]) => path)).toEqual([
      "/grants/g1/revoke",
      "/pending-operations/op7/commit",
    ]);
  });

  it("marks the listed postings reviewed, and pauses every rule", async () => {
    mocks.apiFetch.mockImplementation(async () => json({ data: {} }));
    show(<GrantPostings review={review} />);
    press(sv.dashboard.grant_pause_all);
    expect(
      await screen.findByText(sv.dashboard.grant_paused_note),
    ).toBeTruthy();
    press(sv.dashboard.grant_mark_reviewed);
    await waitFor(() => expect(screen.queryByText(/Telia/)).toBeNull());
    expect(calls()).toEqual([
      ["/grants/pause", "POST", { paused: true }],
      ["/grants/review", "POST", { use_ids: ["u1"] }],
    ]);
  });
});

describe("KopplingarChips", () => {
  const chips = (props = {}, role?: string) =>
    show(
      <KopplingarChips
        aiConnection={NO_AI_CONNECTION}
        hasBank={false}
        hasSkatteverket={false}
        {...props}
      />,
      role,
    );
  const hrefs = () =>
    screen.queryAllByRole("link").map((link) => link.getAttribute("href"));

  it("offers the bank and Skatteverket while they are off", () => {
    chips();
    expect(hrefs()).toEqual([
      expect.stringMatching(/^\/import\?mode=(psd2|bank)$/),
      "/extensions/ext/skatteverket/authorize?return_to=%2F",
    ]);
  });

  it("offers a read-only member neither, and nothing once all are on", () => {
    chips({}, "viewer");
    expect(hrefs()).toEqual([]);
    cleanup();
    const { container } = chips({
      hasBank: true,
      hasSkatteverket: true,
      aiConnection: { connected: true, clients: ["claude"] },
    });
    expect(container.innerHTML).toBe("");
  });
});
