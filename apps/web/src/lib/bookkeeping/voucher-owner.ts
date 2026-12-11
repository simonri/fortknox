/**
 * The types of Accounted's src/lib/core/bookkeeping/voucher-owner.ts (bookkeeping.api.17; the resolver is a server
 * module), copied for the verifikat page and OwnedVoucherActionDialog (bookkeeping.delta.01): which object owns a
 * verifikat, and what to do there instead, as GET /bookkeeping/journal-entries/{id} answers it.
 */

export type VoucherOwnerKind =
  | "invoice"
  | "credit_note"
  | "supplier_invoice"
  | "supplier_credit_note"
  | "accrual_schedule"
  | "asset"
  | "salary_run";

export type VoucherOwnerAction =
  | "credit_invoice"
  | "open_invoice"
  | "credit_supplier_invoice"
  | "open_supplier_invoice"
  | "open_accrual"
  | "open_asset"
  | "open_salary_run";

export interface VoucherOwner {
  kind: VoucherOwnerKind;
  /** The owner's id, of the table `kind` names (polymorphic, like a journal entry's source_id). */
  owner_id: string;
  /**
   * What the owner is known by: the invoice or supplier invoice number, the
   * payroll period (YYYY-MM), the asset's name, the periodisering's text.
   * Null when it has none (a supplier invoice stored without a number).
   */
  label: string | null;
  /** The owner's own page in the dashboard. */
  href: string;
  action: VoucherOwnerAction;
  /** Where `action` is done: the credit flow for a Kreditera, else the owner's page. */
  action_href: string;
  /** The MCP tool that does the action for an agent, when there is one. */
  tool: string | null;
  /** One sentence for an API caller or agent: whose verifikat this is and what to do there. */
  hint_sv: string;
  hint_en: string;
}
