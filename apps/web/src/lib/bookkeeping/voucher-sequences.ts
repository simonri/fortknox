import { PortStub } from "@/lib/port-stub";

/**
 * Stub of the voucher_sequences read the settings voucher-series manager (VoucherSeriesManager, tenancy.web.01) made
 * with the browser Supabase client (`.from('voucher_sequences').select('voucher_series, last_number,
 * fiscal_period_id').eq('company_id', id).order('voucher_series')`). bookkeeping owns the table and replaces this with
 * a read over its API. Row: docs/port/manifest/stubs/tenancy.csv.
 */

export interface VoucherSequenceRow {
  voucher_series: string;
  last_number: number;
  fiscal_period_id: string;
}

export async function fetchVoucherSequences(
  _companyId: string,
): Promise<VoucherSequenceRow[]> {
  throw new PortStub(
    "src/components/settings/VoucherSeriesManager.tsx:voucher_sequences read",
  );
}
