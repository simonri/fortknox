/**
 * Oracle for bookkeeping.api.06's early ports of the dialog proposals: proposeSendLines
 * (lib/bookkeeping/propose-send-lines.ts) and proposePaymentLines / resolveInvoicePaymentSourceType
 * (lib/bookkeeping/propose-payment-lines.ts). The input objects are passed as they are; `undefined` options are
 * recorded as null and dropped here. A proposal that throws is recorded as the throw.
 * Recorded by docs/port/tools/parity/record_bookkeeping_propose_lines.py.
 */

import {
  type ProposePaymentLinesInput,
  proposePaymentLines,
  resolveInvoicePaymentSourceType,
} from "@/lib/bookkeeping/propose-payment-lines";
import {
  type ProposeSendLinesInput,
  proposeSendLines,
} from "@/lib/bookkeeping/propose-send-lines";

function dropNulls<T extends object>(input: T): T {
  return Object.fromEntries(
    Object.entries(input).filter(([, v]) => v !== null),
  ) as T;
}

export function send(input: ProposeSendLinesInput): unknown {
  return proposeSendLines(input);
}

export function payment(input: ProposePaymentLinesInput): unknown {
  return proposePaymentLines(dropNulls(input));
}

export function sourceType(
  invoiceAlreadyBooked: boolean,
  accountingMethod: "accrual" | "cash",
): unknown {
  return resolveInvoicePaymentSourceType({
    invoiceAlreadyBooked,
    accountingMethod,
  });
}
