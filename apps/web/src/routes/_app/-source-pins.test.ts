/*
 * The source-pinning suites wait on their owners' chunks through the port's chunk ledger (docs/port/manifest/chunks.csv):
 * a closed chunk releases its entries with no edit to the suite.
 */
import { describe, expect, it } from "vitest";
import { ownerAtPin, waitingFor } from "./-source-pins";

// auth.api.01 closed in wave 0; a chunk the ledger does not list (or lists open) never counts as at the pin.
const CLOSED = "auth.api.01";
const OPEN = "no_such.chunk.01";

describe("source pins", () => {
  it("reads a chunk the ledger marks done as at the pin, an open one as not", () => {
    expect(ownerAtPin(CLOSED)).toBe(true);
    expect(ownerAtPin(OPEN)).toBe(false);
    expect(ownerAtPin("no_such.chunk.02")).toBe(false);
  });

  it("reads `module.layer.NN/.MM` as both chunks", () => {
    expect(ownerAtPin("auth.api.01/.02")).toBe(true);
    expect(ownerAtPin("auth.api.01/.99")).toBe(false);
  });

  it("waits only on the subjects whose owner has not closed", () => {
    expect(
      waitingFor({
        "components/a.tsx": CLOSED,
        "components/b.tsx": OPEN,
      }),
    ).toEqual([`components/b.tsx (${OPEN})`]);
    expect(waitingFor({ "components/a.tsx": CLOSED })).toEqual([]);
  });
});
