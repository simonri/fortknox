// @vitest-environment jsdom
import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
} from "@testing-library/react";
import type { ReactElement, ReactNode } from "react";
import { IntlProvider } from "use-intl";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { SkattekontoFileParseResult } from "@/lib/import/skattekonto-file/types";
import sv from "@/messages/sv.json";
import SIEUploadStep from "./SIEUploadStep";
import SkattekontoFilePreviewStep from "./SkattekontoFilePreviewStep";
import SkattekontoFileResultStep from "./SkattekontoFileResultStep";
import SkattekontoFileUploadStep from "./SkattekontoFileUploadStep";

// Accounted has no component tests for these; the cases pin what each decides itself.

vi.mock("@/components/auth/HrefLink", () => ({
  Link: ({ href, children }: { href: string; children: ReactNode }) => (
    <a href={href}>{children}</a>
  ),
}));

const wrap = (element: ReactElement) => (
  <IntlProvider locale="sv" messages={sv} timeZone="Europe/Stockholm">
    {element}
  </IntlProvider>
);
const show = (element: ReactElement) => render(wrap(element));
const page = () =>
  (document.body.textContent ?? "").replace(/[\u00a0\u202f]/g, " ");
const pick = (container: HTMLElement, name: string) => {
  const file = new File(["x"], name);
  fireEvent.change(container.querySelector("input") as HTMLInputElement, {
    target: { files: [file] },
  });
  return file;
};
const button = (name: RegExp) =>
  screen.getByRole("button", { name }) as HTMLButtonElement;

afterEach(() => {
  cleanup();
  vi.useRealTimers();
});

describe("SIEUploadStep", () => {
  const base = { isLoading: false, error: null };

  it("takes a SIE file and says why it turns another away", () => {
    const onFileSelect = vi.fn();
    const { container } = show(
      <SIEUploadStep {...base} onFileSelect={onFileSelect} />,
    );
    pick(container, "bok.zip");
    expect(page()).toContain(
      sv.import.sie_upload.zip_file
        .replace("{name}", "bok.zip")
        .replace("{extensions}", ".se, .sie eller .si"),
    );
    pick(container, "bok.pdf");
    expect(page()).toContain(
      sv.import.sie_upload.unsupported_file
        .replace("{name}", "bok.pdf")
        .replace("{extensions}", ".se, .sie eller .si"),
    );
    expect(onFileSelect).not.toHaveBeenCalled();

    const file = pick(container, "BOK.SI");
    expect(onFileSelect).toHaveBeenCalledExactlyOnceWith(file);
    expect(page()).toContain("BOK.SI");
    expect(page()).not.toContain(sv.import.sie_upload.file_unusable);
  });

  it("walks the loading phases while the picked file is read", () => {
    vi.useFakeTimers();
    const { container, rerender } = show(
      <SIEUploadStep {...base} onFileSelect={() => {}} />,
    );
    pick(container, "bok.se");
    rerender(
      wrap(<SIEUploadStep {...base} isLoading onFileSelect={() => {}} />),
    );
    const texts = sv.import.sie_upload;
    expect(page()).toContain(texts.phase_reading);
    act(() => void vi.advanceTimersByTime(2000));
    expect(page()).toContain(texts.phase_encoding);
    act(() => void vi.advanceTimersByTime(2000));
    expect(page()).toContain(texts.phase_parsing);
    act(() => void vi.advanceTimersByTime(3000));
    expect(page()).toContain(texts.phase_matching);
  });

  it("offers to replace the import a duplicate names, and only then", () => {
    const onReplace = vi.fn(async () => {});
    const step = (duplicateImportId: string | null) => (
      <SIEUploadStep
        onFileSelect={() => {}}
        isLoading={false}
        error="Redan importerad"
        errorType="duplicate"
        duplicateImportId={duplicateImportId}
        onReplace={onReplace}
      />
    );
    const { rerender } = show(step(null));
    const replace = { name: sv.import.sie_upload.replace };
    expect(screen.queryByRole("button", replace)).toBeNull();
    rerender(wrap(step("imp-1")));
    fireEvent.click(screen.getByRole("button", replace));
    expect(onReplace).toHaveBeenCalledExactlyOnceWith("imp-1");
  });

  it("lists the validation errors and warnings under the refusal", () => {
    show(
      <SIEUploadStep
        onFileSelect={() => {}}
        isLoading={false}
        error="Filen har fel"
        errorType="validation"
        validationErrors={["Ver A1 balanserar inte"]}
        validationWarnings={["Saknar #ORGNR"]}
      />,
    );
    expect(page()).toContain(sv.import.sie_upload.validation_help);
    expect(page()).toContain("Ver A1 balanserar inte");
    expect(page()).toContain("Saknar #ORGNR");
  });
});

