// Web copy of CONSUMER_INVOICE_MAX_DAYS of Accounted's src/lib/invoices/consumer-credit.ts (invoicing.api.22), copied by parties.delta.02 for CustomerForm.
/**
 * Konsumentkreditlag (2026:1011): an invoice a consumer pays afterwards is a
 * credit (betalningsanstånd, 1 kap. 3 §). It stays outside the act's credit
 * assessment, pre-contract information and right of withdrawal only while it
 * is a "särskild fakturakredit" (1 kap. 3 §; exemptions in 2 kap. 9 §,
 * 3 kap. 19 §, 4 kap. 21 §, 5 kap. 7 §, 6 kap. 13 §):
 *
 *  - the seller gives the credit itself,
 *  - it carries no kreditkostnad (no interest, no fee for paying by invoice),
 *  - it is due within 50 days of the day the goods or service were delivered.
 *
 * Dröjsmålsränta and the statutory påminnelseavgift (lag 1981:739) are costs
 * of being late, not of the credit, and do not break the exemption
 * (prop. 2025/26:223, kommentaren till 1 kap. 3 §).
 *
 * A seller that is not a "mindre företag" (250 employees or more, turnover
 * above EUR 50 million) selling online has 14 days instead. That seller is
 * not who writes invoices here, so the 50-day rule is the one enforced.
 *
 * The act applies to credit agreements entered into from 2026-11-20
 * (övergångsbestämmelserna p. 1 and 3); the invoice date stands in for that
 * day. Outside the exemption the seller would need a credit assessment per
 * invoice, which nothing here supports, so the doors refuse instead.
 */
export const CONSUMER_INVOICE_MAX_DAYS = 50;
