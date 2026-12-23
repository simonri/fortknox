// @vitest-environment jsdom
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, render, screen } from "@testing-library/react";
import type { ReactNode } from "react";
import { IntlProvider } from "use-intl";
import { afterEach, describe, expect, it, vi } from "vitest";
import sv from "@/messages/sv.json";
import { ExpenseClaimantFields } from "./ExpenseClaimantFields";
import { PayerChoiceSelect } from "./PayerChoiceSelect";

/**
 * purchasing.web.02's shared expense controls (Accounted's src/components/expenses/{PayerChoiceSelect,
 * ExpenseClaimantFields}.tsx). Accounted had no tests for them; these pin the help line each answer shows and the
 * claimant field each payer gets.
 */

const apiFetch = vi.hoisted(() => vi.fn());
vi.mock("@/lib/extensions/api-fetch", () => ({ apiFetch }));

const company = vi.hoisted(() => ({
  id: "company-1",
  entity_type: "aktiebolag",
}));
vi.mock("@/contexts/CompanyContext", () => ({
  useCompanyOptional: () => ({ company }),
}));

function wrap(node: ReactNode) {
  return render(
    <QueryClientProvider client={new QueryClient()}>
      <IntlProvider
        locale="sv"
        messages={sv}
        onError={() => {}}
        timeZone="Europe/Stockholm"
      >
        {node}
      </IntlProvider>
    </QueryClientProvider>,
  );
}

const w = sv.inbox_workspace;

afterEach(() => {
  cleanup();
  apiFetch.mockReset();
  company.entity_type = "aktiebolag";
});

describe("PayerChoiceSelect", () => {
  it("shows no help line for Företaget", () => {
    wrap(
      <PayerChoiceSelect
        value="company"
        onChange={() => {}}
        accountingMethod="accrual"
      />,
    );
    expect(screen.getByText(w.payer_company)).toBeTruthy();
    expect(document.querySelectorAll("p.text-xs").length).toBe(0);
  });

  it("names the debt to the owner of an aktiebolag", () => {
    wrap(
      <PayerChoiceSelect
        value="owner"
        onChange={() => {}}
        accountingMethod="accrual"
      />,
    );
    expect(screen.getByText(w.payer_help_owner)).toBeTruthy();
  });

  it("books an enskild firma owner's payment as an egen insättning", () => {
    company.entity_type = "enskild_firma";
    wrap(
      <PayerChoiceSelect
        value="owner"
        onChange={() => {}}
        accountingMethod="accrual"
      />,
    );
    expect(screen.getByText(w.payer_help_owner_ef)).toBeTruthy();
  });

  it("describes an unpaid invoice by accounting method", () => {
    wrap(
      <PayerChoiceSelect
        value="unpaid"
        onChange={() => {}}
        accountingMethod="accrual"
      />,
    );
    expect(screen.getByText(w.payer_help_unpaid)).toBeTruthy();
    cleanup();
    wrap(
      <PayerChoiceSelect
        value="unpaid"
        onChange={() => {}}
        accountingMethod="cash"
      />,
    );
    expect(screen.getByText(w.payer_help_unpaid_cash)).toBeTruthy();
  });
});

describe("ExpenseClaimantFields", () => {
  it("asks the owner's name, with the form's fallback label as placeholder", () => {
    apiFetch.mockImplementation(
      async () => new Response(JSON.stringify({ data: [] }), { status: 200 }),
    );
    wrap(
      <ExpenseClaimantFields
        payer="owner"
        ownerName=""
        onOwnerNameChange={() => {}}
        employeeId=""
        onEmployeeChange={() => {}}
      />,
    );
    const input = screen.getByLabelText(w.expense_owner_name);
    expect(input.getAttribute("placeholder")).toBe("Ägare");
  });

  it("reads GET /salary/employees for an employee and says when there are none", async () => {
    apiFetch.mockResolvedValue(
      new Response(JSON.stringify({ data: [] }), { status: 200 }),
    );
    wrap(
      <ExpenseClaimantFields
        payer="employee"
        ownerName=""
        onOwnerNameChange={() => {}}
        employeeId=""
        onEmployeeChange={() => {}}
      />,
    );
    expect(apiFetch).toHaveBeenCalledWith("/salary/employees");
    expect(await screen.findByText(w.expense_no_employees)).toBeTruthy();
  });

  it("treats a failed employee read as no employees", async () => {
    apiFetch.mockResolvedValue(new Response("{}", { status: 404 }));
    wrap(
      <ExpenseClaimantFields
        payer="employee"
        ownerName=""
        onOwnerNameChange={() => {}}
        employeeId=""
        onEmployeeChange={() => {}}
      />,
    );
    expect(await screen.findByText(w.expense_no_employees)).toBeTruthy();
  });
});
