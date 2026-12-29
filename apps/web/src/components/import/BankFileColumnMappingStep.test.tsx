// @vitest-environment jsdom
import {
  cleanup,
  fireEvent,
  render,
  screen,
  within,
} from "@testing-library/react";
import { IntlProvider } from "use-intl";
import { afterEach, describe, expect, it, vi } from "vitest";
import sv from "@/messages/sv.json";
import BankFileColumnMappingStep from "./BankFileColumnMappingStep";

// BankFileColumnMappingStep has no Accounted test (the parser's cover what it calls). These cases pin what the step
// itself decides: the header row and columns it proposes, the mapping it hands up, and that an amount two decimal
// marks read a thousand apart is asked about instead of guessed.

afterEach(cleanup);

function renderStep(rawFileContent: string) {
  const onConfirm = vi.fn();
  render(
    <IntlProvider locale="sv" messages={sv} timeZone="Europe/Stockholm">
      <BankFileColumnMappingStep
        rawFileContent={rawFileContent}
        onConfirm={onConfirm}
        onBack={() => {}}
      />
    </IntlProvider>,
  );
  return onConfirm;
}

const continueButton = () =>
  screen.getByRole<HTMLButtonElement>("button", { name: "Fortsätt" });

describe("BankFileColumnMappingStep", () => {
  it("finds the header row past a metadata preamble and hands up the proposed mapping", () => {
    const onConfirm = renderStep(
      [
        "Kontonummer;1234567",
        "Period;2026-03",
        "Bokföringsdag;Beskrivning;Belopp;Saldo",
        "2026-03-02;Hyra mars;-5000,50;1000,00",
        "2026-03-03;Kundinbetalning;1250,00;2250,00",
      ].join("\n"),
    );
    expect(
      screen.getByText(
        "Hoppar över 2 metadatarader. Rubrikraden upptäcktes på rad 3.",
      ),
    ).toBeTruthy();
    const rows = within(screen.getByRole("table")).getAllByRole("row");
    expect(rows).toHaveLength(3);
    expect(rows[1]?.textContent).toContain("Hyra mars");

    fireEvent.click(continueButton());
    expect(onConfirm).toHaveBeenCalledWith({
      date: 0,
      description: 1,
      amount: 2,
      balance: 3,
      delimiter: ";",
      decimal_separator: null,
      skip_rows: 3,
      date_format: "YYYY-MM-DD",
    });
  });

  it("reads a file whose first row is data as one without a header", () => {
    const onConfirm = renderStep(
      "2026-03-02;Hyra mars;-5000,50\n2026-03-03;Kundinbetalning;1250,00",
    );
    expect(
      screen.getByRole("switch", { name: "Har filen rubrikrad?" }),
    ).toHaveProperty("ariaChecked", "false");
    fireEvent.click(continueButton());
    expect(onConfirm.mock.calls[0]?.[0]).toMatchObject({
      skip_rows: 0,
      date: 0,
      description: 1,
      amount: 2,
    });
  });

  it("asks which decimal mark is meant instead of guessing, and holds Fortsätt until it knows", () => {
    const onConfirm = renderStep(
      "Datum;Beskrivning;Belopp\n2026-03-02;Hyra mars;1.234",
    );
    expect(screen.getByRole("alert").textContent).toContain(
      "Beloppet 1.234 kan betyda",
    );
    expect(continueButton().disabled).toBe(true);
    expect(screen.queryByRole("table")).toBeNull();
    fireEvent.click(continueButton());
    expect(onConfirm).not.toHaveBeenCalled();
  });
});
