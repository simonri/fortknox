# ruff: noqa: E501
"""The Swedish texts of the systemdokumentation (BFNAR 2013:2 p. 9.2-9.15): the rules the software applies on its own (port of
src/lib/reports/system-rules.ts) and the delsystem, integrations and rules src/lib/reports/systemdokumentation.ts describes in
place. Written once, so the archive's revision/systemdokumentation.json and the report (PDF) cannot drift apart. PR and issue
numbers and migrations are Accounted's: p. 9.16 dates changes to the behandlingsregler."""

from typing import Literal

# SIE import: which account definitions survive and where amounts must land.
SIE_IMPORT_RULES = "SIE-importer bevarar oanvända kontodefinitioner i klass 9. Oanvända konton under 1000 är källsystemets interna konton och tas inte med. Konton med belopp måste mappas till konton 1000-8999, eftersom klass 0 och 9 inte stöds som ekonomiska rapportkonton; för klass 9 med belopp föreslås 2999 OBS-konto. Samma mappningsregel gäller i alla importvägar (SIE-fil, flytt från tidigare system, API och MCP) och går före en mappning till klass 9 som en tidigare import sparat; importvägar utan mappningssteg tillämpar förslaget direkt (ärende #3312). Källfil och kontomappningar bevaras i importarkivet."

# Öresavrundning on supplier invoices, both bokföringsmetoder.
SUPPLIER_INVOICE_ROUNDING_RULES = {
  "val": "Avstängd som standard för nya leverantörsfakturor oavsett företagsinställning. Användaren väljer avrundning när den finns på leverantörens faktura. Redan inlästa avrundningsrader behålls även när valet är avstängt.",
  "registrering": "När öresavrundning väljs i leverantörsfakturaeditorn sparas skillnaden till hel krona som en separat fakturarad på 3740 utan moms. Raden ingår i fakturabeloppet och bokförs vid registrering enligt faktureringsmetoden eller vid betalning enligt kontantmetoden.",
  "moms": "Avrundningsraden ändrar inte momsbeloppet och ingår inte i beskattningsunderlaget för omvänd skattskyldighet.",
  "omfattning": "Undantaget från beskattningsunderlaget gäller bara fakturor i SEK och rader på 3740 med momssats 0 och absolutbelopp högst 0,50 kronor. Det avgränsar regeln till avrundning som editorn kan skapa, inte en allmän momstolerans. Större belopp, andra valutor och rader med annan momssats behåller tidigare behandling.",
  "historik": "Regeln infördes i PR #2849. Programversion och första observerade driftsättning registreras i app_releases och visas i behandlingshistoriken. Äldre fakturor med enbart visningsavrundning ändras inte av denna regel.",
  "betalning_kontantmetoden": "Enligt kontantmetoden bokförs leverantörsfakturan vid betalningen, och betalkontot krediteras med det belopp som faktiskt lämnade banken. När en banktransaktion i SEK matchas mot fakturan och beloppet avviker mindre än 1 krona från fakturabeloppet bokförs mellanskillnaden på 3740 utan moms och fakturan blir slutbetald. En avvikelse på 1 krona eller mer är en delbetalning och avvisas. När betalningen registreras utan banktransaktion och fakturan har enbart visningsavrundning (äldre fakturor) krediteras betalkontot med det avrundade beloppet att betala och mellanskillnaden bokförs på 3740. Kostnad och ingående moms bokförs alltid med fakturans exakta belopp. Regeln infördes med ärende #2852; programversion och driftsättning framgår av behandlingshistoriken. Redan bokförda verifikationer ändras inte.",
}

