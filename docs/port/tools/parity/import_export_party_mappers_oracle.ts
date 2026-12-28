/**
 * The migration's customer and supplier mappers and the provider mappers in front of them, for the Python port
 * (import_export.api.03). Results are as JSON leaves them; an encrypted personnummer is recorded as `ENC(<plaintext>)`.
 * record_import_export_party_mappers.py records it.
 */

import {
  inferTypeFromParty,
  invoiceStubCustomerType,
  mapCustomer,
  mapSupplier,
  partyCountry,
} from "@/extensions/general/arcim-migration/lib/entity-mapper";
import * as bjornlunden from "@/lib/providers/bjornlunden/mapper";
import * as bokio from "@/lib/providers/bokio/mapper";
import { enrichBokioSupplierInvoice } from "@/lib/providers/bokio/supplier-evidence";
import * as briox from "@/lib/providers/briox/mapper";
import type { CustomerDto, SupplierDto } from "@/lib/providers/dto";
import * as fortnox from "@/lib/providers/fortnox/mapper";
import * as visma from "@/lib/providers/visma/mapper";
import * as wint from "@/lib/providers/wint/mapper";
import { decryptPersonnummer } from "@/lib/salary/personnummer";

type Raw = Record<string, unknown>;

const plain = (value: unknown) => JSON.parse(JSON.stringify(value));

const MAPPERS: Record<string, (raw: Raw) => unknown> = {
  "bjornlunden.customer": bjornlunden.mapBLToCustomer,
  "bjornlunden.supplier": bjornlunden.mapBLToSupplier,
  "bjornlunden.salesInvoice": bjornlunden.mapBLToSalesInvoice,
  "bjornlunden.supplierInvoice": bjornlunden.mapBLToSupplierInvoice,
  "bokio.customer": bokio.mapBokioToCustomer,
  "bokio.supplier": bokio.mapBokioToSupplier,
  "bokio.salesInvoice": bokio.mapBokioToSalesInvoice,
  "bokio.supplierInvoice": bokio.mapBokioToSupplierInvoice,
  "bokio.enrichedSupplierInvoice": (raw) =>
    enrichBokioSupplierInvoice(bokio.mapBokioToSupplierInvoice(raw)),
  "briox.customer": briox.mapBrioxToCustomer,
  "briox.supplier": briox.mapBrioxToSupplier,
  "briox.salesInvoice": briox.mapBrioxToSalesInvoice,
  "briox.supplierInvoice": briox.mapBrioxToSupplierInvoice,
  "fortnox.customer": fortnox.mapFortnoxToCustomer,
  "fortnox.supplier": fortnox.mapFortnoxToSupplier,
  "fortnox.salesInvoice": fortnox.mapFortnoxToSalesInvoice,
  "fortnox.supplierInvoice": fortnox.mapFortnoxToSupplierInvoice,
  "visma.customer": visma.mapVismaToCustomer,
  "visma.supplier": visma.mapVismaToSupplier,
  "visma.salesInvoice": visma.mapVismaToSalesInvoice,
  "visma.supplierInvoice": visma.mapVismaToSupplierInvoice,
  "wint.customer": wint.mapWintToCustomer,
};

export const providerDto = (mapper: string, raw: Raw) =>
  plain(MAPPERS[mapper](raw));

export function customer(dto: CustomerDto, provider: string | null) {
  const row = mapCustomer(dto, "user", "company", provider ?? undefined);
  if (typeof row.personal_number === "string") {
    row.personal_number = `ENC(${decryptPersonnummer(row.personal_number)})`;
  }
  return plain({
    row,
    fromParty: inferTypeFromParty(dto.party, dto.vatNumber),
    stub: invoiceStubCustomerType(dto.party, dto.vatNumber),
    country: partyCountry(dto.party.postalAddress?.countryCode),
  });
}

export const supplier = (dto: SupplierDto, activeAccounts: string[]) =>
  plain(mapSupplier(dto, "user", "company", new Set(activeAccounts)));
