/**
 * Oracle for bookkeeping.api.16 part 3: the source type lists that decide which corrections a verifikat takes. Recorded
 * by record_bookkeeping_api16_part3.py; nothing here is Accounted code.
 */

import { LINE_RATTELSE_EXCLUDED_SOURCES } from "@/lib/core/bookkeeping/correction-paths";
import { DATE_FIXED_SOURCE_TYPES } from "@/lib/core/bookkeeping/date-fixed-source-types";

export function sourceListsCase() {
  return {
    lineExcluded: LINE_RATTELSE_EXCLUDED_SOURCES,
    dateFixed: DATE_FIXED_SOURCE_TYPES,
  };
}
