/**
 * Oracle for the closing values assets.api.01 copied as stubs (RULINGS 2026-11-15 ruling 1: each stub is pinned to
 * the TS by a parity test) and the closing rules its tests run as TS bodies while closing stubs them. Recorded by
 * record_assets.py into services/api/src/api/tests/parity/assets/:
 *
 * - ownerValues: ASSET_CATEGORIES, ASSET_ACQUISITION_TYPES, DEPRECIATION_METHODS, ASSET_DISPOSAL_TYPES, ASSET_DISPOSAL_VAT_TREATMENTS,
 *   BAS_RANGES_BY_CATEGORY (entries in key order) and DEFAULT_ACCOUNTS_BY_CATEGORY.
 * - assetErrors: AssetNotFoundError, AssetDeleteBlockedError per reason, AssetOpeningDepreciationInvalidError,
 *   AssetComponentsInvalidError, AssetOwnDevelopmentAccountError.
 * - schemaIssues: CreateAssetSchema / UpdateAssetSchema / DisposeAssetSchema and the subroutes' schemas, safeParse (success, data as JSON text,
 *   every issue's code, path and message).
 * - rule: the pure rules (inBasRange, defaultAccountsForCategory, assetDeleteBlockReason, landRowValid,
 *   validateComponents, validateOpeningDepreciation with an explicit today, findK2ExcludedAccount + k2ExcludedAccountMessages).
 * - doorErrors: the error classes of component-service.ts and building-tax-service.ts (assets.api.02).
 * - previewView: replacementPreviewView / valueAdjustmentPreviewView of a TS-shaped preview (assets.api.02).
 */

import { ASSET_ACQUISITION_TYPES } from "@/lib/bokslut/assets/acquisition-type";
import {
  AddComponentSchema,
  ASSET_CATEGORIES,
  ASSET_DISPOSAL_TYPES,
  ASSET_DISPOSAL_VAT_TREATMENTS,
  CreateAssetSchema,
  DEPRECIATION_METHODS,
  DisposeAssetSchema,
  ReplaceComponentSchema,
  replacementPreviewView,
  UpdateAssetSchema,
  UpdateComponentSchema,
  ValueAdjustmentSchema,
  valueAdjustmentPreviewView,
} from "@/lib/bokslut/assets/asset-api";
import {
  AssetComponentsInvalidError,
  AssetDeleteBlockedError,
  AssetNotFoundError,
  AssetOwnDevelopmentAccountError,
  assetDeleteBlockReason,
  BAS_RANGES_BY_CATEGORY,
  DEFAULT_ACCOUNTS_BY_CATEGORY,
  defaultAccountsForCategory,
  inBasRange,
  landRowValid,
} from "@/lib/bokslut/assets/asset-service";
import {
  AssetTaxPlanInvalidError,
  AssetTaxPlanLockedError,
  TaxPlanSchema,
} from "@/lib/bokslut/assets/building-tax-service";
import {
  AssetComponentNotFoundError,
  AssetComponentReplacementBlockedError,
} from "@/lib/bokslut/assets/component-service";
import { AssetIdentificationSchema } from "@/lib/bokslut/assets/identification";
import {
  findK2ExcludedAccount,
  k2ExcludedAccountMessages,
} from "@/lib/bokslut/assets/k2-account-guard";
import { validateComponents } from "@/lib/bokslut/assets/k3-components";
import {
  AssetOpeningDepreciationInvalidError,
  validateOpeningDepreciation,
} from "@/lib/bokslut/assets/opening-depreciation";
import { TransitionSplitSchema } from "@/lib/bokslut/assets/transition-split-service";

export function ownerValues(): Record<string, unknown> {
  return {
    ASSET_CATEGORIES: [...ASSET_CATEGORIES],
    ASSET_ACQUISITION_TYPES: [...ASSET_ACQUISITION_TYPES],
    DEPRECIATION_METHODS: [...DEPRECIATION_METHODS],
    ASSET_DISPOSAL_TYPES: [...ASSET_DISPOSAL_TYPES],
    ASSET_DISPOSAL_VAT_TREATMENTS: [...ASSET_DISPOSAL_VAT_TREATMENTS],
    BAS_RANGES_BY_CATEGORY: Object.entries(BAS_RANGES_BY_CATEGORY).map(
      ([k, v]) => [k, Object.entries(v)],
    ),
    DEFAULT_ACCOUNTS_BY_CATEGORY: Object.entries(
      DEFAULT_ACCOUNTS_BY_CATEGORY,
    ).map(([k, v]) => [k, Object.entries(v)]),
  };
}

