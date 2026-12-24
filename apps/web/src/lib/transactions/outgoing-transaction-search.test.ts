import { beforeEach, describe, expect, it, vi } from "vitest";

const { dataRead } = vi.hoisted(() => ({ dataRead: vi.fn() }));
vi.mock("./page-reads", () => ({ dataRead }));

import {
  OUTGOING_PICKER_LIMIT,
  searchUnmatchedOutgoingTransactions,
} from "./outgoing-transaction-search";

/**
 * Port of src/lib/transactions/__tests__/outgoing-transaction-search.test.ts
 * (4). The query's filters, order and escaping are the route's here
 * (test_transactions_page_reads.py TestUnmatchedOutgoing); these pin what the
 * browser asks for and how it reads the answer.
 */
describe("searchUnmatchedOutgoingTransactions", () => {
  beforeEach(() => {
    dataRead.mockReset();
  });

  it("without a term reads the newest unmatched outgoing rows", async () => {
    dataRead.mockResolvedValue({ data: [], error: null });
    await searchUnmatchedOutgoingTransactions("  ");
    expect(dataRead).toHaveBeenCalledWith("/transactions/unmatched-outgoing");
  });

  it("sends a term to the database as typed, trimmed", async () => {
    dataRead.mockResolvedValue({ data: [], error: null });
    await searchUnmatchedOutgoingTransactions(" 50%_rabatt ");
    expect(dataRead).toHaveBeenCalledWith(
      "/transactions/unmatched-outgoing?q=50%25_rabatt",
    );
  });

  it("says when the answer came back full", async () => {
    const full = Array.from({ length: OUTGOING_PICKER_LIMIT }, (_, i) => ({
      id: `tx-${i}`,
      date: "2026-10-01",
      description: "Betalning",
      amount: -100,
      currency: "SEK",
    }));
    dataRead.mockResolvedValue({ data: full, error: null });
    const result = await searchUnmatchedOutgoingTransactions("");
    expect(result.rows).toHaveLength(OUTGOING_PICKER_LIMIT);
    expect(result.capped).toBe(true);
  });

  it("throws on a failed read, for the picker to say so", async () => {
    dataRead.mockResolvedValue({ data: null, error: { message: "boom" } });
    await expect(searchUnmatchedOutgoingTransactions("x")).rejects.toThrow(
      "boom",
    );
  });
});