describe("SkattekontoFileUploadStep", () => {
  it("takes Skatteverket's file types and ignores any other", () => {
    const onFileSelect = vi.fn();
    const { container } = show(
      <SkattekontoFileUploadStep
        onFileSelect={onFileSelect}
        isLoading={false}
        error={null}
      />,
    );
    pick(container, "utdrag.xlsx");
    expect(onFileSelect).not.toHaveBeenCalled();
    const file = pick(container, "Utdrag.SKV");
    expect(onFileSelect).toHaveBeenCalledExactlyOnceWith(file);
  });

  it("heads a refusal with its own title, else the general one", () => {
    const step = (errorTitle: string | null) => (
      <SkattekontoFileUploadStep
        onFileSelect={() => {}}
        isLoading={false}
        error="Kunde inte läsas"
        errorTitle={errorTitle}
      />
    );
    const { rerender } = show(step(null));
    expect(page()).toContain(sv.import.skattekonto_error_title);
    rerender(wrap(step("Fel sorts fil")));
    expect(page()).toContain("Fel sorts fil");
    expect(page()).not.toContain(sv.import.skattekonto_error_title);
  });
});

describe("SkattekontoFilePreviewStep", () => {
  const row = (transaktionstext: string, belopp: number) => ({
    transaktionsdatum: "2026-01-12",
    transaktionstext,
    belopp,
    raw_line: "",
  });
  const result = (
    over: Partial<SkattekontoFileParseResult> = {},
  ): SkattekontoFileParseResult => ({
    variant: "csv",
    company_name: "Annat AB",
    org_number: "556000-0001",
    rows: [
      row("Inbetalning bokförd", 5000),
      row("Moms", -1234.5),
      row("Intäktsränta", 1),
    ],
    date_from: "2026-01-01",
    date_to: "2026-01-31",
    opening_saldo: 100.1,
    closing_saldo: 3866.6,
    sum_valid: true,
    events_sum: 3866.6,
    sum_difference: 0,
    issues: [],
    stats: {
      total_rows: 3,
      parsed_rows: 3,
      skipped_rows: 0,
      unreadable_amount_rows: 0,
    },
    ...over,
  });
  const onExecute = vi.fn();
  const step = (
    parseResult: SkattekontoFileParseResult,
    over: { duplicateIndexes?: number[]; orgNumberMismatch?: boolean } = {},
  ) => (
    <SkattekontoFilePreviewStep
      parseResult={parseResult}
      duplicateIndexes={over.duplicateIndexes ?? []}
      promotionIndexes={[2]}
      orgNumberMismatch={over.orgNumberMismatch ?? false}
      isLoading={false}
      onExecute={onExecute}
      onBack={() => {}}
    />
  );
  const importButton = () => button(/^Importera/);

  it("counts only the new rows on the button and marks the others", () => {
    show(step(result(), { duplicateIndexes: [0] }));
    expect(importButton().textContent).toContain("2");
    const rows = screen.getAllByRole("row").slice(1);
    expect(rows[0].textContent).toContain(sv.import.skattekonto_chip_duplicate);
    expect(rows[1].textContent?.replace(/\s/g, "")).toContain("−1234,50");
    expect(rows[2].textContent).toContain(sv.import.skattekonto_chip_promotion);
    fireEvent.click(importButton());
    expect(onExecute).toHaveBeenCalledOnce();
    cleanup();
    show(step(result(), { duplicateIndexes: [0, 1, 2] }));
    expect(importButton().disabled).toBe(true);
  });

  it("waits for the user to confirm another company's file and a gap in the sum, both", () => {
    show(
      step(
        result({
          sum_valid: false,
          events_sum: 3866.6,
          closing_saldo: 4000,
          sum_difference: 133.4,
        }),
        { orgNumberMismatch: true },
      ),
    );
    expect(page()).toContain("556000-0001");
    // The events alone: the calculated balance less the opening one.
    expect(page()).toMatch(/3 766,50/);
    expect(page()).toMatch(/133,40/);
    const [mismatch, gap] = screen.getAllByRole("checkbox");
    expect(importButton().disabled).toBe(true);
    fireEvent.click(mismatch);
    expect(importButton().disabled).toBe(true);
    fireEvent.click(gap);
    expect(importButton().disabled).toBe(false);
    fireEvent.click(mismatch);
    expect(importButton().disabled).toBe(true);
  });

  it("shows the first hundred rows and says how many there are", () => {
    const rows = Array.from({ length: 101 }, (_, i) => row(`Rad ${i}`, 1));
    show(step(result({ rows })));
    expect(screen.getAllByRole("row")).toHaveLength(101);
    expect(page()).toContain("Rad 99");
    expect(page()).not.toContain("Rad 100");
  });
});

describe("SkattekontoFileResultStep", () => {
  it("mentions promoted and failed rows only when there are any", () => {
    const step = (promoted: number, errors: number) => (
      <SkattekontoFileResultStep
        result={{ imported: 7, duplicates: 2, promoted, errors }}
        onNewImport={() => {}}
      />
    );
    const { rerender } = show(step(0, 0));
    expect(page()).toContain("7 händelser importerades, 2 fanns redan.");
    expect(page()).not.toContain("markerades som genomförd");
    expect(page()).not.toContain("kunde inte importeras");
    expect(
      screen.getAllByRole("link").map((link) => link.getAttribute("href")),
    ).toEqual(["/skattekonto", "/transactions"]);
    rerender(wrap(step(3, 4)));
    expect(page()).toContain("3 kommande händelser markerades som genomförda.");
    expect(page()).toContain("4 rader kunde inte importeras.");
  });
});
