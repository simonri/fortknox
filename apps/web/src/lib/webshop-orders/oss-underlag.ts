/**
 * The answer of GET /webshop-orders/oss-underlag, types only: src/lib/webshop-orders/oss-underlag.ts at the pin
 * (webshops.api.08), copied ahead for OssUnderlagView (docs/port/manifest/stubs/reports.csv). The API generates it.
 */
import type { OssAccountKind } from "@/lib/vat/oss-accounts";

/** OperationWarning of src/lib/operations/types.ts. */
interface OperationWarning {
  code: string;
  message_sv: string;
  message_en: string;
}

export interface OssQuarterRef {
  year: number;
  quarter: number;
}

export interface OssUnderlagRow {
  country: string;
  /** Percent, e.g. 19 or 25.5. */
  vat_rate: number;
  /** Null while an ECB rate the row needs is missing. */
  net_eur: number | null;
  vat_eur: number | null;
  net_sek: number;
  vat_sek: number;
  /** Order and refund rows behind the figure. */
  order_count: number;
  /** Verifikat behind the figure that book no order and were placed by their accounts. */
  voucher_count: number;
  /**
   * The VAT those verifikat book is not the row's rate of the sales they
   * book: a wrong rate on the account, a wrong VAT amount, or VAT booked on
   * an account that is not an OSS VAT account. False for a row of orders only.
   */
  rate_mismatch: boolean;
}

export interface OssUnderlagCorrection {
  country: string;
  /** The quarter the corrected sale was declared in. */
  period: OssQuarterRef & { label: string };
  /** Negative for a refund. Null while an ECB rate is missing. */
  vat_eur: number | null;
  vat_sek: number;
  refund_count: number;
  /** Stornos and rättelser of that quarter's verifikat, placed by their accounts. */
  voucher_count: number;
}

export interface OssEuroRate {
  currency: string;
  /** The day the rate is for: the last day of the quarter. */
  for_date: string;
  /** Units of the currency per euro; null when the ECB has none (yet) or could not be reached. */
  rate: number | null;
  /** The ECB publication day used (for_date, or its next day of publication). */
  rate_date: string | null;
  unavailable: boolean;
}

/** A verifikat on an OSS account, with what it books there. */
export interface OssUnaccountedVoucher {
  journal_entry_id: string;
  voucher_series: string | null;
  voucher_number: number;
  entry_date: string;
  description: string;
  /** Credit minus debit on the OSS revenue accounts. */
  net_sek: number;
  /** Credit minus debit on the OSS VAT accounts. */
  vat_sek: number;
}

/** An OSS account and the country it names, for the reader who sets it. */
export interface OssAccount {
  account_number: string;
  account_name: string;
  kind: OssAccountKind;
  /** The country the account names, or null. A VAT account may name 'EU': every EU country. */
  country: string | null;
  /** Percent. Sales accounts only. */
  vat_rate: number | null;
  /** What the account's name states, for an account that names no country yet. */
  suggested_country: string | null;
  suggested_vat_rate: number | null;
  /** A verifikat of the quarter is outside the underlag because this account names no country. */
  blocks_vouchers: boolean;
}

export interface OssUnderlagWarning extends OperationWarning {
  order_numbers: string[];
}

export interface OssUnderlag {
  period: OssQuarterRef & {
    start: string;
    end: string;
    label: string;
    deadline: string;
  };
  rows: OssUnderlagRow[];
  corrections: OssUnderlagCorrection[];
  totals: {
    net_eur: number | null;
    vat_eur: number | null;
    corrections_vat_eur: number | null;
    net_sek: number;
    vat_sek: number;
    corrections_vat_sek: number;
  };
  rates: OssEuroRate[];
  /** The quarter's movement on the OSS VAT accounts, the figure the underlag reconciles to. */
  ledger_vat_sek: number;
  /** Verifikat on OSS accounts in no row: no order behind them and no country on their accounts. */
  unaccounted: OssUnaccountedVoucher[];
  /**
   * Verifikat placed by their accounts that take sales off the quarter: a
   * refund booked as a verifikat of its own. They are in the rows. One that
   * belongs to an earlier quarter is a correction of that quarter instead.
   */
  refund_vouchers: OssUnaccountedVoucher[];
  /**
   * The accounts that name a country, the sales accounts a verifikat in
   * `unaccounted` waits for, and the VAT accounts whose name states a country.
   */
  accounts: OssAccount[];
  warnings: OssUnderlagWarning[];
  /**
   * Nothing to declare: Skatteverket still wants a declaration (a nil
   * return). True only when nothing says otherwise: no row, no correction,
   * no entry in `unaccounted`, no order missing (`warnings`) and no VAT
   * movement on the OSS accounts. Empty rows with this false is an underlag
   * with a gap, not a quarter without sales.
   */
  nil_return: boolean;
}
