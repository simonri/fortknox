/**
 * The animated BankID QR payload (Accounted's src/components/auth/BankIdQrCode.tsx computed it inline), per the
 * BankID spec: `bankid.{qrStartToken}.{time}.{hmac_sha256(qrStartSecret, time)}`, the HMAC as lowercase hex and
 * `time` the whole seconds since the order started.
 */
export async function bankIdQrData(
  qrStartToken: string,
  qrStartSecret: string,
  time: number,
): Promise<string> {
  const encoder = new TextEncoder();
  const key = await crypto.subtle.importKey(
    "raw",
    encoder.encode(qrStartSecret),
    { name: "HMAC", hash: "SHA-256" },
    false,
    ["sign"],
  );
  const signature = await crypto.subtle.sign(
    "HMAC",
    key,
    encoder.encode(time.toString()),
  );
  const qrAuthCode = Array.from(new Uint8Array(signature))
    .map((b) => b.toString(16).padStart(2, "0"))
    .join("");

  return `bankid.${qrStartToken}.${time}.${qrAuthCode}`;
}
