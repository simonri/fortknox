import type { DocType } from "@/lib/documents/classify/taxonomy";

/**
 * What the web needs of Accounted's src/lib/documents/extract/schemas.ts: which fields each schema has, their kind and
 * whether they are required, so a record can show the primary ones first. The prompts, versions and JSON schemas stay
 * with the reader (api.documents.extract.schemas); schemas.test.ts holds both to the same Node recording.
 */
export type FieldKind =
  | "text"
  | "prose"
  | "amount"
  | "date"
  | "orgnr"
  | "int"
  | "percent"
  | "enum";

/** A field of a record, as GET /documents/{id}/extraction lists it. */
export interface FieldDef {
  name: string;
  kind: FieldKind;
  required?: boolean;
}

export interface ExtractionSchemaDef {
  schemaType: string;
  fields: FieldDef[];
}

const field = (name: string, kind: FieldKind): FieldDef => ({ name, kind });
const required = (name: string, kind: FieldKind): FieldDef => ({
  name,
  kind,
  required: true,
});

export const SCHEMAS: Record<string, ExtractionSchemaDef> = {
  "agreement.rental": {
    schemaType: "agreement.rental",
    fields: [
      required("landlord_name", "text"),
      field("landlord_org_number", "orgnr"),
      field("premises_address", "text"),
      required("monthly_rent", "amount"),
      field("rent_currency", "text"),
      field("rent_includes_vat", "enum"),
      required("starts_on", "date"),
      field("ends_on", "date"),
      field("notice_months", "int"),
      field("renewal_terms", "prose"),
      field("deposit_amount", "amount"),
      field("index_clause", "prose"),
      field("signed_on", "date"),
    ],
  },
  "agreement.lease": {
    schemaType: "agreement.lease",
    fields: [
      required("lessor_name", "text"),
      field("lessor_org_number", "orgnr"),
      required("object_description", "prose"),
      required("monthly_fee", "amount"),
      field("currency", "text"),
      field("term_months", "int"),
      field("starts_on", "date"),
      field("ends_on", "date"),
      field("residual_value", "amount"),
      field("first_payment", "amount"),
      field("interest_rate", "percent"),
      field("signed_on", "date"),
    ],
  },
  "agreement.loan": {
    schemaType: "agreement.loan",
    fields: [
      required("lender_name", "text"),
      field("lender_org_number", "orgnr"),
      required("principal", "amount"),
      field("currency", "text"),
      field("interest_rate", "percent"),
      field("interest_terms", "prose"),
      field("term_months", "int"),
      field("disbursed_on", "date"),
      field("maturity_on", "date"),
      field("amortisation_free_months", "int"),
      field("instalment_amount", "amount"),
      field("instalment_frequency", "prose"),
      field("security", "prose"),
      field("conversion_terms", "prose"),
      field("loan_number", "text"),
      field("signed_on", "date"),
    ],
  },
  "agreement.subscription": {
    schemaType: "agreement.subscription",
    fields: [
      required("provider_name", "text"),
      field("provider_org_number", "orgnr"),
      required("service_description", "prose"),
      field("fee_amount", "amount"),
      field("currency", "text"),
      field("fee_period", "enum"),
      field("starts_on", "date"),
      field("ends_on", "date"),
      field("notice_period", "prose"),
      field("auto_renewal", "enum"),
      field("signed_on", "date"),
    ],
  },
  "registration.bolagsverket": {
    schemaType: "registration.bolagsverket",
    fields: [
      required("org_number", "orgnr"),
      required("company_name", "text"),
      field("registered_office", "text"),
      field("postal_address", "text"),
      field("registration_date", "date"),
      field("share_capital", "amount"),
      field("share_count", "int"),
      field("board_members", "prose"),
      field("signatories_rule", "prose"),
      field("auditor", "text"),
      field("fiscal_year", "text"),
      field("business_description", "prose"),
      field("issued_on", "date"),
      field("case_number", "text"),
    ],
  },
  "decision.skatteverket": {
    schemaType: "decision.skatteverket",
    fields: [
      required("decision_type", "prose"),
      field("org_number", "orgnr"),
      field("decision_date", "date"),
      field("f_skatt", "enum"),
      field("f_skatt_from", "date"),
      field("vat_registered", "enum"),
      field("vat_from", "date"),
      field("vat_period", "prose"),
      field("vat_method", "prose"),
      field("employer_registered", "enum"),
      field("employer_from", "date"),
      field("amount", "amount"),
      field("reference", "text"),
    ],
  },
  "agreement.insurance": {
    schemaType: "agreement.insurance",
    fields: [
      required("insurer_name", "text"),
      field("insurer_org_number", "orgnr"),
      field("policy_number", "text"),
      required("cover_description", "prose"),
      field("premium_amount", "amount"),
      field("currency", "text"),
      field("premium_period", "enum"),
      field("deductible_amount", "amount"),
      field("starts_on", "date"),
      field("ends_on", "date"),
      field("notice_months", "int"),
      field("auto_renewal", "enum"),
      field("signed_on", "date"),
    ],
  },
  "agreement.employment": {
    schemaType: "agreement.employment",
    fields: [
      required("employee_name", "text"),
      field("role_title", "text"),
      field("employment_form", "enum"),
      field("starts_on", "date"),
      field("ends_on", "date"),
      field("monthly_salary", "amount"),
      field("currency", "text"),
      field("hours_per_week", "amount"),
      field("vacation_days", "int"),
      field("notice_months", "int"),
      field("collective_agreement", "prose"),
      field("signed_on", "date"),
    ],
  },
  "agreement.shareholder": {
    schemaType: "agreement.shareholder",
    fields: [
      field("company_name", "text"),
      field("adherence", "enum"),
      field("adhering_party_name", "text"),
      field("adhering_party_org_number", "orgnr"),
      required("parties_summary", "prose"),
      field("transfer_restrictions", "prose"),
      field("drag_along", "enum"),
      field("tag_along", "enum"),
      field("board_composition", "prose"),
      field("reserved_matters", "prose"),
      field("effective_on", "date"),
      field("ends_on", "date"),
      field("signed_on", "date"),
    ],
  },
  "agreement.investment": {
    schemaType: "agreement.investment",
    fields: [
      required("investor_name", "text"),
      field("investor_org_number", "orgnr"),
      field("adherence", "enum"),
      required("investment_amount", "amount"),
      field("currency", "text"),
      field("share_count", "int"),
      field("price_per_share", "amount"),
      field("pre_money_valuation", "amount"),
      field("closing_on", "date"),
      field("conditions", "prose"),
      field("signed_on", "date"),
    ],
  },
  "agreement.customer": {
    schemaType: "agreement.customer",
    fields: [
      required("customer_name", "text"),
      field("customer_org_number", "orgnr"),
      required("service_description", "prose"),
      field("fee_amount", "amount"),
      field("currency", "text"),
      field("fee_period", "enum"),
      field("starts_on", "date"),
      field("ends_on", "date"),
      field("notice_months", "int"),
      field("signed_on", "date"),
    ],
  },
  "agreement.other": {
    schemaType: "agreement.other",
    fields: [
      required("counterparty_name", "text"),
      field("counterparty_org_number", "orgnr"),
      required("subject", "prose"),
      field("amount", "amount"),
      field("currency", "text"),
      field("starts_on", "date"),
      field("ends_on", "date"),
      field("notice_months", "int"),
      field("signed_on", "date"),
    ],
  },
  "minutes.board": {
    schemaType: "minutes.board",
    fields: [
      required("meeting_date", "date"),
      field("meeting_number", "text"),
      field("chair", "text"),
      field("attendees", "prose"),
      required("decisions", "prose"),
      field("signed_on", "date"),
    ],
  },
  "minutes.agm": {
    schemaType: "minutes.agm",
    fields: [
      required("meeting_date", "date"),
      field("meeting_kind", "enum"),
      field("chair", "text"),
      field("attendees", "prose"),
      required("decisions", "prose"),
      field("dividend_amount", "amount"),
      field("board_elected", "prose"),
      field("auditor_elected", "text"),
      field("signed_on", "date"),
    ],
  },
  share_subscription_list: {
    schemaType: "share_subscription_list",
    fields: [
      required("issuer_name", "text"),
      field("issuer_org_number", "orgnr"),
      field("instrument", "enum"),
      field("decision_date", "date"),
      field("subscription_period_start", "date"),
      field("subscription_period_end", "date"),
      field("price_per_share", "amount"),
      field("quantity_offered", "int"),
      field("total_amount", "amount"),
      field("subscribers", "prose"),
    ],
  },
  annual_report: {
    schemaType: "annual_report",
    fields: [
      required("fiscal_year_start", "date"),
      required("fiscal_year_end", "date"),
      field("revenue", "amount"),
      field("operating_result", "amount"),
      field("net_result", "amount"),
      field("total_assets", "amount"),
      field("equity", "amount"),
      field("employees_average", "amount"),
      field("auditor_report", "enum"),
      field("board_signatures", "prose"),
      field("signed_on", "date"),
    ],
  },
  "filing.bolagsverket": {
    schemaType: "filing.bolagsverket",
    fields: [
      required("filing_type", "prose"),
      field("org_number", "orgnr"),
      field("case_number", "text"),
      field("filed_on", "date"),
      field("changes_summary", "prose"),
      field("fee_amount", "amount"),
    ],
  },
  receipt: {
    schemaType: "receipt",
    fields: [
      required("merchant_name", "text"),
      field("merchant_org_number", "orgnr"),
      required("receipt_date", "date"),
      field("receipt_number", "text"),
      required("total_amount", "amount"),
      field("vat_amount", "amount"),
      field("currency", "text"),
      field("payment_method", "prose"),
      field("items_summary", "prose"),
    ],
  },
  supplier_invoice: {
    schemaType: "supplier_invoice",
    fields: [
      required("supplier_name", "text"),
      field("supplier_org_number", "orgnr"),
      required("invoice_number", "text"),
      field("invoice_date", "date"),
      field("due_date", "date"),
      required("total_amount", "amount"),
      field("vat_amount", "amount"),
      field("currency", "text"),
      field("ocr_reference", "text"),
      field("bankgiro", "text"),
      field("plusgiro", "text"),
      field("items_summary", "prose"),
    ],
  },
  credit_note: {
    schemaType: "credit_note",
    fields: [
      required("supplier_name", "text"),
      field("supplier_org_number", "orgnr"),
      field("credit_note_number", "text"),
      field("invoice_reference", "text"),
      field("credit_date", "date"),
      required("total_amount", "amount"),
      field("vat_amount", "amount"),
      field("currency", "text"),
    ],
  },
  customer_invoice: {
    schemaType: "customer_invoice",
    fields: [
      required("customer_name", "text"),
      field("customer_org_number", "orgnr"),
      required("invoice_number", "text"),
      field("invoice_date", "date"),
      field("due_date", "date"),
      required("total_amount", "amount"),
      field("vat_amount", "amount"),
      field("currency", "text"),
    ],
  },
  bank_statement: {
    schemaType: "bank_statement",
    fields: [
      field("bank_name", "text"),
      field("account_number", "text"),
      required("period_start", "date"),
      required("period_end", "date"),
      field("opening_balance", "amount"),
      field("closing_balance", "amount"),
      field("currency", "text"),
      field("transaction_count", "int"),
    ],
  },
  tax_account_statement: {
    schemaType: "tax_account_statement",
    fields: [
      field("org_number", "orgnr"),
      required("period_start", "date"),
      required("period_end", "date"),
      field("opening_balance", "amount"),
      field("closing_balance", "amount"),
    ],
  },
  generic: {
    schemaType: "generic",
    fields: [
      required("counterparty_name", "text"),
      field("counterparty_org_number", "orgnr"),
      field("document_date", "date"),
      field("total_amount", "amount"),
      field("currency", "text"),
      field("key_terms", "prose"),
    ],
  },
};

/** The schema that reads a document of this type; the generic one when the taxonomy has no dedicated schema (doc_type other). */
export function schemaForType(
  docType: DocType | string | null | undefined,
): ExtractionSchemaDef {
  return (docType && SCHEMAS[docType]) || SCHEMAS.generic;
}

/** The fields a page shows before folding the rest: the required ones, money, dates, organisation numbers and names. */
export function primaryFields(def: ExtractionSchemaDef): Set<string> {
  return new Set(
    def.fields
      .filter(
        (f) =>
          f.required ||
          f.kind === "amount" ||
          f.kind === "date" ||
          f.kind === "orgnr" ||
          f.name.endsWith("_name"),
      )
      .map((f) => f.name),
  );
}
