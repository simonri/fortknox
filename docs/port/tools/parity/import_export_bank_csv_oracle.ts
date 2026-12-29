/**
 * What a bank's CSV parser claims and reads, or parseGenericCSV under a mapping, recorded by
 * record_import_export_file_formats.py (import_export.api.06, api.07, api.18).
 */

import {
  genericCSVFormat,
  parseGenericCSV,
} from "@/lib/import/bank-file/formats/generic-csv";
import { handelsbankenFormat } from "@/lib/import/bank-file/formats/handelsbanken";
import { icaBankenFormat } from "@/lib/import/bank-file/formats/ica-banken";
import { lansforsakringarFormat } from "@/lib/import/bank-file/formats/lansforsakringar";
import { lunarFormat } from "@/lib/import/bank-file/formats/lunar";
import { myntFormat } from "@/lib/import/bank-file/formats/mynt";
import { nordeaFormat } from "@/lib/import/bank-file/formats/nordea";
import { nordeaBusinessFormat } from "@/lib/import/bank-file/formats/nordea-business";
import { northmillFormat } from "@/lib/import/bank-file/formats/northmill";
import { sebFormat } from "@/lib/import/bank-file/formats/seb";
import { skandiaFormat } from "@/lib/import/bank-file/formats/skandia";
import { swedbankFormat } from "@/lib/import/bank-file/formats/swedbank";
import { wiseFormat } from "@/lib/import/bank-file/formats/wise";
import { wiseStatementFormat } from "@/lib/import/bank-file/formats/wise-statement";
import type { GenericCSVColumnMapping } from "@/lib/import/bank-file/types";

const FORMATS = {
  handelsbanken: handelsbankenFormat,
  ica_banken: icaBankenFormat,
  generic_csv: genericCSVFormat,
  lansforsakringar: lansforsakringarFormat,
  lunar: lunarFormat,
  mynt: myntFormat,
  nordea: nordeaFormat,
  nordea_business: nordeaBusinessFormat,
  northmill: northmillFormat,
  seb: sebFormat,
  skandia: skandiaFormat,
  swedbank: swedbankFormat,
  wise: wiseFormat,
  wise_statement: wiseStatementFormat,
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
