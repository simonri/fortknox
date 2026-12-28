// @vitest-environment jsdom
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
import type { SIEJob } from "@/lib/import/sie-job-contract";
import type { SIELegacyRecoveryAssessment } from "@/lib/import/sie-legacy-recovery";
import sv from "@/messages/sv.json";
import RegisterResultStep, { type RegisterResult } from "./RegisterResultStep";
import {
  RegisterColumnSummary,
  RegisterRowDetails,
  RowExpandButton,
  useExpandedRows,
} from "./RegisterReviewDetails";
import RegisterUploadStep from "./RegisterUploadStep";
import SIEImportHistory from "./SIEImportHistory";
import { SIEImportHoldBanner } from "./SIEImportHoldBanner";
import SIEJobProgress from "./SIEJobProgress";
import SIELegacyRecoveryPanel from "./SIELegacyRecoveryPanel";

// Accounted has no component tests for these; the cases pin what each decides itself.

const state = vi.hoisted(() => ({
  apiFetch: vi.fn(),
  toast: vi.fn(),
  announce: vi.fn(),
  selfHosted: false,
  canWrite: true,
}));

vi.mock("@/lib/extensions/api-fetch", () => ({ apiFetch: state.apiFetch }));
vi.mock("@/lib/analytics/enabled", async (original) => ({
  ...(await original<typeof import("@/lib/analytics/enabled")>()),
  isSelfHosted: () => state.selfHosted,
}));
vi.mock("@/lib/import/sie-holds-client", async (original) => ({
  ...(await original<typeof import("@/lib/import/sie-holds-client")>()),
  announceSIEHoldsChanged: state.announce,
}));
vi.mock("@fortknox/ui/hooks/use-toast", () => ({
  useToast: () => ({ toast: state.toast }),
}));
vi.mock("@/components/ui/viewer-lock", () => ({
  useViewerLock: () => ({ canWrite: state.canWrite, lockedTitle: undefined }),
}));
vi.mock("@/components/auth/HrefLink", () => ({
  Link: ({ href, children }: { href: string; children: ReactNode }) => (
    <a href={href}>{children}</a>
  ),
}));
vi.mock("@/lib/navigation/use-search-params", () => ({
  usePathname: () => "/",
}));

beforeEach(() => {
  state.selfHosted = false;
  state.canWrite = true;
});
afterEach(() => {
  cleanup();
  vi.useRealTimers();
  vi.resetAllMocks();
});

const answer = (body: unknown, status = 200) =>
  new Response(JSON.stringify(body), { status });
const show = (node: ReactNode) =>
  render(
    <IntlProvider locale="sv" messages={sv} timeZone="Europe/Stockholm">
      {node}
    </IntlProvider>,
  );
const page = () => (document.body.textContent ?? "").replace(/\s/g, " ");
const button = (name: string) =>
  screen.getByRole<HTMLButtonElement>("button", { name });
const href = (name: string | RegExp) =>
  screen.getByRole("link", { name }).getAttribute("href");

describe("RegisterResultStep", () => {
  const result = (over: Partial<RegisterResult>): RegisterResult => ({
    success: true,
    created: 3,
    updated: 1,
    skipped: 0,
    failed: 0,
    errors: [],
    ...over,
  });

  it.each([
    ["customers", "Kunder importerade", "Visa alla kunder", "/customers"],
    [
      "suppliers",
      "Leverantörer importerade",
      "Visa alla leverantörer",
      "/suppliers",
    ],
    ["articles", "Artiklar importerade", "Visa alla artiklar", "/articles"],
  ] as const)(
    "a finished %s import links to its register",
    (entity, title, link, to) => {
      const onNewImport = vi.fn();
      show(
        <RegisterResultStep
          entity={entity}
          result={result({})}
          onNewImport={onNewImport}
        />,
      );
      expect(page()).toContain(title);
      expect(href(link)).toBe(to);
      fireEvent.click(button("Ny import"));
      expect(onNewImport).toHaveBeenCalledOnce();
    },
  );

  it("says a partial import finished with errors and that the list is cut", () => {
    show(
      <RegisterResultStep
        entity="customers"
        result={result({
          success: false,
          failed: 7,
          errors: [{ row_index: 4, name: "Acme", reason: "Ogiltig e-post" }],
        })}
        onNewImport={() => {}}
      />,
    );
    expect(page()).toContain("Import slutförd med fel");
    expect(page()).toContain("Rad 4: Acme: Ogiltig e-post");
    expect(page()).toContain("Visar de första 1 av 7 rader som inte kom in.");
  });

  it("says the import failed when nothing came in", () => {
    show(
      <RegisterResultStep
        entity="articles"
        result={result({ success: false, created: 0, updated: 0 })}
        onNewImport={() => {}}
      />,
    );
    expect(page()).toContain("Importen misslyckades");
    expect(page()).toContain("Inga rader bearbetades.");
  });
});

