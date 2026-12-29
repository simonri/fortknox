/**
 * Fortnox's provider mapper and the booking voucher a provider names, for the Python port (import_export.api.14), results
 * as JSON leaves them. record_import_export_fortnox_mapper.py records them.
 */

import * as fortnoxMapper from "@/lib/providers/fortnox/mapper";
import {
  parseSourceVoucherRef,
  sourceVoucherFromParts,
} from "@/lib/providers/source-voucher";

type Raw = Record<string, unknown>;

const plain = (value: unknown) => JSON.parse(JSON.stringify(value));

const MAPPERS: Record<string, (raw: Raw) => unknown> = {
  salesInvoice: fortnoxMapper.mapFortnoxToSalesInvoice,
  supplierInvoice: fortnoxMapper.mapFortnoxToSupplierInvoice,
  customer: fortnoxMapper.mapFortnoxToCustomer,
  supplier: fortnoxMapper.mapFortnoxToSupplier,
  journal: fortnoxMapper.mapFortnoxToJournal,
  account: fortnoxMapper.mapFortnoxToAccountingAccount,
  company: fortnoxMapper.mapFortnoxToCompanyInformation,
  notOpen: fortnoxMapper.fortnoxSupplierInvoiceNotOpen,
  settled: fortnoxMapper.fortnoxSupplierInvoiceSettled,
};

export const fortnox = (name: string, raw: Raw) => plain(MAPPERS[name](raw));

export const voucher = (value: unknown, series: unknown) => [
  parseSourceVoucherRef(value),
  sourceVoucherFromParts(series, value),
];
