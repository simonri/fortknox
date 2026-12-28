/**
 * Oracle for the year-end stock count (closing.api.16 part 1): the arithmetic from a list's rows to the lagerförändring's lines, and
 * what the inventeringslista prints. Recorded by docs/port/tools/parity/record_closing_api16_stock_count.py.
 */

import { createRequire } from "node:module";
import { join } from "node:path";
import {
  StockCountPDF,
  type StockCountPdfInput,
} from "@/lib/bokslut/stock-count/pdf";
import {
  categoryTotals,
  type StockCategory,
  type StockRowInput,
  stockAdjustmentLines,
  stockAdjustments,
  stockRowValue,
} from "@/lib/bokslut/stock-count/valuation";

// A package, not an "@/" path: resolved from the Accounted copy the recorder runs in.
const { renderToBuffer } = createRequire(join(process.cwd(), "package.json"))(
  "@react-pdf/renderer",
) as typeof import("@react-pdf/renderer");

export function stockCount(
  rows: Array<StockRowInput & { category: StockCategory }>,
  ledger: Record<string, number>,
) {
  const totals = categoryTotals(rows);
  const adjustments = stockAdjustments(totals, ledger);
  return {
    values: rows.map(stockRowValue),
    totals,
    adjustments,
    lines: stockAdjustmentLines(adjustments),
  };
}

const ownText = (node: unknown): string =>
  Array.isArray(node)
    ? node.map(ownText).join("")
    : typeof node === "string" || typeof node === "number"
      ? String(node)
      : "";

/** Every text of the element tree in document order, the empty cells and the page counter left out. */
function printed(node: unknown): string[] {
  if (Array.isArray(node)) return node.flatMap(printed);
  if (typeof node !== "object" || node === null || !("props" in node))
    return [];
  const { type, props } = node as {
    type: unknown;
    props: { children?: unknown };
  };
  if (type !== "TEXT") return printed(props.children);
  const text = ownText(props.children);
  return text === "" ? [] : [text];
}

export async function stockCountPdf(input: StockCountPdfInput) {
  const document = StockCountPDF({ input });
  const file = await renderToBuffer(document);
  return {
    texts: printed(document),
    pages: file.toString("latin1").match(/\/Type \/Page\b(?!s)/g)?.length ?? 0,
  };
}
