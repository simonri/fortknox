/**
 * Port of Accounted's src/components/settings/__tests__/company-page-one-title.test.ts (tenancy.delta.05).
 *
 * The top bar names the settings page Företagsuppgifter. Its first group
 * carried the same word as a heading right under it, a second title. The
 * group that the page name is about has no label of its own; the groups after
 * it (Aktiekapital) keep theirs.
 */
import fs from "node:fs";
import path from "node:path";
import { describe, expect, it } from "vitest";
import en from "@/messages/en.json";
import sv from "@/messages/sv.json";

const form = fs.readFileSync(
  path.resolve(__dirname, "CompanyInfoForm.tsx"),
  "utf8",
);

describe("Företagsuppgifter has one title", () => {
  it("the first group has no label", () => {
    expect(form).toMatch(/return \(\s*<SettingsGroup>/);
    expect(form).not.toContain("company_info_heading");
  });

  // The catalogs carry the previous pin's leaves until every module delta closes and port_messages.py regenerates
  // them with --no-carry (FOLLOWUPS web_shell.delta.04); then this case passes and loses its .fails.
  it.fails("the unused heading text is gone from both languages", () => {
    expect("company_info_heading" in sv.settings_company).toBe(false);
    expect("company_info_heading" in en.settings_company).toBe(false);
  });
});
