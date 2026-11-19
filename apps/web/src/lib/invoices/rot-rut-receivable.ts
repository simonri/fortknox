import { PortStub } from "@/lib/port-stub";

/**
 * Stub of Accounted's src/lib/invoices/rot-rut-receivable.ts (invoicing.api.11): getPayoutOreRounding, which
 * RotRutPayoutMatchDialog (banking.web.05, ported early by banking.web.02) calls to preview the öresavrundning a
 * payout that settles a begäran in full books. It read the begäran's 1513 receivable through supabase-js; the
 * owner ports the read to the API and replaces this. Until then it throws, and the dialog's preview catch shows no
 * rounding line (the settle route recomputes it at booking, as before). The signature drops the SupabaseClient.
 */
export interface PayoutOreRounding {
  rounding: number;
  invoiceCount: number;
}

export async function getPayoutOreRounding(
  _companyId: string,
  _request: { id: string; requested_total: number | string },
  _paidAmount: number,
): Promise<PayoutOreRounding> {
  throw new PortStub(
    "src/lib/invoices/rot-rut-receivable.ts:getPayoutOreRounding",
  );
}
