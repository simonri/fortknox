/**
 * Copy of Accounted's src/lib/bokslut/assets/opening-depreciation.ts (closing.api.04) for the asset dialogs
 * (CreateAssetDialog, EditAssetDialog; bookkeeping.web.07), which judge the opening amount in the browser before
 * POST/PATCH /assets. Closing replaces it with its port. Row: docs/port/manifest/stubs/bookkeeping.csv.
 * AssetOpeningDepreciationInvalidError (server only) is not copied; todayIsoStockholm of src/lib/dates/iso.ts
 * (platform) is copied below because the web app has no lib/dates yet.
 *
 * Validation for an asset's opening accumulated depreciation ("Redan
 * avskrivet per <datum>"): depreciation booked in a previous system before
 * the asset entered Accounted. Shared by the create schema (all doors) and
 * the update path, which has to judge the row as it will END UP.
 *
 * The amount never becomes a voucher: it is already in the imported ledger's
 * 12x9 balance. It only tells the depreciation engine how much of the
 * acquisition cost is already written off.
 */
import { roundOre } from "@/lib/money";
import type { K3Component } from "@/types";

/** Today's calendar date in Europe/Stockholm as YYYY-MM-DD (src/lib/dates/iso.ts:todayIsoStockholm). */
function todayIsoStockholm(now: Date = new Date()): string {
  return new Intl.DateTimeFormat("sv-SE", {
    timeZone: "Europe/Stockholm",
    year: "numeric",
    month: "2-digit",
    day: "2-digit",
  }).format(now);
}

export interface OpeningDepreciationCandidate {
  acquisition_cost: number;
  acquisition_date: string;
  /** Restvärde; the depreciable base is acquisition_cost - salvage_value. */
  salvage_value?: number | null;
  opening_accumulated_depreciation?: number | null;
  opening_depreciation_date?: string | null;
  /** K3 components: the depreciable base is their cost less their salvage
   *  values (the asset-level salvage is not read), and an amount given for
   *  the asset is split over them (allocateOpeningToComponents). */
  k3_components?: K3Component[] | null;
}

export type OpeningDepreciationIssueKind =
  | "negative"
  | "exceeds_cost"
  | "date_required"
  | "date_future"
  | "date_before_acquisition";

export interface OpeningDepreciationIssue {
  /** Stable key; the dialogs map it to the `assets.opening.error_<kind>`
   *  message in the active locale. */
  kind: OpeningDepreciationIssueKind;
  path: "opening_accumulated_depreciation" | "opening_depreciation_date";
  /** Swedish message for the API envelope. */
  message: string;
}

/**
 * Rules:
 * - 0 <= amount <= acquisition cost - salvage value (the DB CHECK enforces
 *   the same): planenlig avskrivning never writes off the restvärde, so an
 *   opening amount above the depreciable base would leave a negative plan.
 * - An amount above 0 needs the date it is stated per; the date must not be
 *   after today and not before the acquisition date.
 * - With K3 components the amount is the components' total: their
 *   depreciable bases cap it, and the asset service splits it over them
 *   unless each component states its own (K3 17.4; product decision of
 *   2026-09-23 reversed by the K3 plan, decision 4 of 2026-10-26).
 */
export function validateOpeningDepreciation(
  value: OpeningDepreciationCandidate,
  today: string = todayIsoStockholm(),
): OpeningDepreciationIssue[] {
  const issues: OpeningDepreciationIssue[] = [];
  const amount = value.opening_accumulated_depreciation ?? 0;
  const date = value.opening_depreciation_date ?? null;

  if (!Number.isFinite(amount) || amount < 0) {
    issues.push({
      kind: "negative",
      path: "opening_accumulated_depreciation",
      message: "Redan avskrivet belopp får inte vara negativt.",
    });
    return issues;
  }
  const components =
    Array.isArray(value.k3_components) && value.k3_components.length > 0
      ? value.k3_components
      : null;
  const depreciableBase = components
    ? roundOre(
        components
          .filter((component) => component.useful_life_months !== null)
          .reduce(
            (sum, component) =>
              sum +
              Number(component.cost) -
              Number(component.salvage_value ?? 0),
            0,
          ),
      )
    : roundOre(value.acquisition_cost - Number(value.salvage_value ?? 0));
  if (amount > depreciableBase) {
    issues.push({
      kind: "exceeds_cost",
      path: "opening_accumulated_depreciation",
      message:
        "Redan avskrivet belopp får inte överstiga anskaffningsvärdet minus restvärdet.",
    });
  }
  if (amount > 0 && !date) {
    issues.push({
      kind: "date_required",
      path: "opening_depreciation_date",
      message: "Ange datumet som redan avskrivet belopp avser.",
    });
  }
  if (amount > 0 && date) {
    if (date > today) {
      issues.push({
        kind: "date_future",
        path: "opening_depreciation_date",
        message:
          "Datumet för redan avskrivet belopp får inte vara senare än i dag.",
      });
    }
    if (date < value.acquisition_date) {
      issues.push({
        kind: "date_before_acquisition",
        path: "opening_depreciation_date",
        message:
          "Datumet för redan avskrivet belopp får inte vara före anskaffningsdatumet.",
      });
    }
  }
  return issues;
}
