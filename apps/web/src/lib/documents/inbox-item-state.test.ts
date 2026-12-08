import { describe, expect, it } from "vitest";
import {
  isInboxItemTaken,
  isInboxItemUnbooked,
  isOpenInboxItem,
  itemStage,
  removalCanBePutBack,
  type StageFields,
  whereInboxItemFree,
  whereInboxItemOpen,
  withDocumentHold,
} from "@/lib/documents/inbox-item-state";

/**
 * Pins the web copy to Accounted's tests of src/lib/documents/inbox-item-state.ts at the pin (RULINGS ruling 1):
 * the itemStage, "the one reading of an open item" and withDocumentHold cases of src/lib/inkorg/__tests__/items.test.ts
 * and the removalCanBePutBack cases of src/lib/documents/__tests__/inbox-removal-put-back.test.ts. The item is the
 * fixture's open row (src/lib/inkorg/__tests__/fixtures.ts makeItem), cut to the columns these functions read.
 */
function makeItem(overrides: StageFields = {}): StageFields {
  return {
    status: "received",
    routed_to_arkiv_at: null,
    matched_transaction_id: null,
    created_supplier_invoice_id: null,
    created_journal_entry_id: null,
    matched_transaction_journal_entry_id: null,
    underlag_status: null,
    ...overrides,
  };
}

describe("itemStage: where an item stands, by the workspace precedence", () => {
  it("booked: a supplier invoice, a verifikat of its own, or a booked match that carries this underlag", () => {
    expect(itemStage(makeItem({ created_supplier_invoice_id: "si-1" }))).toBe(
      "booked",
    );
    expect(itemStage(makeItem({ created_journal_entry_id: "je-1" }))).toBe(
      "booked",
    );
    expect(
      itemStage(
        makeItem({
          matched_transaction_id: "tx-1",
          matched_transaction_journal_entry_id: "je-2",
          underlag_status: "anchored",
        }),
      ),
    ).toBe("booked");
  });

  it("linked: a booked match whose verifikat does not carry this underlag is still a decision", () => {
    for (const status of [
      "unlinked",
      "unlinked_locked",
      "anchored_elsewhere",
      "unknown",
    ] as const) {
      expect(
        itemStage(
          makeItem({
            matched_transaction_id: "tx-1",
            matched_transaction_journal_entry_id: "je-2",
            underlag_status: status,
          }),
        ),
      ).toBe("linked");
    }
  });

  it("processing outranks a match: no booking from fields that are not read yet", () => {
    expect(
      itemStage(
        makeItem({ status: "processing", matched_transaction_id: "tx-1" }),
      ),
    ).toBe("processing");
  });

  it("linked before error, error before needs_action", () => {
    expect(
      itemStage(makeItem({ status: "error", matched_transaction_id: "tx-1" })),
    ).toBe("linked");
    expect(itemStage(makeItem({ status: "error" }))).toBe("error");
    expect(itemStage(makeItem())).toBe("needs_action");
  });
});

describe("the one reading of an open item", () => {
  const shapes: Record<string, StageFields> = {
    nothing: {},
    "a supplier invoice": { created_supplier_invoice_id: "si-1" },
    "a stamp": { created_journal_entry_id: "je-1" },
    "a matched bank row": { matched_transaction_id: "tx-1" },
    "a booked match": {
      matched_transaction_id: "tx-1",
      matched_transaction_journal_entry_id: "je-1",
      underlag_status: "anchored",
    },
    "a verifikat on its document, no stamp": {
      document_journal_entry_id: "je-1",
    },
    Arkiv: { routed_to_arkiv_at: "2026-10-01T10:00:00Z" },
    "Arkiv and a stamp": {
      routed_to_arkiv_at: "2026-10-01T10:00:00Z",
      created_journal_entry_id: "je-1",
    },
  };

  it.each([
    ["nothing", true, false, true],
    ["a supplier invoice", false, true, false],
    ["a stamp", false, true, false],
    ["a matched bank row", false, true, true],
    ["a booked match", false, true, false],
    ["a verifikat on its document, no stamp", false, true, false],
    ["Arkiv", false, false, false],
    ["Arkiv and a stamp", false, true, false],
  ] as const)(
    "%s: open %s, taken %s, unbooked %s",
    (shape, open, taken, unbooked) => {
      expect(isOpenInboxItem(shapes[shape])).toBe(open);
      expect(isInboxItemTaken(shapes[shape])).toBe(taken);
      expect(isInboxItemUnbooked(shapes[shape])).toBe(unbooked);
    },
  );

  it("the stage says booked for a document on a verifikat with no stamp, the bug: the Inkorg offered it for booking", () => {
    expect(itemStage({ document_journal_entry_id: "je-1" })).toBe("booked");
  });

  it("matched to a row, a document on another verifikat stays a decision, never a silent booked", () => {
    const elsewhere = {
      matched_transaction_id: "tx-1",
      matched_transaction_journal_entry_id: "je-2",
      underlag_status: "anchored_elsewhere",
      document_journal_entry_id: "je-1",
    };
    expect(itemStage(elsewhere)).toBe("linked");
  });

  it("a row read without its document answers from its own columns", () => {
    expect(isOpenInboxItem({ status: "received" })).toBe(true);
    expect(isOpenInboxItem({ status: "processing" })).toBe(true);
    expect(isOpenInboxItem({ status: "error" })).toBe(true);
    expect(
      isOpenInboxItem({ status: "processing", matched_transaction_id: "tx-1" }),
    ).toBe(false);
  });

  it("the two filters are the same reading over the columns", () => {
    const calls: string[] = [];
    const query = {
      is(column: string) {
        calls.push(column);
        return query;
      },
    };
    whereInboxItemFree(query);
    expect(calls).toEqual([
      "created_supplier_invoice_id",
      "created_journal_entry_id",
      "matched_transaction_id",
    ]);
    calls.length = 0;
    whereInboxItemOpen(query);
    expect(calls).toEqual([
      "created_supplier_invoice_id",
      "created_journal_entry_id",
      "matched_transaction_id",
      "routed_to_arkiv_at",
    ]);
  });
});

