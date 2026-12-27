/**
 * Web copy of Accounted's src/lib/reports/vat-declaration-checks.ts (reports.api.08), in part, with the TS bodies: the
 * finding's shape, its codes, the review mark, and the one rule lib/vat/check-reviews.ts reads. The checks themselves
 * come with VatDeclarationView, which runs them in the browser.
 */
import type { VatDeclarationRutor } from "@/types";

export type VatDeclarationCheckStatus = "ERROR" | "WARNING";

export interface VatDeclarationCheck {
  /** Stable identifier so the UI can render specific guidance per rule. */
  code:
    | "RC_BASIS_MISSING"
    | "RC_OUTPUT_MISSING"
    | "RC_INPUT_VAT_MISMATCH"
    | "SUMMA_MOMS_DRIFT"
    | "TAXABLE_SALES_WITHOUT_OUTPUT"
    | "IMPORT_BASE_WITHOUT_OUTPUT"
    | "IMPORT_OUTPUT_WITHOUT_BASE"
    | "OUTPUT_VAT_WITHOUT_SALES_BASE"
    | "SALES_OUTPUT_VAT_SHORTFALL"
    | "REVENUE_ACCOUNT_WITHOUT_RUTA"
    | "VAT_ACCOUNT_WITHOUT_RUTA"
    | "KONTANTMETOD_CUTOFF_INCOMPLETE"
    | "LEGACY_KONTANTMETOD_VANDNING";
  status: VatDeclarationCheckStatus;
  /** Swedish user-facing message; safe to render directly in the UI. */
  message: string;
  /** The figures and the rule behind the message, for whoever wants them; the UI keeps it behind a "?". */
  detail?: string;
  /** Optional rutor that the user should investigate. */
  rutor?: Array<keyof VatDeclarationRutor>;
  /**
   * Set when the moms side of a pair is booked but holds öre only, so it files
   * as 0 kr and the pair check (FK001, FK003, FK005) refuses the declaration:
   * the books are not missing anything and no verifikat is to be corrected.
   * Readers that add their own advice to a finding (the close check's hint)
   * must not send the user to the ledger for it (crm#1822).
   */
  belowOneKrona?: true;
  /**
   * Set only on a WARNING a person has reviewed for this period while its
   * figures still match the review (applyVatCheckReviews,
   * src/lib/vat/check-reviews.ts). Never set on an ERROR.
   */
  review?: VatCheckReviewMark;
}

/** Every finding code, for validating a code that arrives over the wire (a review names one). */
export const VAT_DECLARATION_CHECK_CODES = [
  "RC_BASIS_MISSING",
  "RC_OUTPUT_MISSING",
  "RC_INPUT_VAT_MISMATCH",
  "SUMMA_MOMS_DRIFT",
  "TAXABLE_SALES_WITHOUT_OUTPUT",
  "IMPORT_BASE_WITHOUT_OUTPUT",
  "IMPORT_OUTPUT_WITHOUT_BASE",
  "OUTPUT_VAT_WITHOUT_SALES_BASE",
  "SALES_OUTPUT_VAT_SHORTFALL",
  "REVENUE_ACCOUNT_WITHOUT_RUTA",
  "VAT_ACCOUNT_WITHOUT_RUTA",
] as const satisfies ReadonlyArray<VatDeclarationCheck["code"]>;

/** Who accepted a WARNING for the period, when, and why. */
export interface VatCheckReviewMark {
  reviewed_at: string;
  /** auth user id of the person who marked it, or who approved the agent's proposal. */
  reviewed_by: string;
  /** Display name or e-mail, when the reader could resolve it. */
  reviewed_by_label?: string | null;
  note: string | null;
  /** web: marked in the momsdeklaration view; agent: an approved gnubok_mark_vat_check_reviewed. */
  source: "web" | "agent";
}

/**
 * Self-assessed utgående moms (rutor 30-32, 60-62) with no deductible input
 * VAT in the period at all (ruta 48 zero). With full avdragsrätt that is never
 * right, and the close check escalates RC_INPUT_VAT_MISMATCH to a blocker in
 * exactly this case, so such a finding is not one a review may quiet.
 */
export function selfAssessedVatWithoutAnyInputVat(
  rutor: VatDeclarationRutor,
): boolean {
  const eps = 0.5;
  const selfAssessed =
    rutor.ruta30 +
    rutor.ruta31 +
    rutor.ruta32 +
    rutor.ruta60 +
    rutor.ruta61 +
    rutor.ruta62;
  return selfAssessed > eps && rutor.ruta48 <= eps;
}
