// Web copy of Accounted's src/lib/payments/orders/page-path.ts (server port: services/api/src/api/transactions/payments/order_page_path.py), for the bank payment components (banking.web.09).
/**
 * The Betalningar page: where a person approves and signs bank payments, and
 * where the company's verification at the payment provider is started or
 * renewed. Dependency-free so client components (the Att göra row) can import
 * it; the operations re-export it.
 */
export const PAYMENTS_PAGE_PATH = "/payments";
