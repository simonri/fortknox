/**
 * What Accounted's SIE parser reads from a file and says about it, for the Python port (import_export.api.11).
 * record_import_export_sie_parser.py records it.
 */

import { parseSIEFile, validateSIEFile } from "@/lib/import/sie-parser";

function localDay(date: Date): string {
  const pad = (part: number) => String(part).padStart(2, "0");
  return `${String(date.getFullYear()).padStart(4, "0")}-${pad(date.getMonth() + 1)}-${pad(date.getDate())}`;
}

/** As JSON has it: a day for a date, null for a NaN year index, no key for an undefined value. */
function plain(value: unknown): unknown {
  if (value instanceof Date) return localDay(value);
  if (Array.isArray(value)) return value.map(plain);
  if (value && typeof value === "object") {
    return Object.fromEntries(
      Object.entries(value).flatMap(([key, item]) =>
        item === undefined ? [] : [[key, plain(item)]],
      ),
    );
  }
  return typeof value === "number" && Number.isNaN(value) ? null : value;
}

export function read(content: string, importOpeningBalances: boolean): unknown {
  const parsed = parseSIEFile(content);
  return plain({
    parsed,
    validation: validateSIEFile(parsed, { importOpeningBalances }),
  });
}
