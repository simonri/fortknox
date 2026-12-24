// Web copy of the view types from Accounted's src/lib/stripe/payment-packs.ts (billing's row, billing.api.02), for the bank payment components (banking.web.09).

/** A decrease waiting for the period end. */
export interface ScheduledPacks {
  packs: number;
  /** ISO instant the decrease takes effect. */
  at: string;
}

/** What the purchase dialog, the pay dialogs and the billing page show (GET /api/billing/payment-packs). */
export interface PaymentPacksView {
  /** Packs are sold here and bank payments are open to the company. */
  offered: boolean;
  /** This person may buy now: offered, the owner, an active subscription, the price read. */
  can_buy: boolean;
  pack_size: number;
  max_packs: number;
  /** Payments a month without packs: the operator's override, else the default. */
  base_payments: number;
  /** Packs the company holds (what the cap counts). */
  packs: number;
  /** The cap: base_payments + packs x pack_size. */
  included_payments: number;
  /** Price per pack and month in SEK exkl. moms, from Stripe; null unless can_buy. */
  pack_price_ex_vat: number | null;
  /** A decrease waiting for the period end; null when none, or unless can_buy. */
  scheduled: ScheduledPacks | null;
  /** Where a decrease would land; null unless can_buy. */
  period_end: string | null;
}
