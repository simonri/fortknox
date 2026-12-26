/**
 * The import file parsers for the Python port (import_export.api.02): parseSuppliersFile over CSV text, which run.mjs
 * can pass where it cannot pass an ArrayBuffer. record_import_export_files.py records it.
 */
import { parseSuppliersFile } from "@/lib/import/suppliers/parser";

export function parseSuppliersCsv(text: string) {
  return parseSuppliersFile(
    new TextEncoder().encode(text).buffer as ArrayBuffer,
    "leverantorer.csv",
  );
}
