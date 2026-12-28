// Port of Accounted's src/components/dashboard/__tests__/row-overflow.test.ts.

/**
 * A truncating label in a flex row needs min-w-0: a flex item never shrinks
 * below its min-content width, and a nowrap label's min-content is the whole
 * text, so a long company name, category or command label pushed its
 * neighbours (chevron, level, amount) out of the row instead of truncating.
 */
import { readFileSync } from "node:fs";
import { join } from "node:path";
import { describe, expect, it } from "vitest";
import { waitingFor } from "@/routes/_app/-source-pins";

/** The source as the pins compare it: quotes and whitespace aside, which the two repos' formatters set differently. */
const squash = (source: string) =>
  source
    .replaceAll("'", '"')
    .replace(/\s+/g, "")
    .replace(/;/g, "")
    .replace(/,(?=[)\]}])/g, "");
const read = (p: string) =>
  squash(readFileSync(join(__dirname, "../../..", p), "utf8"));

/** A subject waits, skipped, until its owner's chunk has ported it (routes/_app/-source-pins.ts). */
const itOnce = (subject: string, owner: string) =>
  it.skipIf(waitingFor({ [subject]: owner }).length > 0);

describe("truncating labels in flex rows", () => {
  it.each([
    [
      "src/components/dashboard/UserMenu.tsx",
      "<span className=\"min-w-0 flex-1 truncate\">{tSwitcher('choose_company')}</span>",
    ],
    [
      "src/components/dashboard/AreaSidebar.tsx",
      '<span className="min-w-0 flex-1 truncate">{item.label}</span>',
    ],
    [
      "src/components/settings/SettingsRail.tsx",
      '<span className="min-w-0 flex-1 truncate">{i.label}</span>',
    ],
    [
      "src/components/common/CommandPalette.tsx",
      '<span className="min-w-0 flex-1 truncate">{entry.label}</span>',
    ],
    [
      "src/components/inbox/PurchaseCategoryChip.tsx",
      '<span className="min-w-0 truncate">{isPurchaseCategoryCode(current.code)',
    ],
  ])("%s", (file, snippet) => {
    expect(read(file)).toContain(squash(snippet));
  });

  itOnce("components/pending-operations/OperationPreview.tsx", "agent.web.03")(
    "src/components/pending-operations/OperationPreview.tsx",
    () => {
      expect(
        read("src/components/pending-operations/OperationPreview.tsx"),
      ).toContain(squash('<span className="min-w-0 truncate mr-4">'));
    },
  );

  it("the Inkorg proposal table truncates its description inside the cell", () => {
    expect(read("src/components/inkorg/FocusStage.tsx")).toContain(
      squash('className="max-w-0 truncate py-1 pr-2"'),
    );
  });
});

describe("rows and footers that wrap instead of overflowing", () => {
  it("a Hem grant posting wraps its badges and buttons", () => {
    expect(read("src/components/dashboard/GrantPostings.tsx")).toContain(
      squash(
        'className="flex flex-wrap items-center gap-3 border-b-hairline px-1 py-3 text-[13px]"',
      ),
    );
  });

  itOnce("components/dashboard/KvittojaktenButton.tsx", "reports.web.02")(
    "the Kvittojakten prerequisites footer wraps a long client name",
    () => {
      expect(read("src/components/dashboard/KvittojaktenButton.tsx")).toContain(
        squash('<DialogFooter className="sm:flex-wrap sm:gap-2 sm:space-x-0">'),
      );
    },
  );
});
