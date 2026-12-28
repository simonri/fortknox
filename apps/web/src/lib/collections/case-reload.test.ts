import { describe, expect, it, vi } from "vitest";
import { reloadUntilReported } from "./case-reload";

const data = (forwardsInFlight: boolean, total: number) => ({
  case: { forwardsInFlight, outstandingTotal: total },
});

describe("reloadUntilReported", () => {
  it("reads again while a report is on its way, then stops with the new amounts", async () => {
    const reads = [data(true, 1250), data(true, 1250), data(false, 750)];
    const read = vi.fn(async () => reads.shift() ?? null);
    const applied: number[] = [];
    const sleep = vi.fn(async () => {});
    await reloadUntilReported(
      read,
      (next) => applied.push(next.case.outstandingTotal),
      { sleep, delayMs: 10 },
    );
    expect(read).toHaveBeenCalledTimes(3);
    expect(sleep).toHaveBeenCalledTimes(2);
    expect(applied).toEqual([1250, 1250, 750]);
  });

  it("reads once when nothing is on its way, and gives up after the tries", async () => {
    const once = vi.fn(async () => data(false, 750));
    await reloadUntilReported(once, () => {}, { sleep: async () => {} });
    expect(once).toHaveBeenCalledTimes(1);

    const stuck = vi.fn(async () => data(true, 1250));
    await reloadUntilReported(stuck, () => {}, {
      sleep: async () => {},
      tries: 3,
    });
    expect(stuck).toHaveBeenCalledTimes(3);
  });

  it("stops when the case cannot be read", async () => {
    const failing = vi.fn(async () => null);
    const apply = vi.fn();
    await reloadUntilReported(failing, apply, { sleep: async () => {} });
    expect(failing).toHaveBeenCalledTimes(1);
    expect(apply).not.toHaveBeenCalled();
  });
});
