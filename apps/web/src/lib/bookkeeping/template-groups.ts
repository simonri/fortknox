import { PortStub } from "@/lib/port-stub";
import type {
  BookingTemplateCategory,
  BookingTemplateLibraryLine,
} from "@/types";

/**
 * Stub of Accounted's src/lib/bookkeeping/template-groups.ts (bookkeeping.api.08), which the settings booking
 * templates panel (BookingTemplatesPanel, tenancy.web.01) reads. TemplateGroup (booking-templates.ts) and
 * GROUP_LABEL_KEYS are owner-value stubs (RULINGS ruling 1), copied verbatim and pinned by
 * apps/web/src/lib/settings/owner-value-stubs.test.ts; libraryTemplateGroup throws until bookkeeping ports it. Row:
 * docs/port/manifest/stubs/tenancy.csv.
 */

/** booking-templates.ts TemplateGroup. */
export type TemplateGroup =
  | "premises"
  | "vehicle"
  | "it_software"
  | "office_supplies"
  | "marketing"
  | "travel"
  | "representation"
  | "insurance"
  | "professional_services"
  | "bank_finance"
  | "telecom"
  | "education"
  | "personnel"
  | "revenue"
  | "financial"
  | "private_transfers"
  | "equipment"
  | "goods"
  | "tax"
  | "closing";

/** i18n keys in the `tx_template_picker` namespace. */
export const GROUP_LABEL_KEYS: Record<TemplateGroup, string> = {
  premises: "group_premises",
  vehicle: "group_vehicle",
  it_software: "group_it_software",
  office_supplies: "group_office_supplies",
  goods: "group_goods",
  marketing: "group_marketing",
  travel: "group_travel",
  representation: "group_representation",
  insurance: "group_insurance",
  professional_services: "group_professional_services",
  bank_finance: "group_bank_finance",
  telecom: "group_telecom",
  education: "group_education",
  personnel: "group_personnel",
  revenue: "group_revenue",
  financial: "group_financial",
  tax: "group_tax",
  closing: "group_closing",
  private_transfers: "group_private_transfers",
  equipment: "group_equipment",
};

export function deriveLibraryCategory(
  _lines: BookingTemplateLibraryLine[],
): BookingTemplateCategory {
  throw new PortStub(
    "src/lib/bookkeeping/template-groups.ts:deriveLibraryCategory",
  );
}

export function libraryTemplateGroup(_t: {
  category: BookingTemplateCategory;
  lines: BookingTemplateLibraryLine[];
}): TemplateGroup {
  throw new PortStub(
    "src/lib/bookkeeping/template-groups.ts:libraryTemplateGroup",
  );
}
