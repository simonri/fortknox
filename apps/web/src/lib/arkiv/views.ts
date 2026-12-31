import type { FindingKind } from "@/lib/arkiv/lint/checks";

/**
 * What the Arkiv routes answer, as their TS route files in Accounted typed it (src/app/api/arkiv/** and
 * src/lib/arkiv/history.ts, agreements/derive.ts); the API's own port is api.arkiv.endpoints.
 */
export type AgreementKind =
  | "rental"
  | "lease"
  | "loan"
  | "subscription"
  | "insurance"
  | "employment"
  | "shareholder"
  | "investment"
  | "customer"
  | "other";
export type Period = "monthly" | "quarterly" | "yearly" | "one_time";
export type SearchKind = "document" | "agreement" | "fact";

export interface AgreementListItem {
  id: string;
  kind: AgreementKind;
  title: string;
  status: "active" | "ended";
  counterparty: { party_id: string | null; name: string | null };
  amount: number | null;
  currency: string;
  period: Period | null;
  starts_on: string | null;
  ends_on: string | null;
  next_payment: {
    due_on: string;
    amount: number;
    currency: string;
    status: "expected" | "matched" | "missed" | "waived";
    kind: string;
  } | null;
  notice_deadline: { due_date: string; title: string } | null;
  end_deadline: { due_date: string; title: string } | null;
  source: { document_id: string; file_name: string; page: number | null };
  /** The nightly lint found another agreement read from another file with the same kind, counterparty, amount and start. */
  duplicate: boolean;
}

export interface AgreementFactView {
  fact_id: string;
  predicate: string;
  label: string;
  value_text: string;
  valid_from: string | null;
  valid_to: string | null;
  sys_from: string;
  sys_to: string | null;
  rank: string;
  source_kind: string;
  source: {
    document_id: string | null;
    page: number | null;
    quote: string | null;
  };
}

export interface AgreementRecordView {
  id: string;
  kind: string;
  title: string;
  status: string;
  counterparty: { party_id: string | null; name: string | null };
  starts_on: string | null;
  ends_on: string | null;
  amount: number | null;
  currency: string;
  period: string | null;
  source: {
    document_id: string;
    file_name: string;
    page: number | null;
    field: string | null;
    quote: string | null;
  };
  facts: AgreementFactView[];
  history: AgreementFactView[];
  obligations: Array<{
    id: string;
    kind: string;
    due_on: string;
    amount: number;
    currency: string;
    estimate: boolean;
    status: string;
    direction: "out" | "in";
    transaction_id: string | null;
  }>;
  deadlines: Array<{
    id: string;
    title: string;
    due_date: string;
    status: string;
    page: number | null;
  }>;
  /** Assets a document of the agreement is tied to. */
  assets: Array<{ asset_id: string; label: string }>;
  documents: Array<{
    document_id: string;
    file_name: string;
    basis: string;
    method: string;
  }>;
  verifikat_count: number;
}

export interface ArkivSearchHit {
  record_ref: string;
  kind: SearchKind;
  title: string;
  /** The file name when it says something the title does not (a duplicate upload, a scan). */
  subtitle: string | null;
  /** The matching passage for a page hit (matches wrapped in <b>), the kind and counterparty for an agreement, nothing for a fact. */
  snippet: string | null;
  page: number | null;
  /** The record page; null for a fact with no page of its own (read off the ledger or the registers). */
  href: string | null;
  /** The original file, opened at the page it was read from. */
  source_href: string | null;
}

export interface ArkivSearchView {
  query: string;
  hits: ArkivSearchHit[];
  count: number;
}

export interface FindingView {
  finding_id: string;
  kind: FindingKind;
  key: string;
  severity: "info" | "warning";
  subject_kind: "company" | "agreement" | "document";
  subject_id: string | null;
  detail: Record<string, unknown>;
  first_seen_at: string;
  last_seen_at: string;
}

export type HistoryEventKind =
  | "ingested"
  | "duplicate"
  | "read"
  | "typed"
  | "retyped"
  | "admitted"
  | "discarded"
  | "extracted"
  | "derived"
  | "asked"
  | "replaced"
  | "deleted"
  | "unknown";
export type HistoryActorKind =
  | "user"
  | "api_key"
  | "service_account"
  | "agent"
  | "system"
  | "arkiv";

export interface HistoryEvent {
  id: string;
  at: string;
  kind: HistoryEventKind;
  /** user_id: for a key or a service account, the person it acted for (the key's owner, the sponsor). */
  actor: {
    kind: HistoryActorKind;
    label: string | null;
    user_id?: string | null;
  };
  document: { id: string; file_name: string } | null;
  detail: string | null;
}

export interface DocumentRecordView {
  document_id: string;
  file_name: string;
  /** So the viewer picks <object> or <img> without a second round trip for it. */
  mime_type: string | null;
  title: string;
  created_at: string;
  page_count: number | null;
  doc_type: string | null;
  admission_state: string;
  /** How far the reading got (phase 9f): history the lanes left for a question says so. */
  read: {
    state: "read" | "partial" | "unread" | "skipped";
    lane: "live" | "history_tied" | "history_loose";
  };
  journal_entry: { id: string; voucher: string } | null;
  /**
   * Whether the record offers the delete (offersDocumentDelete): exactly where DELETE /api/documents/[id] would take it,
   * by the same rule (documentDeleteRefusal) over the same pins (readDocumentDeletePins).
   */
  deletable: boolean;
  classification: {
    summary: string | null;
    confidence: number | null;
    decided_by: string;
    signals: string[];
    suggested_type?: string | null;
  } | null;
  /** The rows of a receipt or invoice as the Underlag reader saw them; empty for anything else. */
  line_items: Array<{
    description: string;
    quantity: number | null;
    unit_price: number | null;
    line_total: number | null;
    vat_rate: number | null;
  }>;
  record: {
    extraction_id: string;
    schema_type: string;
    pass: string;
    review_fields: string[];
    fields: Array<{
      field: string;
      label: string;
      value: unknown;
      page: number | null;
      quote: string | null;
      confidence: number;
      under_review: boolean;
    }>;
  } | null;
  facts: Array<{
    fact_id: string;
    predicate: string;
    label: string;
    value_text: string;
    valid_from: string | null;
    sys_from: string;
    source_kind: string;
    superseded_by: boolean;
  }>;
  links: Array<{
    link_id: string;
    target_kind: string;
    target_id: string;
    basis: string;
    method: string;
    label: string | null;
    href: string | null;
  }>;
  agreement: { id: string; title: string } | null;
}
