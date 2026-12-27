// Port of CONNECTED_FILING_PUBLIC_RELEASED in Accounted's src/lib/bokslut/arsredovisning/capabilities.ts for the web: the
// build variable must match the API's FORTKNOX_BOLAGSVERKET_FILING_ENABLED. The rest of the file runs on the API
// (annual_report/capabilities.py).

export const CONNECTED_FILING_PUBLIC_RELEASED =
  import.meta.env.FORTKNOX_BOLAGSVERKET_FILING_ENABLED === "true";
