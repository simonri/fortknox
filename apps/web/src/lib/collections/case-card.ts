/**
 * Accounted's src/lib/collections/case-card.ts, in part: casePlacement, which the invoice page calls
 * (invoicing.delta.01). The rest of the file is the case card's own and comes with CollectionCaseCard
 * (invoicing.web.08).
 */

/**
 * Where the case stands on the invoice page: at the top, under the header,
 * while the case is open (or still being registered), so the work waiting
 * on the invoice is the first thing the owner sees; a closed or refused
 * case moves down with the rest of the invoice's history.
 */
export function casePlacement(view: { isOpen: boolean }): "top" | "history" {
  return view.isOpen ? "top" : "history";
}
