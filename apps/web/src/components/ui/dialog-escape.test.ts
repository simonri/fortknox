/*
 * Port of Accounted's src/components/ui/__tests__/dialog-escape.test.ts (web_shell.delta.02). The dialogs whose
 * Escape wiring it pins belong to other modules: each is read at its Fortknox place (routes/_app/-source-pins.ts) and
 * its suite waits, skipped, until the chunk that brings it to the f55bc8614 pin closes.
 */
import {
  createEditTracker,
  holdEscapeWhileUnsaved,
} from "@fortknox/ui/components/dialog";
import { afterEach, describe, expect, it, vi } from "vitest";
import { subjectSource, waitingFor } from "@/routes/_app/-source-pins";

/**
 * crm#1558: "Ny verifikation" ignored Escape even with nothing typed in it.
 * The dialog held every Escape to protect a half-typed verifikat, which is
 * only worth anything once something is typed. Escape now closes an
 * untouched form dialog; it is held while there is unsaved input, and while
 * a portaled companion panel (the account list) is open, since that Escape
 * is meant for the panel.
 */
// biome-ignore lint/suspicious/noShadowRestrictedNames: Accounted's helper name, kept as ported
function escape(): KeyboardEvent {
  return { preventDefault: vi.fn() } as unknown as KeyboardEvent;
}

function withCompanionOpen(open: boolean) {
  vi.stubGlobal("document", {
    querySelector: (selector: string) =>
      open && selector === "[data-dialog-companion]" ? {} : null,
  });
}

afterEach(() => {
  vi.unstubAllGlobals();
});

describe("holdEscapeWhileUnsaved", () => {
  it("lets Escape close a dialog with nothing typed", () => {
    withCompanionOpen(false);
    const event = escape();
    holdEscapeWhileUnsaved(event, false);
    expect(event.preventDefault).not.toHaveBeenCalled();
  });

  it("holds Escape while the form has unsaved input", () => {
    withCompanionOpen(false);
    const event = escape();
    holdEscapeWhileUnsaved(event, true);
    expect(event.preventDefault).toHaveBeenCalledOnce();
  });

  it("holds Escape while a companion panel is open, even with nothing typed", () => {
    withCompanionOpen(true);
    const event = escape();
    holdEscapeWhileUnsaved(event, false);
    expect(event.preventDefault).toHaveBeenCalledOnce();
  });

  it("holds an Escape pressed in the assistant beside a non-modal dialog", () => {
    withCompanionOpen(false);
    const event = {
      preventDefault: vi.fn(),
      target: {
        closest: (selector: string) =>
          selector === "[data-agent-ui]" ? {} : null,
      },
    } as unknown as KeyboardEvent;
    holdEscapeWhileUnsaved(event, false);
    expect(event.preventDefault).toHaveBeenCalledOnce();
  });
});

/**
 * Follow-up of crm#1558: six more form dialogs held every Escape. Their
 * forms open filled (a bank row's lines, a momsrapport's settlement, a saved
 * employee or schedule, an inbox item's reading) or keep input outside one
 * form state, so "has content" cannot tell untouched from edited. The edit
 * tracker answers "changed anything since it opened".
 */
describe("createEditTracker", () => {
  const target = (isControl: boolean) =>
    ({ closest: () => (isControl ? {} : null) }) as unknown as EventTarget;

  it("starts untouched", () => {
    expect(createEditTracker().edited()).toBe(false);
  });

  it("turns on at a typed or picked value, not at a change Radix dispatches itself", () => {
    const tracker = createEditTracker();
    tracker.editProps.onChange({ nativeEvent: { isTrusted: false } as Event });
    expect(tracker.edited()).toBe(false);
    tracker.editProps.onChange({ nativeEvent: { isTrusted: true } as Event });
    expect(tracker.edited()).toBe(true);
  });

  it("turns on at a press of a control or list option, not at a click into a field", () => {
    const tracker = createEditTracker();
    tracker.editProps.onPointerDown({ target: target(false) });
    expect(tracker.edited()).toBe(false);
    tracker.editProps.onPointerDown({ target: target(true) });
    expect(tracker.edited()).toBe(true);
  });

  it("turns on at Enter or Space, not at Tab or Escape", () => {
    const tracker = createEditTracker();
    tracker.editProps.onKeyDown({ key: "Tab" });
    tracker.editProps.onKeyDown({ key: "Escape" });
    expect(tracker.edited()).toBe(false);
    tracker.editProps.onKeyDown({ key: "Enter" });
    expect(tracker.edited()).toBe(true);

    const space = createEditTracker();
    space.editProps.onKeyDown({ key: " " });
    expect(space.edited()).toBe(true);
  });

  it("turns on at a double click (fill balance) and at a drop", () => {
    const doubleClick = createEditTracker();
    doubleClick.editProps.onDoubleClick();
    expect(doubleClick.edited()).toBe(true);

    const drop = createEditTracker();
    drop.editProps.onDrop();
    expect(drop.edited()).toBe(true);
  });

  it("starts untouched again when the dialog content mounts or unmounts", () => {
    const tracker = createEditTracker();
    tracker.editProps.onDrop();
    tracker.editProps.ref();
    expect(tracker.edited()).toBe(false);
  });
});

