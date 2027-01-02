// @vitest-environment jsdom

/** What the previews read for themselves. Accounted has no test of these reads; its tests render statically. */
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import type { ReactElement } from "react";
import { IntlProvider } from "use-intl";
import { afterEach, describe, expect, it, vi } from "vitest";

const api = vi.hoisted(() => ({
  fetch: vi.fn<(path: string) => Promise<Response>>(),
  open: vi.fn(),
}));
vi.mock("@/lib/extensions/api-fetch", () => ({ apiFetch: api.fetch }));
vi.mock("@/lib/bookkeeping/api-file", () => ({ openApiFile: api.open }));
vi.mock("@/components/bookkeeping/DocumentViewerPane", () => ({
  default: ({ documentId }: { documentId: string }) => (
    <div data-testid="viewer">{documentId}</div>
  ),
}));
vi.mock("@/components/auth/HrefLink", () => ({
  Link: ({ href, children }: { href: string; children: string }) => (
    <a href={href}>{children}</a>
  ),
}));

import sv from "@/messages/sv.json";
import { AccountNamesContext, OperationPreview } from "./OperationPreview";

const DOC = "11111111-1111-4111-8111-111111111111";
const ENTRY = "22222222-2222-4222-8222-222222222222";
const INVOICE = "33333333-3333-4333-8333-333333333333";

const draw = (element: ReactElement) =>
  render(
    <IntlProvider locale="sv" messages={sv} timeZone="Europe/Stockholm">
      <AccountNamesContext.Provider value={{ "6110": "Kontorsmateriel" }}>
        {element}
      </AccountNamesContext.Provider>
    </IntlProvider>,
  );

const linkOp = {
  operation_type: "link_document_to_voucher",
  params: { document_id: DOC, journal_entry_id: ENTRY },
  preview_data: { voucher_label: "A12", document_file_name: "kvitto.pdf" },
};

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

describe("link_document_to_voucher", () => {
  it("reads the verifikat's kontering in the review, in its own order", async () => {
    api.fetch.mockResolvedValue(
      Response.json({
        data: {
          lines: [
            {
              account_number: "1930",
              debit_amount: "0.00",
              credit_amount: "125.50",
              sort_order: 1,
            },
            {
              account_number: "6110",
              debit_amount: "125.50",
              credit_amount: "0.00",
              sort_order: 0,
            },
          ],
        },
      }),
    );
    draw(<OperationPreview op={linkOp} detail />);
    expect(await screen.findByText("Kontorsmateriel")).toBeTruthy();
    expect(api.fetch.mock.calls).toEqual([
      [`/bookkeeping/journal-entries/${ENTRY}`],
    ]);
    const text = document.body.textContent ?? "";
    expect(text.indexOf("6110")).toBeLessThan(text.indexOf("1930"));
    expect(screen.getByTestId("viewer").textContent).toBe(DOC);
    expect(
      screen
        .getByText(sv.pending.preview_link_open_voucher)
        .getAttribute("href"),
    ).toBe(`/bookkeeping/${ENTRY}`);
  });

  it("says so when the kontering could not be read", async () => {
    api.fetch.mockResolvedValue(Response.json({}, { status: 500 }));
    draw(<OperationPreview op={linkOp} detail />);
    expect(
      await screen.findByText(sv.pending.preview_link_lines_failed),
    ).toBeTruthy();
  });

  it("reads nothing in the compact surfaces", () => {
    draw(<OperationPreview op={linkOp} />);
    expect(api.fetch).not.toHaveBeenCalled();
    expect(screen.queryByTestId("viewer")).toBeNull();
  });
});

describe("the underlag of a supplier invoice", () => {
  const op = {
    operation_type: "approve_supplier_invoice",
    params: { supplier_invoice_id: INVOICE },
    preview_data: {},
  };

  it("is looked up on the invoice, in the review only", async () => {
    api.fetch.mockResolvedValue(Response.json({ data: { document_id: DOC } }));
    draw(<OperationPreview op={op} />);
    expect(api.fetch).not.toHaveBeenCalled();
    cleanup();
    draw(<OperationPreview op={op} detail />);
    expect((await screen.findByTestId("viewer")).textContent).toBe(DOC);
    expect(api.fetch.mock.calls).toEqual([[`/supplier-invoices/${INVOICE}`]]);
  });
});

describe("link_documents_to_vouchers", () => {
  it("opens a pairing's file through the API, which wants the bearer token", () => {
    draw(
      <OperationPreview
        op={{
          operation_type: "link_documents_to_vouchers",
          preview_data: {
            results: [
              {
                document_id: DOC,
                document_file_name: "faktura.pdf",
                status: "matched",
              },
            ],
          },
        }}
      />,
    );
    expect(fireEvent.click(screen.getByText("faktura.pdf"))).toBe(false);
    expect(api.open).toHaveBeenCalledWith(`/documents/${DOC}/inline`, {
      newTab: true,
    });
  });
});
