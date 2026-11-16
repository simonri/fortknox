import type { ParsedSIEFile } from "@/lib/import/types";
import { PortStub } from "@/lib/port-stub";

/**
 * Stub of Accounted's src/lib/import/theater-model.ts (import_export.api.12): the types, which
 * ArcimMigrationTheater imports before the owner lands, and a throwing buildTheaterModel, which the migration wizard
 * (ArcimMigrationWorkspace, integrations_core.web.02) imports dynamically inside a try/catch, so until the owner
 * lands the wizard falls back to its plain progress step. The import_export module ports the file
 * (buildTheaterModel, bucketOfAccount) and keeps these shapes.
 */

export function buildTheaterModel(_parsed: ParsedSIEFile): TheaterModel {
  throw new PortStub("src/lib/import/theater-model.ts:buildTheaterModel");
}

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
