// @vitest-environment jsdom
import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";
import { MatchTransactionInvoicePreview } from "./MatchTransactionInvoicePreview";

// Accounted has no test for this component; these pin the preview's branches
// (compliance warning, the >31-day date drift hint, the "-" fallbacks).

const DRIFT_HINT = /skiljer sig med mer än en månad/;

afterEach(cleanup);

describe("MatchTransactionInvoicePreview", () => {
  it("renders both cards and no drift hint when the dates are close", () => {
    render(
      <MatchTransactionInvoicePreview
        data={{
          transaction_description: "Inbetalning 1001",
          transaction_amount: 1250,
          transaction_date: "2026-03-10",
          invoice_number: "1001",
          invoice_total: 1250,
          invoice_date: "2026-02-20",
          customer_name: "Kund AB",
        }}
      />,
    );
    expect(screen.getByText("Inbetalning 1001")).toBeTruthy();
    expect(screen.getByText("Kund AB")).toBeTruthy();
    expect(screen.getByText("2026-03-10")).toBeTruthy();
    expect(screen.getByText("Totalt")).toBeTruthy();
    expect(screen.queryByText(DRIFT_HINT)).toBeNull();
  });

  it("shows the drift hint when the dates differ by more than 31 days", () => {
    render(
      <MatchTransactionInvoicePreview
        data={{ transaction_date: "2026-04-15", invoice_date: "2026-03-01" }}
      />,
    );
    expect(screen.getByText(DRIFT_HINT)).toBeTruthy();
  });

  it("renders the compliance warning verbatim and ignores a blank one", () => {
    const { rerender } = render(
      <MatchTransactionInvoicePreview
        data={{ compliance_warning: "Dubblettkontrollen kunde inte köras." }}
      />,
    );
    expect(
      screen.getByText("Dubblettkontrollen kunde inte köras."),
    ).toBeTruthy();
    rerender(
      <MatchTransactionInvoicePreview data={{ compliance_warning: "  " }} />,
    );
    expect(
      screen.queryByText("Dubblettkontrollen kunde inte köras."),
    ).toBeNull();
  });

  it("falls back to '-' for missing description, amount and number", () => {
    render(<MatchTransactionInvoicePreview data={{}} />);
    expect(screen.getAllByText("-")).toHaveLength(3);
    expect(screen.queryByText("Totalt")).toBeNull();
  });
});
