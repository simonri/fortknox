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

/**
 * The source types an owner books, and where the owner is found: the
 * voucher's own source_id (the engine writes the owner's id there), or the
 * register row whose foreign key points at the voucher (the voucher carries
 * no owner id: a depreciation is booked as 'year_end', an asset disposal as
 * 'system', beside year-end and system entries that have no owner).
 *
 * Fortknox: VOUCHER_OWNER_SOURCES and mayHaveVoucherOwner copied at the f55bc8614 pin by bookkeeping.delta.06 for
 * JournalEntryList (bookkeeping.api.17 owns the file).
 */
export const VOUCHER_OWNER_SOURCES: Readonly<
  Record<
    string,
    {
      kind: VoucherOwnerKind;
      via: "source_id" | "depreciation_schedules" | "asset_disposal";
    }
  >
> = Object.freeze({
  invoice_created: { kind: "invoice", via: "source_id" },
  credit_note: { kind: "credit_note", via: "source_id" },
  supplier_invoice_registered: { kind: "supplier_invoice", via: "source_id" },
  supplier_credit_note: { kind: "supplier_credit_note", via: "source_id" },
  accrual: { kind: "accrual_schedule", via: "source_id" },
  salary_payment: { kind: "salary_run", via: "source_id" },
  year_end: { kind: "asset", via: "depreciation_schedules" },
  system: { kind: "asset", via: "asset_disposal" },
});

/**
 * Whether a verifikat of this source type can have an owner at all, so a
 * list asks only for those: the owned source types and the storno and
 * correction rows that inherit their root's owner.
 */
export function mayHaveVoucherOwner(
  sourceType: string | null | undefined,
): boolean {
  if (!sourceType) return false;
  return (
    sourceType in VOUCHER_OWNER_SOURCES ||
    sourceType === "storno" ||
    sourceType === "correction"
  );
}
