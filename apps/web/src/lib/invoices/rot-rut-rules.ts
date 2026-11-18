// Web copy of part of Accounted's src/lib/invoices/rot-rut-rules.ts (invoicing.api.12), copied verbatim for the
// article form and the article page under EXECUTOR's web-copy rule (DECISIONS 2026-11-17 parties.web.01): the
// UI label keys, the three work-type lists and the article housework helpers. The deduction math, the caps and the
// invoice validation stay with the owner, who takes the copy over when its web side lands.
import type { ArticleType, DeductionType } from "@/types";

export type { DeductionType } from "@/types";

/** Message keys (namespace `invoices`) for the kind's name in UI chrome. */
export const DEDUCTION_TYPE_LABEL_KEYS: Record<
  DeductionType,
  "rot_rut_type_rot" | "rot_rut_type_rut" | "rot_rut_type_gron_teknik"
> = {
  rot: "rot_rut_type_rot",
  rut: "rot_rut_type_rut",
  gron_teknik: "rot_rut_type_gron_teknik",
};

/** Skatteverket work codes used by Husavdragstjänsten. Maps a free-text */
/** "what the worker did" label to the official code. The code drives which */
/** element the begäran-om-utbetalning file (Begaran.xsd V6) reports the */
/** hours under: see WORK_TYPE_ELEMENTS in lib/invoices/rot-rut-file.ts. */
/** The lists mirror the XSD exactly: rot work types are the seven */
/** ArendeUtfortArbeteRotTYPE elements (IT-tjänster is a RUT service and was */
/** removed from the rot list 2026-07); rut covers all thirteen */
/** ArendeUtfortArbeteRutTYPE elements incl. the two schablontjänster. */
export const ROT_WORK_TYPES = [
  { code: "BYGG", label: "Byggnadsarbete" },
  { code: "EL", label: "Elarbete" },
  { code: "GLAS_PLAT", label: "Glas- och plåtarbete" },
  { code: "MARK_DRAN", label: "Mark- och dräneringsarbete" },
  { code: "MURNING", label: "Murnings- och putsarbete" },
  { code: "MALNING", label: "Mål- och tapetseringsarbete" },
  { code: "VVS", label: "VVS-arbete" },
] as const;

export const RUT_WORK_TYPES = [
  { code: "STAD", label: "Städning" },
  { code: "KLAD", label: "Kläd- och textilvård" },
  { code: "SNOSKOTTNING", label: "Snöskottning" },
  { code: "TRADGARD", label: "Trädgårdsarbete" },
  { code: "BARNPASS", label: "Barnpassning" },
  { code: "PERSONLIG_OMS", label: "Personlig omsorg" },
  { code: "FLYTT", label: "Flyttjänster" },
  { code: "IT", label: "IT-tjänster i hemmet" },
  { code: "REPARATION", label: "Reparation av vitvaror" },
  { code: "MOBLERING", label: "Möblering" },
  { code: "TILLSYN", label: "Tillsyn av bostad" },
  // Schablontjänster: reported as utförd/ej utförd in the Skatteverket file,
  // never with hours or material.
  { code: "TRANSPORT", label: "Transport till försäljning (schablon)" },
  { code: "TVATT", label: "Tvätt vid tvättinrättning (schablon)" },
] as const;

/**
 * Skattereduktion för grön teknik: the three installation types, each with
 * its own rate. The codes are Skatteverkets TypAvUtfortArbete values for
 * TypAvBegaran GRON_TEKNIK (Begaran.xsd V1: "Giltiga värden när GRON_TEKNIK
 * valts: [INSTALLATION_LADDPUNKT, INSTALLATION_LAGRING,
 * INSTALLATION_SOLCELLER]"). Rates per Skatteverket, "Så fungerar
 * skattereduktionen för grön teknik" (företag, checked 2026-09-30):
 * "Skattereduktion för installationen beräknas sedan till 15 procent för
 * solceller och till 50 procent för system för lagring och för
 * laddningspunkter", of "kostnaden för arbete och material", inklusive moms.
 * Not date-versioned, the same as ROT_PERCENT / RUT_PERCENT (2026 rule).
 * Unlike ROT/RUT, the rate follows the work type, not the kind: see
 * deductionPercent.
 */
export const GRON_TEKNIK_WORK_TYPES = [
  {
    code: "INSTALLATION_SOLCELLER",
    label: "Installation av solceller",
    percent: 0.15,
  },
  {
    code: "INSTALLATION_LAGRING",
    label: "Installation av system för lagring av egenproducerad elenergi",
    percent: 0.5,
  },
  {
    code: "INSTALLATION_LADDPUNKT",
    label: "Installation av laddningspunkt till elfordon",
    percent: 0.5,
  },
] as const;