# Kontantmetoden: a part payment of a customer invoice that never reached the ledger as a fordran (bookkeeping/invoice_lines.py
# build_invoice_cash_partial_lines).
CASH_PARTIAL_PAYMENT_RULE = "En delbetalning av en kundfaktura som inte bokförts som fordran bokförs vid betalningen med intäkt och utgående moms per momssats i proportion till det inbetalda beloppet. Andelarna räknas på det sammanlagt inbetalda beloppet, så att delbetalningarna tillsammans ger exakt fakturans belopp per konto och varje delbetalnings moms per momssats avviker högst 1 öre från den exakta andelen. Regeln gäller inte fakturor i utländsk valuta, fakturor med ROT/RUT-avdrag eller skattereduktion för grön teknik, betalningar med egna konteringsrader, betalningar som registreras genom bankmatchning eller med API-nyckel, eller fakturor vars tidigare delbetalningar är bokförda på annat sätt. Då avvisas den automatiska bokföringen och betalningen bokförs manuellt. Programversion och driftsättning framgår av behandlingshistoriken."

# Kvittning: a customer and a supplier invoice of the same counterparty settled against each other.
COUNTERPARTY_SETOFF_RULE = "En kundfaktura och en leverantörsfaktura till samma motpart (samma organisationsnummer) kan kvittas mot varandra med ett eget verifikat: debet leverantörsskulder och kredit kundfordringar på de konton fakturornas egna verifikat bokförde, med högst det lägsta av de två återstående beloppen. Momsen påverkas inte, eftersom den bokfördes när fakturorna registrerades. Båda fakturorna får en betalningsrad daterad kvittningsdagen och nettot matchas mot bankraden som en vanlig delbetalning. En kvittningsavräkning arkiveras som underlag på verifikatet. Kvittning görs bara i svenska kronor, för fakturor som bokförts som fordran respektive skuld (inte kontantmetoden), utan ROT/RUT-avdrag, utan pågående inkassoärende och utan pågående betalning av leverantörsfakturan. En felaktig kvittning rättas genom att verifikatet återförs (storno), vilket återställer båda fakturorna; verifikatet ändras aldrig i efterhand."

# How a verifikation lands in a series, in resolution order, and the exceptions.
VOUCHER_SERIES_RULES = {
  "ordning": [
    "Serie vald av användaren i bokföringsdialogen",
    "Bankkontots egen verifikationsserie (data/cash_accounts.json, fältet voucher_series), gäller verifikat som skapas från banktransaktioner",
    "Standardserie per verifikattyp (data/company_settings.json, fältet default_voucher_series_per_source_type)",
    "Serie A",
  ],
  "undantag": [
    "Betalningar av kund- och leverantörsfakturor som matchas mot en banktransaktion använder fakturatypens serie, inte bankkontots",
    "Samlingsverifikat (bokföring av flera banktransaktioner i ett verifikat) använder standardserien för banktransaktioner",
  ],
}

# How a sales invoice gets its löpnummer (ML 17 kap 24 § p. 2): the series, the next number, and when a number is refused.
INVOICE_NUMBER_RULES = {
  "serie": "Kundfakturor och kreditfakturor numreras i företagets egen serie: fakturaprefixet följt av ett löpnummer med minst tre siffror. Proformafakturor har en egen serie (PF-) och tar inga nummer från fakturaserien. Offerter (OF-) och följesedlar (FS-) har egna serier.",
  "nasta_nummer": "Nästa fakturanummer är det första lediga numret från den inställda startpunkten (Inställningar > Fakturor, Nästa fakturanummer). Nummer som redan finns, till exempel importerade från ett tidigare system, hoppas över; ett överhoppat nummer finns redan och är ingen lucka.",
  "unikt": "Ett fakturanummer är ett värde: 1 och 001 är samma löpnummer. Databasen avvisar en faktura vars nummer redan finns skrivet på ett annat sätt, oavsett om fakturan skapas, importeras eller registreras via API.",
  "ordning": "Ett nummer delas aldrig ut under ett högre nummer som redan finns i serien, eftersom det skulle fylla en lucka i serien eller starta om den. Då stoppas utfärdandet utan att något nummer förbrukas, och företaget anger var serien fortsätter: nästa nummer efter det högsta, eller ett nytt prefix för en ny serie. Inställningen avvisar ett nummer som redan finns eller ligger under det högsta. Varje ändring av nästa fakturanummer sparas i ändringsloggen (audit_log, i arkivet revision/behandlingshistorik.json) med tidpunkt och användare. Accounteds egna nummer i det äldre formatet med årtal före löpnumret (till exempel 2026383), utfärdade före den 11 maj 2026, räknas som en avslutad serie.",
  "andring": "Regeln infördes med migration 20261012161600; programversion och första driftsättning framgår av behandlingshistoriken. Redan utfärdade fakturor och deras nummer ändras inte.",
}

