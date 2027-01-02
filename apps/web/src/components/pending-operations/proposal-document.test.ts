// Port of Accounted's src/components/pending-operations/__tests__/proposal-document.test.ts: the cases of proposalDocumentRef.
// The rendered ones (OperationPreview, ReviewUnderlag) come with those components (agent.web.03, agent.web.07).

import { describe, expect, it } from "vitest";
import { bankRowDocumentRef, proposalDocumentRef } from "./proposal-document";

const DOC = "11111111-1111-4111-8111-111111111111";
const INBOX = "22222222-2222-4222-8222-222222222222";
const INVOICE = "33333333-3333-4333-8333-333333333333";

describe("proposalDocumentRef", () => {
  it.each([
    "create_voucher",
    "create_supplier_invoice_from_inbox",
    "create_expense_claim",
    "delete_document",
  ])(
    "reads the document a %s proposal carries in its params",
    (operation_type) => {
      expect(
        proposalDocumentRef({
          operation_type,
          params: { document_id: DOC, inbox_item_id: INBOX },
          preview_data: {},
        }),
      ).toEqual({
        kind: "document",
        documentId: DOC,
        fileName: null,
        mime: null,
      });
    },
  );

  it("reads the document from the staged preview when the params carry only the inbox item", () => {
    expect(
      proposalDocumentRef({
        operation_type: "delete_inbox_item",
        params: { inbox_item_id: INBOX },
        preview_data: { document_id: DOC, file_name: "kvitto.pdf" },
      }),
    ).toEqual({
      kind: "document",
      documentId: DOC,
      fileName: "kvitto.pdf",
      mime: null,
    });
  });

  it("covers an operation type nobody listed, as long as it carries a document", () => {
    expect(
      proposalDocumentRef({
        operation_type: "some_future_type",
        params: { document_id: DOC },
      }),
    ).toMatchObject({
      kind: "document",
      documentId: DOC,
    });
  });

  it("leaves the two previews that render their own document alone", () => {
    for (const operation_type of [
      "attach_document_to_transaction",
      "link_document_to_voucher",
    ]) {
      expect(
        proposalDocumentRef({ operation_type, params: { document_id: DOC } }),
      ).toBeNull();
    }
  });

  it("points a supplier invoice proposal at the invoice, whose document is looked up", () => {
    for (const operation_type of [
      "link_supplier_invoice_voucher",
      "approve_supplier_invoice",
    ]) {
      expect(
        proposalDocumentRef({
          operation_type,
          params: { supplier_invoice_id: INVOICE },
        }),
      ).toEqual({
        kind: "supplier_invoice",
        supplierInvoiceId: INVOICE,
      });
    }
    expect(
      proposalDocumentRef({
        operation_type: "create_voucher",
        params: { supplier_invoice_id: INVOICE },
      }),
    ).toBeNull();
  });

  it("stops pointing at a removed file once the removal is resolved", () => {
    const op = {
      operation_type: "delete_document",
      params: { document_id: DOC },
    };
    expect(proposalDocumentRef({ ...op, status: "pending" })).not.toBeNull();
    expect(proposalDocumentRef({ ...op, status: "committed" })).toBeNull();
    expect(
      proposalDocumentRef({
        operation_type: "create_voucher",
        params: { document_id: DOC },
        status: "committed",
      }),
    ).not.toBeNull();
  });

  it("reads the file on a bank row off the underlag route's answer", () => {
    expect(
      bankRowDocumentRef({
        source: "matched",
        document: { id: DOC, file_name: "kvitto.jpg", mime_type: "image/jpeg" },
      }),
    ).toEqual({
      kind: "document",
      documentId: DOC,
      fileName: "kvitto.jpg",
      mime: "image/jpeg",
    });
    // A row without a file, an answer that is none, and an id that is no id.
    for (const answer of [
      { document: null },
      undefined,
      null,
      "x",
      { document: { id: "../../etc", file_name: "a.pdf" } },
    ]) {
      expect(bankRowDocumentRef(answer)).toBeNull();
    }
  });

  it("never builds a link from a value that is not an id", () => {
    expect(
      proposalDocumentRef({
        operation_type: "create_voucher",
        params: { document_id: "../../etc" },
      }),
    ).toBeNull();
    expect(
      proposalDocumentRef({
        operation_type: "create_voucher",
        params: null,
        preview_data: null,
      }),
    ).toBeNull();
  });
});
