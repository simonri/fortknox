// The part of Accounted's src/lib/collections/eligibility.ts the web reads: the codes of the checks. The rules are
// api.invoices.collections_eligibility's.

export type EligibilityBlockCode =
  | "elig_not_invoice"
  | "elig_credit_note"
  | "elig_credit_draft"
  | "elig_credited"
  | "elig_not_sent"
  | "elig_paid"
  | "elig_not_overdue"
  | "elig_currency"
  | "elig_foreign"
  | "elig_private_unsupported"
  | "elig_below_minimum"
  | "elig_open_case"
  | "elig_collected_unbooked"
  | "elig_time_barred"
  | "elig_rot_rut_reclaimed"
  | "elig_minor"
  | "debtor_missing_customer"
  | "debtor_missing_address"
  | "debtor_missing_org_number"
  | "debtor_invalid_org_number"
  | "debtor_excluded";

export interface EligibilityBlock {
  code: EligibilityBlockCode;
  /** Values the sentence needs (amount, fields). */
  params?: Record<string, string | number>;
}

/** Things the dialog shows without stopping the handover. */
export type EligibilityHintCode =
  | "debtor_missing_personal_number"
  | "debtor_invalid_personal_number";
