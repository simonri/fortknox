/**
 * Oracle for the documents module's parity pins (documents.api.01) that are not a single exported call:
 *
 * - matchScore: one receipt against one bank row as the matching engine scores it: calculateMerchantSimilarity,
 *   amountVarianceForMatch and calculateMatchConfidence over the result of the other two.
 * - pricedInvoice: inbox-convert.ts's priced-item arithmetic (line_total, vat_amount, the folded lines and the
 *   invoice's subtotal, vat_amount and total), copied from convertInboxItemToSupplierInvoice where it is inline, and
 *   run through Accounted's own roundOre and foldSellerVatIntoCost.
 * Recorded by record_documents.py; nothing here is Accounted code beyond what it imports.
 */

import { foldSellerVatIntoCost } from "@/lib/bookkeeping/vat-registration";
import {
  amountVarianceForMatch,
  calculateMatchConfidence,
  calculateMerchantSimilarity,
} from "@/lib/documents/core-receipt-matcher";
import { roundOre } from "@/lib/money";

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
}

/** inbox-convert.ts lines 177-223, minus the fields that are copied through untouched. */
export function pricedInvoice(
  lines: Line[],
  defaultVatRate: number,
  fold: boolean,
): unknown {
  const pricedItems = lines.map((line) => {
    const vatRate = line.vat_rate ?? defaultVatRate;
    const lineTotal =
      line.amount != null
        ? roundOre(line.amount)
        : roundOre((line.quantity ?? 1) * (line.unit_price ?? 0));
    const vatAmount = roundOre(lineTotal * vatRate);
    return {
      quantity: line.amount != null ? 1 : (line.quantity ?? 1),
      unit_price: line.amount != null ? lineTotal : (line.unit_price ?? 0),
      line_total: lineTotal,
      vat_rate: vatRate,
      vat_amount: vatAmount,
    };
  });
  const sellerVatFold = fold ? foldSellerVatIntoCost(pricedItems) : null;
  const items = sellerVatFold ? sellerVatFold.lines : pricedItems;
  const subtotal = items.reduce((sum, i) => sum + i.line_total, 0);
  const totalVat = items.reduce((sum, i) => sum + i.vat_amount, 0);
  const total = roundOre(subtotal + totalVat);
  return {
    items,
    subtotal: roundOre(subtotal),
    vat_amount: roundOre(totalVat),
    total,
  };
}
