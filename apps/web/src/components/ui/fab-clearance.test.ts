/*
 * Port of Accounted's src/components/ui/__tests__/fab-clearance.test.ts (web_shell.web.06). fab-clearance.ts and the
 * floating bulk bar are kit files (packages/ui/src); the other subjects are other modules' components, read at their
 * Fortknox places (-source-pins.ts), and each case waits, skipped, until the chunks that bring them to the f55bc8614
 * pin close.
 */
import { readFileSync } from "node:fs";
import { join } from "node:path";
import {
  AGENT_FAB_CLEARANCE_CLASS,
  AGENT_FAB_PROPS,
  PAGE_BOTTOM_BAR_PROPS,
} from "@fortknox/ui/lib/fab-clearance";
import { describe, expect, it } from "vitest";
import { subjectSource, waitingFor } from "@/routes/_app/-source-pins";

/**
 * The floating assistant button and the page share the bottom right corner
 * (crm#1841). The wiring is CSS only, so a render test would not see it: these
 * checks keep the three ends connected. The button used to wait for an
 * attribute on <body> that nothing set, so it never lifted.
 */
const KIT = join(
  __dirname,
  "..",
  "..",
  "..",
  "..",
  "..",
  "packages",
  "ui",
  "src",
);
const TRIGGER = "components/agent/AgentTrigger.tsx";
const trigger = () => subjectSource(TRIGGER);
const triggerWaits = waitingFor({ [TRIGGER]: "agent.web.02" }).length > 0;

describe("assistant button clearance", () => {
  it.skipIf(triggerWaits)(
    "the button marks itself, and the clearance reads that marker",
    () => {
      expect(trigger()).toContain("{...AGENT_FAB_PROPS}");
      for (const attr of Object.keys(AGENT_FAB_PROPS)) {
        expect(AGENT_FAB_CLEARANCE_CLASS).toContain(`body:has([${attr}])`);
      }
    },
  );

  it.skipIf(triggerWaits)(
    "the button lifts on the marker a bottom bar renders, not on a body attribute",
    () => {
      for (const attr of Object.keys(PAGE_BOTTOM_BAR_PROPS)) {
        expect(trigger()).toContain(`md:[body:has([${attr}])_&]:bottom-20`);
        expect(trigger()).not.toContain(`body[${attr}]`);
        expect(AGENT_FAB_CLEARANCE_CLASS).toContain(`:has([${attr}])`);
      }
    },
  );

  it.skipIf(triggerWaits)(
    "on a phone the collapsed handle lifts above a bottom bar too, measured from the bottom nav",
    () => {
      for (const attr of Object.keys(PAGE_BOTTOM_BAR_PROPS)) {
        expect(trigger()).toContain(
          `max-md:[body:has([${attr}])_&]:bottom-[calc(var(--bottom-nav-h)+5.5rem)]`,
        );
      }
    },
  );

  it.skipIf(
    waitingFor({
      "components/dashboard/MainContainer.tsx": "reports.web.02",
      "components/transactions/TransactionDrawer.tsx": "banking.delta.06",
    }).length > 0,
  )("the page and the transaction panel reserve the corner", () => {
    // Layout only: biome may wrap the call and leave a trailing comma.
    const flat = (s: string) =>
      s.replace(/[\s;]/g, "").replace(/,([)}\]])/g, "$1");
    expect(
      flat(subjectSource("components/dashboard/MainContainer.tsx")),
    ).toContain("AGENT_FAB_CLEARANCE_CLASS)");
    expect(
      flat(subjectSource("components/transactions/TransactionDrawer.tsx")),
    ).toContain("AGENT_FAB_CLEARANCE_CLASS)");
  });

  it.skipIf(
    waitingFor({
      "app/(dashboard)/transactions/page.tsx": "banking.delta.01",
      "components/reconciliation/ManualMatchMode.tsx":
        "reconciliation.delta.01",
    }).length > 0,
  )("every bottom bar with an action at its right end declares itself", () => {
    const sources: Record<string, string> = {
      "packages/ui/src/components/floating-bulk-bar.tsx": readFileSync(
        join(KIT, "components", "floating-bulk-bar.tsx"),
        "utf8",
      ),
      "app/(dashboard)/transactions/page.tsx": subjectSource(
        "app/(dashboard)/transactions/page.tsx",
      ),
      "components/reconciliation/ManualMatchMode.tsx": subjectSource(
        "components/reconciliation/ManualMatchMode.tsx",
      ),
    };
    for (const [file, src] of Object.entries(sources)) {
      expect(src, file).toContain("{...PAGE_BOTTOM_BAR_PROPS}");
    }
  });
});
