import { apiFetch } from "@/lib/extensions/api-fetch";

/**
 * The voucher_sequences read the settings voucher-series manager (VoucherSeriesManager) made with the browser
 * Supabase client (`.from('voucher_sequences').select('voucher_series, last_number, fiscal_period_id')
 * .eq('company_id', id).order('voucher_series')`).
 *
 * Fortknox: the browser has no database client, so the read goes through GET /bookkeeping/voucher-sequences, which
 * reads the active company (what RLS scoped the browser read to; the component passes the active company's id).
 * A failed read resolves to [] as the component's `data || []` did.
 */

export interface VoucherSequenceRow {
  voucher_series: string;
  last_number: number;
  fiscal_period_id: string;
}

export async function fetchVoucherSequences(
  _companyId: string,
): Promise<VoucherSequenceRow[]> {
  try {
    const res = await apiFetch("/bookkeeping/voucher-sequences");
    if (!res.ok) return [];
    const body = (await res.json()) as { data?: VoucherSequenceRow[] | null };
    return body.data ?? [];
  } catch {
    return [];
  }
}
