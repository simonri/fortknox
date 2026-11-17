import { PortStub } from "@/lib/port-stub";

/**
 * Stub of Accounted's src/lib/vat/account-vat-treatment.ts (vat.api.01): the AccountVatTreatment type only, which the
 * import mapping types and the migration wizard (integrations_core.web.02) read. The vat module ports the file
 * (ACCOUNT_VAT_TREATMENTS, from which the union is derived, and the ruta mappings) and keeps this union.
 */
export type AccountVatTreatment =
  | "standard_25"
  | "reduced_12"
  | "reduced_6"
  | "exempt"
  | "reverse_charge_domestic"
  | "reverse_charge_eu_goods"
  | "reverse_charge_eu_services"
  | "reverse_charge_non_eu_services"
  | "export_goods"
  | "export_services"
  | "vmb"
  | "rental_voluntary"
  | "oss"
  | "triangulation_eu_goods"
  | "own_use"
  | "import_goods";

/** account-vat-treatment.ts AccountVatRate. */
export type AccountVatRate = 0 | 0.06 | 0.12 | 0.25 | null;

/**
 * Stubs of the class filters and the default rate, which AccountVatTreatmentSelect and AddAccountDialog (bookkeeping,
 * ported early by bookkeeping.web.01) call; they throw until vat ports the file. Row: docs/port/manifest/stubs/bookkeeping.csv.
 */
export function isVatTreatmentAllowedForAccountClass(
  _treatment: AccountVatTreatment,
  _accountClass: number,
): boolean {
  throw new PortStub(
    "src/lib/vat/account-vat-treatment.ts:isVatTreatmentAllowedForAccountClass",
  );
}

export function vatTreatmentsForAccountClass(
  _accountClass: number | null,
): AccountVatTreatment[] {
  throw new PortStub(
    "src/lib/vat/account-vat-treatment.ts:vatTreatmentsForAccountClass",
  );
}

export function defaultRateForVatTreatment(
  _treatment: AccountVatTreatment,
  _accountClass: number,
): AccountVatRate {
  throw new PortStub(
    "src/lib/vat/account-vat-treatment.ts:defaultRateForVatTreatment",
  );
}
