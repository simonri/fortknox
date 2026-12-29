// @vitest-environment jsdom
import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { IntlProvider } from "use-intl";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { RegisterImportRunListRow } from "@/lib/import/register-runs";
import sv from "@/messages/sv.json";
import RegisterImportHistory from "./RegisterImportHistory";

// Accounted has no component test for the register import history.

const state = vi.hoisted(() => ({
  apiFetch: vi.fn(),
  toast: vi.fn(),
  canWrite: true,
}));

vi.mock("@/lib/extensions/api-fetch", () => ({ apiFetch: state.apiFetch }));
vi.mock("@fortknox/ui/hooks/use-toast", () => ({
  useToast: () => ({ toast: state.toast }),
}));
vi.mock("@/components/ui/viewer-lock", () => ({
  useViewerLock: () => ({ canWrite: state.canWrite, lockedTitle: undefined }),
}));

beforeEach(() => {
  state.canWrite = true;
});
afterEach(() => {
  cleanup();
  vi.resetAllMocks();
});

const answer = (body: unknown, status = 200) =>
  new Response(JSON.stringify(body), { status });

function run(over: Partial<RegisterImportRunListRow>) {
  return {
    id: "run-1",
    kind: "customers",
    created_count: 2,
    updated_count: 1,
    created_at: "2026-09-24T08:00:00Z",
    undone_at: null,
    undo_result: null,
    ...over,
  };
}

function show(...runs: object[]) {
  state.apiFetch.mockImplementation(async () => answer({ data: runs }));
  render(
    <IntlProvider locale="sv" messages={sv} timeZone="Europe/Stockholm">
      <RegisterImportHistory />
    </IntlProvider>,
  );
}

const KEPT = [
  {
    id: "c-1",
    name: "Acme AB",
    reason: "referenced",
    referenced_by: ["invoices", "sales_orders", "okand_tabell"],
  },
  { id: "c-2", name: "Beta AB", reason: "changed_since_import" },
];

describe("RegisterImportHistory", () => {
  it("undoes a run and opens what it kept, with the reasons", async () => {
    show(run({}));
    fireEvent.click(await screen.findByRole("button", { name: "Ångra" }));
    const confirm = await screen.findByRole("dialog");
    expect(confirm.textContent).toContain(
      "De 2 kunder som importen skapade tas bort.",
    );
    expect(confirm.textContent).toContain(
      "Den befintliga kund som importen ändrade",
    );
    state.apiFetch.mockImplementation(async (url: string) =>
      url.endsWith("/undo")
        ? answer({ data: { deleted: 1, restored: 0, kept: KEPT } })
        : answer({ data: [run({ undone_at: "2026-09-25T08:00:00Z" })] }),
    );
    fireEvent.click(
      within(confirm).getByRole("button", { name: "Ångra import" }),
    );
    await waitFor(() => expect(state.toast).toHaveBeenCalled());
    expect(state.apiFetch).toHaveBeenCalledWith(
      "/import/registers/run-1/undo",
      { method: "DELETE" },
    );
    expect(state.toast).toHaveBeenCalledWith({
      title: "Import ångrad",
      description: "1 borttagen. 2 fick vara kvar.",
    });
    expect(
      await screen.findByText("Används i fakturor, kundorder och annan data"),
    ).toBeTruthy();
    expect(screen.getByText("Ändrad igen efter importen")).toBeTruthy();
    await waitFor(() =>
      expect(state.apiFetch).toHaveBeenLastCalledWith("/import/registers"),
    );
  });

  it("says why an undo was refused and keeps the run", async () => {
    show(run({ kind: "articles", updated_count: 0 }));
    fireEvent.click(await screen.findByRole("button", { name: "Ångra" }));
    const confirm = await screen.findByRole("dialog");
    expect(confirm.textContent).toContain("De 2 artiklar");
    expect(confirm.textContent).not.toContain("tidigare uppgifter");
    state.apiFetch.mockImplementation(async () =>
      answer({ error: "Importen är redan ångrad" }, 409),
    );
    fireEvent.click(
      within(confirm).getByRole("button", { name: "Ångra import" }),
    );
    await waitFor(() =>
      expect(state.toast).toHaveBeenCalledWith(
        expect.objectContaining({
          title: "Kunde inte ångra importen",
          variant: "destructive",
        }),
      ),
    );
    expect(state.apiFetch).toHaveBeenCalledTimes(2);
  });

  it("keeps an undone run's leftovers one click away, without another undo", async () => {
    show(
      run({
        kind: "suppliers",
        undone_at: "2026-09-25T08:00:00Z",
        undo_result: { deleted: 1, restored: 0, kept: [KEPT[1]] } as never,
      }),
    );
    expect(await screen.findByText("Ångrad")).toBeTruthy();
    expect(screen.getByText("Leverantörer")).toBeTruthy();
    expect(screen.queryByRole("button", { name: "Ångra" })).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "1 behölls" }));
    expect(await screen.findByText("Beta AB")).toBeTruthy();
  });

  it("locks the undo for a viewer", async () => {
    state.canWrite = false;
    show(run({}));
    expect(
      (await screen.findByRole<HTMLButtonElement>("button", { name: "Ångra" }))
        .disabled,
    ).toBe(true);
  });

  it("reads the list again when the first read failed", async () => {
    show();
    cleanup();
    state.apiFetch.mockImplementationOnce(async () => answer({}, 500));
    render(
      <IntlProvider locale="sv" messages={sv} timeZone="Europe/Stockholm">
        <RegisterImportHistory />
      </IntlProvider>,
    );
    expect(
      await screen.findByText("Kunde inte hämta importhistoriken."),
    ).toBeTruthy();
    fireEvent.click(screen.getByRole("button"));
    expect(
      await screen.findByText(/Inga tidigare importer av kunder/),
    ).toBeTruthy();
  });
});
