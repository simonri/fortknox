/*
 * Port of Accounted's src/app/(dashboard)/__tests__/pending-refused-approval.test.ts (web_shell.delta.01). The suite reads its
 * subjects at their Fortknox places (./-source-pins.ts) and waits, skipped, while one of them is not at the
 * f55bc8614 pin: WAITING names each with the chunk that brings it there, and the suite runs once that chunk closes.
 */
/**
 * /pending, an approval the executor refused (tracker #206 point 2). A
 * refusal that closed the proposal left its row in the list with Godkänn
 * still on it, and the second click answered "Redan hanterad". The page now
 * says the proposal was closed, lets the row go, and Historik says why.
 * Components are not rendered in this suite (vitest runs in `node`), so the
 * wiring is pinned on the page source and the copy on the message files.
 */
import { describe, expect, it } from "vitest";
import enCatalog from "@/messages/en.json";
import svCatalog from "@/messages/sv.json";
import { subjectSource, waitingFor } from "./-source-pins";

const sv: any = svCatalog;
const en: any = enCatalog;
// Agent's list of fixable refusals (agent.web.01), loaded by path: it has no Fortknox file until agent lands.
const FIXABLE_REFUSALS: Record<string, unknown> =
  Object.values(
    import.meta.glob<{ FIXABLE_REFUSALS: Record<string, unknown> }>(
      "/src/lib/pending-operations/fixable-refusals.ts",
      { eager: true },
    ),
  )[0]?.FIXABLE_REFUSALS ?? {};
const WAITING = waitingFor({
  "lib/pending-operations/fixable-refusals.ts": "agent.web.01",
  "app/(dashboard)/pending/page.tsx": "agent.web.01",
  "messages pending.*": "web_shell.delta.04/.05",
});

/** Source and expectation alike without whitespace, trailing commas and quote style: the port is laid out by the formatter. */
const flat = (source: string) =>
  source
    .replace(/\s+/g, "")
    .replace(/'/g, '"')
    .replace(/;/g, "")
    .replace(/,(?=[)\]}])/g, "");

const page = flat(subjectSource("app/(dashboard)/pending/page.tsx"));

describe.skipIf(WAITING.length > 0)("/pending, a refused approval", () => {
  it("says the proposal was closed and drops its row before the generic failure", () => {
    const closedAt = page.indexOf(
      flat("if (refusal?.closed) return closeRefusedRow(op, refusal)"),
    );
    const throwAt = page.indexOf(flat("if (!res.ok) throw"), closedAt);
    expect(closedAt).toBeGreaterThan(-1);
    expect(throwAt).toBeGreaterThan(closedAt);
    const branch = page.slice(
      page.indexOf(flat("function closeRefusedRow(")),
      page.indexOf(flat("function openRejectDialog(")),
    );
    expect(branch).toContain(flat("title: t('refusal_closed_title')"));
    expect(branch).toContain(flat("description: refusal.message"));
    expect(branch).toContain(flat("dropFromList(op.id)"));
    // The approval queue closes the confirm dialog and refetches once drained.
    expect(
      branch.slice(0, branch.indexOf(flat("function askToFixRefusal("))),
    ).not.toContain(flat("afterResolve"));
    expect(sv.pending.refusal_closed_title).toBe("Förslaget stängdes");
    expect(en.pending.refusal_closed_title).toBe("The proposal was closed");
  });

  it("names a proposal closed by a refusal as that in the history, with the reason", () => {
    expect(page).toContain(flat("op.rejection_category === 'failed'"));
    expect(page).toContain(flat("t('badge_closed_by_refusal')"));
    expect(page).toContain(
      flat(
        "t('closed_by_refusal_detail', { reason: closedByRefusalReason(op) ?? '' })",
      ),
    );
    expect(sv.pending.badge_closed_by_refusal).toBe("Kunde inte godkännas");
    expect(en.pending.badge_closed_by_refusal).toBe("Could not be approved");
    expect(sv.pending.closed_by_refusal_detail).toContain("{reason}");
    expect(en.pending.closed_by_refusal_detail).toContain("{reason}");
  });

  it("asks the person to fix a refusal that kept the proposal, after the closed check and before the plain failure", () => {
    const closedAt = page.indexOf(
      flat("if (refusal?.closed) return closeRefusedRow(op, refusal)"),
    );
    const fixAt = page.indexOf(
      flat("if (refusal && askToFixRefusal(op, refusal)) return"),
    );
    const throwAt = page.indexOf(flat("if (!res.ok) throw"), fixAt);
    expect(fixAt).toBeGreaterThan(closedAt);
    expect(throwAt).toBeGreaterThan(fixAt);
    const ask = page.slice(
      page.indexOf(flat("function askToFixRefusal(")),
      page.indexOf(flat("function openRejectDialog(")),
    );
    // Only the codes on the one list, for this operation type.
    expect(ask).toContain(
      flat("fixableRefusalFor(op.operation_type, refusal.code)"),
    );
    // The row is neither dropped nor refetched away: the proposal is pending.
    expect(ask).not.toContain(flat("dropFromList"));
    // One warnings dialog at a time: a second refusal waits behind the first.
    expect(ask).toContain(
      flat("const prompt = { op, warnings: warnings as VoucherWarning[] }"),
    );
    expect(ask).toContain(
      flat(
        "setVoucherConfirms((prev) => [...prev.filter((waiting) => waiting.op.id !== op.id), prompt])",
      ),
    );
    expect(ask).toContain(flat("setFixNotes("));
  });

  it("confirms the warnings by sending the same approval again with their codes, never on its own", () => {
    const dialog = page.slice(
      page.indexOf(flat("<VoucherWarningsDialog")),
      page.indexOf(flat("{/* Bulk commit confirmation dialog */}")),
    );
    expect(dialog).toContain(flat("onCancel={closeVoucherConfirm}"));
    // Through the same queue as every other approval.
    expect(dialog).toContain(
      flat(
        "void queueApproval(op, undefined, warnings.map((warning) => warning.code))",
      ),
    );
    expect(page).toContain(
      flat(
        "...(acknowledgedWarnings ? { acknowledged_warnings: acknowledgedWarnings } : {})",
      ),
    );
    // The only caller that passes codes is the dialog's confirm.
    // (The lookbehind leaves out the function's own declaration.)
    expect(page.match(/(?<!function)queueApproval\([^()]*,[^()]*,/g)).toEqual([
      "queueApproval(op,undefined,",
    ]);
  });

  it("has words for every code on the list of fixable refusals but the one answered in a dialog", () => {
    for (const code of Object.keys(FIXABLE_REFUSALS)) {
      if (code === "VOUCHER_NEEDS_CONFIRMATION") continue;
      expect(page, code).toContain(flat(`  ${code}: { note: '`));
    }
  });

  it("has the fix copy in both languages", () => {
    const keys = [
      "refusal_fix_title",
      "refusal_fix_skatteverket",
      "refusal_fix_skatteverket_link",
      "refusal_fix_invoice_series",
      "refusal_fix_payment_details",
      "refusal_fix_vat_number",
      "refusal_fix_invoicing_link",
      "refusal_fix_tax_link",
      "refusal_fix_disabled_payee",
      "refusal_fix_bookkeeping_link",
    ] as const;
    for (const key of keys) {
      expect(sv.pending[key]).toBeTruthy();
      expect(en.pending[key]).toBeTruthy();
    }
  });
});