/** The grön teknik installation type for a code, or null for anything else. */
export function gronTeknikWorkType(
  code: string | null | undefined,
): (typeof GRON_TEKNIK_WORK_TYPES)[number] | null {
  const trimmed = code?.trim();
  if (!trimmed) return null;
  return GRON_TEKNIK_WORK_TYPES.find((w) => w.code === trimmed) ?? null;
}

/**
 * Which deduction kind a Skatteverket work-type code belongs to. The code
 * lists are disjoint, so the code alone decides ROT vs RUT vs grön teknik:
 * this is what lets an article's housework_type pre-fill both the invoice
 * line's work_type and its deduction_type. Unknown or absent codes map to
 * null (no deduction).
 */
export function deductionTypeForWorkType(
  code: string | null | undefined,
): DeductionType | null {
  if (!code) return null;
  if (ROT_WORK_TYPES.some((w) => w.code === code)) return "rot";
  if (RUT_WORK_TYPES.some((w) => w.code === code)) return "rut";
  if (GRON_TEKNIK_WORK_TYPES.some((w) => w.code === code)) return "gron_teknik";
  return null;
}

/** Human label for a Skatteverket work-type code, or null for unknown codes. */
export function workTypeLabel(code: string | null | undefined): string | null {
  const trimmed = code?.trim();
  if (!trimmed) return null;
  const hit = [
    ...ROT_WORK_TYPES,
    ...RUT_WORK_TYPES,
    ...GRON_TEKNIK_WORK_TYPES,
  ].find((w) => w.code === trimmed);
  return hit ? hit.label : null;
}

/**
 * The two vocabularies `articles.housework_type` has been written in:
 * - a Skatteverket work-type code (`BYGG`, `STAD`, `INSTALLATION_SOLCELLER`,
 *   ...): the intended value, decides both the deduction kind and the line's
 *   arbetstyp;
 * - the bare kind `ROT` / `RUT`: what the article form stored before it
 *   offered real work types (legacy rows), decides the kind only. There is no
 *   bare grön teknik kind: its rate needs the installation type.
 * Anything else (free text, `0`/`1` from a mis-mapped CSV column) is not a
 * housework flag at all and normalizes to null.
 */
export interface ArticleHousework {
  deductionType: DeductionType | null;
  /** Skatteverket work-type code, or null when only the kind is known. */
  workType: string | null;
}

export function parseArticleHouseworkType(
  value: string | null | undefined,
): ArticleHousework {
  const raw = value?.trim().toUpperCase() ?? "";
  if (!raw) return { deductionType: null, workType: null };
  const kindFromCode = deductionTypeForWorkType(raw);
  if (kindFromCode) return { deductionType: kindFromCode, workType: raw };
  if (raw === "ROT" || raw === "RUT")
    return {
      deductionType: raw.toLowerCase() as DeductionType,
      workType: null,
    };
  return { deductionType: null, workType: null };
}

/**
 * The deduction an article pre-fills onto an invoice line when it is picked.
 *
 * ROT and RUT are computed on arbetskostnaden only (IL 67 kap. 11-19 §§,
 * HUSFL 2009:194): material, travel and machine hire never carry the
 * reduction. A goods article (`vara`) therefore pre-fills no ROT/RUT
 * deduction, whatever its housework_type says. The article form already hides
 * and clears the ROT/RUT codes for goods, but rows written by a file import or
 * an older writer can still carry a flag nobody can see; this is the one
 * place that turns the flag into a claim, so it is the one place that has to
 * refuse it.
 *
 * Grön teknik is the exception: Skatteverket gives it "för kostnaden för
 * arbete och material", so the solar panels, the battery or the charger
 * installed are part of the base and a goods article with an installation
 * type does pre-fill it.
 */
export function articleDeductionPrefill(article: {
  type?: ArticleType | null;
  housework_type?: string | null;
}): ArticleHousework {
  const parsed = parseArticleHouseworkType(article.housework_type);
  if (article.type === "vara" && parsed.deductionType !== "gron_teknik") {
    return { deductionType: null, workType: null };
  }
  return parsed;
}

/**
 * Canonical stored form of a housework_type input: the work-type code, the
 * bare kind (`ROT`/`RUT`), or null. Case-insensitive; unknown values are
 * null so the column never accumulates a third vocabulary again.
 */
export function normalizeHouseworkType(
  value: string | null | undefined,
): string | null {
  const parsed = parseArticleHouseworkType(value);
  if (parsed.workType) return parsed.workType;
  if (parsed.deductionType) return parsed.deductionType.toUpperCase();
  return null;
}
