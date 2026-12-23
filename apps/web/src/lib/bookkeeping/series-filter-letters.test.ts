import { beforeEach, describe, expect, it, vi } from "vitest";
import {
  ALL_SERIES_LETTERS,
  readSeriesInUse,
  seriesFilterLetters,
} from "@/lib/bookkeeping/series-filter-letters";

const apiFetch = vi.hoisted(() => vi.fn());
vi.mock("@/lib/extensions/api-fetch", () => ({ apiFetch }));

/**
 * The verifikat list's series filter (crm#1680) offered a fixed A-G while
 * companies number vouchers in J, K, L, M, N and beyond. It now offers the
 * letters the company has vouchers in.
 *
 * Port of Accounted's src/lib/bookkeeping/__tests__/series-filter-letters.test.ts, every case. That the read is the active
 * company's own rows is the API's (services/api/src/api/tests/bookkeeping).
 */
describe("seriesFilterLetters", () => {
  it("offers every single-letter series the company uses, past G, sorted", () => {
    expect(
      seriesFilterLetters(["N", "A", "J", "B", "L", "M", "A", "K"]),
    ).toEqual(["A", "B", "J", "K", "L", "M", "N"]);
  });

  it("leaves out series the list API cannot filter on", () => {
    expect(
      seriesFilterLetters([
        "A",
        "A_IM",
        "1",
        "EXTERNAL A",
        "b",
        "",
        null,
        undefined,
        7,
      ]),
    ).toEqual(["A"]);
  });

  it("keeps the active filter selectable even when no voucher uses it", () => {
    expect(seriesFilterLetters(["A"], "Q")).toEqual(["A", "Q"]);
    expect(seriesFilterLetters([], null)).toEqual([]);
  });

  it("offers every letter A-Z when the series could not be read", () => {
    expect(seriesFilterLetters(null)).toEqual([...ALL_SERIES_LETTERS]);
    expect(ALL_SERIES_LETTERS).toHaveLength(26);
    expect(ALL_SERIES_LETTERS[0]).toBe("A");
    expect(ALL_SERIES_LETTERS[25]).toBe("Z");
  });
});

describe("readSeriesInUse", () => {
  beforeEach(() => vi.clearAllMocks());

  it("reads the company's own voucher sequences in one request", async () => {
    apiFetch.mockResolvedValue(
      Response.json({
        data: [
          { voucher_series: "A" },
          { voucher_series: "L" },
          { voucher_series: "A" },
        ],
      }),
    );
    const series = await readSeriesInUse();
    expect(series).toEqual(["A", "L", "A"]);
    expect(apiFetch.mock.calls).toEqual([["/bookkeeping/voucher-sequences"]]);
    expect(seriesFilterLetters(series)).toEqual(["A", "L"]);
  });

  it("throws on a read error so the filter falls back to every letter", async () => {
    apiFetch.mockResolvedValue(
      Response.json({ error: "boom" }, { status: 500 }),
    );
    await expect(readSeriesInUse()).rejects.toThrow("voucher-sequences 500");
  });
});
