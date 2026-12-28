/**
 * Port of Accounted's src/components/import/__tests__/archive-dialog-reset-path.test.ts (import_export.web.02).
 *
 * The menu trail is the assistant's (lib/agent/ask/ui-map.ts menuTrail and its test fixture gateContext), which
 * agent.api.16 ports: the case is written whole and skipped until then, its modules read through dynamic imports as in
 * components/settings/settings-menu-paths.test.ts. What needs only the catalogs is checked now.
 *
 * The archive dialog on Exportera says where a migration is started over:
 * Gör om migrering, in the Riskzon at the foot of the company settings page
 * (CompanyDangerZone). It sent people to "Inställningar > Företag > Allmänt",
 * names the settings menu no longer shows. The path is checked against the
 * real menu (the assistant's menu trail for /settings/company, built from
 * settings-sections.ts and the rail's labels) and the zone's own labels, so
 * a renamed or moved page fails here instead of reaching a user as a dead
 * direction.
 */
import { describe, expect, it } from "vitest";
import en from "@/messages/en.json";
import sv from "@/messages/sv.json";

interface UiMap {
  loadUiLabels: (locale: "sv" | "en") => Promise<unknown>;
  menuTrail: (
    route: string,
    input: { ctx: unknown; labels: unknown },
  ) => string[] | null;
}
interface UiFixture {
  gateContext: () => unknown;
}

// Kept in variables so the bundler does not resolve them before agent ports them.
const UI_MAP = "@/lib/agent/ask/ui-map";
const UI_FIXTURE = "@/lib/agent/ask/ui-fixture";

const LOCALES = [
  ["sv", sv],
  ["en", en],
] as const;

describe.skip("the archive dialog names the way to Gör om migrering as the app shows it (waits on agent.api.16's ui-map)", () => {
  it.each(LOCALES)("%s", async (locale, messages) => {
    const { loadUiLabels, menuTrail } = (await import(
      /* @vite-ignore */ UI_MAP
    )) as UiMap;
    const { gateContext } = (await import(
      /* @vite-ignore */ UI_FIXTURE
    )) as UiFixture;
    const trail = menuTrail("/settings/company", {
      ctx: gateContext(),
      labels: await loadUiLabels(locale),
    });
    expect(trail).not.toBeNull();
    const zone = messages.settings_company;
    const description = messages.import.archive_dialog_description;

    expect(description).toContain(
      [...(trail ?? []), zone.danger_heading].join(" → "),
    );
    expect(description).toContain(zone.reset_row_label);
  });
});

describe("the archive dialog uses the danger zone's own labels", () => {
  it.each(LOCALES)("%s", (_locale, messages) => {
    const zone = messages.settings_company;
    const description = messages.import.archive_dialog_description;
    expect(description).toContain(` → ${zone.danger_heading}`);
    expect(description).toContain(zone.reset_row_label);
  });
});
