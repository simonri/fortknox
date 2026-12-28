// OpenSuggestion of Accounted's src/lib/suggestions/types.ts (agent.api.27), copied ahead for the Förslag cards in
// Att göra (reports.web.01). The agent module takes the file over.

/** One open suggestion as Att göra and the agent briefing show it. */
export interface OpenSuggestion {
  suggestion_id: string;
  pending_operation_id: string;
  detector: string;
  suggestion_key: string;
  operation_type: string;
  /** The package the switch concerns; null for an operation of another kind. */
  package_id: string | null;
  title: string;
  reason: string | null;
  created_at: string;
}
