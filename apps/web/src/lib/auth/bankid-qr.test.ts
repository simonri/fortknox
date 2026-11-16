/**
 * The animated BankID QR payload (auth.web.02). Accounted had no test for src/components/auth/BankIdQrCode.tsx;
 * this pins the spec's `bankid.{token}.{time}.{hex hmac_sha256(secret, time)}` against Node's own HMAC.
 */
import { createHmac } from "node:crypto";
import { describe, expect, it } from "vitest";
import { bankIdQrData } from "./bankid-qr";

const token = "67df3917-fa0d-44e5-b327-edcc928297f8";
const secret = "d28db9a7-4cde-4b50-bd6a-3e3b2d0d5a7e";

describe("bankIdQrData", () => {
  it.each([0, 1, 10, 29])(
    "signs second %i with the start secret",
    async (time) => {
      const hmac = createHmac("sha256", secret)
        .update(String(time))
        .digest("hex");
      await expect(bankIdQrData(token, secret, time)).resolves.toBe(
        `bankid.${token}.${time}.${hmac}`,
      );
    },
  );

  it("changes every second", async () => {
    const first = await bankIdQrData(token, secret, 0);
    const second = await bankIdQrData(token, secret, 1);
    expect(first).not.toBe(second);
    expect(second.split(".")[3]).toMatch(/^[0-9a-f]{64}$/);
  });
});
