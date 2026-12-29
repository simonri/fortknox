// Port of Accounted's src/lib/bolaget/owner-tax/types.ts: the enums the pickers read. Web copy (services/api has api/corporate/owner_tax/types.py).

/** A loan, or security the company gave for the party's debt (ABL 21:3). */
export type LoanKind = "loan" | "security";

/** lends: the company lends to (or secures for) the party; borrows: the party lends to the company. */
export type LoanDirection = "lends" | "borrows";

/**
 * What the registers cannot tell about the party: an insider in another
 * company of the group, a spouse, cohabitant or relative of an insider, or a
 * legal person an insider controls (ABL 21:1).
 */
export const LOAN_RELATIONS = [
  "none",
  "group_insider",
  "related_person",
  "controlled_entity",
] as const;
export type LoanRelation = (typeof LOAN_RELATIONS)[number];

/** The låneförbud exception a loan is granted under (ABL 21:2 and 21:8). */
export const LOAN_EXCEPTIONS = [
  "none",
  "group_company",
  "business_loan",
  "dispensation",
] as const;
export type LoanException = (typeof LOAN_EXCEPTIONS)[number];

export type LoanStatus = "active" | "repaid" | "cancelled";

/** The BAS 2026 accounts an owner loan is booked on, long and short term. */
export const DEFAULT_LOAN_ACCOUNTS: Record<
  LoanDirection,
  { long: string; short: string }
> = {
  lends: { long: "1360", short: "1685" },
  borrows: { long: "2393", short: "2893" },
};