# What the supplier payment row means when a bank match settles a debt.
SUPPLIER_PAYMENT_RULES = {
  "bankmatchning": "supplier_invoice_payments.amount anger den reglerade skulden i fakturans valuta, inklusive eventuell öresavrundning på 3740. Beloppet motsvarar ökningen av supplier_invoices.paid_amount. Banktransaktionen och verifikatets betalningskonto visar det faktiskt utbetalda beloppet.",
  "andring": "PR #2850 rättar bankmatchningens betalningsrad. Ändringen gäller nya matchningar från den programversion som innehåller rättningen. Programversionernas första registrerade drifttid finns i app_releases och rapporten Behandlingshistorik; fakturans betalningsdatum anger inte vilken programversion som skapade raden.",
  "historik": "Äldre bankmatchningar med öresavrundning kan ha sparat utbetalt belopp i stället för reglerad skuld. Historiska reskontror och återföringar som använder dessa rader kan därför avvika med den tidigare avrundningen. Rättningen ändrar inte äldre betalningsrader eller redan avvikande fakturasaldon. Vid granskning jämförs raden med det ursprungliga betalningsverifikatet och banktransaktionen. Äldre delbetalningar utan avrundning har samma belopp enligt båda reglerna.",
}

# The kontantmetoden year end: årsomföring per invoice, no vändning.
KONTANTMETOD_CUTOFF_RULES = "Enligt kontantmetoden bokförs kund- och leverantörsfakturor som är obetalda vid räkenskapsårets utgång (BFL 5 kap 2 §) genom årsomföring: en verifikation per faktura, daterad räkenskapsårets sista dag och bokförd som fakturans registrering enligt faktureringsmetoden (intäkt eller kostnad, moms på de ordinarie momskontona, kundfordran på 1510 eller leverantörsskuld på 2440 och för ROT/RUT Skatteverkets del på 1513). Verifikationen kopplas till fakturan, så betalningen nästa år bokförs mot 1510 eller 2440 utan intäkt, kostnad eller moms, och momsen redovisas en gång, i den momsperiod som innehåller räkenskapsårets sista dag. Ingen vändning bokförs. En faktura som betalades efter årsskiftet men innan årsomföringen bokfördes rättas genom storno och rättelse av betalningsverifikationen på dess eget datum. En årsomföring kan bara ångras genom storno daterad samma dag, och bara så länge fakturan saknar betalningar och krediteringar. Äldre bokslutsavgränsningar med vändning ändras inte. Regeln infördes med ärende #3440; programversion och driftsättning framgår av behandlingshistoriken."

# Kontantmetoden and an EU goods acquisition: booked at registration (ML 2023:200 7 kap. 26 and 40 §§).
KONTANTMETOD_EU_GOODS_RULE = "Enligt kontantmetoden bokförs leverantörsfakturor när de betalas. En faktura för varor från ett annat EU-land (unionsinternt förvärv, omvänd skattskyldighet) bokförs ändå när den registreras, daterad som under Varor från annat EU-land, registreringsdatum, och som en registrering enligt faktureringsmetoden (kostnad, beskattningsunderlag på 4515, 4516 eller 4517 mot 4598, beräknad moms på 2614, 2624 eller 2634 och 2645, leverantörsskuld på 2440), eftersom momsen ska redovisas för den period då fakturan utfärdats, senast för perioden med den 15:e i månaden efter leveransen (ML 7 kap. 26 och 40 §§). Betalningen bokförs sedan mot 2440 utan kostnad eller moms. Köp av tjänster från utlandet bokförs som tidigare vid betalning (ML 7 kap. 16 och 34 §§). Regeln infördes med ärende #73; programversion och driftsättning framgår av behandlingshistoriken."

