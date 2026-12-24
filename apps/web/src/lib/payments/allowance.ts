// Web copy of the refusal details type from Accounted's src/lib/payments/allowance.ts (server port: services/api/src/api/transactions/payments/allowance.py), for the bank payment components (banking.web.09).

/** What a refused signing carries, for the person's screen and for agents. */
export interface BankPaymentsAllowanceDetails {
  /** YYYY-MM in Stockholm time. */
  period: string;
  /** Payments that reached the provider this month, outside this signing. */
  used: number;
  /** What the month includes. */
  included: number;
  /** The hard stop: included, or the safety ceiling once extra payments are accepted. */
  cap: number;
  /** Whether payments above `included` can be asked for at unit_price_ore. */
  extra_offered: boolean;
  /** Whether the charge is open for the company: payments above `included` are then billed instead of refused. */
  billed: boolean;
  /** Whether more would be offered with a subscription of its own: the company has none (lib/usage/paying.ts). */
  subscription_required: boolean;
  /** Whether more will be offered once the company's subscription, started during the trial, has its first charge. */
  subscription_starting: boolean;
  /** Öre exkl. moms per payment above `included`. */
  unit_price_ore: number;
  /** What this month still takes, up to the cap. */
  remaining: number;
  /** The payments of this signing. */
  requested: number;
}
