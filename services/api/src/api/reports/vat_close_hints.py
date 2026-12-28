"""What an agent is told to do about each finding of the VAT close check (src/lib/reports/vat-close-check.ts). Swedish, and read by
agents: the tools they name are wire identifiers."""

UNCATEGORIZED_TRANSACTIONS_HINT = (
  "Kategorisera via gnubok_categorize_transaction eller kör gnubok_auto_match_period. "
  + "Är affärshändelsen redan bokförd på ett befintligt verifikat: koppla i stället med "
  + "gnubok_link_transaction_to_journal_entry (ingen ny bokföring skapas)."
)
"""Names both ways out: a transaction whose affärshändelse already has a verifikat is linked, never booked again."""

RC_BASIS_MISSING_HINT = (
  "Verifikat med fiktiv moms (2614/2624/2634) saknar basbelopp: hitta dem i huvudboken för 2614/2624/2634 "
  + "(gnubok_get_general_ledger) och lägg till 45xx D / 4598 K via gnubok_correct_entry, per momssats bara det "
  + "som saknas: fiktiv moms / sats minus det basbelopp verifikatet redan redovisar på den satsen i ruta 20-24, "
  + "på 44xx/45xx eller på ett konto vars momskod redovisar ruta 20-24. Konton för 25/12/6 %: 4535-4537 "
  + "EU-tjänster ruta 21, 4531-4533 tjänster utanför EU ruta 22, 4515-4517 EU-varor ruta 20. Eller Korrigera i "
  + "momsvyn. Har ett konto en momskod för omvänd skattskyldighet utan Standard moms 25, 12 eller 6 %, rätta "
  + "kontot i kontoplanen först."
)
"""A blocking RC_BASIS_MISSING: the verifikat carry fiktiv moms without the basis pair, which gnubok_correct_entry adds."""

VAT_BELOW_ONE_KRONA_HINT = (
  "Rätta ingenting i bokföringen för det här: momsen är bokförd men under en krona och faller bort när "
  + "deklarationen lämnas i hela kronor. Lägg inte till, ändra eller storno verifikat för att få kontrollen "
  + "att passera. Perioden kan inte lämnas till Skatteverket från Fortknox med de här beloppen: säg det till "
  + "användaren och hänvisa till Skatteverket för hur perioden ska redovisas."
)
"""Moms booked but under a krona (`belowOneKrona`): the whole-krona rule empties the rutor, the ledger is not short (crm#1822)."""

RC_BASIS_NEGATIVE_HINT = (
  "Den fiktiva momsen (2614/2624/2634) är negativ i perioden men ruta 20-24 är tomma: lägg INTE till "
  + "45xx D / 4598 K, det ökar underlaget åt fel håll. Hitta verifikaten som debiterar 2614/2624/2634 i "
  + "huvudboken (gnubok_get_general_ledger). Är det en kreditnota på ett inköp med omvänd "
  + "skattskyldighet: rätta verifikatet med gnubok_correct_entry så att underlaget följer med åt samma håll, "
  + "4598 D / 45xx K på samma basbeloppskonto som inköpet (4535-4537 EU-tjänster ruta 21, 4531-4533 "
  + "tjänster utanför EU ruta 22, 4515-4517 EU-varor ruta 20). Har en rättelse flyttat bara den fiktiva "
  + "momsen: återför den med storno och rätta underlag och fiktiv moms i samma verifikation, i den period "
  + "där inköpet redovisades."
)
"""A blocking RC_BASIS_MISSING whose fiktiva moms is negative: a credit whose basis did not follow, so the pair is the opposite one."""

RC_BASIS_ADVISORY_HINT = (
  "Lägg inte till basbelopp: summan per momssats stämmer, så basbeloppet för dessa verifikat finns i ett annat "
  + "verifikat i perioden (ofta ett rättelseverifikat). Visa användaren verifikaten (gnubok_get_general_ledger för "
  + "2614/2624/2634 och 44xx/45xx). Bekräftar användaren att basbeloppet avser just de här inköpen: "
  + "gnubok_mark_vat_check_reviewed med check_code RC_BASIS_MISSING och en notering om var basbeloppet finns."
)
"""An advisory RC_BASIS_MISSING: the basis is booked in another verifikat, so adding one would count it twice (crm#1171)."""

