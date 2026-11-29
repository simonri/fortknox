import { apiFetch } from "@/lib/extensions/api-fetch";

/**
 * Web side of Accounted's src/lib/invoices/rot-rut-receivable.ts getPayoutOreRounding (invoicing.api.11), which
 * RotRutPayoutMatchDialog calls to preview the öresavrundning a payout that settles a begäran in full books. It read
 * the begäran's 1513 receivable through supabase-js; the read now runs in the API (GET
 * /rot-rut/payout-requests/{id}/ore-rounding, over api.invoices.rot_rut_receivable.get_payout_ore_rounding), which
 * reads the begäran's requested_total from the active company. A failed read rejects, as a failed supabase-js read
 * threw in getRequestReceivable; the dialog's preview catch then shows no rounding line. The signature drops the
 * SupabaseClient.
 */
export interface PayoutOreRounding {
  rounding: number;
  invoiceCount: number;
}

export async function getPayoutOreRounding(
  _companyId: string,
  request: { id: string; requested_total: number | string },
  paidAmount: number,
): Promise<PayoutOreRounding> {
  const params = new URLSearchParams({ paid_amount: String(paidAmount) });
  const res = await apiFetch(
    `/rot-rut/payout-requests/${encodeURIComponent(request.id)}/ore-rounding?${params.toString()}`,
  );
  const body = (await res.json().catch(() => null)) as {
    data?: PayoutOreRounding;
  } | null;
  if (!res.ok || !body?.data) {
    throw new Error(
      `Failed to read the begäran's receivable: HTTP ${res.status}`,
    );
  }
  return body.data;
}
