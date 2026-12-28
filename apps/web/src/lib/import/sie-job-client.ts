import { PortStub } from "@/lib/port-stub";
import type { ImportFailure } from "./import-failure";
import type { ImportResult } from "./types";

/**
 * Stub of Accounted's src/lib/import/sie-job-client.ts (import_export.api.11), which the migration wizard
 * (ArcimMigrationWorkspace, integrations_core.web.02) uses to upload each SIE file and poll its import job. The
 * import_export module ports the client and the job contract (src/lib/import/sie-job-contract.ts). SIEJobFailedError
 * is a real class because the wizard tests `instanceof`; the job is typed by the fields the wizard and
 * describeSIEJobFailure (import-failure.ts) read.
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

export interface SIEJob {
  id: string;
  job_state: SIEJobState;
  chunks_total: number;
  chunks_done: number;
  error_message: string | null;
  job_result: Record<string, unknown> | null;
  [field: string]: unknown;
}

export class SIEJobFailedError extends Error {
  constructor(
    readonly job: SIEJob,
    readonly failure: ImportFailure,
  ) {
    super(failure.message);
    this.name = "SIEJobFailedError";
  }
}

export async function uploadSIEFile(_file: File): Promise<string> {
  throw new PortStub("src/lib/import/sie-job-client.ts:uploadSIEFile");
}

export async function waitForSIEJob(
  _importId: string,
  _onProgress?: (job: SIEJob) => void,
  _signal?: AbortSignal,
): Promise<ImportResult> {
  throw new PortStub("src/lib/import/sie-job-client.ts:waitForSIEJob");
}
