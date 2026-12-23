// Ported early (RULINGS 1 and 4) from Accounted's src/lib/agent-context/profile-line.ts (agent.api.15) for the /rules
// page (bookkeeping.delta.02): the ProfileFacts shape and the pure profileLine, which the page builds in the browser
// from the `rules` messages. profileFactsFrom and readProfileFacts are the server read behind readRulesPicture
// (./rules-picture.ts) and stay agent's to port. Pinned by apps/web/src/routes/_app/rules/-page.test.tsx.
import type { AccountingMethod, MomsPeriod } from "@/types";

/**
 * How the company books, as the one sentence above the list of
 * Bokföringsregler: the accounting method, the VAT period and the voucher
 * series. The same values the bookkeeping profile shows (buildLedgerContext,
 * ledger-context.ts): company_settings.accounting_method and moms_period, and
 * the series of voucher_sequences. Read on their own here, without the
 * ledger statistics the profile also carries.
 *
 * A part the company has no value for is null (no series: an empty list),
 * and the sentence leaves it out. The VAT period is a value only for a
 * company registered for VAT.
 */
export interface ProfileFacts {
  method: AccountingMethod | null;
  vatPeriod: MomsPeriod | null;
  series: string[];
}

type Translate = (
  key: string,
  values?: Record<string, string | number>,
) => string;

/**
 * The sentence, from the `rules` messages (profile_line and its three
 * parts), in the reader's language: the parts the company has a value for,
 * joined as a list; null when it has none. Pure.
 */
export function profileLine(
  facts: ProfileFacts,
  t: Translate,
  locale: string,
): string | null {
  const list = new Intl.ListFormat(locale === "en" ? "en-GB" : "sv", {
    type: "conjunction",
  });
  const parts: string[] = [];
  if (facts.method) parts.push(t("profile_method", { method: facts.method }));
  if (facts.vatPeriod)
    parts.push(t("profile_vat", { period: facts.vatPeriod }));
  if (facts.series.length > 0)
    parts.push(
      t("profile_series", {
        count: facts.series.length,
        series: list.format(facts.series),
      }),
    );
  return parts.length > 0
    ? t("profile_line", { parts: list.format(parts) })
    : null;
}
