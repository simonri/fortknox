// Port of Accounted's src/lib/bolaget/capital/filing-year.ts: incomeYearToFile. Web copy (services/api has api/corporate/capital/filing_year.py).

/**
 * The inkomstår whose owner filings are due: last year in January, while KU31
 * (dividends) and KU20 (interest to owners) for it are due by 31 January;
 * this year from February. One rule for the pages that work per inkomstår:
 * Kapitalhändelser opens KU31 on it, Ägarskatt och närstående opens on it.
 * `today` is the Stockholm date (todayIsoStockholm). Pure, safe in the browser.
 */
export function incomeYearToFile(today: string): number {
  const year = Number(today.slice(0, 4));
  return today.slice(5, 7) === "01" ? year - 1 : year;
}