describe("withDocumentHold", () => {
  it.each([
    [
      "a posted verifikat holds it",
      { journal_entry_id: "je-1", entry: { status: "posted" } },
      "je-1",
    ],
    [
      "a draft does",
      { journal_entry_id: "je-1", entry: { status: "draft" } },
      "je-1",
    ],
    [
      "a verifikat whose status could not be read does: never open on a guess",
      { journal_entry_id: "je-1", entry: null },
      "je-1",
    ],
    [
      "a reversed one no longer books it",
      { journal_entry_id: "je-1", entry: { status: "reversed" } },
      null,
    ],
    [
      "nor a cancelled one",
      { journal_entry_id: "je-1", entry: { status: "cancelled" } },
      null,
    ],
    ["a document on nothing", { journal_entry_id: null, entry: null }, null],
    ["no document", null, null],
    [
      "the array shape of a to-one embed",
      [{ journal_entry_id: "je-1", entry: [{ status: "posted" }] }],
      "je-1",
    ],
  ])("%s", (_label, hold, expected) => {
    expect(
      withDocumentHold({ id: "item-1", document_hold: hold as never }),
    ).toEqual({ id: "item-1", document_journal_entry_id: expected });
  });
});

describe("removalCanBePutBack", () => {
  const OPEN = {
    id: "item-1",
    status: "received",
    document_id: "doc-1",
    matched_transaction_id: null,
    created_supplier_invoice_id: null,
    created_journal_entry_id: null,
    routed_to_arkiv_at: null,
  };

  it("is true for an item that carries a document and that nothing holds", () => {
    expect(removalCanBePutBack(OPEN)).toBe(true);
  });

  it("is false for an item without a document: its removal keeps no copy", () => {
    expect(
      removalCanBePutBack({ ...OPEN, status: "error", document_id: null }),
    ).toBe(false);
    expect(removalCanBePutBack({ status: "received" })).toBe(false);
  });

  it("is false while something holds the item: its bank row, or a verifikat on its document", () => {
    expect(
      removalCanBePutBack({ ...OPEN, matched_transaction_id: "tx-1" }),
    ).toBe(false);
    expect(
      removalCanBePutBack({ ...OPEN, document_journal_entry_id: "je-1" }),
    ).toBe(false);
    const held = withDocumentHold({
      ...OPEN,
      document_hold: { journal_entry_id: "je-1", entry: { status: "posted" } },
    });
    expect(removalCanBePutBack(held)).toBe(false);
  });

  it("is true when the verifikat that held its document is reversed: nothing books it any more", () => {
    const released = withDocumentHold({
      ...OPEN,
      document_hold: {
        journal_entry_id: "je-1",
        entry: { status: "reversed" },
      },
    });
    expect(removalCanBePutBack(released)).toBe(true);
  });

  it("does not ask where the item stood in the queue: Arkiv routing and a failed reading come back too", () => {
    expect(
      removalCanBePutBack({
        ...OPEN,
        routed_to_arkiv_at: "2026-11-01T00:00:00.000Z",
      }),
    ).toBe(true);
    expect(removalCanBePutBack({ ...OPEN, status: "error" })).toBe(true);
  });
});
