/**
 * Bokio's and Briox's provider mappers and the evidence of a Bokio voucher for the Python port (import_export.api.13),
 * results as JSON leaves them. record_import_export_bokio_briox.py records them.
 */

import type { BokioVoucherEvidence } from "@/lib/providers/bokio/attachments";
import * as bokioMapper from "@/lib/providers/bokio/mapper";
import { enrichBokioSupplierInvoice } from "@/lib/providers/bokio/supplier-evidence";
import * as brioxMapper from "@/lib/providers/briox/mapper";

type Raw = Record<string, unknown>;

const plain = (value: unknown) => JSON.parse(JSON.stringify(value));

const BOKIO: Record<string, (raw: Raw) => unknown> = {
  salesInvoice: bokioMapper.mapBokioToSalesInvoice,
  creditNote: bokioMapper.mapBokioToCreditNote,
  supplierInvoice: bokioMapper.mapBokioToSupplierInvoice,
  customer: bokioMapper.mapBokioToCustomer,
  supplier: bokioMapper.mapBokioToSupplier,
  journal: bokioMapper.mapBokioToJournal,
  account: bokioMapper.mapBokioToAccountingAccount,
  company: bokioMapper.mapBokioToCompanyInformation,
};

const BRIOX: Record<string, (raw: Raw) => unknown> = {
  salesInvoice: brioxMapper.mapBrioxToSalesInvoice,
  supplierInvoice: brioxMapper.mapBrioxToSupplierInvoice,
  customer: brioxMapper.mapBrioxToCustomer,
  supplier: brioxMapper.mapBrioxToSupplier,
  journal: brioxMapper.mapBrioxToJournal,
  account: brioxMapper.mapBrioxToAccountingAccount,
  company: brioxMapper.mapBrioxToCompanyInformation,
};

export const bokio = (name: string, raw: Raw) => plain(BOKIO[name](raw));

export const briox = (name: string, raw: Raw) => plain(BRIOX[name](raw));

export const evidence = (raw: Raw, entry: BokioVoucherEvidence | null) =>
  plain(
    enrichBokioSupplierInvoice(
      bokioMapper.mapBokioToSupplierInvoice(raw),
      entry ?? undefined,
    ),
  );
