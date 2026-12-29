import type { BankFileFormatId } from "./types";

/**
 * The names of Accounted's src/lib/import/bank-file/formats.ts registry, which the import history shows. The parsers
 * and their detection run in the API (api.sie.bank_file.formats).
 */
const FORMAT_NAMES: Record<BankFileFormatId, string> = {
  camt053: "ISO 20022 camt.053",
  nordea: "Nordea",
  nordea_business: "Nordea Företag",
  seb: "SEB",
  swedbank: "Swedbank",
  handelsbanken: "Handelsbanken",
  mynt: "Mynt",
  lansforsakringar: "Länsförsäkringar",
  ica_banken: "ICA Banken",
  skandia: "Skandia",
  lunar: "Lunar",
  northmill: "Northmill",
  wise: "Wise",
  wise_statement: "Wise balance statement",
  generic_csv: "CSV (manuell mappning)",
};

/**
 * Get a format by its ID
 */
export function getFormat(id: BankFileFormatId): { name: string } | undefined {
  return Object.hasOwn(FORMAT_NAMES, id)
    ? { name: FORMAT_NAMES[id] }
    : undefined;
}
