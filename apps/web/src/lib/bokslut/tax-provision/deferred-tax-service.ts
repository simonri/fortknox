// Types-only stub of Accounted's src/lib/bokslut/tax-provision/deferred-tax-service.ts for the year-end cards
// (bookkeeping.web.10). Closing owns the file and replaces this copy with its port. Row:
// docs/port/manifest/stubs/bookkeeping.csv.

/** z.infer of ManualDifferenceSchema. */
export interface ManualDifference {
  label: string;
  nature: "asset" | "liability";
  carrying_amount: number;
  tax_value: number;
}

export interface DeferredTaxAssessment {
  loss_recognised: boolean;
  loss_reason: string | null;
  manual_items: ManualDifference[];
}

/** deferred-tax.ts's, beside this file in Accounted. */
export type DeferredTaxKind = "loss_carryforward" | "building" | "manual";

/** One row of deferred_tax_items, as commit_deferred_tax takes it. */
export interface DeferredTaxItem {
  kind: DeferredTaxKind;
  label: string;
  carrying_amount: number;
  tax_value: number;
  /** Positive: taxable (a liability); negative: deductible (an asset). */
  temporary_difference: number;
  tax_rate: number;
  /** Positive: a deferred tax liability; negative: an asset. */
  deferred_tax: number;
  /**
   * A recognised loss carried forward: the 29.29 judgement as it stood when
   * the voucher posted, kept on the immutable item (the assessment stays
   * editable).
   */
  reason?: string;
}

export interface DeferredTaxSnapshot {
  rate: number;
  /** The year's closing underskott from the bolagsskatt computation. */
  closingDeficit: number;
  assessment: DeferredTaxAssessment;
  items: DeferredTaxItem[];
  /** Net deferred tax the ledger holds now and at the balansdag after the posting. */
  opening: number;
  closing: number;
  change: number;
  /**
   * The ledger holds deferred tax (2240/1370) and nobody has saved the
   * year's inputs: nothing is proposed. The items are only what the app can
   * see (the buildings, the year's underskott), so a posting would take
   * every other difference behind that balance (an SIE import, a voucher
   * booked by hand, last year's loss) back through 8940 unasked.
   */
  needsInputs: boolean;
}
