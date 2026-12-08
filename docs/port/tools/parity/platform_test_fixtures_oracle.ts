// The test fixtures platform.knowledge.03 ports into services/api/src/api/tests/fixtures/ (camt053, mail_html,
// report_books, representative_companies, streamed_xlsx, full_raw_transaction, engine_input), read at the pin so the
// Python copies are pinned to them (record_platform_test_fixtures.py).
import { createHash } from "node:crypto";
import * as camt053 from "@/tests/fixtures/camt053";
import { fullRawTransaction } from "@/tests/fixtures/full-raw-transaction";
import * as mailHtml from "@/tests/fixtures/mail-html";
import {
  REPRESENTATIVE_COMPANIES,
  representativeCompanyTables,
} from "@/tests/fixtures/representative-companies";
import {
  HANDELSBANKEN_XLSX_ROWS,
  type StreamedZipOptions,
  streamedXlsx,
  type XlsxSheet,
} from "@/tests/fixtures/streamed-xlsx";

const sha256 = (text: string) =>
  createHash("sha256").update(text, "utf8").digest("hex");

/** Every string constant of camt053.ts and mail-html.ts, as its length and sha256. */
export function fixtureStrings(): unknown {
  const out: Record<string, { length: number; sha256: string }> = {};
  for (const [name, value] of Object.entries({ ...camt053, ...mailHtml })) {
    if (typeof value === "string")
      out[name] = { length: value.length, sha256: sha256(value) };
  }
  return {
    strings: out,
    mailFixtureNames: mailHtml.MAIL_HTML_FIXTURES.map(([label, html]) => [
      label,
      sha256(html),
    ]),
  };
}

/** A streamed workbook's bytes as hex. */
export function streamedXlsxHex(
  sheet: XlsxSheet,
  options?: StreamedZipOptions,
): string {
  return Buffer.from(streamedXlsx(sheet, options)).toString("hex");
}

export function handelsbankenRows(): unknown {
  return HANDELSBANKEN_XLSX_ROWS;
}

export function representativeCompanies(): unknown {
  return REPRESENTATIVE_COMPANIES.map((c) => ({
    company: c,
    tables: representativeCompanyTables(c),
  }));
}

/** The full row with its random external_id replaced by its shape. */
export function fullRawTransactionShape(): unknown {
  const row = fullRawTransaction();
  return {
    ...row,
    external_id: /^full-raw-[0-9a-z]{1,8}$/.test(row.external_id)
      ? "full-raw-<random>"
      : row.external_id,
  };
}
