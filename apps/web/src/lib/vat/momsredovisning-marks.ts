/**
 * Web copy of the shape GET /reports/vat-declaration/not-momsredovisning answers, from Accounted's
 * src/lib/vat/momsredovisning-marks.ts (vat.api.02). The API's port is api/vat/momsredovisning_marks.py.
 */
export interface MarkedMomsredovisningEntry {
  journal_entry_id: string;
  voucher_series: string | null;
  voucher_number: number | null;
  entry_date: string;
}
