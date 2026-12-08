import { describe, expect, it } from "vitest";
import {
  inboxKindLabelKey,
  isOwnIssuedInvoice,
} from "@/lib/documents/inbox-kind-label";

/**
 * Pins the stub to Accounted's src/lib/documents/__tests__/inbox-kind.test.ts at the pin (RULINGS ruling 1): the
 * isOwnIssuedInvoice and inboxKindLabelKey assertions of "the company's own invoice (crm#1830)". Its
 * resolveInboxKind assertions wait for documents' port of inbox-kind.ts.
 */
describe("the company's own invoice (crm#1830)", () => {
  const own = {
    documentKind: "other",
    sellerIsOwnCompany: true,
    supplier: { name: null },
  };

  it("is the reading the own-company guard stamped: other, seller the company, no seller named", () => {
    expect(isOwnIssuedInvoice(own)).toBe(true);
    expect(isOwnIssuedInvoice({ ...own, supplier: null })).toBe(true);
    expect(
      isOwnIssuedInvoice({ documentKind: "other", supplier: { name: null } }),
    ).toBe(false);
    expect(
      isOwnIssuedInvoice({
        documentKind: "supplier_invoice",
        supplier: { name: null },
      }),
    ).toBe(false);
    expect(isOwnIssuedInvoice(null)).toBe(false);
    expect(isOwnIssuedInvoice(undefined)).toBe(false);
  });

  it("stops counting once a person names a seller or types the document", () => {
    expect(
      isOwnIssuedInvoice({ ...own, supplier: { name: "Leverantören AB" } }),
    ).toBe(false);
    expect(isOwnIssuedInvoice({ ...own, supplier: { name: "  " } })).toBe(true);
    expect(
      isOwnIssuedInvoice({ ...own, documentKind: "supplier_invoice" }),
    ).toBe(false);
  });

  it("is labelled as the own invoice; everything else by its kind", () => {
    expect(inboxKindLabelKey("other", own)).toBe("doc_kind_own_invoice");
    expect(inboxKindLabelKey("other", { documentKind: "other" })).toBe(
      "doc_kind_other",
    );
    expect(
      inboxKindLabelKey("supplier_invoice", {
        documentKind: "supplier_invoice",
      }),
    ).toBe("doc_kind_supplier_invoice");
    expect(inboxKindLabelKey(null, null)).toBeNull();
  });
});
