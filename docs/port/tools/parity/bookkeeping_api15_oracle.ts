/**
 * Oracle for bookkeeping.api.15 part 1: the functions that take a client or a Map, wrapped so a JSON case can drive
 * them. The client answers what the case says and nothing else.
 * Recorded by record_bookkeeping_api15.py; nothing here is Accounted code.
 */

import {
  BOOKING_TEMPLATES,
  getTemplateById,
} from "@/lib/bookkeeping/booking-templates";
import { carriedSekOf } from "@/lib/bookkeeping/ledger-carried-sek";
import { previewProposalLines } from "@/lib/bookkeeping/proposal-preview";
import {
  reverseChargeBoxesBooked,
  reverseChargeCostAccounts,
} from "@/lib/bookkeeping/rc-basis-reconcile";
import {
  type PayoutItemFact,
  type SkatteverketShareInvoice,
  skatteverketSettledByInvoice,
} from "@/lib/bookkeeping/skatteverket-share";
import { supplierInvoiceReverseChargeAccountConflict } from "@/lib/bookkeeping/supplier-invoice-registration-lines";
import {
  chartVatTreatmentsOf,
  generateReverseChargePurchaseLines,
} from "@/lib/bookkeeping/vat-entries";
import {
  getBoxForAccount,
  VAT_ACCOUNT_TABLE,
} from "@/lib/vat/moms-box-mapping";

/** carriedSekOf over a client whose document_carried_sek answers `answer`; `reads` counts the questions. */
export async function carriedSekOfCase(
  side: never,
  document: never,
  answer: unknown,
) {
  let reads = 0;
  const client = {
    rpc: async () => {
      reads += 1;
      return { data: answer, error: null };
    },
  };
  const sek = await carriedSekOf(client as never, "c-1", side, document);
  return { sek, reads };
}

/** A builder's reverse-charge set beside its cost lines, and what the two readers of it answer. */
export function reverseChargeSetCase(
  purchase: { kind: never; rate: number; base: number },
  mirrored: boolean,
  costLines: Array<{ account: string; amount: number }>,
  chartRows: never[],
) {
  const lines = generateReverseChargePurchaseLines({
    ...purchase,
    basisBase: purchase.base,
  }).map((l) => ({
    account_number: l.account_number,
    debit_amount: mirrored ? l.credit_amount : l.debit_amount,
    credit_amount: mirrored ? l.debit_amount : l.credit_amount,
    description: "",
  }));
  const pattern = costLines.length !== 1;
  const business = costLines.map((l) => ({
    account_number: l.account,
    debit_amount: mirrored ? 0 : l.amount,
    credit_amount: mirrored ? l.amount : 0,
    description: "",
    business_line: true,
  }));
  const cost = costLines[0]?.account ?? "5420";
  const result = {
    debit_account: mirrored ? "1930" : cost,
    credit_account: mirrored ? cost : "1930",
    vat_lines: pattern ? [...business, ...lines] : lines,
    ...(pattern ? { all_lines_complete: true } : {}),
  } as never;
  return {
    accounts: reverseChargeCostAccounts(result),
    boxes: reverseChargeBoxesBooked(result, chartVatTreatmentsOf(chartRows)),
  };
}

export function templateIds(): string[] {
  return BOOKING_TEMPLATES.map((t) => t.id).filter((id) => getTemplateById(id));
}

/** previewProposalLines for a typed total, over a company with these settings and this chart. */
export async function previewTotalCase(
  request: never,
  settings: { entity_type: string; vat_registered: boolean | null },
  chartRows: unknown[],
  skattekonto: string,
) {
  const answers: Record<string, unknown> = {
    company_settings: { ...settings, fiscal_year_start_month: 1 },
    chart_of_accounts: chartRows,
  };
  const query = (data: unknown) => {
    const q: Record<string, unknown> = new Proxy(
      {},
      {
        get: (_t, prop) =>
          prop === "then"
            ? (resolve: (v: unknown) => unknown) =>
                Promise.resolve({ data, error: null }).then(resolve)
            : () => q,
      },
    );
    return q;
  };
  const client = {
    from: (table: string) => query(answers[table] ?? null),
    rpc: async () => ({ data: skattekonto, error: null }),
  };
  const outcome = await previewProposalLines(
    {
      supabase: client as never,
      companyId: "company-1",
      log: console as never,
    },
    request,
  );
  return outcome.ok
    ? { ok: true, lines: outcome.lines }
    : { ok: false, code: outcome.code };
}

/** The accounts a momsdeklaration ruta reads. */
export function vatAccountTableKeys(): string[] {
  return Object.keys(VAT_ACCOUNT_TABLE);
}

/** skatteverketSettledByInvoice, its Map as an object. */
export function settledByInvoiceCase(
  invoices: (SkatteverketShareInvoice & {
    id: string;
    payout_items?: PayoutItemFact[] | null;
  })[],
  asOfDate?: string,
): Record<string, number> {
  return Object.fromEntries(skatteverketSettledByInvoice(invoices, asOfDate));
}

/** getBoxForAccount over every account of VAT_ACCOUNT_TABLE. */
export function vatBoxes(): Record<string, string | null> {
  return Object.fromEntries(
    Object.keys(VAT_ACCOUNT_TABLE).map((a) => [a, getBoxForAccount(a) ?? null]),
  );
}

export function accountConflictCase(
  accounts: string[],
  chart: Parameters<typeof chartVatTreatmentsOf>[0],
): unknown {
  return supplierInvoiceReverseChargeAccountConflict(
    accounts.map((account_number) => ({ account_number })),
    chartVatTreatmentsOf(chart),
  );
}
