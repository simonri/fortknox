/**
 * Oracle for the full-archive coverage contract (platform.tests.01): the three table lists in
 * src/lib/reports/full-archive-export.ts. Reports owns them; platform stubs them as a typed value
 * (api.reports.full_archive_export) so tests/pg/full-archive-coverage's guards run before reports lands.
 * Recorded by record_reports_archive.py; nothing here is Accounted code beyond the expressions it quotes.
 */

import {
  ARCHIVE_COVERED_ELSEWHERE_TABLES,
  ARCHIVE_EXCLUDED_TABLES,
  MASTER_DATA_DUMP_TABLES,
} from "@/lib/reports/full-archive-export";

export function fullArchiveContract(): unknown {
  return {
    MASTER_DATA_DUMP_TABLES: MASTER_DATA_DUMP_TABLES.map((t) => ({ ...t })),
    // run.mjs sorts object keys, and these mappings' order is the archive's order: entries keep it.
    ARCHIVE_COVERED_ELSEWHERE_TABLES: Object.entries(
      ARCHIVE_COVERED_ELSEWHERE_TABLES,
    ),
    ARCHIVE_EXCLUDED_TABLES: Object.entries(ARCHIVE_EXCLUDED_TABLES),
  };
}
