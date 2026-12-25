// @vitest-environment jsdom
import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import { useState } from "react";
import { IntlProvider } from "use-intl";
import { afterEach, describe, expect, it, vi } from "vitest";
import sv from "@/messages/sv.json";
import { ExpenseClaimantFields } from "./ExpenseClaimantFields";

/**
 * Port of Accounted's src/components/expenses/__tests__/claimant-name-prefill.test.ts (PH 101: "jag måste skriva in mitt
 * namn hela tiden"). The owner field opens with the name the company's last owner claim used. Accounted pinned the
 * wiring on the source because its suite does not render; this one renders the field for the first two cases and keeps
 * the source check for the two doors. The rule itself is tested in lib/expenses/claimants.test.ts.
 */

const apiFetch = vi.hoisted(() => vi.fn());
vi.mock("@/lib/extensions/api-fetch", () => ({ apiFetch }));
vi.mock("@/contexts/CompanyContext", () => ({
  useCompanyOptional: () => ({
    company: { id: "company-1", entity_type: "aktiebolag" },
  }),
}));

const CLAIMS = [
  {
    claimant_type: "owner",
    claimant_name: "Sofia Berg",
    created_at: "2026-11-02T08:00:00Z",
  },
];

let answerClaims: (response: Response) => void = () => {};
const named: string[] = [];

function Host({ initial = "" }: { initial?: string }) {
  const [name, setName] = useState(initial);
  return (
    <ExpenseClaimantFields
      payer="owner"
      ownerName={name}
      onOwnerNameChange={(next) => {
        named.push(next);
        setName(next);
      }}
      employeeId=""
      onEmployeeChange={() => {}}
    />
  );
}

function renderHost(initial?: string) {
  apiFetch.mockImplementation((path: string) =>
    path === "/expense-claims"
      ? new Promise<Response>((answer) => {
          answerClaims = answer;
        })
      : Promise.resolve(new Response(JSON.stringify({ data: [] }))),
  );
  render(
    <QueryClientProvider client={new QueryClient()}>
      <IntlProvider locale="sv" messages={sv} timeZone="Europe/Stockholm">
        <Host initial={initial} />
      </IntlProvider>
    </QueryClientProvider>,
  );
}

const field = () =>
  screen.getByLabelText<HTMLInputElement>(
    sv.inbox_workspace.expense_owner_name,
  );

async function claimsAnswered() {
  await act(async () => {
    answerClaims(new Response(JSON.stringify({ data: CLAIMS })));
    await new Promise((resolve) => setTimeout(resolve, 0));
  });
}

afterEach(() => {
  cleanup();
  apiFetch.mockReset();
  named.length = 0;
});

describe('the owner name under "Jag, privat"', () => {
  it("opens with the last owner name the company typed, read from its claims", async () => {
    renderHost();
    await claimsAnswered();
    await waitFor(() => expect(field().value).toBe("Sofia Berg"));
  });

  it("fills only an empty field, once per mount, so a person typing first keeps what they typed", async () => {
    renderHost();
    fireEvent.change(field(), { target: { value: "Kim" } });
    await claimsAnswered();
    expect(field().value).toBe("Kim");
    fireEvent.change(field(), { target: { value: "" } });
    await act(async () => {});
    expect(field().value).toBe("");
    expect(named).toEqual(["Kim", ""]);
  });

  it("is the field both utlägg doors render: the inbox dialog and the supplier-invoice form", () => {
    for (const host of [
      "../extensions/general/RegisterExpenseDialog.tsx",
      "../supplier-invoices/NewSupplierInvoiceForm.tsx",
    ]) {
      const source = readFileSync(resolve(import.meta.dirname, host), "utf8");
      expect(source).toContain("<ExpenseClaimantFields");
      expect(source).toMatch(/onOwnerNameChange=\{/);
    }
  });
});
