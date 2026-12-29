/**
 * The model of Accounted's src/lib/import/theater-model.ts. The API builds it
 * (services/api/src/api/sie/theater_model.py); the browser only draws it.
 */

/**
 * Aggregated, display-ready model for the import theater: the knowledge graph
 * that builds itself while an SIE import runs. Everything is derived from the
 * client-parsed file, capped hard so 2 000+ vouchers become a readable
 * constellation instead of a hairball.
 */
export interface TheaterModel {
  companyName: string;
  /** Fiscal years present in the file, oldest first (tree rings). */
  years: { start: string; end: string }[];
  /** Class buckets that exist in the file, with total line weight. */
  buckets: { id: TheaterBucket; weight: number }[];
  /** Top accounts by posting count, heaviest first. */
  accounts: {
    number: string;
    name: string;
    bucket: TheaterBucket;
    weight: number;
  }[];
  /** Top recognized counterparties from voucher texts, heaviest first. */
  counterparties: { name: string; account: string; weight: number }[];
  totalVouchers: number;
  totalCounterparties: number;
}

export type TheaterBucket = "tillgangar" | "skulder" | "intakter" | "kostnader";
