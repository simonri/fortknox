import { apiFetch } from "@/lib/extensions/api-fetch";
import type { CreateJournalEntryLineInput } from "@/types";

/**
 * Web side of Accounted's src/lib/invoices/rot-rut-payout-recognition.ts getPayoutRecognition (invoicing.api.26): the
 * part of a begäran's payout that kontantmetoden books as revenue and moms instead of against 1513, which
 * RotRutPayoutMatchDialog previews. It read the begäran over supabase-js; the read now runs in the API (GET
 * /rot-rut/payout-requests/{id}/recognition), over the same function the settle books with.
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

const SPLIT_UNKNOWN = "ROT_RUT_SETTLE_DEDUCTION_SPLIT_UNKNOWN";

/** Does not throw: the dialog's catch would drop the öresavrundning it previews beside this. */
export async function getPayoutRecognition(
  _companyId: string,
  request: { id: string; requested_total: number | string },
  paidAmount: number,
  paymentDate: string,
): Promise<PayoutRecognitionResult> {
  try {
    const params = new URLSearchParams({
      paid_amount: String(paidAmount),
      payment_date: paymentDate,
    });
    const res = await apiFetch(
      `/rot-rut/payout-requests/${encodeURIComponent(request.id)}/recognition?${params.toString()}`,
    );
    const body = (await res.json().catch(() => null)) as {
      data?: { recognition: PayoutRecognition | null };
      error?: { code?: string; details?: Record<string, unknown> };
    } | null;
    if (res.ok && body?.data) {
      return { ok: true, recognition: body.data.recognition };
    }
    if (body?.error?.code === SPLIT_UNKNOWN) {
      return {
        ok: false,
        code: SPLIT_UNKNOWN,
        details: body.error.details ?? {},
      };
    }
    return {
      ok: false,
      error: new Error(
        `Failed to read the payout's recognition: HTTP ${res.status}`,
      ),
    };
  } catch (error) {
    return { ok: false, error };
  }
}
