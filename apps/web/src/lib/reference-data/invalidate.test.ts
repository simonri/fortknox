import { QueryClient } from "@tanstack/react-query";
import { describe, expect, it } from "vitest";
import {
  invalidateReferenceData,
  registerReferenceQueryClient,
} from "./invalidate";
import { refKeys } from "./keys";

// Fortknox's port of SWR's global mutate filter (no Accounted test of its own): the predicate matches exactly the
// reference keys of the given kinds, including tenancy's ["company_settings", id] key.
describe("invalidateReferenceData", () => {
  it("resolves when no query client is registered yet", async () => {
    await expect(invalidateReferenceData("ref:accounts")).resolves.toEqual([]);
  });

  it("invalidates exactly the reference entries of the given kinds", async () => {
    const client = new QueryClient();
    registerReferenceQueryClient(client);
    const keys: (readonly unknown[])[] = [
      refKeys.fiscalPeriods("c1") ?? [],
      refKeys.accounts("c1") ?? [],
      ["company_settings", "c1"],
      ["worklist-badges", "c1"],
    ];
    for (const key of keys) client.setQueryData(key, []);

    await invalidateReferenceData(["ref:fiscal-periods", "company_settings"]);

    expect(
      keys.map((key) => client.getQueryState(key)?.isInvalidated ?? false),
    ).toEqual([true, false, true, false]);
  });
});
