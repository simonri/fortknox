// Web copy of Accounted's src/lib/webshop-orders/country-rule-checks.ts (webshops.api.07), in part: the problems a refused
// save answers with, which CountryAccountRulesForm shows. The checks are the server's.
import type { MomsBox } from "@/lib/vat/moms-box-mapping";

export type CountryRuleProblemCode =
  | "platform_unsupported"
  | "country_invalid"
  | "country_sweden"
  | "duplicate"
  | "swedish_outside_eu"
  | "swedish_rate"
  | "swedish_revenue_zero_rate"
  | "swedish_revenue_vat_code"
  | "account_unknown"
  | "revenue_account_class"
  | "revenue_counts_as_swedish"
  | "revenue_in_declaration"
  | "revenue_swedish_vat_on_eu"
  | "revenue_box_wrong_region"
  | "vat_account_required"
  | "vat_account_class"
  | "vat_account_in_declaration";

export interface CountryRuleProblem {
  /** Index of the rule in the submitted array. */
  index: number;
  field: "country" | "vat_rate" | "revenue_account" | "vat_account";
  code: CountryRuleProblemCode;
  account?: string;
  box?: MomsBox;
}
