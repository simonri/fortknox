/**
 * The part of Accounted's src/types/index.ts (platform, platform.api.07) that the browser imports, copied under the
 * web-copy rule as the TS wrote it. A type lands here the first time a web chunk needs it (integrations_core.web.03:
 * the inbox dialogs and the custom-domain settings).
 */

// Entity types (legal forms). Every form-dependent fact lives in one profile
// per form under lib/company/forms/ (docs/LEGAL-FORMS.md); call sites read a
// capability through lib/company/entity-type.ts and never compare the form to
// a string. Adding a member here fails compilation until the profile exists.
export type EntityType =
  | "enskild_firma"
  | "aktiebolag"
  | "ideell_forening"
  | "ekonomisk_forening";

// VAT treatment
export type VatTreatment =
  | "standard_25" // 25% Swedish VAT
  | "reduced_12" // 12% reduced rate
  | "reduced_6" // 6% reduced rate
  | "reverse_charge" // EU reverse charge (0%)
  | "export" // Non-EU export (0%)
  | "exempt"; // VAT exempt

// Accounting method (bokföringsmetod)
export type AccountingMethod = "accrual" | "cash";

// Currency types
/**
 * Currencies the app can book. Single source for every TS list: the Zod
 * schema, the form dropdowns, the MCP tool schemas and the Riksbanken series
 * map all derive from this tuple. Must match the seed of public.currencies
 * (supabase/migrations) and the SERIES_IDS map in lib/currency/riksbanken.ts;
 * lib/currency/__tests__/currencies.test.ts pins both.
 */
export const CURRENCIES = [
  "SEK",
  "EUR",
  "USD",
  "GBP",
  "NOK",
  "DKK",
  "CHF",
] as const;
export type Currency = (typeof CURRENCIES)[number];
/** Currencies that need an exchange rate to reach SEK. */
export const FOREIGN_CURRENCIES: readonly Currency[] = CURRENCIES.filter(
  (c) => c !== "SEK",
);

// Backed by the cash_accounts table; bank_connections.accounts_data remains
// the source for PSD2 sync metadata + UI display until a follow-up migration
// drops it 30 days after this PR.
export type CashAccountSource = "enable_banking" | "manual" | "sie_import";

/**
 * What a customer pays to. Lives on cash_accounts (migration 20260904010000)
 * and is the single source for the payee printed on customer invoices; the
 * per-currency map on company_settings is a trigger-maintained mirror of the
 * default account per currency.
 */
export interface CashAccountPayeeFields {
  // The bank name printed with the payment details. Not the bank the account
  // belongs to: that is bank_connections.bank_name, read through
  // lib/cash-accounts/labels.ts. A backfill or an admin may put a payee on
  // another account than the one it names.
  bank_name: string | null;
  clearing_number: string | null;
  account_number: string | null;
  bankgiro: string | null;
  plusgiro: string | null;
  swish: string | null;
  iban: string | null;
  bic: string | null;
  bank_code: string | null;
  foreign_account_number: string | null;
}

export interface CashAccount extends CashAccountPayeeFields {
  id: string;
  company_id: string;
  bank_connection_id: string | null;
  external_uid: string | null; // PSD2 StoredAccount.uid
  // Raw BBAN from the bank connection (Swedish: clearing + account number,
  // no separator). Prefill only; clearing_number/account_number print.
  bban: string | null;
  // The IBAN printed on customer invoices. Separate from `iban` (the bank's
  // identity of the account, written by every sync and used to re-pair on
  // reconnect) so a sync never rewrites an invoice instruction.
  payee_iban: string | null;
  // True when the account may be printed as the payee on customer invoices.
  invoice_payee: boolean;
  name: string | null;
  currency: string; // 3-char ISO; broader than Currency union to
  // tolerate future currencies without DB-driven enum drift
  ledger_account: string;
  balance: number | null;
  available_balance: number | null;
  balance_updated_at: string | null;
  enabled: boolean;
  is_primary: boolean;
  source: CashAccountSource;
  // Optional verifikationsserie (single letter) for entries booked from this
  // account. null = follow company_settings.default_voucher_series_per_source_type.
  // See 20260902121420_cash_accounts_voucher_series.sql.
  voucher_series: string | null;
  created_at: string;
  updated_at: string;
}

