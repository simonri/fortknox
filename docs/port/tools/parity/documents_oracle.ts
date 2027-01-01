/**
 * Oracle for the documents module's parity pins (documents.api.01) that are not a single exported call:
 *
 * - matchScore: one receipt against one bank row as the matching engine scores it: calculateMerchantSimilarity,
 *   amountVarianceForMatch and calculateMatchConfidence over the result of the other two.
 * - pricedInvoice: inbox-convert.ts's priced-item arithmetic (line_total, vat_amount, the document's VAT
 *   spread over the lines, the folded lines and the invoice's subtotal, vat_amount and total), copied from
 *   convertInboxItemToSupplierInvoice where it is inline, and run through the functions it imports.
 * - the extraction pins of documents.api.02: the SCHEMAS table and arkiv's FIELD_PREDICATES as values, and the
 *   extract functions that take a schema, called with the schema of a named type (schemaForType), so a fixture
 *   carries the type name instead of the whole definition.
 * - inboxFieldsParse: UpdateInboxItemFieldsSchema.safeParse, the output or the issues' code, path and message.
 * Recorded by record_documents.py; nothing here is Accounted code beyond what it imports.
 */

import { FIELD_PREDICATES } from "@/lib/arkiv/facts/predicates";
import { netVat } from "@/lib/bookkeeping/gross-split";
import { rateForStoredRowVat } from "@/lib/bookkeeping/supplier-invoice-registration-lines";
import { foldSellerVatIntoCost } from "@/lib/bookkeeping/vat-registration";
import {
  amountVarianceForMatch,
  calculateMatchConfidence,
  calculateMerchantSimilarity,
} from "@/lib/documents/core-receipt-matcher";
import { eagerFields, eagerSchema } from "@/lib/documents/extract/eager";
import {
  buildExtractSystem,
  selectPages,
} from "@/lib/documents/extract/extract";
import type { PageText } from "@/lib/documents/extract/locate";
import { mergeReadings, runChecks } from "@/lib/documents/extract/merge";
import {
  fieldKinds,
  jsonSchemaFor,
  primaryFields,
  SCHEMAS,
  schemaForType,
} from "@/lib/documents/extract/schemas";
import { auditSample } from "@/lib/documents/extract/store";
import { UpdateInboxItemFieldsSchema } from "@/lib/documents/inbox-item-actions";
import { roundOre } from "@/lib/money";
import { supplierInvoicePayableTotal } from "@/lib/supplier-invoices/create";
import { allocateDocumentVat } from "@/lib/vat/document-vat";

interface Side {
  merchant: string;
  amount: number | null;
  currency: string;
  sek: number | null;
}

export function matchScore(
  receipt: Side,
  tx: Side,
  dateVariance: number,
): unknown {
  const similarity = calculateMerchantSimilarity(receipt.merchant, tx.merchant);
  const variance = amountVarianceForMatch(
    receipt.amount,
    receipt.currency,
    receipt.sek,
    tx.amount ?? 0,
    tx.currency,
    tx.sek ?? 0,
  );
  return {
    similarity,
    variance,
    ...calculateMatchConfidence(dateVariance, variance, similarity),
  };
}

interface Line {
  amount?: number | null;
  quantity?: number | null;
  unit_price?: number | null;
  vat_rate?: number | null;
  vat_amount?: number | null;
}

/** inbox-convert.ts's pricedItems to total, minus the fields that are copied through untouched. */
export function pricedInvoice(
  lines: Line[],
  defaultVatRate: number,
  fold: boolean,
  vatBreakdown: { vat_rate: number; vat_amount: number }[] | null,
  reverseCharge: boolean,
): unknown {
  const pricedItems = lines.map((line) => {
    const vatRate = line.vat_rate ?? defaultVatRate;
    const lineTotal =
      line.amount != null
        ? roundOre(line.amount)
        : roundOre((line.quantity ?? 1) * (line.unit_price ?? 0));
    return {
      quantity: line.amount != null ? 1 : (line.quantity ?? 1),
      unit_price: line.amount != null ? lineTotal : (line.unit_price ?? 0),
      line_total: lineTotal,
      vat_rate: vatRate,
      vat_amount:
        line.vat_amount != null
          ? roundOre(line.vat_amount)
          : netVat(lineTotal, vatRate),
    };
  });
  const documentVat = allocateDocumentVat(
    pricedItems.map((line, index) => ({
      lineTotal: line.line_total,
      rate: line.vat_rate,
      overrideVat: lines[index].vat_amount ?? null,
    })),
    vatBreakdown?.map((entry) => ({
      rate: entry.vat_rate,
      vatAmount: entry.vat_amount,
    })) ?? null,
  );
  if (!documentVat.ok)
    return { code: documentVat.code, details: documentVat.details };
  documentVat.lineVat.forEach((lineVat, index) => {
    pricedItems[index].vat_amount = lineVat;
    pricedItems[index].vat_rate = rateForStoredRowVat(
      pricedItems[index].line_total,
      pricedItems[index].vat_rate,
      lineVat,
    );
  });
  const sellerVatFold = fold ? foldSellerVatIntoCost(pricedItems) : null;
  const items = sellerVatFold ? sellerVatFold.lines : pricedItems;
  const subtotal = items.reduce((sum, i) => sum + i.line_total, 0);
  const totalVat = items.reduce((sum, i) => sum + i.vat_amount, 0);
  return {
    items,
    vat_by_rate: documentVat.byRate,
    subtotal: roundOre(subtotal),
    vat_amount: roundOre(totalVat),
    total: supplierInvoicePayableTotal(subtotal, totalVat, reverseCharge),
  };
}

export function extractSchemas(): unknown {
  return SCHEMAS;
}

export function fieldPredicates(): unknown {
  return FIELD_PREDICATES;
}

/** Everything derived from one schema: the JSON schema, the field kinds, the primary and eager fields. */
export function schemaViews(type: string | null): unknown {
  const def = schemaForType(type);
  return {
    schemaType: def.schemaType,
    jsonSchema: jsonSchemaFor(def),
    fieldKinds: fieldKinds(def),
    primary: [...primaryFields(def)],
    eager: [...eagerFields(def.schemaType)],
    eagerSchema: eagerSchema(def),
  };
}

export function extractSystem(
  type: string,
  company: { name: string; orgNumber: string | null },
): unknown {
  return buildExtractSystem(schemaForType(type), company);
}

export function extractPages(pages: PageText[], type: string): unknown {
  return selectPages(pages, schemaForType(type)).map((p) => ({
    pageNo: p.pageNo,
    text: p.text,
  }));
}

export function merge(
  type: string,
  a: Record<string, unknown>,
  b: Record<string, unknown>,
): unknown {
  const def = schemaForType(type);
  const out = mergeReadings(def, a, b);
  return { ...out, rechecked: runChecks(def, out.payload) };
}

export function audit(
  documentId: string,
  type: string,
  reviewFields: string[],
  oneIn?: number,
): unknown {
  return auditSample(documentId, schemaForType(type), reviewFields, oneIn);
}

export function inboxFieldsParse(body: unknown): unknown {
  const out = UpdateInboxItemFieldsSchema.safeParse(body);
  if (out.success) return { success: true, data: out.data };
  return {
    success: false,
    issues: out.error.issues.map((i) => ({
      code: i.code,
      path: i.path,
      message: i.message,
    })),
  };
}
