/**
 * Owner-module value of Accounted's src/lib/receipt-hunt/select.ts (purchasing), canHaveEmailReceipt with its two
 * patterns copied verbatim as a typed stub value (RULINGS 1): the web copy of lib/inkorg/missing.ts (documents.api.07)
 * reads it to say where a purchase's underlag comes from. Pinned by select.test.ts beside it; its row in
 * docs/port/manifest/stubs/documents.csv is closed by purchasing, which replaces this file with the port.
 */

/**
 * Payments that cannot have an emailed receipt, however hard we look.
 *
 * Salary, tax, employer contributions, VAT settlements, dividends, loan
 * amortisation and interest are all money moving on the strength of a
 * declaration or an agreement, not a purchase a merchant confirms by mail.
 *
 * Deliberately narrow. Supplier payments over bankgiro DO arrive with an
 * emailed invoice (a provkörning matched a Sting office invoice that way), and
 * an "Utlägg" reimbursement has a real receipt behind it, so neither the rail
 * nor the word "överföring" is grounds for skipping.
 *
 * Swedish bank statements truncate hard, which is why "skat" has to match as
 * well as "skatt": a real ledger row reads "Inbetalning skat BG 000005...".
 *
 * Swedish also compounds: "Löneutbetalning", "Preliminärskatt", "Prel
 * Vinstskatt" and "Skattekonto" never matched a whole-word "lön" or "skatt",
 * so imported salary and tax verifikat were offered for a mail search their
 * underlag (the lönespecifikation, the skattekonto) can never satisfy (agent
 * feedback seq 956543). Hence "skatt" anywhere in a word, the "löne-" stems
 * as prefixes (they survive truncation; a bare "lone" would catch "Lonely")
 * and the bank's "Prel" abbreviation.
 */
const NO_EMAIL_RECEIPT_EXISTS =
  /\bl[oö]n\b|\bl[oö]ner\b|\bl[oö]ne(?:utb|spec|k[oö]rn)|skatt|\bskat\b|\bprel\b|arbetsgivaravg|\bmoms\b|utdelning|amortering|\br[aä]nta\b|egen ins[aä]ttning/i;

/**
 * How a bookkeeper notes the VAT on a purchase, which reads like a tax word
 * and is not one: a rate ("25% moms", "12 % moms", "0 USD moms", "moms 25%"),
 * a qualifier ("ingen moms", "inkl. moms", "omvänd moms", "ej avdragsgill
 * moms", "utan debiterad moms") or the liability itself ("omvänd
 * skattskyldighet"). A verifikat whose bank row has no merchant name is
 * described by its description, where the note sits, and in a trial run the
 * note sent flights, hotels and subscriptions to the salary-and-tax errand
 * (2026-10-28). A payment of VAT ("Betalning moms", "Skattekonto: moms") is
 * no such note and still matches.
 */
const VAT_NOTE =
  /skattskyldig[a-zåäö]*|\bmoms\s+\d+(?:[.,]\d+)?\s*%|(?:\d\s*(?:%|kr|sek|usd|eur)|\b(?:ingen|ej|utan|inkl|exkl|med|omv[aä]nd|svensk|utl[aä]ndsk|(?:s[aä]ljar)?debiterad|avdragsgill|ing[aä]ende))\.?(?:\s+(?:svensk|utl[aä]ndsk|(?:s[aä]ljar)?debiterad|avdragsgill|ing[aä]ende))*\s+moms\b/gi;

/**
 * Whether it is worth spending a mailbox search on this purchase.
 *
 * Only gates the mail leg: the Underlag pairing is scored on amount and
 * merchant and is already safe on these rows.
 */
export function canHaveEmailReceipt(
  description: string | null | undefined,
): boolean {
  if (!description) return true;
  return !NO_EMAIL_RECEIPT_EXISTS.test(description.replace(VAT_NOTE, " "));
}