describe("RegisterReviewDetails", () => {
  const FIELDS = {
    name_col: {
      label: "Namn",
      value: (r: { name: string; email: string | null }) => r.name,
    },
    email_col: {
      label: "E-post",
      value: (r: { name: string; email: string | null }) => r.email,
    },
  };

  it("names the columns the import leaves behind, and every use on request", () => {
    show(
      <RegisterColumnSummary
        headers={["Namn", "E-post", "Rabatt", "", "A", "B", "C", "D"]}
        previewRows={[["Acme", "a@b.se", "5", "x", "1", "2", "3", "4"]]}
        columns={{ name_col: 0, email_col: 1 }}
        fields={FIELDS}
      />,
    );
    expect(page()).toContain("2 av 8 kolumner i filen importeras.");
    expect(page()).toContain(
      "Importeras inte: Rabatt, Kolumn 4, A, B, C och 1 till.",
    );
    expect(screen.queryByRole("table")).toBeNull();
    fireEvent.click(button("Visa kolumner"));
    const rows = within(screen.getByRole("table")).getAllByRole("row");
    expect(rows[2].textContent).toBe("E-postE-post");
    expect(rows[3].textContent).toBe("RabattImporteras inte");
  });

  it("unfolds a row's fields and errors across the whole table", () => {
    function Table() {
      const [spans, toggle] = useExpandedRows();
      return (
        <table>
          <tbody>
            <tr>
              <td>
                <RowExpandButton
                  expanded={spans.has("r1")}
                  onToggle={(trigger) => toggle("r1", trigger)}
                />
              </td>
              <td>Acme</td>
              <td />
            </tr>
            <RegisterRowDetails
              row={{ name: "Acme", email: null }}
              fields={FIELDS}
              colSpan={spans.get("r1")}
              errors={["E-post: ogiltig"]}
            />
          </tbody>
        </table>
      );
    }
    show(<Table />);
    expect(page()).not.toContain("E-post: ogiltig");
    fireEvent.click(button("Visa alla fält"));
    const details = screen.getByText("E-post: ogiltig").closest("td");
    expect(details?.colSpan).toBe(3);
    expect(details?.querySelectorAll("dd")[1].textContent).toBe("-");
    fireEvent.click(button("Dölj fälten"));
    expect(page()).not.toContain("E-post: ogiltig");
  });
});

describe("RegisterUploadStep", () => {
  const step = (
    entity: "customers" | "articles",
    onFileSelect: (file: File) => void = () => {},
  ) => (
    <RegisterUploadStep
      entity={entity}
      onFileSelect={onFileSelect}
      isLoading={false}
      error={null}
    />
  );

  it("names the size each register's file may have", () => {
    show(step("customers"));
    expect(page()).toContain("max 4 MB");
    cleanup();
    state.selfHosted = true;
    show(step("customers"));
    expect(page()).toContain("max 10 MB");
    cleanup();
    show(step("articles"));
    expect(page()).toContain("max 50 MB");
  });

  it("takes a spreadsheet and ignores any other file", () => {
    const onFileSelect = vi.fn();
    const { container } = show(step("customers", onFileSelect));
    const input = container.querySelector("input") as HTMLInputElement;
    fireEvent.change(input, {
      target: { files: [new File(["x"], "kunder.pdf")] },
    });
    expect(onFileSelect).not.toHaveBeenCalled();
    const file = new File(["x"], "Kunder.XLSX");
    fireEvent.change(input, { target: { files: [file] } });
    expect(onFileSelect).toHaveBeenCalledWith(file);
  });
});

