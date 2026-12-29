// WINT's raw payloads to a rendered SIE file per year, through every export of wint/sie-builder.ts (import_export.api.05).
import {
  buildWintSieFile,
  deriveIbByYear,
  mapWintAccountForSie,
  mapWintVoucherForSie,
} from "@/lib/providers/wint/sie-builder";

type Raw = Record<string, unknown>;

export function renderYears(
  accountsRaw: Raw[],
  vouchersRaw: Record<string, Raw[]>,
  anchorYear: number,
  wantedYears: number[],
  orgNumber: string | null,
) {
  const accounts = accountsRaw.map(mapWintAccountForSie);
  const vouchers = new Map(
    Object.entries(vouchersRaw).map(([year, rows]) => [
      Number(year),
      rows.map(mapWintVoucherForSie),
    ]),
  );
  const anchorIb = new Map(
    accounts.filter((a) => a.ib).map((a) => [a.accountNumber, a.ib as number]),
  );
  const ibByYear = deriveIbByYear(anchorYear, anchorIb, vouchers, wantedYears);
  const range = (year: number) => ({
    year,
    start: `${year}-01-01`,
    end: `${year}-12-31`,
  });
  return wantedYears.map((year) => {
    const ibByAccount = ibByYear.get(year);
    if (!ibByAccount) return null;
    return buildWintSieFile({
      companyName: 'Bolaget "Å" \\ AB',
      orgNumber: orgNumber ?? undefined,
      programVersion: "1.0",
      generatedDate: "2026-08-06",
      year: range(year),
      previousYear: wantedYears.includes(year - 1)
        ? range(year - 1)
        : undefined,
      accounts,
      vouchers: vouchers.get(year) ?? [],
      ibByAccount,
    });
  });
}