/** The formatter wraps long expressions, so the wiring is compared without layout. */
const flat = (s: string) => s.replace(/[\s;]/g, "").replace(/,([)}\]])/g, "$1");

describe.each([
  [
    "NewSupplierInvoiceDialog",
    "components/supplier-invoices/NewSupplierInvoiceDialog.tsx",
    "purchasing.delta.04",
    "holdEscapeWhileUnsaved(e, edited())",
    '<div className="contents" {...editProps}>',
  ],
  [
    "NewRecurringScheduleDialog",
    "components/invoices/NewRecurringScheduleDialog.tsx",
    "invoicing.delta.05",
    "holdEscapeWhileUnsaved(e, edited())",
    '<div className="contents" {...editProps}>',
  ],
  [
    "NewEmployeeDialog",
    "components/salary/NewEmployeeDialog.tsx",
    "salary.delta.03",
    "holdEscapeWhileUnsaved(e, edited())",
    '<div className="contents" {...editProps}>',
  ],
  [
    "employee edit dialog",
    "app/(dashboard)/salary/employees/[id]/page.tsx",
    "salary.delta.01",
    "holdEscapeWhileUnsaved(e, editFormEdited())",
    "<form {...editFormProps} onSubmit={handleSave}",
  ],
  [
    "TransactionBookingDialog",
    "components/transactions/TransactionBookingDialog.tsx",
    "banking.delta.06",
    "holdEscapeWhileUnsaved(e, edited() || held.files.length > 0 || held.inboxDocs.length > 0)",
    '<div className="space-y-4" {...editProps}>',
  ],
  [
    "VatDeclarationView book dialog",
    "components/reports/lazy-views/VatDeclarationView.tsx",
    "reports.web.04",
    "holdEscapeWhileUnsaved(e, edited())",
    '<div className="contents" {...editProps}>',
  ],
])("%s Escape wiring", (_name, path, owner, hold, tracked) => {
  // One space per line break: the formatter breaks a long opening tag over lines.
  const source = subjectSource(path).replace(/\s+/g, " ");
  const waiting = waitingFor({ [path]: owner });

  it.skipIf(waiting.length > 0)(
    "lets Escape close it until something changed instead of always holding it",
    () => {
      expect(flat(source)).toContain(flat(hold));
      expect(flat(source)).toContain(flat(tracked));
      expect(source).not.toContain(
        "onEscapeKeyDown={(e) => e.preventDefault()}",
      );
    },
  );

  it.skipIf(waiting.length > 0)(
    "still never closes on a backdrop click",
    () => {
      expect(source).toContain(
        "onPointerDownOutside={(e) => e.preventDefault()}",
      );
      expect(source).toContain("onInteractOutside={(e) => e.preventDefault()}");
    },
  );
});

const JOURNAL_DIALOG = "components/bookkeeping/NewJournalEntryDialog.tsx";

describe.skipIf(
  waitingFor({ [JOURNAL_DIALOG]: "bookkeeping.delta.06" }).length > 0,
)("NewJournalEntryDialog Escape wiring", () => {
  const source = subjectSource(JOURNAL_DIALOG);

  it("decides Escape on the form's unsaved input instead of always holding it", () => {
    expect(source).toContain(
      "onEscapeKeyDown={(e) => holdEscapeWhileUnsaved(e, hasUnsavedInput)}",
    );
    expect(source).toContain("onHasContentChange={setHasUnsavedInput}");
    expect(source).not.toContain("onEscapeKeyDown={(e) => e.preventDefault()}");
  });

  it("still never closes on a backdrop click", () => {
    expect(source).toContain(
      "onPointerDownOutside={(e) => e.preventDefault()}",
    );
    expect(source).toContain("onInteractOutside={(e) => e.preventDefault()}");
  });
});
