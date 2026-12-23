import { describe, expect, it, vi } from "vitest";
import {
  fetchRattelseFlags,
  RATTELSE_FLAGS_MAX_IDS,
} from "@/lib/bookkeeping/rattelse-flags";

/**
 * The "Rättad" marker in the voucher list at any list size: "Visa alla" on a ledger of more than 200 vouchers got a
 * 400 and every marker disappeared without a word. Port of Accounted's
 * src/lib/bookkeeping/__tests__/rattelse-flags.test.ts, every case. The route is the API's, so it is stood in for here
 * with its cap; the cap itself is tested in services/api/src/api/tests/bookkeeping.
 */
const ids = (count: number) =>
  Array.from({ length: count }, (_, i) => `entry-${i}`);
const idsOf = (url: string) =>
  new URL(url, "http://x").searchParams.get("ids")!.split(",");

function routeWith(corrected: string[]) {
  return async (url: string) => {
    const asked = idsOf(url);
    if (asked.length > 200)
      return Response.json({ error: "too many ids" }, { status: 400 });
    return Response.json({
      data: asked.filter((id) => corrected.includes(id)),
    });
  };
}

describe("fetchRattelseFlags", () => {
  it("asks nothing for an empty list", async () => {
    const request = vi.fn();
    const flags = await fetchRattelseFlags([], request);
    expect(request).not.toHaveBeenCalled();
    expect(flags).toEqual({ corrected: new Set(), incomplete: false });
  });

  it("keeps every marker on a list longer than one request may ask about", async () => {
    const flags = await fetchRattelseFlags(
      ids(450),
      routeWith(["entry-3", "entry-250", "entry-449"]),
    );

    expect(flags.incomplete).toBe(false);
    expect([...flags.corrected].sort()).toEqual([
      "entry-250",
      "entry-3",
      "entry-449",
    ]);
  });

  it("asks in batches at the route limit, each id once", async () => {
    const request = vi.fn(
      async (_url: string) => new Response(JSON.stringify({ data: [] })),
    );
    await fetchRattelseFlags(ids(RATTELSE_FLAGS_MAX_IDS * 2 + 1), request);

    const batches = request.mock.calls.map(([url]) => idsOf(url));
    expect(batches.map((batch) => batch.length)).toEqual([
      RATTELSE_FLAGS_MAX_IDS,
      RATTELSE_FLAGS_MAX_IDS,
      1,
    ]);
    expect(new Set(batches.flat()).size).toBe(RATTELSE_FLAGS_MAX_IDS * 2 + 1);
  });

  it("says the answer is incomplete when one batch is refused, and keeps the rest", async () => {
    const request = vi.fn(async (url: string) =>
      url.includes("entry-0,")
        ? new Response(JSON.stringify({ data: ["entry-0"] }))
        : new Response(JSON.stringify({ error: "boom" }), { status: 500 }),
    );
    const flags = await fetchRattelseFlags(
      ids(RATTELSE_FLAGS_MAX_IDS + 1),
      request,
    );
    expect(flags.incomplete).toBe(true);
    expect([...flags.corrected]).toEqual(["entry-0"]);
  });

  it("says the answer is incomplete when the network fails", async () => {
    const flags = await fetchRattelseFlags(ids(2), async () => {
      throw new TypeError("offline");
    });
    expect(flags).toEqual({ corrected: new Set(), incomplete: true });
  });
});