# The registration date of an EU goods acquisition, both methods.
EU_GOODS_REGISTRATION_DATE_RULE = "En leverantörsfaktura för varor från ett annat EU-land (unionsinternt förvärv, omvänd skattskyldighet) registreras daterad fakturadatum, men senast den 15:e i månaden efter den månad då varorna levererades när fakturan har ett leveransdatum, eftersom den beräknade utgående och ingående momsen ska redovisas senast för den period som omfattar den dagen (ML 7 kap. 12, 26 och 40 §§). Utan leveransdatum dateras registreringen fakturadatum. Regeln gäller enligt både faktureringsmetoden och kontantmetoden och infördes med ärende #93; programversion och driftsättning framgår av behandlingshistoriken. Redan bokförda verifikationer ändras inte."

# Semesterlöneskuld (2920/2940), BFN vägledning Bokföring punkt 9.9 c: what one day is worth, how the debt is counted, how each
# booking method (company_settings.salary_vacation_liability_method) moves it, and since when.
_DAY_VALUE = {
  "percent_4_6": "Dagvärdet är vid sammalöneregeln 4,6 procent av månadslönen plus semestertillägget, och vid procentregeln semesterlöneprocenten av årslönen delad med antalet semesterdagar.",
  "daily_divisor": "Dagvärdet är vid sammalöneregeln månadslönen delad med 21 vid femdagarsvecka (dagdivisorn för annat schema) plus semestertillägget, och vid procentregeln semesterlöneprocenten av årslönen delad med antalet semesterdagar.",
}
_LIABILITY = "Skulden beräknas per anställd som obetald semesterlön för intjänade dagar som inte är uttagna: återstående betalda dagar för semesteråret (vid sammanfallande semesterår den del av årets dagar som är intjänad), sparade dagar och, vid semesterår 1 april till 31 mars, dagar som tjänas in under pågående intjänandeår, gånger dagvärdet, plus obetald semesterlön på rörliga lönedelar enligt sammalöneregeln. Sociala avgifter beräknas med varje anställds avgiftssats för året efter värderingsdagen. "
_LIABILITY_SINCE = "Regeln infördes med migration 20261027213121; programversion och driftsättning framgår av behandlingshistoriken, och byte av metod sparas i ändringsloggen. Redan bokförda verifikationer ändras inte."
_LIABILITY_BOOKING = {
  "remeasure": (
    "Vid varje bokförd lönekörning bokförs semesterlöneskulden till sitt beräknade värde: verifikatet för semesterlöneskuld är skillnaden mellan den beräknade skulden per lönekörningens utbetalningsdag, med lönekörningen inräknad, och det som är bokfört på 2920 och 2940. ",
    " Kostnadssidan bokförs per anställd på 7090 (kollektivanställda) eller 7290 (övriga) mot 2920 och på 7519 mot 2940, debet när skulden ökar och kredit när den minskar. Belopp inom 1 krona bokförs inte. Samma beräkning kan bokföras per ett passerat datum utan lönekörning (Stäm av i rapporten Semesterskuld), och vid byte till metoden bokförs en första justering per bytesdagen. Varje beräkning sparas som underlag för sitt verifikat. Vid semesterårsavslutet bokförs bara en kvarvarande skillnad. ",
  ),
  "accrual": (
    "Vid varje bokförd lönekörning bokförs en semesteravsättning: debet 7090 (kollektivanställda) eller 7290 (övriga) mot kredit 2920, och debet 7519 mot kredit 2940 med den anställdes avgiftssats. Enligt procentregeln är avsättningen semesterlöneprocenten av den semesterlönegrundande lönen, enligt sammalöneregeln semestertillägget för årets dagar och semesterlön på rörliga lönedelar. Uttagen semester bokförs som lönekostnad och minskar inte 2920 löpande. Vid semesterårsavslutet bokförs skillnaden mot den beräknade skulden som ett justeringsverifikat daterat semesterårets sista dag, och beräkningen sparas som underlag. ",
    " Rapporten Semesterskuld visar den beräknade skulden och det bokförda beloppet per datum, och skillnaden kan bokföras per ett passerat datum (Stäm av). ",
  ),
}


