/**
 * Oracle for closing.api.03 (part 3): the asset register's wire shapes, its component patch plan and the split of an opening over the
 * components. Recorded by docs/port/tools/parity/record_closing_api03_assets.py.
 */
import {
  AssetViewSchema,
  disposalPreviewView,
  assetView as view,
} from "@/lib/bokslut/assets/asset-api";
import { planComponentPatch } from "@/lib/bokslut/assets/asset-service";
import { allocateOpeningToComponents } from "@/lib/bokslut/assets/k3-components";

/* eslint-disable @typescript-eslint/no-explicit-any */
export function assetView(asset: any, posted: boolean) {
  const shown = view(asset, posted);
  return { view: shown, valid: AssetViewSchema.safeParse(shown).success };
}

export const disposalView = (preview: any, input: any) =>
  disposalPreviewView(preview, input);

export const componentPatch = (existing: any, input: any) =>
  planComponentPatch(existing, input);

export const allocateOpening = (
  components: any,
  opening: any,
  acquired: string,
) => allocateOpeningToComponents(components, opening, acquired);
