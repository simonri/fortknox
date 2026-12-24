// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { IntlProvider } from "use-intl";
import { afterEach, beforeAll, describe, expect, it, vi } from "vitest";
import sv from "@/messages/sv.json";
import BatchCategorySelector from "./BatchCategorySelector";
import BatchDuplicateDialog, {
  type BatchDuplicateRow,
} from "./BatchDuplicateDialog";

// banking.delta.03: Accounted tests neither batch dialog. These cases pin what each one hands back: the selector books
// only from the footer, sends the treatment the choice means, and holds a reverse-charge purchase until its box is named.

beforeAll(() => {
  // Radix Select needs these, and jsdom has neither.
  Element.prototype.scrollIntoView = vi.fn();
  Element.prototype.hasPointerCapture = () => false;
});
afterEach(cleanup);

function wrap(ui: React.ReactNode) {
  return render(
    <IntlProvider locale="sv" messages={sv} timeZone="Europe/Stockholm">
      {ui}
    </IntlProvider>,
  );
}

function renderSelector(progress: { done: number; total: number } | null) {
  const onSelectCategory = vi.fn();
  wrap(
    <BatchCategorySelector
      open
      onOpenChange={vi.fn()}
      selectedCount={3}
      onSelectCategory={onSelectCategory}
      progress={progress}
    />,
  );
  return onSelectCategory;
}

function choose(combobox: HTMLElement, option: RegExp) {
  fireEvent.keyDown(combobox, { key: "Enter" });
  fireEvent.keyDown(screen.getByRole("option", { name: option }), {
    key: "Enter",
  });
}

const chip = (group: string, name: string) => {
  const button = [
    ...screen.getByRole("group", { name: group }).querySelectorAll("button"),
  ].find((b) => b.textContent === name);
  if (!button) throw new Error(`no chip ${name}`);
  return button;
};
const primary = () =>
  screen.getByRole("button", {
    name: "Bokför 3 transaktioner",
  }) as HTMLButtonElement;

const EXPENSE = sv.tx_categories.expense_software;
const INCOME = sv.tx_categories.income_services;

describe("BatchCategorySelector", () => {
  it("chooses a category with a chip and books it from the footer, treatment left to the server", () => {
    const onSelect = renderSelector(null);
    expect(primary().disabled).toBe(true);
    fireEvent.click(chip("Kostnader", EXPENSE));
    expect(chip("Kostnader", EXPENSE).getAttribute("aria-pressed")).toBe(
      "true",
    );
    expect(onSelect).not.toHaveBeenCalled();
    fireEvent.click(primary());
    expect(onSelect.mock.calls).toEqual([
      ["expense_software", undefined, undefined],
    ]);
  });

  it("sends an explicit no-VAT choice as exempt", () => {
    const onSelect = renderSelector(null);
    fireEvent.click(chip("Kostnader", EXPENSE));
    choose(screen.getByRole("combobox"), /^Ingen moms/);
    fireEvent.click(primary());
    expect(onSelect.mock.calls).toEqual([
      ["expense_software", "exempt", undefined],
    ]);
  });

  it("holds a reverse-charge purchase until its box is named, and never sends a box for a sale", () => {
    const onSelect = renderSelector(null);
    fireEvent.click(chip("Kostnader", EXPENSE));
    choose(screen.getByRole("combobox"), /^Omvänd/);
    const box = screen.getByRole("combobox", { name: "Ruta för omvänd moms" });
    expect(primary().disabled).toBe(true);
    expect(box.getAttribute("aria-invalid")).toBe("true");

    fireEvent.click(chip("Intäkter", INCOME));
    expect(primary().disabled).toBe(false);

    fireEvent.click(chip("Kostnader", EXPENSE));
    choose(box, /ruta 22/);
    fireEvent.click(primary());
    fireEvent.click(chip("Intäkter", INCOME));
    fireEvent.click(primary());
    expect(onSelect.mock.calls).toEqual([
      ["expense_software", "reverse_charge", "non_eu_services"],
      ["income_services", "reverse_charge", undefined],
    ]);
  });

  it("shows progress and locks the footer while booking", () => {
    renderSelector({ done: 1, total: 3 });
    expect(screen.getByText("1 av 3 klara")).toBeTruthy();
    expect(
      (screen.getByRole("button", { name: "Avbryt" }) as HTMLButtonElement)
        .disabled,
    ).toBe(true);
    expect(primary().disabled).toBe(true);
  });
});

describe("BatchDuplicateDialog", () => {
  it("shows a krona row without its unit, keeps a foreign code, and books all", () => {
    const row = (
      transactionId: string,
      amount: number | null,
      currency: string | null,
    ) =>
      ({
        transactionId,
        date: "2026-03-01",
        description: transactionId,
        amount,
        currency,
        candidate: {
          journal_entry_id: "je",
          voucher_label: "A-1",
          entry_date: "2026-03-01",
        },
      }) as BatchDuplicateRow;
    const onBookAll = vi.fn();
    wrap(
      <BatchDuplicateDialog
        rows={[
          row("sek", 250, null),
          row("eur", 250, "EUR"),
          row("none", null, null),
        ]}
        onBookAll={onBookAll}
        onCancel={vi.fn()}
      />,
    );
    const amount = (id: string) =>
      screen.getByText(id).closest("tr")?.querySelectorAll("td")[2].textContent;
    expect(amount("sek")).toBe("250");
    expect(amount("eur")).toMatch(/^250.*(EUR|€)$/);
    expect(amount("none")).toBe(
      sv.transactions.dialog_duplicate_amount_unknown,
    );
    fireEvent.click(
      screen.getByRole("button", {
        name: sv.transactions.dialog_batch_duplicate_book_all,
      }),
    );
    expect(onBookAll).toHaveBeenCalledTimes(1);
  });
});
