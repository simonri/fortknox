// The browser half of Accounted's src/lib/parties/scb/client.ts (the SCB client is the API's,
// services/api/src/api/parties/scb/client.py): the search shapes the registry picker reads, copied type-only for
// the web by parties.web.01.

export interface ScbCandidate {
  orgNumber: string;
  name: string;
  city: string | null;
  industry: string | null;
  legalForm: string | null;
  /** SCB's legal form code ("49" övriga aktiebolag, "10" enskild näringsidkare). */
  legalFormCode: string | null;
  /** SCB's own status text; active is Företagsstatus code 1. */
  status: string | null;
  active: boolean;
}

export interface ScbSearchResult {
  query: string;
  /** How SCB was asked: a prefix match first, a contains match as fallback. */
  mode: "starts_with" | "contains";
  /** Rows SCB counted before the cap; above the cap the list is cut and the user should refine. */
  total: number;
  truncated: boolean;
  candidates: ScbCandidate[];
}
