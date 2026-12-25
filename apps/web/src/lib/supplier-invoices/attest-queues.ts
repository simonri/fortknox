/**
 * The shapes of a client's attest queues as GET /byra/overview?attest=1 answers them, for the byrå client list: the
 * types of Accounted's src/lib/supplier-invoices/attest-queues.ts. The queues are read on the server
 * (api.supplier_invoices.attest_queues).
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
