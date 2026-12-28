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
import type {
  UnderlagPlan,
  UnderlagPlanCandidate,
  UnderlagPlanRow,
  UnderlagPlanStatus,
} from "@/lib/documents/underlag-import";
import sv from "@/messages/sv.json";
import UnderlagImportWizard from "./UnderlagImportWizard";

// Accounted tests only the header box (underlag-include-all.test.ts); these pin what the wizard sends and offers.

const state = vi.hoisted(() => ({
  apiFetch: vi.fn(),
  toast: vi.fn(),
  picker: {} as Record<string, unknown>,
}));

vi.mock("@/lib/extensions/api-fetch", () => ({ apiFetch: state.apiFetch }));
vi.mock("@fortknox/ui/hooks/use-toast", () => ({
  useToast: () => ({ toast: state.toast }),
}));
vi.mock("@/components/common/FyPicker", () => ({
  FyPicker: ({
    onChange,
    ...props
  }: {
    onChange: (id: string, period: { id: string; name: string }) => void;
  }) => {
    state.picker = props;
    return (
      <>
        {["2023", "2024"].map((year) => (
          <button
            key={year}
            type="button"
            onClick={() =>
              onChange(`fy-${year}`, { id: `fy-${year}`, name: year })
            }
          >
            {year}
          </button>
        ))}
      </>
    );
  },
}));
vi.mock("./CloseImportedYearsOffer", () => ({
  CloseImportedYearsOffer: () => <p>close-years-offer</p>,
}));

const candidate = (
  id: string,
  over: Partial<UnderlagPlanCandidate> = {},
): UnderlagPlanCandidate => ({
  journal_entry_id: id,
  voucher_label: id.toUpperCase(),
  source_voucher_label: id.toUpperCase(),
  entry_date: "2023-03-02",
  description: null,
  period_locked: false,
  ...over,
});
const row = (
  file_name: string,
  status: UnderlagPlanStatus,
  candidates: UnderlagPlanCandidate[] = [],
): UnderlagPlanRow => ({
  file_name,
  status,
  parsed_ref: status === "unparsed" ? null : { series: "A", number: 1 },
  journal_entry_id:
    candidates.length === 1 ? candidates[0].journal_entry_id : null,
  candidates,
});
const plan = (
  rows: UnderlagPlanRow[],
  over: Partial<UnderlagPlan> = {},
): UnderlagPlan => {
  const count = (status: UnderlagPlanStatus) =>
    rows.filter((r) => r.status === status).length;
  return {
    rows,
    summary: {
      total: rows.length,
      matched: count("matched"),
      needs_confirmation: count("needs_confirmation"),
      ambiguous: count("ambiguous"),
      period_locked: count("period_locked"),
      no_match: count("no_match"),
      unparsed: count("unparsed"),
    },
    fiscal_period_id: "fy-2023",
    no_source_refs: false,
    ...over,
  };
};

const answer = (body: unknown, status = 200) =>
  new Response(JSON.stringify(body), { status });
const pdf = (name: string, type = "application/pdf") =>
  new File(["x"], name, { type });
const page = () => (document.body.textContent ?? "").replace(/\s/g, " ");
const button = (name: string | RegExp) =>
  screen.getByRole<HTMLButtonElement>("button", { name });
const inputs = () =>
  document.querySelectorAll<HTMLInputElement>('input[type="file"]');
const choose = (input: HTMLInputElement, files: File[]) =>
  fireEvent.change(input, { target: { files } });
const tableRow = (name: string) =>
  within(screen.getByTitle(name).closest("tr") as HTMLTableRowElement);
const box = (name: string) =>
  tableRow(name).getByRole<HTMLInputElement>("checkbox");
const attached = () =>
  state.apiFetch.mock.calls
    .filter(([url]) => url === "/import/documents/attach")
    .map(([, init]) => {
      const { file, ...fields } = Object.fromEntries(
        (init.body as FormData).entries(),
      );
      return { ...fields, file: (file as unknown as File).name };
    });

function show() {
  render(
    <IntlProvider locale="sv" messages={sv} timeZone="Europe/Stockholm">
      <UnderlagImportWizard />
    </IntlProvider>,
  );
}
async function review(p: UnderlagPlan) {
  state.apiFetch.mockResolvedValueOnce(answer({ data: p }));
  show();
  fireEvent.click(button("2023"));
  choose(
    inputs()[0],
    p.rows.map((r) => pdf(r.file_name)),
  );
  await screen.findByText(sv.import.underlag_col_target);
}

