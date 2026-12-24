// @vitest-environment jsdom

import { TooltipProvider } from "@fortknox/ui/components/tooltip-provider";
import { QueryClientProvider } from "@tanstack/react-query";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import type { ComponentProps, ReactNode } from "react";
import { IntlProvider } from "use-intl";
import { afterEach, describe, expect, it, vi } from "vitest";
import { PaymentBankList } from "@/components/salary/PaymentBankList";
import { PaymentFilePanel } from "@/components/salary/PaymentFilePanel";
import { SalaryOverridePanel } from "@/components/salary/SalaryOverridePanel";
import { TaxPaymentPanel } from "@/components/salary/TaxPaymentPanel";
import { TaxTableStatus } from "@/components/salary/TaxTableStatus";
import sv from "@/messages/sv.json";
import { makeQueryClient } from "@/providers/react-query";

/** Fortknox's own cases for the panels at f55bc8614; Accounted has no test that renders them. */

const apiFetch = vi.hoisted(() => vi.fn());
vi.mock("@/lib/extensions/api-fetch", () => ({ apiFetch }));
const downloadFile = vi.hoisted(() =>
  vi.fn(async (_input: { url: string; postJson?: unknown }) => ({ ok: true })),
);
vi.mock("@/lib/browser/download-file", () => ({ downloadFile }));
vi.mock("@/components/auth/HrefLink", () => ({
  Link: ({ href, children }: { href: string; children: ReactNode }) => (
    <a href={href}>{children}</a>
  ),
}));

vi.mock("@tanstack/react-router", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@tanstack/react-router")>()),
  Link: ({
    href,
    to,
    children,
  }: {
    href?: string;
    to?: string;
    children: ReactNode;
  }) => <a href={href ?? to}>{children}</a>,
}));

const PAY = sv.salary_payments;

function mount(node: ReactNode) {
  return render(
    <QueryClientProvider client={makeQueryClient()}>
      <IntlProvider locale="sv" messages={sv} timeZone="Europe/Stockholm">
        <TooltipProvider>{node}</TooltipProvider>
      </IntlProvider>
    </QueryClientProvider>,
  );
}

function answer(body: unknown, status = 200) {
  apiFetch.mockImplementation(
    async () => new Response(JSON.stringify(body), { status }),
  );
}

const BANK_LIST = {
  format: "pain001",
  filename: "lon_2026-09.xml",
  paymentDate: "2026-09-25",
  periodLabel: "2026-09",
  employeeCount: 1,
  totalAmount: 500,
  payees: [
    {
      employeeId: "e1",
      name: "Anna Andersson",
      maskedAccount: "8327-****9999",
      amount: 500,
      reference: "LON-1",
    },
  ],
  payer: { name: "Testbolaget AB", orgNumber: null, account: "SE1" },
  warnings: [],
  correction: null,
};

afterEach(() => {
  cleanup();
  apiFetch.mockReset();
  downloadFile.mockClear();
});

describe("PaymentBankList", () => {
  it("says a correction pays only the difference and names whom it overpaid", async () => {
    answer({
      data: {
        ...BANK_LIST,
        correction: {
          correctsRunId: "run-0",
          overpaid: [{ employee_id: "e2", name: "Bertil Berg", amount: 300 }],
        },
      },
    });
    mount(<PaymentBankList salaryRunId="run-1" format="pain001" />);
    expect(
      await screen.findByText(sv.salary_correction_payment.difference_only),
    ).toBeTruthy();
    expect(screen.getByText(/Bertil Berg \(300/)).toBeTruthy();
  });

  it("asks once on a refusal, and names the employees without an account", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      answer(
        {
          error: {
            code: "SALARY_RUN_PAYMENT_FILE_EMPLOYEE_BANK_MISSING",
            message: "Bankuppgifter saknas",
            details: { employees: [{ name: "Anna Andersson" }] },
          },
        },
        400,
      );
      mount(<PaymentBankList salaryRunId="run-1" format="pain001" />);
      expect(await screen.findByText(/Anna Andersson/)).toBeTruthy();
      expect(
        screen
          .getByText(PAY.employee_bank_link)
          .closest("a")
          ?.getAttribute("href"),
      ).toBe("/salary/employees");
      await vi.advanceTimersByTimeAsync(60_000);
      expect(apiFetch).toHaveBeenCalledTimes(1);
    } finally {
      vi.useRealTimers();
    }
  });

  it("shows a server failure at once and keeps retrying it", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      answer({ error: { code: "INTERNAL_ERROR", message: "Fel" } }, 500);
      mount(<PaymentBankList salaryRunId="run-1" format="pain001" />);
      await waitFor(() =>
        expect(screen.getByText(PAY.bank_list_label)).toBeTruthy(),
      );
      await vi.advanceTimersByTimeAsync(100);
      expect(
        screen.getByText((text) =>
          text.startsWith(PAY.bank_list_unavailable.split("{")[0].trim()),
        ),
      ).toBeTruthy();
      answer({ data: BANK_LIST });
      await vi.advanceTimersByTimeAsync(5_000);
      expect(await screen.findByText(PAY.bank_list_show)).toBeTruthy();
    } finally {
      vi.useRealTimers();
    }
  });
});

