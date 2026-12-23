import type { BookingProposal } from "@/lib/bookkeeping/proposal";

/**
 * Browser half of Accounted's src/lib/transactions/category-suggestions.ts at f55bc8614 (banking.delta.17): what the
 * transactions page, TemplatePicker and the direct-booking policy read. The suggestions themselves (category history,
 * mapping rules, the catalog match, the learned counterparts) are made by the API
 * (services/api/src/api/transactions/category_suggestions.py) and arrive as proposals.
 */

/**
 * A row suggestion is a BookingProposal (lib/bookkeeping/proposal.ts): the
 * one object every source produces and every surface consumes. 'rule' is a
 * mapping rule that MATCHED this transaction; 'recent' is a template a rule
 * points at, offered because it was used lately, not because anything
 * matched; 'counterparty' is the learned per-counterpart rule
 * (categorization_templates); 'assistant' is the model's read.
 */
export type SuggestedTemplate = BookingProposal;

/**
 * The suggestion a row wears as its chip and books from its Bokför: the
 * first one that matched the row itself. A template merely used lately is
 * a picker convenience, not a recommendation. Neither is a weak counterpart
 * match the assistant's read booked differently: the row then recommends
 * nothing, and what follows the match is not moved up in its place, so the
 * read can take a suggestion down but never put itself on the row.
 */
export function rowProposal(
  list: SuggestedTemplate[] | undefined,
): SuggestedTemplate | undefined {
  const first = list?.find((s) => s.source !== "recent");
  return first?.contested ? undefined : first;
}