// Booking template library categories
export type BookingTemplateCategory =
  | "eu_trade"
  | "tax_account"
  | "private_transfer"
  | "salary"
  | "representation"
  | "year_end"
  | "vat"
  | "financial"
  | "other";

// Booking template library line
export interface BookingTemplateLibraryLine {
  account: string;
  label: string;
  side: "debit" | "credit";
  type: "business" | "vat" | "settlement";
  ratio?: number;
  vat_rate?: number;
}

// Booking template library entry (system, team, or company-scoped)
export interface BookingTemplateLibrary {
  id: string;
  company_id: string | null;
  team_id: string | null;
  created_by: string | null;
  name: string;
  description: string;
  category: BookingTemplateCategory;
  entity_type: "all" | EntityType;
  lines: BookingTemplateLibraryLine[];
  is_system: boolean;
  is_active: boolean;
  created_at: string;
  updated_at: string;
}

export type InboxItemSource =
  | "email"
  | "upload"
  | "whatsapp"
  | "mail_hunt"
  | "peppol";

export type CompanyInboundDomainStatus = "pending" | "verified" | "failed";

// A DNS record the user must publish to verify their custom inbound domain
// (verbatim from the Resend domains API).
export interface InboundDomainDnsRecord {
  record: string;
  name: string;
  value: string;
  type: string;
  ttl: string;
  status: string;
  priority?: number;
}

export interface CompanyInboundDomain {
  id: string;
  company_id: string;
  domain: string;
  status: CompanyInboundDomainStatus;
  resend_domain_id: string | null;
  dns_records: InboundDomainDnsRecord[] | null;
  verified_at: string | null;
  last_checked_at: string | null;
  created_at: string;
  updated_at: string;
}

// Chat-sourced context attached to an inbox item. `raw_answer` + timestamps
// double as the Skatteverket representation documentation trail.
export interface InboxChannelContext {
  /**
   * Which intake wrote this. 'mail_hunt' rows carry the mail_* fields below;
   * everything else on this type belongs to the WhatsApp branch and is absent
   * on them.
   */
  channel: "whatsapp" | "mail_hunt" | "peppol";
  /** Set by lib/invoices/peppol-inbox-delivery.ts: provenance of a received e-invoice. */
  peppol_provider?: string | null;
  /** The provider's id for the received document (Qvalia integrationId). */
  peppol_document_id?: string | null;
  peppol_document_type?: "Invoice" | "CreditNote" | null;
  peppol_sender_endpoint?: string | null;
  /** Archived exact UBL XML, when the inbox document is a rendering (embedded PDF) instead. */
  peppol_xml_document_id?: string | null;
  /** Set by lib/receipt-hunt/ingest.ts: which mailbox the receipt came out of. */
  mail_mailbox?: string | null;
  mail_provider?: "gmail" | "microsoft" | null;
  mail_subject?: string | null;
  mail_from?: string | null;
  mail_received_at?: string | null;
  caption?: string | null;
  company_selected_via?:
    | "button"
    | "list"
    | "numbered"
    | "pin"
    | "default"
    | "single";
  representation?: {
    participants: { name: string; company: string | null }[];
    purpose: string | null;
    event_date: string | null;
    raw_answer: string;
    answered_at: string;
    /** True when the user answered `nej` (or the LLM read a denial): the
     *  receipt is NOT representation and the question is settled. */
    denied?: boolean;
  };
  user_note?: string | null;
  /** What the user actually typed when answering a context question, kept
   *  next to the LLM paraphrase in user_note. The paraphrase is what renders;
   *  this is the durable human answer, mirroring the representation branch
   *  (whatsapp_messages.body_text is purged at 90 days, so it is no trail). */
  context_answer?: {
    raw_answer: string;
    answered_at: string;
  };
  quality?: {
    resend_requested_at: string;
    resent?: boolean;
    /** Set on the OLD item when a re-sent, sharper file created a fresh item
     *  (WORM archive + anchored-doc invariant forbid swapping the document
     *  out from under the original). */
    superseded?: boolean;
  };
  pending_question?: {
    type: "representation" | "context" | "resend";
    asked_at: string;
    status: "open" | "answered" | "moved_to_app";
  };
}

