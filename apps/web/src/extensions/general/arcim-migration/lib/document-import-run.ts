import { markPortStub, PortStub } from "@/lib/port-stub";
import type {
  ImportDocumentsResult,
  UnreachableAttachmentSource,
} from "./import-documents";

/**
 * Stub of Accounted's src/extensions/general/arcim-migration/lib/document-import-run.ts (import_export.api.17): the
 * kept underlag run the wizard (ArcimMigrationWorkspace, arcim-document-import-flow) reads from GET /status. The
 * shapes are copied from the TS. documentImportRunStartedAfter keeps its TS body and marks itself (it decides whether
 * a kept run may be continued, so a throw would silently restart every run from the top); foldDocumentImportSlice
 * throws. The import_export module ports the file and replaces this one.
 */

/** Who answered the latest slice: the tab's chain, or the server's continuation. */
export type DocumentImportRunDriver = "browser" | "server";

/** A server worker holding the run while it works through slices. */
export interface DocumentImportRunLease {
  owner: string;
  until: string;
}

export interface DocumentImportRunSummary {
  provider: string;
  startedAt: string;
  /** When the latest slice of the run answered. */
  updatedAt: string;
  /** The run reached the end of the provider's list. */
  complete: boolean;
  /** Underlag in the provider's list, as the latest slice counted them. */
  total: number;
  scanned: number;
  linked: number;
  skipped: number;
  unmatched: number;
  failed: number;
  locked: number;
  lockedPeriods: string[];
  /** The first unmatched files, for support to name the verifikat. */
  unmatchedSamples: ImportDocumentsResult["unmatchedSamples"];
  unreachableSources: UnreachableAttachmentSource[];
  /** Where the next slice of an unfinished run continues; null once complete. */
  nextCursor: string | null;
  /**
   * The run stopped because the provider refused the connection (a dead
   * token, or a permission the files need): a reconnect, then a new run,
   * carries on. Absent on summaries stored before it existed.
   */
  needsReconnect?: boolean;
  /** Who answered the latest slice. Absent on summaries stored before it existed: the tab. */
  driver?: DocumentImportRunDriver;
  /**
   * The connection (provider_consents id) the run reads, so the server
   * continues it against the same one. Absent on summaries stored before it
   * existed: the company's one accepted connection of the provider is meant.
   */
  consentId?: string;
  /** A server worker holds the run until then (document-import-continuation.ts). */
  lease?: DocumentImportRunLease;
  /** Server attempts in a row that failed since the latest slice answered. */
  serverFailures?: number;
  /** The server tries again no earlier than this after a failed attempt. */
  serverRetryAt?: string;
}

/** Who folds a slice in, against which connection, and for which run. */
export interface DocumentImportSliceSource {
  driver: DocumentImportRunDriver;
  consentId?: string;
  /** The run id (the run's startedAt) the slice's chain belongs to; absent when the tab sent none. */
  run?: string | null;
}

export interface DocumentImportRunStatus extends DocumentImportRunSummary {
  /**
   * Unfinished, silent past DOCUMENT_IMPORT_RUN_STALL_MS, and no worker holds
   * it: a held run is moving, and the server folds its slice only at the end.
   */
  stalled: boolean;
  /**
   * Left silent, the server picks the run up again on its own (crm#1581).
   * Always set by this server; a page served by an older one reads it absent.
   */
  continuesOnServer?: boolean;
}

export function foldDocumentImportSlice(
  _previous: DocumentImportRunSummary | null,
  _slice: ImportDocumentsResult,
  _cursor: string | null,
  _now: string,
  _source?: DocumentImportSliceSource,
): DocumentImportRunSummary | null {
  throw new PortStub(
    "src/extensions/general/arcim-migration/lib/document-import-run.ts:foldDocumentImportSlice",
  );
}

export function documentImportRunStartedAfter(
  run: Pick<DocumentImportRunSummary, "startedAt">,
  notBefore: readonly (string | null | undefined)[],
): boolean {
  markPortStub(
    "src/extensions/general/arcim-migration/lib/document-import-run.ts:documentImportRunStartedAfter",
  );
  const startedAt = Date.parse(run.startedAt);
  return notBefore.every(
    (at) => typeof at !== "string" || !(Date.parse(at) > startedAt),
  );
}