beforeEach(() => {
  state.apiFetch.mockReset();
  state.toast.mockReset();
});
afterEach(cleanup);

describe("choosing the files", () => {
  it("asks for the year first and never fills it in", () => {
    show();
    expect(button("Välj filer").disabled).toBe(true);
    expect(button("Välj mapp").disabled).toBe(true);
    expect(page()).toContain(sv.import.underlag_year_required);
    expect(state.picker).toMatchObject({
      value: null,
      requireExplicitChoice: true,
      includeAllOption: false,
    });
    choose(inputs()[0], [pdf("A1.pdf")]);
    expect(state.apiFetch).not.toHaveBeenCalled();
  });

  it("sends only the names of a folder's documents", async () => {
    state.apiFetch.mockResolvedValue(
      answer({ data: plan([row("A1.pdf", "matched", [candidate("a1")])]) }),
    );
    show();
    fireEvent.click(button("2023"));
    choose(inputs()[1], [
      pdf("Thumbs.db", ""),
      pdf("._A1.pdf"),
      pdf("A1.pdf"),
      pdf("export.csv", "text/csv"),
    ]);
    await screen.findByText(sv.import.underlag_col_target);
    const [url, init] = state.apiFetch.mock.calls[0];
    expect(url).toBe("/import/documents/preview");
    expect(JSON.parse(init.body)).toEqual({
      file_names: ["A1.pdf"],
      fiscal_period_id: "fy-2023",
    });
  });

  it("says so when a folder holds no documents", () => {
    show();
    fireEvent.click(button("2023"));
    choose(inputs()[1], [pdf("Thumbs.db", "")]);
    expect(page()).toContain(sv.import.underlag_folder_no_documents);
    expect(state.apiFetch).not.toHaveBeenCalled();
  });

  it("shows a refused preview and stays on the step", async () => {
    state.apiFetch.mockResolvedValue(
      answer(
        { error: { code: "X", message: "Räkenskapsåret finns inte." } },
        404,
      ),
    );
    show();
    fireEvent.click(button("2023"));
    choose(inputs()[0], [pdf("A1.pdf")]);
    await screen.findByText("Räkenskapsåret finns inte.");
    expect(button("Välj filer").disabled).toBe(false);
  });
});

describe("the review", () => {
  it("ticks only the sure matches and never offers a locked verifikat", async () => {
    await review(
      plan([
        row("sure.pdf", "matched", [candidate("a1")]),
        row("maybe.pdf", "needs_confirmation", [
          candidate("a2", { source_voucher_label: "A3" }),
        ]),
        row("locked.pdf", "period_locked", [
          candidate("a4", { period_locked: true }),
        ]),
        row("none.pdf", "no_match"),
      ]),
    );
    expect(box("sure.pdf").checked).toBe(true);
    expect(box("maybe.pdf").checked).toBe(false);
    expect(box("maybe.pdf").disabled).toBe(false);
    expect(box("locked.pdf").disabled).toBe(true);
    expect(box("none.pdf").disabled).toBe(true);
    expect(page()).toContain("A2 (ursprungligt A3)");
    expect(page()).toContain(sv.import.underlag_renumbered_hint);
    expect(page()).toContain("1 fil pekar på en stängd eller låst period.");

    const all = screen.getByLabelText<HTMLInputElement>(
      sv.import.underlag_include_all,
    );
    expect(all.indeterminate).toBe(true);
    fireEvent.click(all);
    expect(box("maybe.pdf").checked).toBe(true);
    expect(box("locked.pdf").checked).toBe(false);
    expect(all.checked).toBe(true);
    expect(button("Koppla 2 underlag").disabled).toBe(false);
    fireEvent.click(all);
    expect(button("Koppla 0 underlag").disabled).toBe(true);
  });

  it("says when the year holds no numbers from the old system", async () => {
    await review(plan([row("A1.pdf", "no_match")], { no_source_refs: true }));
    expect(page()).toContain(sv.import.underlag_no_source_refs);
  });

  it("resolves a typed number in the plan's year, a miss stays unticked", async () => {
    await review(plan([row("scan.pdf", "unparsed")]));
    const typed = () => screen.getByLabelText(sv.import.underlag_manual_label);
    state.apiFetch.mockResolvedValueOnce(
      answer({ data: plan([row("Z9", "no_match")]) }),
    );
    fireEvent.change(typed(), { target: { value: "Z9" } });
    fireEvent.keyDown(typed(), { key: "Enter" });
    await waitFor(() =>
      expect(state.toast).toHaveBeenCalledWith(
        expect.objectContaining({
          title: sv.import.underlag_manual_not_found_title,
          variant: "destructive",
        }),
      ),
    );
    expect(box("scan.pdf").disabled).toBe(true);

    state.apiFetch.mockResolvedValueOnce(
      answer({ data: plan([row("A7", "matched", [candidate("a7")])]) }),
    );
    fireEvent.change(typed(), { target: { value: " A7 " } });
    fireEvent.blur(typed());
    await waitFor(() => expect(box("scan.pdf").checked).toBe(true));
    expect(JSON.parse(state.apiFetch.mock.calls[2][1].body)).toEqual({
      file_names: ["A7"],
      fiscal_period_id: "fy-2023",
    });
    expect(page()).toContain(sv.import.underlag_status_needs_confirmation);
  });
});