describe("SIEImportHistory", () => {
  const row = (over: object) => ({
    id: "imp-1",
    filename: "bok.se",
    fiscal_year_start: "2025-01-01",
    fiscal_year_end: "2025-12-31",
    transactions_count: 340,
    status: "completed",
    job_state: "completed",
    job_kind: "import",
    imported_at: "2026-09-24T08:00:00Z",
    created_at: "2026-09-24T08:00:00Z",
    ...over,
  });
  const list = (rows: object[], count = rows.length) =>
    state.apiFetch.mockImplementation(async () =>
      answer({ data: rows, count }),
    );

  it("undoes a completed import through the durable job and refetches", async () => {
    list([row({})]);
    show(<SIEImportHistory />);
    fireEvent.click(await screen.findByRole("button", { name: "Ångra" }));
    state.apiFetch.mockClear();
    fireEvent.click(
      await screen.findByRole("button", { name: "Ångra import" }),
    );
    await waitFor(() => expect(state.apiFetch).toHaveBeenCalledTimes(2));
    expect(state.apiFetch.mock.calls[0]).toEqual([
      "/import/sie/imp-1/undo",
      { method: "DELETE" },
    ]);
    expect(state.announce).toHaveBeenCalledOnce();
    expect(state.toast).toHaveBeenCalledWith(
      expect.objectContaining({ title: "Import ångrad" }),
    );
  });

  it("offers each row only what its state allows", async () => {
    list([
      row({ id: "moving", job_state: "running" }),
      row({ id: "repair", job_kind: "duplicate_repair" }),
      row({ id: "removed", job_state: "undone", removed_at: "2026-10-01" }),
      row({ id: "stopped", repair_outcome: "stopped", job_state: "undone" }),
      row({ id: "legacy", job_state: null, status: "replaced" }),
    ]);
    show(<SIEImportHistory />);
    const rows = (await screen.findAllByRole("row")).slice(1);
    expect(within(rows[0]).getByRole("link").getAttribute("href")).toBe(
      "/import?mode=sie&job=moving",
    );
    expect(within(rows[1]).queryByRole("button")).toBeNull();
    expect(rows[2].textContent).toContain("Ångrad och borttagen");
    expect(rows[3].textContent).toContain("Dubbletträttelsen är stoppad");
    expect(rows[4].textContent).toContain("Ersatt");
    expect(within(rows[4]).getByRole("button").textContent).toBe("Granska");
  });

  it("locks the undo for a viewer", async () => {
    state.canWrite = false;
    list([row({})]);
    show(<SIEImportHistory />);
    expect(
      (await screen.findByRole<HTMLButtonElement>("button", { name: "Ångra" }))
        .disabled,
    ).toBe(true);
  });

  it("pages through a long history", async () => {
    list([row({})], 21);
    show(<SIEImportHistory />);
    fireEvent.click(await screen.findByRole("button", { name: "Nästa" }));
    await waitFor(() =>
      expect(state.apiFetch.mock.lastCall?.[0]).toBe(
        "/import/sie?limit=20&offset=20",
      ),
    );
    await screen.findByText("Sida 2");
    expect(button("Nästa").disabled).toBe(true);
  });

  it("says when the history could not be read, and when it is empty", async () => {
    state.apiFetch.mockImplementation(async () => answer({}, 500));
    show(<SIEImportHistory />);
    await screen.findByText("Kunde inte hämta importhistoriken.");
    cleanup();
    list([]);
    show(<SIEImportHistory />);
    await screen.findByText("Inga tidigare SIE-importer.");
  });
});

