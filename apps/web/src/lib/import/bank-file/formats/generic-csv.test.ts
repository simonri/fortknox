/** The generic CSV cases of Accounted's bank-file/__tests__/parser.test.ts, for the parser the mapping step runs. */
import { describe, expect, it } from "vitest";
import { parseCSVLine } from "../csv-line";
import {
  genericDecimalMark,
  getCSVPreview,
  normalizeMinusSign,
  parseGenericCSV,
} from "./generic-csv";

/** What the server reads a file by when nobody maps it. */
const unattended = (content: string) =>
  parseGenericCSV(content, {
    date: 0,
    description: 1,
    amount: 2,
    delimiter: ",",
    decimal_separator: null,
    skip_rows: 1,
    date_format: "YYYY-MM-DD",
  });

describe("generic CSV behind Excel's sep= hint line", () => {
  const content = [
    "sep=;",
    "Datum;Text;Summa",
    "2026-01-15;SPOTIFY;-99,00",
    "2026-01-16;ICA;-10,50",
  ].join("\r\n");

  it("previews the header as the first row, so the mapping step counts its fields per delimiter", () => {
    expect(getCSVPreview(content, ";", 1)[0]).toEqual([
      "Datum",
      "Text",
      "Summa",
    ]);
    expect(getCSVPreview(content, ",", 1)[0]).toHaveLength(1);
  });

  it("parses every data row with the header as the one skipped row", () => {
    const result = parseGenericCSV(content, {
      date: 0,
      description: 1,
      amount: 2,
      delimiter: ";",
      decimal_separator: ",",
      skip_rows: 1,
      date_format: "YYYY-MM-DD",
    });
    expect(
      result.transactions.map((t) => [t.date, t.description, t.amount]),
    ).toEqual([
      ["2026-01-15", "SPOTIFY", -99],
      ["2026-01-16", "ICA", -10.5],
    ]);
  });
});

describe("parseGenericCSV: column bounds checking", () => {
  it("skips rows with too few columns and adds warning", () => {
    const content = [
      "Date,Description,Amount",
      "2024-01-15,Test,-100.00",
      "2024-01-16,Short", // Only 2 columns, mapping needs column 2 (amount)
    ].join("\n");

    const result = parseGenericCSV(content, {
      date: 0,
      description: 1,
      amount: 2,
      delimiter: ",",
      decimal_separator: ".",
      skip_rows: 1,
      date_format: "YYYY-MM-DD",
    });

    expect(result.transactions).toHaveLength(1);
    expect(result.transactions[0].description).toBe("Test");
    expect(result.stats.skipped_rows).toBe(1);
    expect(
      result.issues.some((i) =>
        i.message.includes("columns but mapping requires"),
      ),
    ).toBe(true);
  });

  it("skips rows when mapping index exceeds field count", () => {
    const content = ["A,B", "val1,val2"].join("\n");

    const result = parseGenericCSV(content, {
      date: 0,
      description: 1,
      amount: 5, // Column 5 does not exist (only 2 columns)
      delimiter: ",",
      decimal_separator: ".",
      skip_rows: 1,
      date_format: "YYYY-MM-DD",
    });

    expect(result.transactions).toHaveLength(0);
    expect(result.stats.skipped_rows).toBe(1);
    expect(result.issues).toHaveLength(1);
  });

  it("parses normally when all columns are within bounds", () => {
    const content = [
      "Date,Description,Amount",
      "2024-01-15,SPOTIFY,-99.00",
      "2024-01-16,SALARY,25000.00",
    ].join("\n");

    const result = parseGenericCSV(content, {
      date: 0,
      description: 1,
      amount: 2,
      delimiter: ",",
      decimal_separator: ".",
      skip_rows: 1,
      date_format: "YYYY-MM-DD",
    });

    expect(result.transactions).toHaveLength(2);
    expect(result.stats.skipped_rows).toBe(0);
    expect(result.issues).toHaveLength(0);
  });

  it("parses amounts that use Unicode minus (U+2212): was NaN before normalization", () => {
    const content = [
      "Date,Description,Amount",
      '2024-01-15,SPOTIFY,"\u221299,00"',
      '2024-01-16,REFUND,"\u201350,00"',
      '2024-01-17,SALARY,"25000,00"',
    ].join("\n");

    const result = parseGenericCSV(content, {
      date: 0,
      description: 1,
      amount: 2,
      delimiter: ",",
      decimal_separator: ",",
      skip_rows: 1,
      date_format: "YYYY-MM-DD",
    });

    expect(result.transactions).toHaveLength(3);
    expect(result.transactions[0].amount).toBe(-99);
    expect(result.transactions[1].amount).toBe(-50);
    expect(result.transactions[2].amount).toBe(25000);
  });

  it("skips metadata rows when skip_rows is set higher than 1 (multi-row preamble)", () => {
    // Mimics a file with 5 metadata rows + header + 2 transactions.
    const content = [
      "Account,12345",
      "Owner,Acme AB",
      "Period,2024-01,2024-12",
      "Currency,SEK",
      "Type,Statement",
      "Date,Description,Amount",
      "2024-01-15,SPOTIFY,-99.00",
      "2024-01-16,SALARY,25000.00",
    ].join("\n");

    const result = parseGenericCSV(content, {
      date: 0,
      description: 1,
      amount: 2,
      delimiter: ",",
      decimal_separator: ".",
      skip_rows: 6,
      date_format: "YYYY-MM-DD",
    });

    expect(result.transactions).toHaveLength(2);
    expect(result.transactions[0].amount).toBe(-99);
    expect(result.transactions[1].amount).toBe(25000);
    expect(result.issues).toHaveLength(0);
  });
});

