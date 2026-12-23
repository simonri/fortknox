/**
 * Port of Accounted's src/components/bookkeeping/__tests__/booking-screen-page.test.ts. Fortknox: the /bokfor page
 * (src/app/(dashboard)/bokfor/page.tsx) is the routes/_app/bokfor.tsx route file. Biome writes double quotes, so the
 * key pin reads them, and breaks the voucher screen's props over lines.
 */
import fs from "node:fs";
import path from "node:path";
import { describe, expect, it } from "vitest";

const PAGE_SRC = fs.readFileSync(
  path.resolve(__dirname, "../../routes/_app/bokfor.tsx"),
  "utf8",
);

describe("/bokfor", () => {
  // Stepping to the next row keeps the route and changes the query, and
  // React keeps a component's state across that: without a key per row, the
  // last row's filled-in suggestion lines would open on the next row.
  it("mounts a fresh screen per row", () => {
    expect(PAGE_SRC).toContain(
      // biome-ignore lint/suspicious/noTemplateCurlyInString: the pin is the template literal's source text.
      'key={`${subject.transactionId}:${subject.account ?? ""}:${found?.inbox_item_id ?? ""}:${subject.picked ? "vald" : ""}`}',
    );
    expect(PAGE_SRC).toMatch(/<BookingScreen\s+key="voucher"/);
    expect(PAGE_SRC.match(/<BookingScreen\b/g)?.length).toBe(2);
  });
});