VAT_CHECK_REVIEW_HINT = (
  "Är det rätt som bokfört enligt användaren: gnubok_mark_vat_check_reviewed med check_code, så återkommer varningen " + "bara om underlaget ändras."
)
"""Appended to the hint of every other reviewable WARNING."""

BANK_ROWS_MISSING_HINT = (
  "Importera kontoutdraget för de datumen som bankfil (Importera, Bankfil) eller skapa raderna med "
  + "gnubok_create_transactions. Koppla dem sedan till de befintliga verifikaten i Stäm av eller med "
  + "gnubok_reconcile_match: ingenting bokförs på nytt, så kategorisera dem inte. En PDF i Underlag "
  + "eller en signerad avstämning ersätter inte bankraderna."
)
"""Every bank row is matched and the difference is verifikat the bank has no row for (crm#185)."""

SETTLED_ELSEWHERE_HINT = (
  "Inget att matcha och ingen bankrad att importera: verifikaten är rättade med verifikat daterade i en annan period "
  + '(gnubok_list_reconciliation_items med bucket "matched" visar vilka). Visa användaren verifikaten och differensen; '
  + "om kontrollen godtas trots differensen är användarens beslut."
)
"""Nothing left to match: the difference is verifikat settled against a rättelse dated outside the period (crm#1074)."""

REVENUE_ACCOUNT_WITHOUT_RUTA_HINT = (
  "Fråga användaren vad kontot avser och sätt sedan default_vat_treatment på kontot med "
  + "gnubok_update_account (standard_25/reduced_12/reduced_6 för ruta 05, exempt för ruta 42). "
  + "Avser kontot inte försäljning, sätt default_vat_rate 0. Inga verifikat ändras."
)
"""The fix is on the account, and which ruta is the user's call (#3387)."""

VAT_ACCOUNT_WITHOUT_RUTA_HINT = (
  "Fråga användaren vad momsen på kontot avser och sätt sedan vat_box på kontot med "
  + "gnubok_update_account (till exempel 30/31/32 för utgående moms vid omvänd betalningsskyldighet "
  + "25/12/6 %, 48 för ingående moms). Redovisas momsen inte i momsdeklarationen (till exempel OSS), "
  + "markera varningen som granskad med gnubok_mark_vat_check_reviewed när användaren bekräftat det. "
  + "Inga verifikat ändras."
)
"""As for a revenue account; moms declared elsewhere (OSS) belongs in no ruta, so the review is named as the way out."""

UNATTRIBUTED_EU_SALE_HINT = (
  "Bokför inget på nytt. Finns en kundfaktura till köparen (kund med land och VAT-nummer), koppla den till "
  + "verifikatet: under kontantmetoden med gnubok_link_invoice_to_voucher, under faktureringsmetoden en redan bokförd "
  + "faktura med gnubok_register_booked_invoice. Annars lägg till köparen i periodisk sammanställning i Skatteverkets "
  + "e-tjänst. Verifikaten står i eu_sales; per köpare: gnubok_get_periodisk_sammanstallning."
)
"""The sale is booked: the fix names its buyer (crm#1362)."""

KONTANTMETOD_CUTOFF_HINT = (
  "Under kontantmetoden bokförs kund- och leverantörsfakturor som är obetalda vid räkenskapsårets slut "
  + "(BFL 5 kap 2 §). gnubok_year_end_readiness visar dem under kontantmetod_cutoff_required; bokför "
  + "avgränsningen med gnubok_post_kontantmetod_cutoff före inlämning. Bokför aldrig momsen, fordringarna "
  + "eller skulderna för hand."
)
"""What kontantmetoden requires at the year end is the cut-off, never an attest (#88)."""

SETTLEMENT_ACCOUNT_DRIFT_HINT = (
  "Bokför Skatteverkets momsrader på skattekontot (sidan Skattekonto, eller gnubok_book_skattekonto_rows), eller betalningen till "
  + "Skatteverket mot 2650. Hör beloppet till en period som redan är betald och bokförd på annat konto, rätta med en verifikation. "
  + "Beloppet är en del av kontots saldo i huvudboken samma dag, aldrig ett eget belopp att boka bort: stäm av verifikaten som nämns "
  + "mot Skatteverkets momsrader först. De är de senaste som förde moms till kontot före fönstret på 150 dagar, eftersom betalningar "
  + "räknas mot äldst moms först."
)
