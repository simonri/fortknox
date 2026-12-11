// The owner values platform.tests.08 copied into their owners' packages (RULINGS 1) for the kontantmetod new-year
// payment suite, read at the pin so the Python copies are pinned to them (record_platform_owner_values.py). The two
// modules pull in server-only imports, so the recorder runs this with --conditions react-server.
import { KONTANTMETOD_CARRY_SUPPLIER_STATUSES } from "@/lib/core/bookkeeping/kontantmetod-cutoff";
import {
  VAT_ACCOUNTS,
  VAT_INPUT_ACCOUNTS,
  VAT_OUTPUT_ACCOUNTS,
  VAT_SETTLEMENT_NET_ACCOUNTS,
} from "@/lib/reports/vat-declaration";

export function kontantmetodVatOwnerValues(): unknown {
  return {
    VAT_ACCOUNTS,
    VAT_OUTPUT_ACCOUNTS,
    VAT_INPUT_ACCOUNTS,
    VAT_SETTLEMENT_NET_ACCOUNTS,
    KONTANTMETOD_CARRY_SUPPLIER_STATUSES,
  };
}
