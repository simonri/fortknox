// Port of k3ArsredovisningEnabled in Accounted's src/lib/bokslut/arsredovisning/k3-release.ts for the web: the build
// variable must match the API's FORTKNOX_K3_ARSREDOVISNING_ENABLED. The per-form checks run on the API (k3_release.py).

/**
 * Whether a K3 årsredovisning for a mindre aktiebolag may be locked, signed
 * and filed on paper. Off by default: until an accountant has reviewed the
 * document every K3 report is a
 * granskningsutkast (AR-K3-DRAFT-ONLY), watermarked, and the paper package
 * is not offered.
 *
 * On (FORTKNOX_K3_ARSREDOVISNING_ENABLED=true): the K3 document is checked
 * against the disclosure matrix and the K3 scope checks instead, and a report
 * that passes them can be locked, BankID-signed and filed on paper. Digital
 * filing of K3 is a separate gate (capabilities.py on the API).
 */
export function k3ArsredovisningEnabled(): boolean {
  return import.meta.env.FORTKNOX_K3_ARSREDOVISNING_ENABLED === "true";
}
