import type {
  ImportDocumentsResult,
  UnreachableAttachmentSource,
} from "./import-documents";

/**
 * The kept underlag run the wizard (ArcimMigrationWorkspace, arcim-document-import-flow) reads from GET /status: the part
 * of Accounted's src/extensions/general/arcim-migration/lib/document-import-run.ts the browser uses. The server's own is
 * api.migration_providers.document_import_run.
 */

const MAX_UNMATCHED_SAMPLES = 20;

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

/**
 * A slice that started after `cursor` belongs to the saved run when the run
 * is unfinished, has the same provider, and the slice starts exactly where
 * the run stopped.
 *
 * The run's own chain (`run` is the run's startedAt, sent back by the tab)
 * may also start past that point: an earlier slice of it answered, but its
 * fold was not stored (a failed write, or a retry that raced the first try).
 * Its files are linked; only their counts are missing.
 *
 * A slice that starts before the point would count files twice. Another
 * run's chain never joins past it.
 */
function continuesRun(
  previous: DocumentImportRunSummary | null,
  provider: string,
  cursor: string | null,
  run: string | null,
): previous is DocumentImportRunSummary {
  if (
    cursor === null ||
    previous === null ||
    previous.complete ||
    previous.provider !== provider ||
    previous.nextCursor === null
  ) {
    return false;
  }
  if (cursor === previous.nextCursor) return true;
  return (
    run !== null && run === previous.startedAt && cursor > previous.nextCursor
  );
}

/**
 * The summary after one more slice, or null when the slice is not part of
 * the recorded run: a dry run, or a slice that does not continue it
 * (continuesRun). `source.run` is the run id the slice's chain sent with it.
 */
export function foldDocumentImportSlice(
  previous: DocumentImportRunSummary | null,
  slice: ImportDocumentsResult,
  cursor: string | null,
  at: string,
  source: DocumentImportSliceSource = { driver: "browser" },
): DocumentImportRunSummary | null {
  if (slice.dryRun) return null;
  const continues = continuesRun(
    previous,
    slice.provider,
    cursor,
    source.run ?? null,
  );
  if (cursor !== null && !continues) return null;
  const base = continues ? previous : null;

  // A refusal holds until a reconnect; an error (a timeout, a 5xx) is the
  // answer of the slice that met it only. Every slice lists every source
  // again, so a later slice that got through must not keep the earlier error.
  const unreachableByScope = new Map(
    (base?.unreachableSources ?? [])
      .filter((entry) => entry.reason !== "error")
      .map((entry) => [entry.scope, entry]),
  );
  for (const entry of slice.unreachableSources)
    unreachableByScope.set(entry.scope, entry);
  const consentId = source.consentId ?? base?.consentId;

  return {
    provider: slice.provider,
    startedAt: base?.startedAt ?? at,
    updatedAt: at,
    complete: !slice.partial,
    total: slice.total,
    scanned: (base?.scanned ?? 0) + slice.scanned,
    linked: (base?.linked ?? 0) + slice.linked,
    skipped: (base?.skipped ?? 0) + slice.skipped,
    unmatched: (base?.unmatched ?? 0) + slice.unmatched,
    failed: (base?.failed ?? 0) + slice.failed,
    locked: (base?.locked ?? 0) + slice.locked,
    lockedPeriods: [
      ...new Set([...(base?.lockedPeriods ?? []), ...slice.lockedPeriods]),
    ].sort(),
    unmatchedSamples: [
      ...(base?.unmatchedSamples ?? []),
      ...slice.unmatchedSamples,
    ].slice(0, MAX_UNMATCHED_SAMPLES),
    unreachableSources: [...unreachableByScope.values()],
    nextCursor: slice.partial ? slice.nextCursor : null,
    // A slice that answered got through: the connection works again.
    needsReconnect: false,
    driver: source.driver,
    ...(consentId ? { consentId } : {}),
  };
}

/**
 * The run started after every moment in `notBefore`: the sweep skips every
 * file up to the cursor, so a run is continued only while those files are
 * the ones it saw. Not when the connection was made after it started (it may
 * read another Fortnox database), nor when a ledger import landed after it
 * started (files it left unmatched may match now): those start from the top.
 * One rule for the page's resume (arcim-document-import-flow.ts) and the
 * server's continuation (documentImportRunStillCurrent). A missing or
 * unreadable moment holds nothing back.
 */
export function documentImportRunStartedAfter(
  run: Pick<DocumentImportRunSummary, "startedAt">,
  notBefore: readonly (string | null | undefined)[],
): boolean {
  const startedAt = Date.parse(run.startedAt);
  return notBefore.every(
    (at) => typeof at !== "string" || !(Date.parse(at) > startedAt),
  );
}