describe("a file amount never loses kronor or öre silently", () => {
  const generic = (decimal: "," | ".", ...cells: string[]) =>
    parseGenericCSV(
      [
        "Datum;Text;Belopp;Saldo",
        ...cells.map((cell) => `2026-01-05;Text;${cell};${cell}`),
      ].join("\n"),
      {
        date: 0,
        description: 1,
        amount: 2,
        balance: 3,
        delimiter: ";",
        decimal_separator: decimal,
        skip_rows: 1,
        date_format: "YYYY-MM-DD",
      } as never,
    );

  it.each([
    [",", "-1 234,56", -1234.56],
    [",", "-1.234,56", -1234.56],
    [",", "1.234.567,89", 1234567.89],
    [".", "1,234.56", 1234.56],
    [".", "\u2212139.00", -139],
    [".", "349.000", 349],
    [",", "349.000", 349000],
    [",", "\u2014250,50", -250.5],
    [",", "1 500,50 kr", 1500.5],
  ] as const)(
    "generic CSV with a %s mapping reads %s",
    (decimal, cell, amount) => {
      const { transactions, issues } = generic(decimal, cell);
      expect(transactions[0]?.amount).toBe(amount);
      expect(transactions[0]?.balance).toBe(amount);
      expect(issues).toEqual([]);
    },
  );

  // "349.000" is 349 kr or 349 000 kr. Nothing in such a file says which, and a
  // wrong guess moves every amount a thousand times: nobody's default decides.
  describe("an amount two decimal marks read differently", () => {
    const undecided = [
      "Datum,Text,Belopp",
      "2026-01-02,Kaffe,-45.000",
      "2026-01-03,Lunch,-129.000",
      "2026-01-04,Swish,250.000",
    ].join("\n");

    it("refuses the file where nobody can choose: no row is read, and the cell is named", () => {
      const { transactions, issues } = unattended(undecided);
      expect(transactions).toEqual([]);
      expect(issues).toHaveLength(1);
      expect(issues[0]).toMatchObject({ row: 2, severity: "error" });
      expect(issues[0].message).toContain("-45.000");
      expect(issues[0].message).toContain("-45");
      expect(issues[0].message).toContain("-45000");
      expect(issues[0].message).toContain("Inget importerades");
    });

    it("reads under the mark a person chose", () => {
      const mapping = {
        date: 0,
        description: 1,
        amount: 2,
        delimiter: ",",
        skip_rows: 1,
        date_format: "YYYY-MM-DD",
      };
      expect(
        parseGenericCSV(undecided, {
          ...mapping,
          decimal_separator: ".",
        }).transactions.map((t) => t.amount),
      ).toEqual([-45, -129, 250]);
      expect(
        parseGenericCSV(undecided, {
          ...mapping,
          decimal_separator: ",",
        }).transactions.map((t) => t.amount),
      ).toEqual([-45000, -129000, 250000]);
    });

    it("needs no answer when one cell of the file settles the mark, in the amounts or in the balance", () => {
      const withAmount = `${undecided}\n2026-01-05,Hyra,-1500.50`;
      expect(unattended(withAmount).transactions.map((t) => t.amount)).toEqual([
        -45, -129, 250, -1500.5,
      ]);

      const mapping = {
        date: 0,
        description: 1,
        amount: 2,
        balance: 3,
        delimiter: ",",
        decimal_separator: null,
        skip_rows: 1,
        date_format: "YYYY-MM-DD",
      };
      const withBalance =
        "Datum,Text,Belopp,Saldo\n2026-01-02,Kaffe,-45.000,1000.50\n";
      expect(
        parseGenericCSV(withBalance, mapping).transactions.map((t) => t.amount),
      ).toEqual([-45]);
    });

    it("needs no answer when no cell can be read two ways", () => {
      const plain =
        "Datum,Text,Belopp\n2026-01-02,Hyra,-1500\n2026-01-03,Swish,250\n";
      expect(unattended(plain).transactions.map((t) => t.amount)).toEqual([
        -1500, 250,
      ]);
    });

    it("is any cell the two marks read as two amounts, whatever its sign or unit", () => {
      const mapping = {
        amount: 0,
        delimiter: ";",
        decimal_separator: null,
        skip_rows: 0,
      };
      for (const cell of [
        "349.000",
        "-45.000",
        "1.234",
        "1,234",
        "\u2212349.000",
        "349.000 kr",
      ]) {
        expect(genericDecimalMark(cell, mapping).undecided, cell).toEqual({
          row: 1,
          cell,
        });
      }
    });

    it("is no cell both marks read alike: 0.000 is no kronor either way", () => {
      const mapping = {
        amount: 0,
        delimiter: ";",
        decimal_separator: null,
        skip_rows: 0,
      };
      for (const cell of ["349", "1 234", "0.000", "0,000", "100,00 SEK"]) {
        expect(genericDecimalMark(cell, mapping).undecided, cell).toBeNull();
      }
    });

    it("holds for a comma grouping too", () => {
      const comma = "Datum;Text;Belopp\n2026-01-02;Kaffe;1,234\n";
      const mapping = {
        date: 0,
        description: 1,
        amount: 2,
        delimiter: ";",
        decimal_separator: null,
        skip_rows: 1,
        date_format: "YYYY-MM-DD",
      };
      expect(parseGenericCSV(comma, mapping).issues[0]?.severity).toBe("error");
    });

    it("tells the wizard what the import will read, over the whole file", () => {
      const mapping = {
        amount: 2,
        delimiter: ",",
        decimal_separator: null,
        skip_rows: 1,
      };
      expect(genericDecimalMark(undecided, mapping)).toEqual({
        mark: null,
        undecided: { row: 2, cell: "-45.000" },
      });
      expect(
        genericDecimalMark(undecided, { ...mapping, decimal_separator: "." }),
      ).toEqual({ mark: ".", undecided: null });
      const late = `Datum,Text,Belopp\n${Array.from({ length: 40 }, () => "2026-01-02,Kaffe,-349.000").join("\n")}\n2026-01-03,Hyra,-1422.190`;
      expect(genericDecimalMark(late, mapping)).toEqual({
        mark: ".",
        undecided: null,
      });
    });
  });

  it("generic CSV goes by the file when its cells prove the other mark, and says so at three rows", () => {
    const { transactions, issues } = generic(",", "12.50", "13.50", "14.50");
    expect(transactions.map((t) => t.amount)).toEqual([12.5, 13.5, 14.5]);
    expect(issues[0]?.message).toContain("Decimalavgränsare");
  });

  it("generic CSV skips, loudly, a cell that is not one amount rather than read a part of it", () => {
    const { transactions, issues, stats } = generic(
      ",",
      "100,00-",
      "100,00 EUR",
      "200,00",
    );
    expect(transactions.map((t) => t.amount)).toEqual([200]);
    expect(stats.skipped_rows).toBe(2);
    expect(issues.map((issue) => issue.message).join(" ")).toContain(
      "100,00 EUR",
    );
  });
});