def vacation_liability_rule_text(method: Literal["accrual", "remeasure"], day_value: Literal["daily_divisor", "percent_4_6"]) -> str:
  how, effect = _LIABILITY_BOOKING[method]
  return f"{how}{_LIABILITY}{_DAY_VALUE[day_value]}{effect}{_LIABILITY_SINCE}"


# Retention and integrity of the stored räkenskapsinformation.
ARCHIVE_RULES = {
  "lagringsregel": "Till och med utgången av det sjunde kalenderåret efter det kalenderår då räkenskapsåret avslutades",
  "gallring_tidigare_an": "1 januari det åttonde efterföljande kalenderåret",
  "format": "WORM (Write Once, Read Many)",
  "integritetskontroll": "SHA-256 hashning vid uppladdning, regelbunden verifiering",
  "lagringsplats": "Objektlagring (S3-kompatibel)",
}

# How a locked årsredovisning version is bound to its evidence.
ANNUAL_REPORT_RULES = {
  "versionering": "Låsta versioner är oföränderliga och SHA-256-hashade",
  "kontrollunderlag": "Regelverksprofil, upplysningsbekräftelser och valideringsresultat sparas med versionen",
  "underskrifter": "Undertecknarlista, metod, datum och bevisreferens binds till exakt version",
  "inlamning": "Exakt skickad iXBRL-fil och Bolagsverkets kvittens arkiveras före och efter överföring",
}

# BFNAR 2013:2 p. 9.15: where and how the behandlingshistorik is produced.
BEHANDLINGSHISTORIK_RULES = {
  "beskrivning": "Skapas automatiskt (BFL 5 kap. 11 §, BFNAR 2013:2 punkt 9.16): registreringstidpunkt och utförare för varje bokföringspost (journal_entries), förändringar via databasens oföränderliga ändringslogg audit_log (kontoplan, inställningar som styr bokföringen, räkenskapsår, API-nycklar, anställdas lönegrunder, kopplingar och ignoreringar av skattekontohändelser, makuleringar, raderingar), rättelser i samma verifikat (journal_entry_rattelse_log) samt SIE-, bankfils- och migreringsloggar.",
  "rapport": "Rapporter > Export & arkiv > Behandlingshistorik: per räkenskapsår eller datumintervall, som PDF, CSV eller Excel",
  "arkivfil": "revision/behandlingshistorik.json i detta arkiv (råa loggrader)",
  "tidszon": "Europe/Stockholm i rapporten, UTC i JSON-filen",
}

# Rättelse (BFL 5 kap. 5 §) and period locks as the database enforces them: what is not checked is said.
CORRECTION_AND_LOCK_RULES = (
  "Bokförda verifikationer kan inte ändras eller raderas utanför de två loggade rättelsevägarna nedan; databastriggrar avvisar varje annan skrivning (varaktighet, BFNAR 2013:2 punkt 2.1).",
  "Stornobokning: en ny verifikation omför den felaktiga posten och länkas till originalet, som i sin tur visar rättelseposten. Alltid tillåten.",
  "Rättelse i samma verifikat: uppgifter eller rader stryks och ersätts inom verifikatet; ursprungsvärdet förblir läsbart och vem som rättade och när loggas oföränderligt i rättelseloggen. Tillåten bara i ett öppet, olåst räkenskapsår och för datum efter företagets låsdatum.",
  "Rättelse i samma verifikat spärras dessutom för stornoposter, rader i utländsk valuta, rader med kopplat underlag och rader som hör till en banktransaktion eller betalning; där återstår stornobokning.",
  "Systemet kontrollerar inte om en deklaration har lämnats för perioden. Låsdatumet sätts av företaget efter deklaration, så att bara stornobokning återstår.",
  "Ett stängt eller låst räkenskapsår och datum till och med låsdatumet tar inte emot nya bokföringsposter; spärren ligger i databasen, inte bara i gränssnittet.",
  "Ett utkast som inte bokförs makuleras; det raderas aldrig.",
)

