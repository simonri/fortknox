import { describe, expect, it } from "vitest";
import {
  COUNTERPARTY_PREFIX,
  formatCounterpartyName,
  isCounterpartyTemplateId,
  toCounterpartyTemplateId,
} from "@/lib/bookkeeping/counterparty-template-format";

/**
 * Pins the web copy to Accounted's src/lib/bookkeeping/counterparty-template-format.ts at the pin (RULINGS ruling
 * 1). No pinned test imports the file directly: formatCounterpartyName is pinned to its doc example and its suffix
 * set, and the id convention to what src/lib/transactions/__tests__/counterparty-suggestion.test.ts reads
 * (isCounterpartyTemplateId of a counterparty suggestion's template_id).
 */
describe("formatCounterpartyName", () => {
  it('capitalizes a normalized name: "telia sverige ab" is "Telia Sverige AB"', () => {
    expect(formatCounterpartyName("telia sverige ab")).toBe("Telia Sverige AB");
  });

  it("uppercases every Swedish company suffix, and only as a whole word", () => {
    for (const suffix of ["ab", "hb", "kb", "ek", "ef", "uf"]) {
      expect(formatCounterpartyName(`acme ${suffix}`)).toBe(
        `Acme ${suffix.toUpperCase()}`,
      );
    }
    expect(formatCounterpartyName("abc konsult")).toBe("Abc Konsult");
  });
});

describe("the counterparty template id", () => {
  it("is the template's id behind the counterparty: prefix", () => {
    expect(COUNTERPARTY_PREFIX).toBe("counterparty:");
    expect(toCounterpartyTemplateId("tmpl-1")).toBe("counterparty:tmpl-1");
    expect(isCounterpartyTemplateId(toCounterpartyTemplateId("tmpl-1"))).toBe(
      true,
    );
    expect(isCounterpartyTemplateId("tmpl-1")).toBe(false);
  });
});
