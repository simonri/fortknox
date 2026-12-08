/**
 * The platform half of Accounted's src/lib/__tests__/status-display.test.ts. Its cases read the three per-record
 * helpers (invoicing, purchasing, salary) and scan their pages; they move with those owners' ports
 * (docs/port/FOLLOWUPS.md, platform.api.10). Here: the shared values they are measured against.
 */
import { describe, expect, it } from "vitest";
import { OVERDUE_CHIP, statusChipTextClass } from "@/lib/status-display";

describe("the shared status values", () => {
  it('gives "Förfallen" the attention tone', () => {
    expect(OVERDUE_CHIP).toBe("warning");
  });

  it("writes a status word in the tone of its chip", () => {
    expect(statusChipTextClass("warning")).toBe("text-attn");
    expect(statusChipTextClass("destructive")).toBe("text-destructive");
    expect(statusChipTextClass("outline")).toBe("text-muted-foreground");
    expect(statusChipTextClass("secondary")).toBe("text-muted-foreground");
  });
});
