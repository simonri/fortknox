/**
 * Oracle for closing.api.04 (part 1): what a disposal books and the jämkning of input VAT.
 * Recorded by docs/port/tools/parity/record_closing_api04_disposal.py.
 */
import { buildAssetDisposalPlan } from "@/lib/bokslut/assets/asset-service";
import {
  assessJamkning,
  assessJamkningEligibility,
} from "@/lib/bokslut/assets/jamkning";

/* eslint-disable @typescript-eslint/no-explicit-any */
export const disposalPlan = (args: any) => buildAssetDisposalPlan(args);

export const jamkning = (input: any) => ({
  assessment: assessJamkning(input),
  eligibility: assessJamkningEligibility(input),
});
