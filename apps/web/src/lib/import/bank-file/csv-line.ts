/** A CSV line in its fields, quotes respected (Accounted src/lib/import/bank-file/formats/nordea.ts parseCSVLine). */
export function parseCSVLine(line: string, delimiter: string): string[] {
  const fields: string[] = [];
  let current = "";
  let inQuotes = false;

  for (let i = 0; i < line.length; i++) {
    const char = line[i];

    if (char === '"') {
      if (inQuotes && line[i + 1] === '"') {
        current += '"';
        i++; // Skip escaped quote
      } else {
        inQuotes = !inQuotes;
      }
    } else if (char === delimiter && !inQuotes) {
      fields.push(current);
      current = "";
    } else {
      current += char;
    }
  }

  // Push last field: if inQuotes is still true, the quote was unclosed.
  // Treat the accumulated data as-is rather than silently merging fields.
  fields.push(current);
  return fields;
}
