import { legalFormProfile } from "@/lib/company/entity-type";
import type { EntityType } from "@/types";

// Web copy, in part, of Accounted's src/lib/skatteverket/skattekonto-account.ts: the account choices and the template
// substitution, which booking-templates.ts needs (copied by bookkeeping.delta.18). The reads are the server's
// (api.skatteverket.service.resolve_skattekonto_account).

/** The default, and the only account outside an enskild firma. */
export const SKATTEKONTO_ACCOUNT_DEFAULT = "1630";

/** An enskild firma's alternative, in eget kapital (BAS K1 chart). */
export const SKATTEKONTO_ACCOUNT_EQUITY = "2012";

export const SKATTEKONTO_LEDGER_ACCOUNTS = [
  SKATTEKONTO_ACCOUNT_DEFAULT,
  SKATTEKONTO_ACCOUNT_EQUITY,
] as const;
export type SkattekontoLedgerAccount =
  (typeof SKATTEKONTO_LEDGER_ACCOUNTS)[number];

/** Name of 2012 when the product adds it to a chart (BAS K1 chart wording). */
export const SKATTEKONTO_EQUITY_ACCOUNT_NAME =
  "Avräkning för skatter och avgifter (skattekonto)";

export function isSkattekontoLedgerAccount(
  value: unknown,
): value is SkattekontoLedgerAccount {
  return (
    value === SKATTEKONTO_ACCOUNT_DEFAULT ||
    value === SKATTEKONTO_ACCOUNT_EQUITY
  );
}

/** The accounts a company of this form may run its skattekonto on, the default first. */
export function skattekontoAccountChoices(
  entityType: EntityType,
): SkattekontoLedgerAccount[] {
  return legalFormProfile(entityType).bookkeeping.skattekontoAccounts.filter(
    isSkattekontoLedgerAccount,
  );
}

/**
 * The TS mirror of company_skattekonto_account() for a caller that already
 * holds both facts: the stored choice when the form allows it, else 1630.
 */
export function skattekontoAccountFor(
  entityType: EntityType,
  stored: unknown,
): SkattekontoLedgerAccount {
  return isSkattekontoLedgerAccount(stored) &&
    skattekontoAccountChoices(entityType).includes(stored)
    ? stored
    : SKATTEKONTO_ACCOUNT_DEFAULT;
}

/**
 * A booking template's account for this company. Every template (the static
 * catalog, the library and its packs, "Insättning skattekonto", "Momsbetalning
 * via skattekonto", F-skatt) names the skattekonto as 1630, BAS's account for
 * it; for a company that runs the skattekonto on 2012 the same template books
 * 2012, so the bank side lands where the twin and cover guards look. Any other
 * account, and every account without a known skattekonto account, is kept.
 */
export function templateSkattekontoAccount(
  account: string,
  skattekontoAccount: SkattekontoLedgerAccount | undefined,
): string {
  return skattekontoAccount && account === SKATTEKONTO_ACCOUNT_DEFAULT
    ? skattekontoAccount
    : account;
}

/** Whether a template names the skattekonto at all (so only then is the account read). */
export function templateTouchesSkattekonto(
  accounts: ReadonlyArray<string | undefined | null>,
): boolean {
  return accounts.some((a) => a === SKATTEKONTO_ACCOUNT_DEFAULT);
}
