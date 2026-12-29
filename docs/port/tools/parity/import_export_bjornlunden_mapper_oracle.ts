/**
 * Björn Lundén's provider mappers for the Python port (import_export.api.13), results as JSON leaves them.
 * record_import_export_bjornlunden_mapper.py records it.
 */

import * as mapper from "@/lib/providers/bjornlunden/mapper";

type Raw = Record<string, unknown>;

const MAPPERS: Record<string, (raw: Raw) => unknown> = {
  salesInvoice: mapper.mapBLToSalesInvoice,
  supplierInvoice: mapper.mapBLToSupplierInvoice,
  customer: mapper.mapBLToCustomer,
  supplier: mapper.mapBLToSupplier,
  journal: mapper.mapBLToJournal,
  account: mapper.mapBLToAccountingAccount,
  company: mapper.mapBLToCompanyInformation,
};

export const bjornlunden = (name: string, raw: Raw) =>
  JSON.parse(JSON.stringify(MAPPERS[name](raw)));