// ── Invoice extraction (used by invoice-inbox extension and core utils) ──

export type ExtractedDocumentKind =
  | "receipt"
  | "supplier_invoice"
  | "credit_note"
  | "government_letter"
  | "other";
export type ExtractedPaymentMethod =
  | "card"
  | "swish"
  | "cash"
  | "invoice"
  | "other";
export type ExtractedMerchantCategory =
  | "restaurant"
  | "cafe"
  | "taxi"
  | "parking"
  | "fuel"
  | "grocery"
  | "hotel"
  | "other";
export type ExtractedLegibility = "good" | "partial" | "unreadable";

export interface InvoiceExtractionResult {
  // Classification fields (2026-08): optional because extractions stored
  // before they existed lack them. They route UI emphasis and clarifying
  // questions only: never bookings.
  documentKind?: ExtractedDocumentKind | null;
  merchantCategory?: ExtractedMerchantCategory | null;
  legibility?: ExtractedLegibility | null;
  purchaseTime?: string | null;
  payment?: {
    method: ExtractedPaymentMethod | null;
    cardLast4: string | null;
  } | null;
  supplier: {
    name: string | null;
    orgNumber: string | null;
    vatNumber: string | null;
    address: string | null;
    bankgiro: string | null;
    plusgiro: string | null;
    /** Payment details for a foreign supplier; read since 2026-09 so a betalfil can carry it. */
    iban?: string | null;
    bic?: string | null;
  };
  invoice: {
    invoiceNumber: string | null;
    invoiceDate: string | null;
    dueDate: string | null;
    paymentReference: string | null;
    currency: string;
    // Service/coverage window the invoice charges for: drives the
    // periodisering prefill. Optional: extractions from before the field
    // existed lack it.
    servicePeriodStart?: string | null;
    servicePeriodEnd?: string | null;
    // On a credit note: the number of the invoice it credits (ML 17 kap
    // 22 § requires the reference). Optional: older readings lack it.
    creditedInvoiceNumber?: string | null;
  };
  lineItems: ExtractedInvoiceLineItem[];
  totals: {
    subtotal: number | null;
    vatAmount: number | null;
    total: number | null;
    // Öresavrundning line on Swedish receipts; negative when rounded down.
    roundingAmount?: number | null;
  };
  vatBreakdown: VatBreakdownItem[];
  // Amounts visible on non-invoice documents (bankintyg, avtal, contracts)
  // with no invoice-style total. Matching hint only, never booked. Optional:
  // extractions from before the field existed lack it.
  prominentAmounts?: ProminentAmount[];
  // 'prominent' = totals.total was promoted from the document's single
  // prominent amount (promoteSingleProminentAmount), not read off an invoice.
  // Matching treats such a total as fallback-grade; cleared when a user edits
  // totals.total.
  totalSource?: "prominent" | null;
  confidence: number;
  suggestedTemplateId?: string;
  // Set by the caller (not the model) when a long PDF was sliced before
  // extraction: fields were read from `analyzed` of `total` pages (the first
  // pages plus the last, where totals usually sit).
  pages?: { total: number; analyzed: number };
}

export interface ExtractedInvoiceLineItem {
  description: string;
  quantity: number;
  unitPrice: number | null;
  lineTotal: number;
  vatRate: number | null;
  accountSuggestion: string | null;
  suggestedTemplateId?: string;
}

export interface VatBreakdownItem {
  rate: number;
  base: number;
  amount: number;
}

/** One amount printed on a non-invoice document, with the document's own label. */
export interface ProminentAmount {
  amount: number;
  label: string | null;
}