describe("attaching", () => {
  it("names the year, attaches what is ticked and lists what failed", async () => {
    await review(
      plan([
        row("sure.pdf", "matched", [candidate("a1")]),
        row("two.pdf", "ambiguous", [candidate("a2"), candidate("a3")]),
        row("scan.pdf", "unparsed"),
        row("none.pdf", "no_match"),
      ]),
    );
    fireEvent.change(tableRow("two.pdf").getByRole("combobox"), {
      target: { value: "a3" },
    });
    state.apiFetch.mockResolvedValueOnce(
      answer({ data: plan([row("A7", "matched", [candidate("a7")])]) }),
    );
    const typed = tableRow("scan.pdf").getByLabelText(
      sv.import.underlag_manual_label,
    );
    fireEvent.change(typed, { target: { value: "A7" } });
    fireEvent.keyDown(typed, { key: "Enter" });
    await waitFor(() => expect(box("scan.pdf").checked).toBe(true));

    state.apiFetch.mockImplementation(async (_url, init) =>
      (init.body as FormData).get("journal_entry_id") === "a3"
        ? answer({ error: { code: "X", message: "Perioden är låst." } }, 409)
        : answer({ data: {} }),
    );
    fireEvent.click(button("Koppla 3 underlag"));
    const dialog = within(await screen.findByRole("dialog"));
    expect(page()).toContain(
      "3 filer arkiveras och kopplas till verifikat i 2023.",
    );
    expect(attached()).toEqual([]);
    fireEvent.click(dialog.getByRole("button", { name: "Koppla" }));

    await screen.findByText("close-years-offer");
    const year = { fiscal_period_id: "fy-2023" };
    expect(attached()).toHaveLength(3);
    expect(attached()).toEqual(
      expect.arrayContaining([
        { journal_entry_id: "a1", ...year, file: "sure.pdf" },
        // The server proposed this one itself, so its filename check stays on.
        { journal_entry_id: "a3", ...year, file: "two.pdf" },
        { journal_entry_id: "a7", ...year, override: "true", file: "scan.pdf" },
      ]),
    );
    expect(page()).toContain("2 kopplade, 1 misslyckades.");
    expect(page()).toContain("two.pdfPerioden är låst.");
    expect(state.toast).toHaveBeenLastCalledWith(
      expect.objectContaining({ variant: "destructive" }),
    );

    // The year is carried to the next batch of the same sitting.
    fireEvent.click(button(sv.import.underlag_new_import));
    expect(state.picker.value).toBe("fy-2023");
  });

  it("attaches nothing when the question is answered no", async () => {
    await review(plan([row("sure.pdf", "matched", [candidate("a1")])]));
    fireEvent.click(button("Koppla 1 underlag"));
    const dialog = within(await screen.findByRole("dialog"));
    fireEvent.click(dialog.getByRole("button", { name: "Avbryt" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(attached()).toEqual([]);
    expect(button("Koppla 1 underlag").disabled).toBe(false);
  });
});
