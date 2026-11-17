// The browser half of Accounted's src/lib/rules/service.ts (bookkeeping.api.12; the API's port is
// services/api/src/api/bookkeeping/rules_service.py): only the RuleMatch shape GET /rules/{id} answers, which
// RuleDetail reads. Copied by bookkeeping.web.02.

/** One of this year's transactions a rule matched. */
export interface RuleMatch {
  id: string;
  date: string;
  description: string;
  amount: number;
  currency: string;
  journal_entry_id: string | null;
}
