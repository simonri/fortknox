import { markPortStub } from "@/lib/port-stub";
import type { CreateJournalEntryLineInput } from "@/types";

/**
 * Web side of Accounted's src/lib/invoices/rot-rut-payout-recognition.ts, owned by invoicing.api.26: the part of a
 * begäran's payout that kontantmetoden books as revenue and moms instead of against 1513. RotRutPayoutMatchDialog
 * previews with it (banking.delta.05); the reads belong in the API, as getPayoutOreRounding's do
 * (rot-rut-receivable.ts). Until the API settles a payout this way too, the preview names 1513, which is what the
 * settle books.
 */
export interface PayoutRecognition {
  /** Kronor of the leg's amount the lines below carry (moms included). */
  amount: number;
  /** Credit lines: the deduction share's försäljning and utgående moms. */
  lines: CreateJournalEntryLineInput[];
  /** The invoices recognised, with what Skatteverket paid on each. */
  invoices: Array<{ invoiceId: string; paid: number }>;
}

export type PayoutRecognitionResult =
  | { ok: true; recognition: PayoutRecognition | null }
  | {
      ok: false;
      code: "ROT_RUT_SETTLE_DEDUCTION_SPLIT_UNKNOWN";
      details: Record<string, unknown>;
    }
  | { ok: false; error: unknown };

/** Does not throw: the dialog's catch would drop the öresavrundning it previews beside this. */
export async function getPayoutRecognition(
  _companyId: string,
  _request: { id: string; requested_total: number | string },
  _paidAmount: number,
  _paymentDate: string,
): Promise<PayoutRecognitionResult> {
  markPortStub(
    "src/lib/invoices/rot-rut-payout-recognition.ts:getPayoutRecognition",
  );
  return { ok: true, recognition: null };
}
