// Web copy of the response type of Accounted's src/lib/customers/merge-customers.ts (parties.api.04 ports the merge itself); hand-written where Accounted infers it from its Zod schema.

interface MovedCounts {
  invoices: number;
  sales_orders: number;
  recurring_invoice_schedules: number;
  deadlines: number;
}

export interface CustomerMergeResult {
  survivor: {
    customer_id: string;
    name: string;
    customer_number: string | null;
  };
  merged: Array<
    MovedCounts & {
      customer_id: string;
      name: string;
      customer_number: string | null;
      /** The customer_merges row; null on a dry run. */
      merge_id: string | null;
      was_archived: boolean;
      source_records: number;
    }
  >;
  totals: MovedCounts;
}