describe("SIELegacyRecoveryPanel", () => {
  const assessment = (
    over: Partial<SIELegacyRecoveryAssessment>,
  ): SIELegacyRecoveryAssessment => ({
    importId: "imp-1",
    status: "completed",
    hasArchiveReference: true,
    periodResolution: "linked",
    period: {
      id: "p1",
      period_start: "2025-01-01",
      period_end: "2025-12-31",
      is_closed: false,
      locked_at: null,
      import_hold: null,
    },
    companyLock: { known: true, through: null },
    entries: { all: 12, posted: 11, importOrOpening: 10 },
    assessedAt: "2026-10-01T00:00:00Z",
    ...over,
  });
  const panel = (
    <SIELegacyRecoveryPanel
      importId="imp-1"
      filename="gammal.se"
      onClose={() => {}}
      onCloseAutoFocus={() => {}}
    />
  );

  it("points an open year at the year reset", async () => {
    state.apiFetch.mockResolvedValue(answer({ data: assessment({}) }));
    show(panel);
    await screen.findByText(
      "Översikten gäller räkenskapsåret som är kopplat till importen.",
    );
    expect(state.apiFetch.mock.calls[0][0]).toBe("/import/sie/imp-1/recovery");
    expect(page()).toContain("Alla verifikat, inklusive utkast12");
    expect(page()).toContain("Inget låsdatum registrerat");
    expect(href("Öppna Räkenskapsår")).toBe("/settings/fiscal-years");
  });

  it("sends a locked year to support", async () => {
    const open = assessment({});
    state.apiFetch.mockResolvedValue(
      answer({
        data: assessment({
          period: { ...open.period!, locked_at: "2026-02-01T00:00:00Z" },
          companyLock: { known: false, through: null },
        }),
      }),
    );
    show(panel);
    await screen.findByText("Låst");
    expect(page()).toContain("Uppgift saknas");
    expect(page()).toContain("Kontakta supporten om du behöver ångra");
    expect(screen.queryByRole("link")).toBeNull();
  });

  it("offers a retry when the overview could not be read", async () => {
    state.apiFetch.mockResolvedValueOnce(answer({}, 500));
    show(panel);
    await screen.findByText("Kunde inte hämta importöversikten.");
    state.apiFetch.mockResolvedValue(answer({ data: assessment({}) }));
    fireEvent.click(button("Försök igen"));
    await screen.findByText("Öppet");
  });
});

describe("SIEImportHoldBanner", () => {
  const period = (over: object) => ({
    id: "p1",
    name: "2025",
    import_hold: null,
    opening_balance_review_token: null,
    opening_balance_entry_id: null,
    ...over,
  });
  const holds = (...periods: object[]) =>
    state.apiFetch.mockImplementation(async () => answer({ data: periods }));

  it("links each held year to its import", async () => {
    holds(period({ import_hold: "job-1" }));
    show(<SIEImportHoldBanner companyId="c1" />);
    await waitFor(() =>
      expect(href("2025: Visa import")).toBe("/import?mode=sie&job=job-1"),
    );
  });

  it("asks for a review of a changed next year, and says when its IB was derived", async () => {
    holds(
      period({
        opening_balance_review_token: "t",
        opening_balance_entry_id: "e1",
      }),
    );
    show(<SIEImportHoldBanner companyId="c1" />);
    await waitFor(() =>
      expect(page()).toContain("Balanserna har inte ändrats automatiskt."),
    );
    expect(href("Granska räkenskapsåret")).toBe("/settings/fiscal-years");
    cleanup();
    holds(period({ opening_balance_review_token: "t" }));
    show(<SIEImportHoldBanner companyId="c1" />);
    await waitFor(() => expect(page()).toContain("saknar underlag"));
  });

  it("renders nothing without a hold, and asks nothing without a company", async () => {
    holds(period({}));
    const { container } = show(<SIEImportHoldBanner companyId="c1" />);
    await waitFor(() => expect(state.apiFetch).toHaveBeenCalledOnce());
    await act(async () => {});
    expect(container.innerHTML).toBe("");
    cleanup();
    state.apiFetch.mockClear();
    show(<SIEImportHoldBanner companyId={null} />);
    expect(state.apiFetch).not.toHaveBeenCalled();
  });
});

