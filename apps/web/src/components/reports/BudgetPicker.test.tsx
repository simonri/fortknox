// @vitest-environment jsdom
import { cleanup, render, screen } from "@testing-library/react";
import { IntlProvider } from "use-intl";
import { afterEach, describe, expect, it, vi } from "vitest";
import sv from "@/messages/sv.json";
import { BudgetPicker } from "./BudgetPicker";

const useReportData = vi.hoisted(() => vi.fn());
vi.mock("@/lib/hooks/use-report-data", () => ({ useReportData }));
vi.mock("@/lib/api-base-url", () => ({
  apiUrl: (path: string) => `api:${path}`,
}));

const onChange = vi.fn();
const show = (value: string | null) =>
  render(
    <IntlProvider locale="sv" messages={sv} timeZone="Europe/Stockholm">
      <BudgetPicker periodId="p1" value={value} onChange={onChange} />
    </IntlProvider>,
  );

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

/** No Accounted test renders it (reports.web.07, ported early for FocusedReport). */
describe("BudgetPicker", () => {
  it("shows nothing for a year without budgets", () => {
    useReportData.mockReturnValue({ data: null });
    expect(show("b1").container.textContent).toBe("");
    expect(onChange).not.toHaveBeenCalled();
    expect(useReportData.mock.calls[0][0]).toBe(
      "api:/budgets?fiscal_period_id=p1",
    );
  });

  it("names the chosen budget, and drops one of another year", () => {
    useReportData.mockReturnValue({
      data: {
        budgets: [{ budget_id: "b1", name: "Plan A", is_default: true }],
      },
    });
    show("b1");
    expect(screen.getByRole("combobox").textContent).toBe("Plan A");
    expect(onChange).not.toHaveBeenCalled();
    cleanup();
    show("b0");
    expect(onChange).toHaveBeenCalledWith(null);
  });
});