describe("normalizeMinusSign", () => {
  it("replaces U+2212 (minus sign) with ASCII hyphen", () => {
    expect(normalizeMinusSign("\u2212139,00")).toBe("-139,00");
  });

  it("replaces U+2013 (en dash) and U+2014 (em dash) with ASCII hyphen", () => {
    expect(normalizeMinusSign("\u2013100")).toBe("-100");
    expect(normalizeMinusSign("\u2014250")).toBe("-250");
  });

  it("leaves ASCII hyphen and digits untouched", () => {
    expect(normalizeMinusSign("-139.00")).toBe("-139.00");
    expect(normalizeMinusSign("139.00")).toBe("139.00");
  });

  it("makes parseFloat work on Unicode-minus strings (regression for Northmill)", () => {
    expect(Number.parseFloat("\u2212139.00")).toBeNaN();
    expect(Number.parseFloat(normalizeMinusSign("\u2212139.00"))).toBe(-139);
  });
});

// --- Fix 8: parseCSVLine unclosed quote handling ---

describe("parseCSVLine: unclosed quote handling", () => {
  it("handles normal quoted fields correctly", () => {
    const fields = parseCSVLine('"hello","world"', ",");
    expect(fields).toEqual(["hello", "world"]);
  });

  it("handles escaped quotes (doubled) inside fields", () => {
    const fields = parseCSVLine('"he said ""hi""",other', ",");
    expect(fields).toEqual(['he said "hi"', "other"]);
  });

  it("produces a result even with unclosed quotes instead of hanging", () => {
    // Unclosed quote: the parser should not hang or crash
    const fields = parseCSVLine('"unclosed,field2,field3', ",");
    // With unclosed quote, everything after the opening quote is one field
    // The important thing is it doesn't crash and returns something
    expect(fields.length).toBeGreaterThan(0);
  });

  it("preserves data with unclosed quote rather than losing it", () => {
    const fields = parseCSVLine('normal,"unclosed value', ",");
    // Should have at least the first field and whatever was accumulated
    expect(fields.length).toBe(2);
    expect(fields[0]).toBe("normal");
    // The unclosed quoted field should still contain the text
    expect(fields[1]).toContain("unclosed value");
  });

  it("handles semicolon delimiter with quotes", () => {
    const fields = parseCSVLine('"2024-01-15";"SPOTIFY AB";"-99,00"', ";");
    expect(fields).toEqual(["2024-01-15", "SPOTIFY AB", "-99,00"]);
  });
});
