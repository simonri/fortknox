import type { TemplateGroup } from "@/lib/bookkeeping/template-groups";
import type {
  EntityType,
  RiskLevel,
  TransactionCategory,
  VatTreatment,
} from "@/types";

/**
 * Copy of Accounted's src/lib/bookkeeping/booking-templates.ts, in part: the BookingTemplate shape, which the browser
 * needs to type a static catalog template a picker hands over (TemplateBookDialog, bookkeeping.web.01). The catalogue
 * and its mapping builders are the API's (services/api/src/api/bookkeeping/booking_templates.py); TemplateGroup is
 * spelled once, in template-groups.ts.
 */

export interface BookingTemplate {
  id: string;
  name_sv: string;
  name_en: string;
  group: TemplateGroup;
  direction: "expense" | "income" | "transfer";
  /** `all`, one legal form, or a list of forms the template is valid for. */
  entity_applicability: "all" | EntityType | readonly EntityType[];
  debit_account: string;
  credit_account: string;
  debit_account_ab?: string;
  credit_account_ab?: string;
  vat_treatment: VatTreatment | null;
  vat_rate: number;
  deductibility: "full" | "non_deductible" | "conditional";
  deductibility_note_sv?: string;
  special_rules_sv?: string;
  mcc_codes: number[];
  keywords: string[];
  risk_level: RiskLevel;
  requires_review: boolean;
  impact_score: number;
  auto_match_confidence: number;
  default_private: boolean;
  fallback_category: TransactionCategory;
  description_sv: string;
  common: boolean;
  requires_vat_registration_data?: boolean;
  /**
   * Supplier-type hint for reverse-charge bookings. Determines which 44xx/45xx
   * basbelopp account is emitted alongside the 2645/2614 fiktiv-moms pair so
   * Skatteverket's momsdeklaration rutor 20-24 line up with rutor 30-32
   * (felkod FK004 if absent). Default 'eu_business' when unset.
   */
  reverse_charge_supplier_type?:
    | "eu_business"
    | "non_eu_business"
    | "swedish_business";
}
