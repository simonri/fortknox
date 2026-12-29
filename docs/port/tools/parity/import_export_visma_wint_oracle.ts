/**
 * Visma's and WINT's provider mappers for the Python port (import_export.api.15), results as JSON leaves them.
 * record_import_export_visma_wint.py records them.
 */

import * as vismaMapper from "@/lib/providers/visma/mapper";
import * as wintMapper from "@/lib/providers/wint/mapper";

type Raw = Record<string, unknown>;
type Mappers = Record<string, (raw: Raw) => unknown>;

const plain = (value: unknown) => JSON.parse(JSON.stringify(value));

const VISMA: Mappers = {
  salesInvoice: vismaMapper.mapVismaToSalesInvoice,
  supplierInvoice: vismaMapper.mapVismaToSupplierInvoice,
  customer: vismaMapper.mapVismaToCustomer,
  supplier: vismaMapper.mapVismaToSupplier,
  journal: vismaMapper.mapVismaToJournal,
  account: vismaMapper.mapVismaToAccountingAccount,
  company: vismaMapper.mapVismaToCompanyInformation,
};

const WINT: Mappers = {
  salesInvoice: wintMapper.mapWintToSalesInvoice,
  customer: wintMapper.mapWintToCustomer,
  account: wintMapper.mapWintToAccountingAccount,
  company: wintMapper.mapWintToCompanyInformation,
};

export const visma = (name: string, raw: Raw) => plain(VISMA[name](raw));

export const wint = (name: string, raw: Raw) => plain(WINT[name](raw));
