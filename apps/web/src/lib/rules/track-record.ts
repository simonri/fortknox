// Web copy of the shapes of Accounted's src/lib/rules/track-record.ts (bookkeeping.api.18; the API's port is
// services/api/src/api/bookkeeping/rule_track_record.py), copied by bookkeeping.delta.08 for RuleDetail's track record
// (GET /rules/{id} answers track_record). Types only: the reading stays on the server.

export interface TrackCounts {
  /** Decided bank lines where the rule was the first suggestion. */
  decided: number;
  /** Of those, booked as the rule proposed. */
  as_proposed: number;
}

export interface RuleTrackRecord extends TrackCounts {
  /** The rule's current version; null before versions are recorded. */
  version: number | null;
  /** The same counts for the current version alone; null before versions are recorded. */
  current: TrackCounts | null;
  /** True when only the newest TRACK_RECORD_WINDOW decisions were read. */
  capped: boolean;
}
