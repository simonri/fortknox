// @vitest-environment jsdom
// Fortknox: Accounted has no test of the studio. These cover the wiring the port changed: the API paths, the saved
// profile, the refused lock, the failed reload and the version PDF.
import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import type { ComponentProps } from "react";
import { IntlProvider } from "use-intl";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { AnnualReportComplianceIssue } from "@/lib/bokslut/arsredovisning/compliance-types";
import sv from "@/messages/sv.json";
import { AnnualReportStudio } from "./AnnualReportStudio";

const apiFetch = vi.hoisted(() => vi.fn());
vi.mock("@/lib/extensions/api-fetch", () => ({ apiFetch }));
const openApiFile = vi.hoisted(() => vi.fn());
vi.mock("@/lib/bookkeeping/api-file", () => ({ openApiFile }));
const toast = vi.hoisted(() => vi.fn());
vi.mock("@fortknox/ui/hooks/use-toast", () => ({
  useToast: () => ({ toast }),
}));
const lock = vi.hoisted(() => ({ canWrite: true, lockedTitle: undefined }));
vi.mock("@/components/ui/viewer-lock", () => ({ useViewerLock: () => lock }));

const BASE = "/bookkeeping/fiscal-periods/p1/arsredovisning";
const strings = sv.annualReportStudio;

const PROFILE = {
  id: "prof",
  company_id: "c1",
  fiscal_period_id: "p1",
  is_public_limited_company: false,
  is_in_liquidation: false,
  securities_traded_on_regulated_market: false,
  is_parent_company: false,
  parent_group_size: "small",
  prepares_consolidated_accounts: true,
  has_foreign_branch: null,
  has_crypto_assets: null,
  has_share_based_payments: null,
  has_convertible_debt: null,
  building_revenue_share_pct: null,
  has_material_deferred_tax: null,
  previous_year_framework: "k3",
  has_other_temporary_differences: false,
  reporting_currency: "SEK",
  auditor_report_required: false,
  auditor_report_included: false,
  auditor_firm_name: null,
  auditor_opinion: null,
  dividend_prudence_confirmed: null,
  narrative_confirmed_at: null,
  k2_assessment_confirmed_at: null,
  signer_roster_confirmed_at: null,
  updated_at: null,
};

const VERSION = {
  id: "v1",
  version_number: 3,
  status: "draft",
  framework: "k2",
  content_hash: "abcdef0123456789",
  taxonomy_version: null,
  entry_point: null,
  finalized_at: null,
  created_at: "2026-03-01T10:00:00Z",
};

function issue(
  code: string,
  section: AnnualReportComplianceIssue["section"],
): AnnualReportComplianceIssue {
  return { code, section, severity: "error", message: `fel ${code}` };
}

function compliance({
  issues = [],
  profile = {},
}: {
  issues?: AnnualReportComplianceIssue[];
  profile?: Partial<Record<keyof typeof PROFILE, unknown>>;
} = {}) {
  return {
    profile: { ...PROFILE, ...profile },
    eligibility: {
      k2_eligible: true,
      digital_filing_eligible: true,
      size_classification: "smaller",
      issues: [],
      digital_issues: [],
    },
    validation: {
      stage: "signing",
      ok: issues.length === 0,
      error_count: issues.length,
      warning_count: 0,
      issues,
    },
    report_summary: { proposed_dividend: 0, distributable_equity: 0 },
  };
}

function json(body: unknown, status = 200) {
  return new Response(JSON.stringify(body), { status });
}

/** The routes by "METHOD path"; a write not listed fails the test. */
function serve(routes: Record<string, () => Response>) {
  apiFetch.mockImplementation(async (path: string, init?: RequestInit) => {
    const key = `${init?.method ?? "GET"} ${path}`;
    const route = routes[key];
    if (!route) throw new Error(`unexpected request ${key}`);
    return route();
  });
}

function loaded(
  data = compliance(),
  versions: unknown[] = [],
): Record<string, () => Response> {
  return {
    [`GET ${BASE}/compliance`]: () => json({ data }),
    [`GET ${BASE}/versions`]: () => json({ data: versions }),
  };
}

function sentBody(method: string) {
  const call = apiFetch.mock.calls.find(([, init]) => init?.method === method);
  return JSON.parse(call?.[1].body);
}

