import { describe, expect, it } from "vitest";
import {
  orderedSelection,
  type PickerCompany,
  readOnlySelection,
  setAccessInSet,
  toggleInSet,
} from "@/components/settings/CompanyPickerList";

/**
 * Fortknox-only cases (Accounted had no test for CompanyPickerList): the helpers ApiKeysPanel builds the
 * POST /settings/api-keys `company_ids` / `read_only_company_ids` from.
 */

const companies: PickerCompany[] = [
  { company_id: "a", name: "Aktiv AB", is_active: true },
  { company_id: "b", name: "Bolag B", is_active: false },
  { company_id: "c", name: "Bolag C", is_active: false },
];

function holder(initial: Set<string>) {
  let value = initial;
  const setter = (update: (prev: Set<string>) => Set<string>) => {
    value = update(value);
  };
  return { setter, get: () => value };
}

describe("CompanyPickerList helpers", () => {
  it("orderedSelection lists the ticked ids in picker order, not click order", () => {
    expect(orderedSelection(companies, new Set(["c", "a"]))).toEqual([
      "a",
      "c",
    ]);
  });

  it("readOnlySelection keeps only read-only companies that are also ticked", () => {
    expect(
      readOnlySelection(companies, new Set(["a", "b"]), new Set(["b", "c"])),
    ).toEqual(["b"]);
  });

  it("toggleInSet adds and removes one id without mutating the previous Set", () => {
    const initial = new Set(["a"]);
    const h = holder(initial);
    toggleInSet(h.setter)("b", true);
    expect([...h.get()]).toEqual(["a", "b"]);
    toggleInSet(h.setter)("a", false);
    expect([...h.get()]).toEqual(["b"]);
    expect([...initial]).toEqual(["a"]);
  });

  it("setAccessInSet adds the id on read and removes it on write", () => {
    const h = holder(new Set());
    setAccessInSet(h.setter)("a", "read");
    expect(h.get().has("a")).toBe(true);
    setAccessInSet(h.setter)("a", "write");
    expect(h.get().has("a")).toBe(false);
  });
});
