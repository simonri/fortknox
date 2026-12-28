/**
 * Text of an import file the browser parses, ready for the parsers (Accounted src/lib/import/shared/encoding.ts; the
 * server decodes the bytes in api.sie.shared.encoding).
 */

import {
  hasMojibakeSignature,
  reverseMojibake,
} from "@/lib/bookkeeping/charset-repair";

/**
 * Re-decode a string that suffered the canonical "UTF-8 bytes read as
 * Windows-1252" mojibake (e.g. "MalmÃ¶" → "Malmö", "GÃ–TEBORG" → "GÖTEBORG").
 *
 * The reversal is reverseMojibake (lib/bookkeeping/charset-repair), the one
 * definition: it maps each Windows-1252 character back to the byte it was
 * read from, which matters for uppercase Å/Ä/Ö, whose second UTF-8 byte
 * (0x85/0x84/0x96) reads as U+2026/U+201E/U+2013, far above 0xFF. Truncating those
 * code points to a byte destroyed the letter. The decode is strict, so a
 * string that is not a clean double encoding (already-correct text, a mix of
 * both) is returned unchanged rather than half-repaired.
 */
export function decodeStringContent(content: string): string {
  if (!hasMojibakeSignature(content)) return content;
  return reverseMojibake(content) ?? content;
}

/**
 * Normalize line endings to \n
 */
export function normalizeLineEndings(content: string): string {
  return content.replace(/\r\n/g, "\n").replace(/\r/g, "\n");
}

/**
 * Strip BOM (Byte Order Mark) from start of content.
 *
 * Also strips the literal mojibake form "ï»¿" (U+00EF U+00BB U+00BF): a
 * UTF-8 BOM whose bytes were decoded as Windows-1252/Latin-1 upstream.
 * Covers string-entry paths that were pre-decoded outside decodeFileContent.
 */
export function stripBOM(content: string): string {
  if (content.charCodeAt(0) === 0xfeff) {
    return content.slice(1);
  }
  if (content.startsWith("ï»¿")) {
    return content.slice(3);
  }
  return content;
}

/**
 * Excel writes `sep=;` as the first line so a double-click opens the file with
 * the right delimiter. It is an instruction to a spreadsheet, not data, and
 * the format detectors read the FIRST line to identify a file: left in place
 * it hides the real header. Only the exact one-character form is matched, so
 * a data row that begins with "sep=" survives.
 */
const EXCEL_SEPARATOR_HINT_RE = /^"?sep=.?"?\s*$/i;

function stripSeparatorHint(content: string): string {
  const firstBreak = content.indexOf("\n");
  const firstLine = firstBreak === -1 ? content : content.slice(0, firstBreak);
  if (!EXCEL_SEPARATOR_HINT_RE.test(firstLine)) return content;
  return firstBreak === -1 ? "" : content.slice(firstBreak + 1);
}

/**
 * Prepare file content for parsing: strip BOM, normalize line endings, handle
 * encoding, and drop Excel's `sep=` hint line so the real header is first.
 */
export function prepareContent(content: string): string {
  return stripSeparatorHint(
    normalizeLineEndings(stripBOM(decodeStringContent(content))),
  );
}