describe("PaymentFilePanel", () => {
  const panel = (props: Partial<ComponentProps<typeof PaymentFilePanel>>) => (
    <PaymentFilePanel
      salaryRunId="run-1"
      periodLabel="2026-09"
      paymentFileFormat="pain001"
      paymentFileGeneratedAt="2026-09-20T10:00:00Z"
      defaultFormat="pain001"
      {...props}
    />
  );

  it("folds a settled run's file to one line that downloads the format it was made in", async () => {
    answer({ data: BANK_LIST });
    mount(panel({ settled: true, paymentFileFormat: "bg_lb" }));
    expect(screen.queryByText(PAY.format_label)).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: PAY.download_again }));
    await waitFor(() => expect(downloadFile).toHaveBeenCalledTimes(1));
    expect(downloadFile.mock.calls[0][0].url).toMatch(
      /\/salary\/runs\/run-1\/payment\/bg-lb$/,
    );
    fireEvent.click(screen.getByRole("button", { name: PAY.settled_label }));
    expect(screen.getAllByText(PAY.format_label).length).toBeGreaterThan(0);
  });

  it("makes a new version only once the person confirms the earlier file was not approved", async () => {
    answer({ data: BANK_LIST });
    mount(panel({ paymentFileVersion: 2 }));
    fireEvent.click(
      screen.getByRole("button", { name: PAY.new_version_action }),
    );
    const submit = await screen.findByRole("button", {
      name: PAY.new_version_submit.replace("{version}", "3"),
    });
    expect((submit as HTMLButtonElement).disabled).toBe(true);
    fireEvent.click(screen.getByRole("checkbox"));
    fireEvent.click(submit);
    await waitFor(() => expect(downloadFile).toHaveBeenCalledTimes(1));
    expect(downloadFile.mock.calls[0][0]).toMatchObject({
      postJson: { confirm_previous_not_approved: true },
      filename: "lon_2026-09_v3.xml",
    });
  });
});

describe("TaxPaymentPanel", () => {
  const panel = (props: Partial<ComponentProps<typeof TaxPaymentPanel>>) => (
    <TaxPaymentPanel
      period="2026-09"
      totalTax={7000}
      totalAvgifter={9426}
      paymentFileFormat={null}
      paymentFileGeneratedAt={null}
      taxPaidAt={null}
      defaultFormat="pain001"
      {...props}
    />
  );

  it("offers no payment for a period in conflict, only marking it paid", () => {
    mount(
      panel({
        periodConflict: {
          code: "X",
          message: "Månaden har två lönekörningar.",
        },
      }),
    );
    expect(screen.getByText("Månaden har två lönekörningar.")).toBeTruthy();
    expect(screen.queryByText(PAY.tax_label_total)).toBeNull();
    expect(
      screen.queryByRole("button", { name: PAY.tax_download_button }),
    ).toBeNull();
    expect(
      screen.getByRole("button", { name: PAY.tax_mark_paid_button }),
    ).toBeTruthy();
  });

  it("shows the server's due date and an unsigned bank payment as not signed", () => {
    mount(
      panel({
        paymentDueDate: "2026-10-12",
        bankPayment: {
          status: "submitted",
          amount: 16426,
          requested_execution_date: "2026-10-09",
          signed: false,
          pays_declaration: false,
        },
      }),
    );
    expect(screen.getByText("2026-10-12")).toBeTruthy();
    expect(
      screen.getByText(new RegExp(PAY.tax_bank_payment_not_signed)),
    ).toBeTruthy();
  });
});

describe("SalaryOverridePanel", () => {
  it("stores underlag 0 and avgift 0 when the pay is no underlag for avgifter", async () => {
    answer({ data: {} });
    mount(
      <SalaryOverridePanel
        runId="run-1"
        employeeId="e1"
        taxWithheld={7000}
        avgifterAmount={9426}
        avgifterBasis={30000}
        taxOverride={null}
        avgifterOverride={null}
        avgifterBasisOverride={null}
        reason="Pension"
        onSaved={() => {}}
      />,
    );
    fireEvent.click(
      screen.getByRole("button", { name: sv.salary_override.show }),
    );
    fireEvent.click(await screen.findByRole("switch"));
    fireEvent.click(
      screen.getByRole("button", { name: sv.salary_override.save }),
    );
    await waitFor(() => expect(apiFetch).toHaveBeenCalled());
    expect(JSON.parse(apiFetch.mock.calls[0][1].body)).toMatchObject({
      avgifter_amount_override: 0,
      avgifter_basis_override: 0,
    });
  });
});

describe("TaxTableStatus", () => {
  it("says the check failed and offers it again", async () => {
    answer({ error: "x" }, 500);
    mount(<TaxTableStatus year={2026} compact />);
    expect(
      await screen.findByText(sv.salary_tax_tables.check_failed),
    ).toBeTruthy();
    answer({
      data: { year: 2026, source: "api", reachable: true, checkedAt: "" },
    });
    fireEvent.click(
      screen.getByRole("button", { name: sv.salary_tax_tables.recheck }),
    );
    expect(await screen.findByText(/2026/)).toBeTruthy();
  });
});