export function assetErrors(): Record<string, unknown> {
  const shape = (e: Error & { code?: string; reason?: string }) => ({
    code: e.code,
    message: e.message,
    name: e.name,
    reason: e.reason ?? null,
  });
  const issues = [
    {
      kind: "negative" as const,
      path: "opening_accumulated_depreciation" as const,
      message: "Första.",
    },
    {
      kind: "date_required" as const,
      path: "opening_depreciation_date" as const,
      message: "Andra.",
    },
  ];
  return {
    not_found: shape(new AssetNotFoundError("Asset not found")),
    delete_disposed: shape(new AssetDeleteBlockedError("disposed")),
    delete_posted: shape(new AssetDeleteBlockedError("depreciation_posted")),
    opening_invalid: shape(new AssetOpeningDepreciationInvalidError(issues)),
    components_invalid: shape(
      new AssetComponentsInvalidError(["Första.", "Andra."]),
    ),
    own_development: shape(new AssetOwnDevelopmentAccountError()),
  };
}

export function doorErrors(): Record<string, unknown> {
  const shape = (e: Error & { code?: string; reason?: string }) => ({
    code: e.code,
    message: e.message,
    name: e.name,
    reason: e.reason ?? null,
  });
  return {
    component_not_found: shape(new AssetComponentNotFoundError()),
    replacement_blocked: shape(
      new AssetComponentReplacementBlockedError("year_depreciated"),
    ),
    tax_plan_invalid: shape(new AssetTaxPlanInvalidError("Regeln.")),
    tax_plan_locked: shape(new AssetTaxPlanLockedError()),
  };
}

export function previewView(
  kind: "replacement" | "value_adjustment",
  // eslint-disable-next-line @typescript-eslint/no-explicit-any
  preview: any,
): unknown {
  return kind === "replacement"
    ? replacementPreviewView(preview)
    : valueAdjustmentPreviewView(preview);
}

const SCHEMAS = {
  CreateAssetSchema,
  UpdateAssetSchema,
  DisposeAssetSchema,
  AddComponentSchema,
  UpdateComponentSchema,
  ReplaceComponentSchema,
  ValueAdjustmentSchema,
  TaxPlanSchema,
  TransitionSplitSchema,
  AssetIdentificationSchema,
} as const;

export function schemaIssues(
  name: keyof typeof SCHEMAS,
  body: string,
): unknown {
  const result = SCHEMAS[name].safeParse(JSON.parse(body));
  if (result.success)
    return {
      success: true,
      data: JSON.stringify(result.data ?? null),
      issues: [],
    };
  const issues = result.error.issues.map((i) => ({
    code: i.code,
    path: i.path.map((p) => (typeof p === "number" ? p : String(p))),
    message: i.message,
  }));
  return { success: false, data: null, issues };
}

// eslint-disable-next-line @typescript-eslint/no-explicit-any
export function rule(kind: string, ...args: any[]): unknown {
  switch (kind) {
    case "inBasRange":
      return inBasRange(args[0], args[1]);
    case "defaultAccountsForCategory":
      return defaultAccountsForCategory(args[0], args[1], {
        internallyGenerated: args[2],
      });
    case "assetDeleteBlockReason":
      return assetDeleteBlockReason(args[0], args[1]);
    case "landRowValid":
      return landRowValid(args[0]);
    case "validateComponents":
      return validateComponents(args[0]);
    case "validateOpeningDepreciation":
      return validateOpeningDepreciation(args[0], args[1]);
    case "k2Guard": {
      const excluded = findK2ExcludedAccount(args[0]);
      return {
        account: excluded ? excluded.account_number : null,
        messages: excluded
          ? k2ExcludedAccountMessages(excluded, args[1])
          : null,
      };
    }
    default:
      throw new Error(`unknown rule ${kind}`);
  }
}
