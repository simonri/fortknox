/** Trim a string-or-blank cell, returning null when empty. */
export function cellOrNull(value: unknown): string | null {
  if (value === null || value === undefined) return null;
  const str = String(value).trim();
  return str === "" ? null : str;
}
