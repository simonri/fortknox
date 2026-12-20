/**
 * removalCanBePutBack (lib/documents/inbox-item-state.ts): the one answer to
 * "can taking this item out of the inbox be undone?", behind the confirm's
 * sentence, the toast's Ångra and a staged removal's approval sentence. Port of
 * the removalCanBePutBack cases of Accounted's
 * src/lib/documents/__tests__/inbox-removal-put-back.test.ts; its
 * deleteInboxItem cases are services/api/src/api/tests/documents/test_inbox_removal_put_back.py.
 */
import { describe, expect, it } from "vitest";
import {
  removalCanBePutBack,
  withDocumentHold,
} from "@/lib/documents/inbox-item-state";

const OPEN = {
  id: "item-1",
  status: "received",
  document_id: "doc-1",
  matched_transaction_id: null,
  created_supplier_invoice_id: null,
  created_journal_entry_id: null,
  routed_to_arkiv_at: null,
};

describe("removalCanBePutBack", () => {
  it("is true for an item that carries a document and that nothing holds", () => {
    expect(removalCanBePutBack(OPEN)).toBe(true);
  });

  it("is false for an item without a document: its removal keeps no copy", () => {
    // The row a refused attachment leaves: an error, the mail fields, no file.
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
