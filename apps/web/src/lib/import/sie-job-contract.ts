/**
 * The durable SIE import job as the API answers it (the types of Accounted's src/lib/import/sie-job-contract.ts; its
 * limits, ordinals, hashing and chunking are the server's, services/api/src/api/sie/job_contract.py).
 */
export type SIEJobState =
  | "queued"
  | "preparing"
  | "running"
  | "reconciling"
  | "paused"
  | "finalizing"
  | "completed"
  | "undoing"
  | "undone"
  | "failed";

export type SIEJobPhase = "prepare" | "vouchers" | "finalize" | "undo";

export interface SIEJob {
  id: string;
  company_id: string;
  user_id: string;
  execution_actor_id: string | null;
  fiscal_period_id: string;
  fiscal_year_start: string;
  fiscal_year_end: string;
  job_state: SIEJobState;
  job_kind?: "import" | "duplicate_repair";
  job_phase: SIEJobPhase;
  job_attempt: number;
  worker_id: string | null;
  lease_until: string | null;
  chunks_total: number;
  chunks_done: number;
  transactions_count: number;
  next_attempt_at: string | null;
  consecutive_failures: number;
  error_message: string | null;
  manifest: Record<string, unknown>;
  job_result: Record<string, unknown> | null;
  supersedes_import_id: string | null;
  /** The import this batch appends to (issue #108); null for every import. */
  base_import_id?: string | null;
  file_storage_path: string;
  file_hash: string;
  prepared_through: number;
  audit_mode: "full" | "chunk";
}
