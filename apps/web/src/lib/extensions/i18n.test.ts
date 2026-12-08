import { Puzzle as PuzzlePieceIcon } from "lucide-react";
import { describe, expect, it } from "vitest";
import en from "@/messages/en.json";
import sv from "@/messages/sv.json";
import { ENABLED_EXTENSION_IDS } from "./enabled-extensions";
import {
  extensionDescriptionKey,
  extensionLongDescriptionKey,
  extensionNameKey,
} from "./i18n";
import { resolveIcon } from "./icon-resolver";

/**
 * Port of Accounted's src/lib/extensions/__tests__/i18n.test.ts.
 *
 * An extension card reads its icon from the manifest by name and its texts
 * from the `extensions` messages by slug. A name the icon map lacks renders
 * the generic puzzle piece, and a slug the key lookup lacks shows the Swedish
 * manifest text in an English UI; both went unnoticed for the extensions
 * enabled after the maps were written.
 *
 * Fortknox has no manifest files on disk (the API serves the definitions,
 * api.integrations.catalog.ACCOUNTED_DEFINITIONS) and no extensions.config.json
 * (the shipped set is ENABLED_EXTENSION_IDS). MANIFESTS pins what the TS read
 * from src/extensions/general/<id>/manifest.json at the pin: each real
 * manifest's id, icon and quickAction icon (none has one); directories
 * starting with _ are templates.
 */

type Manifest = {
  id: string;
  definition: { icon: string; quickAction?: { icon?: string } };
};

const MANIFESTS: Manifest[] = [
  ["arcim-migration", "ArrowRightLeft"],
  ["bolagsverket", "Landmark"],
  ["calendar", "Calendar"],
  ["cloud-backup", "Cloud"],
  ["document-extraction", "MessageCircle"],
  ["email", "Mail"],
  ["enable-banking", "Landmark"],
  ["invoice-inbox", "Inbox"],
  ["mail", "Mail"],
  ["mcp-server", "Terminal"],
  ["shopify", "ShoppingBag"],
  ["skatteverket", "FileCheck"],
  ["stripe", "CreditCard"],
  ["tic", "Briefcase"],
  ["whatsapp-inbox", "MessageCircle"],
  ["woocommerce", "ShoppingCart"],
  ["zettle", "CreditCard"],
].map(([id, icon]) => ({ id, definition: { icon } }));

const ENABLED: string[] = [...ENABLED_EXTENSION_IDS];

describe("extension icons", () => {
  it.each(MANIFESTS.map((m) => [m.id, m] as const))(
    "%s has its own icon",
    (_id, manifest) => {
      expect(resolveIcon(manifest.definition.icon)).not.toBe(PuzzlePieceIcon);
      if (manifest.definition.quickAction?.icon) {
        expect(resolveIcon(manifest.definition.quickAction.icon)).not.toBe(
          PuzzlePieceIcon,
        );
      }
    },
  );
});

describe("extension texts", () => {
  const svTexts = sv.extensions as Record<string, string>;
  const enTexts = en.extensions as Record<string, string>;

  it.each(ENABLED)("%s is translated in both languages", (slug) => {
    const keys = [
      extensionNameKey(slug),
      extensionDescriptionKey(slug),
      extensionLongDescriptionKey(slug),
    ];
    for (const key of keys) {
      expect(key).not.toBeNull();
      expect(svTexts[key!]).toEqual(expect.any(String));
      expect(enTexts[key!]).toEqual(expect.any(String));
    }
  });

  it("falls back to the manifest for a slug it does not know", () => {
    expect(extensionNameKey("no-such-extension")).toBeNull();
  });
});