describe("SIEJobProgress", () => {
  const job = (over: Partial<SIEJob>) =>
    ({
      id: "job-1",
      job_state: "running",
      job_kind: "import",
      chunks_total: 4,
      chunks_done: 1,
      prepared_through: 0,
      transactions_count: 250,
      error_message: null,
      job_result: null,
      ...over,
    }) as SIEJob;
  const poll = (...jobs: SIEJob[]) => {
    for (const next of jobs.slice(0, -1))
      state.apiFetch.mockImplementationOnce(async () => answer({ data: next }));
    state.apiFetch.mockImplementation(async () =>
      answer({ data: jobs[jobs.length - 1] }),
    );
  };

  it("follows the job every two seconds and hands over its result", async () => {
    vi.useFakeTimers();
    const result = { success: true };
    poll(job({}), job({ job_state: "completed", job_result: result }));
    const onCompleted = vi.fn();
    show(<SIEJobProgress importId="job-1" onCompleted={onCompleted} />);
    await act(async () => vi.advanceTimersByTimeAsync(0));
    expect(page()).toContain("Importerar verifikationer");
    expect(page()).toContain("1 av 4 delar klara. 250 verifikationer sparade.");
    expect(state.announce).toHaveBeenCalled();
    expect(onCompleted).not.toHaveBeenCalled();
    await act(async () => vi.advanceTimersByTimeAsync(2000));
    expect(onCompleted).toHaveBeenCalledWith(result);
    await act(async () => vi.advanceTimersByTimeAsync(10_000));
    expect(state.apiFetch).toHaveBeenCalledTimes(2);
  });

  it("keeps polling through a lost connection", async () => {
    vi.useFakeTimers();
    state.apiFetch.mockRejectedValueOnce(new TypeError("Failed to fetch"));
    show(<SIEJobProgress importId="job-1" />);
    await act(async () => vi.advanceTimersByTimeAsync(0));
    expect(page()).toContain("Kontakten med servern är bruten.");
    poll(job({}));
    await act(async () => vi.advanceTimersByTimeAsync(2000));
    expect(page()).not.toContain("Kontakten med servern är bruten.");
  });

  it("resumes a paused job, showing why it stopped", async () => {
    poll(job({ job_state: "paused", error_message: "Perioden är låst." }));
    show(<SIEJobProgress importId="job-1" />);
    await screen.findByText(/Perioden är låst\./);
    fireEvent.click(button("Fortsätt"));
    await waitFor(() =>
      expect(state.apiFetch).toHaveBeenCalledWith("/import/sie/job-1/action", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: '{"action":"resume"}',
      }),
    );
  });

  it("sends a failed import to a new one and offers no undo", async () => {
    poll(job({ job_state: "failed" }));
    show(<SIEJobProgress importId="job-1" />);
    await screen.findByText("Importen misslyckades");
    expect(href("Ny import")).toBe("/import?mode=sie");
    expect(screen.queryByRole("button", { name: "Ångra import" })).toBeNull();
  });

  it("reports a stopped duplicate repair without completing an import", async () => {
    poll(
      job({
        job_state: "completed",
        job_kind: "duplicate_repair",
        job_result: { repairOutcome: "stopped", reversed: 2, cancelled: 1 },
      }),
    );
    const onCompleted = vi.fn();
    show(<SIEJobProgress importId="job-1" onCompleted={onCompleted} />);
    await screen.findByText("Dubbletträttelsen är stoppad");
    expect(page()).toContain(
      "2 dubbletter rättades. 1 återstår för en ny granskning.",
    );
    expect(onCompleted).not.toHaveBeenCalled();
  });

  it("tells the page when the undo is done", async () => {
    poll(job({ job_state: "undone" }));
    const onUndone = vi.fn();
    show(<SIEJobProgress importId="job-1" onUndone={onUndone} />);
    await waitFor(() => expect(onUndone).toHaveBeenCalledOnce());
  });
});