# The journal source types, in no order of their own (the document follows STANDARD_VOUCHER_SERIES_MAP).
SOURCE_TYPE_LABELS_SV = {
  "manual": "Manuell verifikation",
  "bank_transaction": "Banktransaktion",
  "inbox_item": "Underlag från inkorgen",
  "invoice_created": "Kundfaktura",
  "credit_note": "Kreditfaktura till kund",
  "reminder_fee": "Påminnelseavgift",
  "invoice_paid": "Kundbetalning",
  "invoice_cash_payment": "Kundbetalning (kontantmetoden)",
  "rot_rut_payout": "ROT/RUT-utbetalning från Skatteverket",
  "rot_rut_reclaim": "ROT/RUT-återkrav",
  "customer_loss": "Kundförlust (befarad, konstaterad, återvunnen)",
  "counterparty_setoff": "Kvittning kund-/leverantörsfaktura",
  "rot_rut_reclassification": "Omföring av ROT/RUT-avdrag på migrerad faktura",
  "supplier_invoice_registered": "Leverantörsfaktura",
  "supplier_credit_note": "Kreditfaktura från leverantör",
  "supplier_invoice_paid": "Leverantörsbetalning",
  "supplier_invoice_cash_payment": "Leverantörsbetalning (kontantmetoden)",
  "supplier_invoice_privately_paid": "Leverantörsfaktura betald privat",
  "salary_payment": "Lön",
  "accrual": "Periodisering",
  "webshop_order": "Webbutiksorder",
  "pos_daily_sales": "Dagskassa från kassasystem",
  "stripe_payout": "Stripe-utbetalning",
  "collection_settlement": "Utbetalning från inkassobolaget",
  "expense_claim": "Utlägg",
  "expense_payout": "Utbetalning av utlägg",
  "vat_settlement": "Momsredovisning",
  "currency_revaluation": "Valutaomvärdering",
  "opening_balance": "Ingående balans",
  "year_end": "Årsbokslut",
  "result_appropriation": "Resultatdisposition",
  "import": "Import",
  "system": "System",
  "tax_account": "Skattekonto",
  "storno": "Storno",
  "correction": "Rättelse",
}

# (key, label, description, kontering)
DELSYSTEM = (
  (
    "kundfakturering",
    "Kundfakturering",
    "Utgående fakturor med momssats per rad, kreditfakturor och påminnelser; e-faktura via Peppol när det är anslutet",
    "Debet 1510, kredit 30xx och 26xx",
  ),
  (
    "kundbetalningar",
    "Kundbetalningar",
    "Inbetalningar mot kundfakturor, från bankfeed eller registrerade manuellt",
    "Debet 1930 (eller annat likvidkonto), kredit 1510",
  ),
  (
    "leverantorsfakturor",
    "Leverantörsfakturor",
    "Inkommande fakturor från dokumentinkorgen, uppladdning eller Peppol; registrering och betalning",
    "Debet kostnadskonto och 2641, kredit 2440",
  ),
  ("leverantorsbetalningar", "Leverantörsbetalningar", "Utbetalningar mot leverantörsfakturor", "Debet 2440, kredit 1930"),
  (
    "bank",
    "Banktransaktioner",
    "Synkroniserade via PSD2 (Enable Banking) eller importerade bankfiler; konteras via regler och mallar efter granskning",
    "Enligt kategoriseringsregel eller konteringsmall",
  ),
  (
    "underlag",
    "Kvitto- och underlagshantering",
    "Uppladdade, inmejlade eller via WhatsApp inskickade underlag, maskinellt avlästa och kopplade till verifikat",
    "Efter granskning",
  ),
  (
    "loner",
    "Löner",
    "Lönekörningar, lönespecifikationer och arbetsgivardeklaration (AGI)",
    "Debet 7xxx och 7510, kredit 2710, 2731 och 1930; semesterlöneskuld 2920 och 2940",
  ),
  ("anlaggningar", "Anläggningstillgångar", "Anläggningsregister med årliga avskrivningar", "Debet 78xx, kredit ackumulerade avskrivningar (t.ex. 1219, 1229)"),
  ("periodiseringar", "Periodiseringar", "Periodiseringsscheman vars delposter bokförs på förfallodagen", "Debet/kredit 17xx respektive 29xx"),
  (
    "stripe",
    "Kortbetalningar (Stripe)",
    "Stripe-saldot som eget konto: betalningar, återbetalningar, utbetalningar och Stripes avgifter hämtas dagligen till transaktionsinkorgen och bokförs när användaren godkänner dem. Avgiftsraderna bokförs antingen var för sig eller kopplas till en samlad verifikation för Stripes månadsfaktura, aldrig båda; betallänkar på kundfakturor",
    "Betalning: debet 1686, kredit 30xx och 26xx, eller 1510 mot kundfaktura. Avgifter: debet 6570 för kortavgift, övriga Stripe-tjänster med omvänd skattskyldighet (2645/2614), kredit 1686. Utbetalning: debet 1930, kredit 1686",
  ),
  (
    "webbutik",
    "Webbutiker (Shopify, WooCommerce, Zettle)",
    "Order och återbetalningar hämtas som underlag och bokförs när användaren godkänner dem",
    "Vid bokföring av ordern",
  ),
  ("moms", "Momsredovisning", "Momsdeklaration per period från bokförda belopp, redovisning av momsskulden", "Debet 26xx, kredit 2650 (eller omvänt)"),
  ("dimensioner", "Dimensioner", "Kostnadsställen och projekt på konteringsrader; påverkar inte huvudbokföringens saldon", "Ingen egen kontering"),
)