function studio(
  props: Partial<ComponentProps<typeof AnnualReportStudio>> = {},
) {
  return (
    <IntlProvider locale="sv" messages={sv} timeZone="Europe/Stockholm">
      <AnnualReportStudio
        periodId="p1"
        periodStart="2025-01-01"
        periodEnd="2025-12-31"
        framework="k2"
        hasUnsavedNarrative={false}
        narrativeRevision={null}
        contentSection={<p>texterna</p>}
        boardSection={<p>styrelsen</p>}
        primaryAction={null}
        {...props}
      />
    </IntlProvider>
  );
}

const button = (name: string) =>
  screen.getByRole<HTMLButtonElement>("button", { name });

beforeEach(() => {
  lock.canWrite = true;
});

afterEach(() => {
  cleanup();
  vi.unstubAllEnvs();
  vi.resetAllMocks();
});

describe("AnnualReportStudio", () => {
  it("loads the check and the versions and hands both to the page", async () => {
    const issues = [issue("AR-X", "notes")];
    serve(loaded(compliance({ issues }), [VERSION]));
    const onVersionsChanged = vi.fn();
    const onComplianceChanged = vi.fn();
    render(studio({ onVersionsChanged, onComplianceChanged }));

    expect(onComplianceChanged).toHaveBeenCalledWith(null);
    await screen.findByText("Version 3");
    expect(onVersionsChanged).toHaveBeenCalledWith([VERSION]);
    expect(onComplianceChanged).toHaveBeenLastCalledWith({
      issues,
      signerRosterConfirmed: false,
    });
  });

  it("shows each blocking issue in the step that fixes it and keeps the lock closed", async () => {
    serve(
      loaded(
        compliance({
          issues: [
            issue("S", "company"),
            issue("C", "management_report"),
            issue("B", "signatures"),
            issue("L", "filing"),
          ],
        }),
      ),
    );
    const { container } = render(studio());
    await screen.findByText("fel S");

    for (const [step, code] of [
      ["scope", "S"],
      ["content", "C"],
      ["board", "B"],
      ["lock", "L"],
    ]) {
      const section = container.querySelector<HTMLElement>(`#ar-step-${step}`);
      expect(section).not.toBeNull();
      const shown = within(section as HTMLElement).getAllByText(/^fel /);
      expect(shown.map((node) => node.textContent)).toEqual([`fel ${code}`]);
    }
    expect(button(strings.lock_version).disabled).toBe(true);
    expect(button(strings.create_snapshot).disabled).toBe(false);
  });

  it("saves the assessment without group answers for a company that is no parent", async () => {
    serve({
      ...loaded(),
      [`PATCH ${BASE}/compliance`]: () => json({ data: compliance() }),
    });
    render(studio());
    fireEvent.click(await screen.findByText(strings.save_scope));

    await waitFor(() =>
      expect(toast).toHaveBeenCalledWith({ title: strings.scope_saved }),
    );
    const body = sentBody("PATCH");
    expect(body).toMatchObject({
      is_parent_company: false,
      parent_group_size: null,
      prepares_consolidated_accounts: null,
      k2_assessment_confirmed: true,
    });
    expect(body).not.toHaveProperty("previous_year_framework");
  });

  it("sends the K3 scope answers with a K3 report", async () => {
    serve({
      ...loaded(),
      [`PATCH ${BASE}/compliance`]: () => json({ data: compliance() }),
    });
    render(studio({ framework: "k3" }));
    fireEvent.click(await screen.findByText(strings.save_scope));

    await waitFor(() => expect(toast).toHaveBeenCalled());
    expect(sentBody("PATCH")).toMatchObject({
      previous_year_framework: "k3",
      has_other_temporary_differences: false,
    });
  });

  it.each([
    [strings.confirm_content, { narrative_confirmed: true }],
    [strings.confirm_signer_roster, { signer_roster_confirmed: true }],
  ])("%s sends only its own confirmation", async (name, expected) => {
    serve({
      ...loaded(),
      [`PATCH ${BASE}/compliance`]: () => json({ data: compliance() }),
    });
    render(studio());
    fireEvent.click(await screen.findByRole("button", { name }));

    await waitFor(() => expect(toast).toHaveBeenCalled());
    expect(sentBody("PATCH")).toEqual(expected);
  });

  it("shows what is already confirmed as done", async () => {
    const at = "2026-03-01T10:00:00Z";
    serve(
      loaded(
        compliance({
          profile: {
            narrative_confirmed_at: at,
            signer_roster_confirmed_at: at,
          },
        }),
      ),
    );
    render(studio());
    await screen.findByText(strings.save_scope);
    expect(button(strings.content_confirmed).disabled).toBe(true);
    expect(button(strings.signer_roster_confirmed).disabled).toBe(true);
  });

  it("locks the version and reloads", async () => {
    serve({
      ...loaded(),
      [`POST ${BASE}/versions`]: () => json({ data: VERSION }),
    });
    render(studio());
    fireEvent.click(
      await screen.findByRole("button", { name: strings.lock_version }),
    );

    await waitFor(() =>
      expect(toast).toHaveBeenCalledWith({ title: strings.version_locked }),
    );
    expect(sentBody("POST")).toEqual({ action: "finalize" });
    await waitFor(() => expect(apiFetch).toHaveBeenCalledTimes(5));
  });

  it("shows the issues a refused lock answers with", async () => {
    const refused = compliance({ issues: [issue("NY", "signatures")] });
    serve({
      ...loaded(),
      [`POST ${BASE}/versions`]: () =>
        json(
          {
            error: {
              code: "X",
              message: "Nekad",
              details: refused.validation,
            },
          },
          422,
        ),
    });
    render(studio());
    fireEvent.click(
      await screen.findByRole("button", { name: strings.lock_version }),
    );

    await screen.findByText("fel NY");
    expect(toast).toHaveBeenCalledWith(
      expect.objectContaining({
        title: strings.lock_error,
        variant: "destructive",
      }),
    );
  });

  it("asks for the text to be saved before it is confirmed or locked", async () => {
    serve(loaded());
    render(studio({ hasUnsavedNarrative: true }));
    await screen.findByText(strings.lock_hint_unsaved);
    expect(button(strings.confirm_content).disabled).toBe(true);
    expect(button(strings.lock_version).disabled).toBe(true);
    screen.getByText(strings.save_content_first);
  });

  it("disables every write for a viewer", async () => {
    lock.canWrite = false;
    serve(loaded());
    render(studio());
    await screen.findByText(strings.save_scope);
    for (const name of [
      strings.save_scope,
      strings.confirm_content,
      strings.confirm_signer_roster,
      strings.create_snapshot,
      strings.lock_version,
    ]) {
      expect(button(name).disabled).toBe(true);
    }
  });

  it("says a failed first load in the first step, with a retry that loads", async () => {
    serve({
      ...loaded(),
      [`GET ${BASE}/compliance`]: () =>
        json({ error: { code: "X", message: "Trasigt" } }, 500),
    });
    render(studio());
    await screen.findByText(strings.load_error);
    // The page's own inputs stay on screen.
    screen.getByText("texterna");

    serve(loaded());
    fireEvent.click(screen.getByRole("button", { name: sv.common.retry }));
    await screen.findByText(strings.save_scope);
    await waitFor(() =>
      expect(screen.queryByText(sv.common.refresh_failed)).toBeNull(),
    );
  });

  it("keeps the sections when a reload fails", async () => {
    serve(loaded());
    const { rerender } = render(studio());
    await screen.findByText(strings.save_scope);

    apiFetch.mockRejectedValue(new TypeError("Failed to fetch"));
    rerender(studio({ refreshKey: 1 }));
    await screen.findByText(sv.common.refresh_failed);
    screen.getByText(strings.save_scope);
  });

  it("says a K3 report is a granskningsutkast until K3 is released", async () => {
    serve(loaded());
    const { unmount } = render(studio({ framework: "k3" }));
    await screen.findByText(strings.k3_draft_notice);
    unmount();

    vi.stubEnv("FORTKNOX_K3_ARSREDOVISNING_ENABLED", "true");
    render(studio({ framework: "k3" }));
    await screen.findByText(strings.save_scope);
    expect(screen.queryByText(strings.k3_draft_notice)).toBeNull();
  });

  it("opens a version's PDF through the API and says a failure", async () => {
    serve(loaded(compliance(), [VERSION]));
    openApiFile.mockResolvedValue({ ok: false, status: 404, body: null });
    render(studio());
    fireEvent.click(
      await screen.findByRole("button", { name: strings.open_pdf }),
    );

    await waitFor(() =>
      expect(toast).toHaveBeenCalledWith(
        expect.objectContaining({
          title: sv.reports.pdf_download_failed_title,
          variant: "destructive",
        }),
      ),
    );
    expect(openApiFile).toHaveBeenCalledWith(`${BASE}/pdf?version=v1`, {
      newTab: true,
    });
  });
});
