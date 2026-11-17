// The browser half of Accounted's src/lib/parties/registry-search.ts (the search is the API's,
// services/api/src/api/parties/registry_search.py): the shape GET /parties/{id}/enrich/candidates answers with,
// copied type-only for the web by parties.web.01.

import type { ScbSearchResult } from "./scb/client";

export interface ForeignReading {
  name: string;
  legalForm?: string;
  country?: string;
}

export interface RegistryCandidatesResult extends ScbSearchResult {
  /** Every query the server tried or would try, best first. */
  queries: string[];
  foreign: ForeignReading | null;
  /**
   * What the model read out of a text the rules could not anchor (a bank
   * memo), when a model is configured. Shown as "läst ur verifikatet"; the
   * search ran on it. Null when the rules found a name or no model answered.
   */
  aiRead: { name: string; country: string | null } | null;
}