# (key, label, description)
INTEGRATIONER = (
  ("enable_banking", "Enable Banking (PSD2)", "Bankkontosynkronisering: bank till systemet, läsning av transaktioner och saldon"),
  ("skatteverket", "Skatteverket", "Momsdeklaration, arbetsgivardeklaration (AGI) och skattekonto; inlämning signeras med BankID"),
  ("peppol", "Peppol (accesspunkt Qvalia)", "E-fakturor in och ut"),
  ("stripe", "Stripe", "Betallänkar på kundfakturor, betalningar och utbetalningar"),
  ("shopify", "Shopify", "Order och återbetalningar som underlag"),
  ("woocommerce", "WooCommerce", "Order och återbetalningar som underlag"),
  ("zettle", "Zettle", "Order och återbetalningar som underlag"),
  ("whatsapp", "WhatsApp (Meta)", "Kvitton och underlag som skickas via WhatsApp"),
  ("email_inbox", "E-postinkorg", "Underlag hämtade från företagets e-post"),
  ("cloud_backup", "Molnsynkronisering (Google Drive, Dropbox)", "Kopia av Komplett arkiv i företagets egen molnlagring"),
  (
    "ai",
    "Maskinell behandling (Amazon Bedrock, EU)",
    "Kategorisering av transaktioner och avläsning av underlag med Anthropics Claude-modeller inom EU; förslag, aldrig bokföring utan godkännande",
  ),
  ("resend", "Resend", "E-post ut (fakturor, påminnelser) och in (dokumentinkorgens adress)"),
  ("riksbanken", "Riksbanken", "Valutakurser"),
)

