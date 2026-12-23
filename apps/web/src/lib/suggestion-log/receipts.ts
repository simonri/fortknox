// The shape GET /bookkeeping/journal-entries/{id}/decision-receipts answers with: z.infer of DecisionReceiptSchema in
// Accounted's src/lib/suggestion-log/receipts.ts (agent.api.26), which owns the reads. First needed by receipt-display.ts.

export type DecisionActorType =
  | "user"
  | "api_key"
  | "mcp_oauth"
  | "cron"
  | "system"
  | "agent_chat"
  | "service_account";

export interface DecisionCandidate {
  source:
    | "assistant"
    | "rule"
    | "catalog"
    | "counterparty_template"
    | "recent"
    | "precedent"
    | "extraction"
    | "pending_operation";
  source_id: string;
  rank: number;
  accounts: string[];
  vat_treatment: string | null;
  confidence: number | null;
  model: string | null;
  prompt_sha256: string | null;
  /** True when what was booked agrees with this suggestion. */
  matches_final: boolean;
  contested: boolean;
  /** Assistant only: the share of samples that chose this account. */
  agreement: number | null;
  /** Assistant only: the read chose one of the deterministic candidates. */
  from_candidate: boolean | null;
  reasoning_sha256: string | null;
}

export interface DecisionReceipt {
  receipt_id: string;
  subject_kind: "bank_line" | "inbox_item" | "operation";
  decided_at: string;
  outcome: "accepted" | "changed" | "manual" | "dismissed";
  decided_by: {
    actor_type: DecisionActorType;
    user_id: string | null;
    label: string | null;
    commit_method: string | null;
  };
  proposed_by: {
    pending_operation_id: string;
    operation_type: string;
    actor_type: string;
    actor_id: string | null;
    label: string | null;
    user_id?: string | null;
    risk_level: string | null;
    model: string | null;
    prompt_hash: string | null;
    staged_at: string;
    approved_at: string | null;
  } | null;
  candidates: DecisionCandidate[];
  chosen: DecisionCandidate | null;
  booked: {
    journal_entry_id: string | null;
    voucher: string | null;
    entry_status: string | null;
    account: string | null;
    vat_treatment: string | null;
    supplier_invoice_id: string | null;
    changed_fields: string[];
  } | null;
  evidence: {
    transaction_id: string | null;
    inbox_item_id: string | null;
    document_ids: string[];
  };
  confidence: {
    value: number | null;
    basis: "backing" | "model_reported" | null;
  };
  rule_version: string | null;
  policy_version: string | null;
  input_hash: string | null;
  checks:
    | { id: string; result: "pass" | "warn" | "fail"; detail: string | null }[]
    | null;
  confidence_band: "direct" | "review" | null;
  agent_reason: string | null;
  review_shown: boolean | null;
}
