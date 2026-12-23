/**
 * Why two records are linked: the vocabulary of Accounted's src/lib/links/link-basis.ts, as far as the browser reads
 * it. The API resolves a link's basis and its evidence (api.bookkeeping.link_basis says what each value means).
 */

export const LINK_BASES = [
  "user_confirmed",
  "user_created",
  "rule_ocr_reference",
  "rule_amount_date",
  "rule_counterparty",
  "agent_proposed_user_approved",
  "agent_autonomous_within_grant",
  "client_asserted",
  "import_carried_over",
  "system_derived",
] as const;

export type LinkBasis = (typeof LINK_BASES)[number];

export const RULE_LINK_BASES = [
  "rule_ocr_reference",
  "rule_amount_date",
  "rule_counterparty",
] as const;

export function isLinkBasis(value: unknown): value is LinkBasis {
  return (
    typeof value === "string" &&
    (LINK_BASES as readonly string[]).includes(value)
  );
}
