/**
 * Web copy of the types of Accounted's src/lib/vat/rc-basis-supplier-default.ts (vat.api.02): where the
 * momsdeklaration's Korrigera starts a row's supplier type. The API answers it with each gap.
 */
import type { RcBasisGap } from "@/lib/reports/rc-basis-gaps";

/** A supplier type Korrigera may start on: never the Swedish one (see the file comment). */
export type RcBasisPreselectedSupplierType = "eu_business" | "non_eu_business";

export interface RcBasisSupplierDefault {
  supplierType: RcBasisPreselectedSupplierType;
  /** ISO 3166-1 alpha-2 the default was read from; null when only the supplier card's type said it. */
  country: string | null;
  source: "supplier_card" | "directory";
}

/** A worklist row as the gap list route answers it: the scan's row and where its picker starts. */
export type RcBasisGapWithDefault = RcBasisGap & {
  supplierDefault: RcBasisSupplierDefault | null;
};
