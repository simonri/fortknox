/**
 * Web copy, in part, of Accounted's src/lib/invoices/rot-rut-link-voucher.ts (invoicing; the API's port is
 * services/api/src/api/invoices/rot_rut_link_voucher.py): the candidate shape GET
 * /rot-rut/payout-requests/{id}/link-voucher answers, copied verbatim by invoicing.web.05 for RotRutLinkVoucherDialog.
 */

export interface RotRutPayoutVoucherCandidate {
  journal_entry_id: string;
  entry_date: string;
  voucher_series: string;
  voucher_number: number;
  description: string | null;
  /** Net debit on 19xx: what reached the bank. */
  bank_amount: number;
  /** Net credit on 1513: the receivable the voucher clears. */
  receivable_credit: number;
  /**
   * Kontantmetoden's two steps: the net credit on revenue and utgående moms
   * the voucher books as Skatteverket's share instead of 1513. 0 otherwise.
   */
  share_credit: number;
}