# The rules of the collections connection that follow from no setting of it, in document order.
COLLECTIONS_RULES = (
  "Inkassobolaget frågar alltid innan ett inkassokrav skickas och innan ett ärende går till Kronofogden.",
  "Innan en faktura lämnas över, och innan inkassobolaget får gå vidare till nästa steg, kontrolleras att fakturan fortfarande är obetald enligt bokföringen och att banken inte visar en obokförd inbetalning som kan vara den.",
  "Betalningar och kreditfakturor som bokförs på en faktura hos inkassobolaget rapporteras automatiskt till inkassobolaget, och en borttagen betalning återkallas där. Varje ny inbetalning i banken som kan vara betalning av en sådan faktura pausar ärendet hos inkassobolaget tills en användare har tagit ställning, och en gång per dygn jämförs det belopp inkassobolaget kräver med bokföringen.",
  "Bara en person godkänner en överlämning eller nästa steg i Fortknox; en AI-agent eller API-nyckel kan föreslå dem men inte godkänna dem.",
  "Medan kopplingen är aktiv skickar Fortknox inga egna påminnelser och bokför inga egna påminnelseavgifter; inkassobolaget sköter påminnelserna.",
  "Fakturans status och bokföring ändras inte av överlämningen. Ärendets förlopp och varje beslut om det sparas i en logg som inte kan ändras.",
  "Varje inbetalning som inkassobolaget tagit emot får ett betalningsunderlag som Fortknox upprättar ur inkassobolagets uppgifter (faktura, ärende, belopp, betalningsdag, inkassobolagets referens och när och av vem den bokfördes); underlaget arkiveras innan verifikationen bokförs, och avräkningen från inkassobolaget bifogas samma verifikation som kopia när utbetalningen bokförs.",
  "En inbetalning som inkassobolaget tagit emot kan inte makuleras med en vanlig storno, eftersom fakturan då skulle stå som betald mot en öppen fordran. Den rättas genom att bokföras om under Avräkningar: verifikationen stornas, betalningen tas bort från fakturan och bokförs på nytt med ett nytt betalningsunderlag som anger vilken verifikation det ersätter, och den stornerade verifikationen sparas med sitt underlag. Makuleras en utbetalning från inkassobolaget går den tillbaka till en användare för att bokföras på nytt.",
  "Bankraden för en bokförd utbetalning kopplas till utbetalningens verifikation när den hittas (samma belopp, inom tre dagar, på det bankkonto utbetalningen bokförs mot, inkassobolagets referens i texten), och radens förslag om betalning av en öppen faktura tas bort.",
  "En utbetalning som verkar redan bokförd för hand bokförs inte förrän en användare har bekräftat att den inte är en dubblett, eller markerat den som hanterad på annat sätt med en motivering; båda besluten loggas med användaren.",
  "Ändringar av reglerna registreras i behandlingshistoriken.",
)

# The behandlingsregler written in place, by rubrik.
RULES_IN_PLACE = {
  "Verifikationsnummer": "Tilldelas i löpande följd av programmets bokföringsfunktion (commit_entry) vid bokföring, unikt per företag, räkenskapsår och serie, säkert vid samtidiga anrop. Kan inte sättas manuellt. Luckor förklaras i systemets funktion för nummerluckor och förklaringarna bevaras.",
  "Balanskontroll": "Varje verifikation måste balansera (debet lika med kredit, båda större än noll); databasen avvisar allt annat.",
  "Moms": "Momssats väljs per rad och byts inte automatiskt efter datum. Utgående moms bokförs på 2611, 2621 och 2631 efter sats, ingående på 2641. Omvänd skattskyldighet vid inköp bokför beräknad utgående moms på 2614, 2624 eller 2634 och ingående på 2645 (utland) eller 2647 (inrikes). Förvärv av varor från ett annat EU-land bokförs från leverantörsfakturan med omvänd skattskyldighet och beskattningsunderlaget i ruta 20. Importmoms skapas inte automatiskt från leverantörsfakturor utan bokförs manuellt.",
  "Bankavstämning": "Banktransaktioner matchas mot bokförda verifikationer på belopp och datum, referens, datumintervall och sannolikhet. Förslag med mycket hög säkerhet kopplas automatiskt mot redan bokförda verifikationer; inga nya verifikationer skapas då.",
  "Maskinell och automatisk bokföring": "Förslag från maskinella hjälpmedel (kategorisering av banktransaktioner, avläsning av underlag) bokförs först när en användare har godkänt dem. Utan godkännande per verifikation bokför: schemalagda periodiseringsposter, återkommande fakturor med automatiskt utskick och API-nycklar med skrivbehörighet. Varje verifikation registreras i behandlingshistoriken med tidpunkt, sätt och utförare.",
  "Valutor": "Belopp i utländsk valuta räknas om med Riksbankens kurs; valutaomvärdering bokförs som egen verifikation.",
}
