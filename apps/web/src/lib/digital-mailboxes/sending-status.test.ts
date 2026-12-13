// Pins the web stub of Accounted's sendingStateOf (src/lib/digital-mailboxes/sending-status.ts) to the TS body.
import { describe, expect, it } from "vitest";
import { sendingStateOf } from "./sending-status";

describe("sendingStateOf (web stub)", () => {
  it("is active when the company sends, whatever its access request says", () => {
    expect(
      sendingStateOf({ send_state: "active", send_request: "rejected" }),
    ).toBe("active");
  });

  it("names the access request while sending is not active", () => {
    expect(sendingStateOf({ send_state: "off", send_request: "pending" })).toBe(
      "pending",
    );
    expect(
      sendingStateOf({ send_state: "ended", send_request: "rejected" }),
    ).toBe("rejected");
  });

  it("is off with no connection, no request or an unknown state", () => {
    expect(sendingStateOf(null)).toBe("off");
    expect(sendingStateOf({ send_state: "off", send_request: null })).toBe(
      "off",
    );
    expect(sendingStateOf({})).toBe("off");
  });
});
