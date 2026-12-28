// The types of src/lib/reports/periodisk-sammanstallning.ts, web copy; the report itself is services/api/src/api/reports/periodisk_sammanstallning.py.
export type PsPeriodType = "monthly" | "quarterly";

export interface PsRow {
  country: string; // 2-char, EL for Grekland
  vatNumber: string; // normalized, no country prefix
  services: number; // typ 3 (account 3308), hela kronor
  goods: number; // typ 1 (account 3108)
  triangulation: number; // typ 2 (account 3107)
  customerId: string | null;
  customerName: string | null;
  hasBlockingIssue: boolean;
}

export type PsWarningCode =
  | "MISSING_COUNTRY"
  | "MISSING_VAT_NUMBER"
  | "VIES_UNVALIDATED"
  | "COUNTRY_PREFIX_MISMATCH"
  | "NON_EU_COUNTRY_ON_EU_ACCOUNT"
  | "CUSTOMER_NOT_FOUND"
  | "ZERO_NET_EXCLUDED"
  | "GOODS_SOLD_WITH_QUARTERLY_PERIOD"
  /** One verifikat linked to invoices of different customers: cannot be split per customer. */
  | "MIXED_CUSTOMER_SETTLEMENT"
  /** A posted EU sale the declaration counts but no invoice names a buyer for. */
  | "UNATTRIBUTED_EU_SALE"
  /** A bucket's total differs from the ruta the declaration counts for the same dates. */
  | "RUTA_DIFFERENCE";

export interface PsWarning {
  level: "error" | "warning";
  code: PsWarningCode;
  message: string;
  customerId?: string;
  customerName?: string;
  invoiceId?: string;
  /** The verifikat a MIXED_CUSTOMER_SETTLEMENT or UNATTRIBUTED_EU_SALE warning is about. */
  journalEntryId?: string;
  /** Its voucher label ("A66"). */
  voucher?: string;
  /** The momsdeklaration ruta an UNATTRIBUTED_EU_SALE or RUTA_DIFFERENCE is about. */
  ruta?: "35" | "38" | "39";
  /**
   * How the buyer is added for an UNATTRIBUTED_EU_SALE: register the customer
   * invoice against the verifikat (any currency its 151x lines carry), which
   * links it and files the sale under that customer's VAT number.
   */
  resolveWith?: "register_booked_invoice";
  amount?: number;
}

export interface PeriodiskSammanstallningReport {
  period: {
    type: PsPeriodType;
    year: number;
    period: number;
    start: string;
    end: string;
    label: string;
  };
  rows: PsRow[];
  warnings: PsWarning[];
  totals: {
    services: number;
    goods: number;
    triangulation: number;
    grand: number;
    rowCount: number;
  };
  reconciliation: {
    ruta39: number | null;
    ruta35: number | null;
    ruta38: number | null;
    matches: boolean | null;
    tolerance: number;
  };
}
