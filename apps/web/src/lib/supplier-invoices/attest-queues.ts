/**
 * Typed stub of Accounted's src/lib/supplier-invoices/attest-queues.ts (purchasing owns it, purchasing.api.09): the
 * shapes of a client's attest queues as GET /byra/overview?attest=1 answers them, for the byrå client list
 * (tenancy.delta.01). The types are copied as the TS spells them (RULINGS 1); the queues are read on the server
 * (api.supplier_invoices.service.load_attest_queues). Row: docs/port/manifest/stubs/tenancy.csv.
 */

/** One queue: how many, the nearest due date, and how many of them have fallen due. */
export interface AttestQueue {
  count: number;
  /** The earliest due date in the queue (ISO yyyy-MM-dd); null when empty. */
  next_due: string | null;
  /** How many have passed their due date (isOverduePayable). */
  overdue: number;
}

export interface AttestQueues {
  waiting: AttestQueue;
  ready: AttestQueue;
}
