/**
 * The values of reports' that import_export.api.06 needs before reports lands (RULINGS 1), recorded by
 * record_import_export_accounts.py.
 */

import { ARCHIVE_OVERHEAD_BYTES } from "@/lib/reports/full-archive-export";
import { UTF8_BOM } from "@/lib/reports/xlsx-export";

export function reportValues(): unknown {
  return { ARCHIVE_OVERHEAD_BYTES, UTF8_BOM };
}
