// Record the English region names Kivra's payslip names the employer's country by (channels.api.06): kivra.ts asks
// Intl.DisplayNames(['en'], {type: 'region'}), which Python has not got.
//
//   node docs/port/tools/parity/record_channels_region_names.mjs
import { writeFileSync } from "node:fs";

const names = new Intl.DisplayNames(["en"], { type: "region" });
const letters = [..."ABCDEFGHIJKLMNOPQRSTUVWXYZ"];
const recorded = {};
for (const code of letters.flatMap((a) => letters.map((b) => a + b))) {
  const name = names.of(code);
  if (name !== code) recorded[code] = name;
}
const out = new URL(
  "../../../../services/api/src/api/notifications/digital_mailboxes/region_names_en.json",
  import.meta.url,
);
writeFileSync(out, `${JSON.stringify(recorded, null, 2)}\n`);
