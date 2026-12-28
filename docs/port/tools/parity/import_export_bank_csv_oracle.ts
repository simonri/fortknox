/**
 * What a bank's CSV parser claims and reads, or parseGenericCSV under a mapping, recorded by
 * record_import_export_file_formats.py (import_export.api.06).
 */

import {
  genericCSVFormat,
  parseGenericCSV,
} from "@/lib/import/bank-file/formats/generic-csv";
import { handelsbankenFormat } from "@/lib/import/bank-file/formats/handelsbanken";
import { icaBankenFormat } from "@/lib/import/bank-file/formats/ica-banken";
import type { GenericCSVColumnMapping } from "@/lib/import/bank-file/types";

const FORMATS = {
  handelsbanken: handelsbankenFormat,
  ica_banken: icaBankenFormat,
  generic_csv: genericCSVFormat,
};

export function readBankCsv(
  id: keyof typeof FORMATS,
  content: string,
  mapping: GenericCSVColumnMapping | null,
): unknown {
  const format = FORMATS[id];
  return {
    detected: format.detect(content, "export.csv"),
    parsed: mapping ? parseGenericCSV(content, mapping) : format.parse(content),
  };
}
