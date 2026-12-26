/**
 * The provider invoice mappers for the Python port (import_export.api.02): the rate index as a plain object, which
 * run.mjs passes, and the result as JSON leaves it. record_import_export_invoice_mappers.py records it.
 */

import {
  type CandidateRow,
  planInvoiceLineCompletion,
} from "@/extensions/general/arcim-migration/lib/complete-invoice-lines";
import {
  type FxRateIndex,
  mapSalesInvoice,
  mapSupplierInvoice,
} from "@/extensions/general/arcim-migration/lib/entity-mapper";
import type { SalesInvoiceDto, SupplierInvoiceDto } from "@/lib/providers/dto";
import type { ExchangeRate } from "@/types";

type Rates = Record<string, ExchangeRate>;

const index = (rates: Rates): FxRateIndex => new Map(Object.entries(rates));
const plain = (value: unknown) => JSON.parse(JSON.stringify(value));

export const sales = (dto: SalesInvoiceDto, rates: Rates) =>
  plain(mapSalesInvoice(dto, "user", "company", "customer", index(rates)));

export const supplier = (dto: SupplierInvoiceDto, rates: Rates) =>
  plain(mapSupplierInvoice(dto, "user", "company", "supplier", index(rates)));

export function plan(row: CandidateRow, dto: SalesInvoiceDto) {
  const result = plain(planInvoiceLineCompletion(row, dto, "company"));
  return "plan" in result
    ? {
        items: result.plan.items,
        header: result.plan.header,
        vatUnresolved: result.vatUnresolved,
      }
    : result;
}
