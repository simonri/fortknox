/**
 * Oracle for purchasing.api.07: the attest settings' two request bodies, AttestPolicyInput and AttestSubstituteInput
 * (lib/operations/supplier-invoice-attest.ts, agent.api.23's file), as a door reads them: the parsed value, or the
 * issues' paths and messages; and the purchase category search over one locale's messages. Recorded by docs/port/tools/parity/record_purchasing_api07.py.
 */

import {
  purchaseCategoryGroupNameKey,
  purchaseCategoryNameKey,
} from "@/lib/categories/purchase-categories";
import {
  buildPurchaseCategorySearchIndex,
  searchPurchaseCategories,
} from "@/lib/categories/purchase-category-search";
import {
  AttestPolicyInput,
  AttestSubstituteInput,
} from "@/lib/operations/supplier-invoice-attest";
import en from "@/messages/en.json";
import sv from "@/messages/sv.json";

const SCHEMAS = {
  policy: AttestPolicyInput,
  substitute: AttestSubstituteInput,
};

export function parseAttestBody(
  schema: keyof typeof SCHEMAS,
  body: unknown,
): unknown {
  const parsed = SCHEMAS[schema].safeParse(body);
  if (parsed.success) return { data: parsed.data };
  return {
    issues: parsed.error.issues.map((issue) => [
      issue.path.join("."),
      issue.message,
    ]),
  };
}

function nameIn(messages: unknown, key: string): string {
  return key
    .split(".")
    .reduce(
      (node: unknown, part) => (node as Record<string, unknown>)[part],
      messages,
    ) as string;
}

export function searchCategories(locale: "sv" | "en", query: string): string[] {
  const { purchaseCategories } = { sv, en }[locale];
  const index = buildPurchaseCategorySearchIndex({
    category: (code) =>
      nameIn(purchaseCategories, purchaseCategoryNameKey(code)),
    group: (group) =>
      nameIn(purchaseCategories, purchaseCategoryGroupNameKey(group)),
  });
  return searchPurchaseCategories(index, query);
}
