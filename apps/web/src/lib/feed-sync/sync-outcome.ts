/**
 * Stub of the types of Accounted's src/lib/feed-sync/sync-outcome.ts (banking.api.13), copied for FeedConnectorPanel
 * (integrations_core.web.06), which takes the connector's `summarize` as a prop and imports only these. banking ports
 * the file (feedSyncOutcome with them) and drops this note.
 */

/** The sync summary over the wire; connectors add their own counts. */
export interface FeedSyncWire {
  fetched?: number;
  /** New rows this run, for the connectors whose summary says inserted. */
  inserted?: number;
  /** New rows this run, for the connectors whose summary says imported. */
  imported?: number;
  errors?: number;
  revoked?: boolean;
  deadlineReached?: boolean;
  [count: string]: unknown;
}

/** Success body of POST /api/extensions/ext/<id>/sync and /backfill. */
export interface FeedSyncPayload {
  success?: boolean;
  transactions?: FeedSyncWire | null;
}

/**
 * A type alias, not an interface: next-intl's `t(key, values)` takes a
 * `Record<string, string | number | Date>`, and only anonymous object types get
 * the implicit index signature that makes them assignable to it.
 */
export type FeedSyncCounts = { fetched: number; imported: number } & Record<
  string,
  number
>;

export type FeedSyncOutcome =
  /** The provider refused the connection; it was flipped to revoked. */
  | { reason: "revoked" }
  /** The window genuinely held nothing. A real answer, not a silent success. */
  | { reason: "empty" }
  /**
   * The time budget ran out with rows still unfetched. Reported before the
   * count-based outcomes so a truncated run never reads as a complete one;
   * the cursor persisted, so pressing sync again continues where it stopped.
   */
  | { reason: "partial"; values: FeedSyncCounts & { errors: number } }
  /** Rows landed, and some rows did not. Both halves get said. */
  | { reason: "errors"; values: FeedSyncCounts & { errors: number } }
  /** Rows landed. */
  | { reason: "feed"; values: FeedSyncCounts }
  /** 2xx whose body could not be read: the sync ran, the counts are unknown. */
  | { reason: "unknown" };
