/**
 * Web copy of Accounted's src/lib/reports/vat-manual-filing.ts (reports.api.09), in part, with the TS bodies:
 * buildFiledAmounts. The PDF's rows are api/reports/vat_manual_filing.py.
 */
import { VAT_RUTA_LABELS, type VatDeclarationRutor } from "@/types";

// The output-VAT rutor that sum into ruta 49 per the SKV 4700 formula
// (swedish-vat reference, Section G): (10+11+12+30+31+32+60+61+62) - 48 = 49.
const OUTPUT_VAT_RUTOR: (keyof VatDeclarationRutor)[] = [
  "ruta10",
  "ruta11",
  "ruta12",
  "ruta30",
  "ruta31",
  "ruta32",
  "ruta60",
  "ruta61",
  "ruta62",
];

/**
 * The rutor exactly as they are filed at Skatteverket: every ruta truncated to
 * a whole krona (öretal faller bort per SFF 2011:1261 22 kap. 1 §: dropped,
 * not rounded to nearest) and the ruta 49 net recomputed from those truncated
 * output/input rutor rather than from the pre-computed öre value, so the
 * arithmetic ties out exactly to what is filed. This is NOT bookkeeping math
 * (nothing here is posted), so the öre-precision money rule
 * (Math.round(x*100)/100) does not apply; it mirrors the SRU income-tax path,
 * which drops öre under the same rule.
 *
 * This is the single source of truth for the whole-krona amounts of a
 * momsdeklaration. Every output takes them from here and none computes its
 * own: the manual-filing PDF (buildManualFilingRows), the eSKD XML file
 * (lib/reports/vat-eskd-file.ts), the settlement proposal's net on 2650/1650
 * (lib/reports/vat-settlement.ts) and the payload the Skatteverket integration
 * files (rutorToMomsuppgift in the skatteverket extension). A second rule in
 * any of them files one amount and books another.
 */
export function buildFiledAmounts(rutor: VatDeclarationRutor): {
  /** Every ruta truncated to whole kronor. ruta49 carries its sign (negative = återfå). */
  amounts: Record<keyof VatDeclarationRutor, number>;
  /** The recomputed ruta 49 net, signed: positive = att betala, negative = att återfå. */
  net: number;
} {
  // Truncate toward zero: öretal faller bort (SFF 2011:1261 22 kap. 1 §), never
  // round up, and a negative ruta never gains a krona (-100,75 files as -100).
  const kr = (key: keyof VatDeclarationRutor): number =>
    Math.trunc(rutor[key] ?? 0);

  const outputVat = OUTPUT_VAT_RUTOR.reduce((sum, key) => sum + kr(key), 0);
  const net = outputVat - kr("ruta48");

  const amounts = {} as Record<keyof VatDeclarationRutor, number>;
  for (const key of Object.keys(
    VAT_RUTA_LABELS,
  ) as (keyof VatDeclarationRutor)[]) {
    amounts[key] = kr(key);
  }
  // ruta49 is the recomputed net, not the source öre value.
  amounts.ruta49 = net;

  return { amounts, net };
}
