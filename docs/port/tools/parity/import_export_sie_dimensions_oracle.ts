/**
 * The dimensions an SIE file mentions, for the Python port (import_export.api.09): what Accounted's parser reads from the
 * file, narrowed to what collectSIEDimensionUsage looks at, and the usage it collects.
 * record_import_export_sie_dimensions.py records it.
 */

import { collectSIEDimensionUsage } from "@/lib/import/sie-dimensions";
import { parseSIEFile } from "@/lib/import/sie-parser";
import { SIE_RESERVED_DIMENSIONS } from "@/lib/reports/sie-export";

export function usage(content: string): unknown {
  const parsed = parseSIEFile(content);
  const { dims, values, taggedLines, invalidCodes } =
    collectSIEDimensionUsage(parsed);
  return JSON.parse(
    JSON.stringify({
      parsed: {
        dimensions: parsed.dimensions,
        dimensionValues: parsed.dimensionValues,
        vouchers: parsed.vouchers.map((voucher) => ({
          lines: voucher.lines.map(({ dimensions }) => ({ dimensions })),
        })),
        objectOpeningBalances: parsed.objectOpeningBalances,
        objectClosingBalances: parsed.objectClosingBalances,
      },
      dims: [...dims].map(([number, { name, parent }]) => [
        number,
        name,
        parent ?? null,
      ]),
      values: [...values.values()].map(({ sieDimNo, code, name }) => [
        sieDimNo,
        code,
        name,
      ]),
      taggedLines,
      invalidCodes: [...invalidCodes].sort(),
    }),
  );
}

export function reserved(): unknown {
  return Object.entries(SIE_RESERVED_DIMENSIONS).map(
    ([number, { name, parent }]) => [Number(number), name, parent ?? null],
  );
}
