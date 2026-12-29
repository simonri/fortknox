/** The browser half of Accounted src/lib/bookkeeping/charset-repair.ts; api.bookkeeping.charset_repair is the whole. */

/** The 0x80-0x9F block, where Windows-1252 is not Latin-1: 0x96 reads as an en dash, 0x85 as an ellipsis. */
const CP1252_TO_BYTE = new Map(
  Array.from({ length: 32 }, (_, i): [string, number] => [
    new TextDecoder("windows-1252").decode(Uint8Array.of(0x80 + i)),
    0x80 + i,
  ]),
);

/** True if the name carries the double-encoded signature (Â/Ã lead byte). */
export function hasMojibakeSignature(s: string): boolean {
  return /[ÂÃ]/.test(s);
}

/**
 * Reverse a double-encoded (UTF-8-bytes-read-as-CP1252-then-re-UTF-8) string,
 * or null when the input can't be one: a char outside CP1252, or bytes that
 * aren't valid UTF-8, which makes it a no-op on already-correct names.
 */
export function reverseMojibake(s: string): string | null {
  const bytes: number[] = [];
  for (const ch of s) {
    const cp = ch.codePointAt(0) ?? 0;
    const byte = cp <= 0xff ? cp : CP1252_TO_BYTE.get(ch);
    if (byte === undefined) return null;
    bytes.push(byte);
  }
  try {
    return new TextDecoder("utf-8", { fatal: true }).decode(
      new Uint8Array(bytes),
    );
  } catch {
    return null;
  }
}
