# Kostnadskoll

Vad bolaget betalar varje månad för prenumerationer och återkommande leverantörer, vad som ökat och vad som kanske kan sägas upp.

## Så räknas den
- Period: de senaste sex hela månaderna.
- Återkommande kostnad: samma leverantör med en dragning i minst tre av de sex månaderna. Leverantören är motparten på banktransaktionen (gruppera på dess namn) eller leverantören på fakturan.
- Både bokförda och obokförda banktransaktioner räknas, så att bilden är komplett.
- Löner, skatter, moms och överföringar mellan egna konton räknas inte, och inte heller engångsköp som restaurangbesök.
- För varje återkommande kostnad: snitt per månad, per år (snitt gånger 12), senaste beloppet, och om det ökat mer än 10 procent mot snittet.
- Nya abonnemang: en leverantör som ser ut som en tjänst (inte ett engångsköp) med första dragningen de senaste 60 dagarna.
- Möjliga dubbeldragningar: samma leverantör och samma belopp inom sju dagar.

## Så visas den
- Överst: totalt per månad och per år, och hur många leverantörer det är.
- En lista sorterad på kostnad per år, med leverantör, belopp per månad, trend (upp, ner, oförändrad) och en markering för ökningar, nya abonnemang och möjliga dubbeldragningar.
- En ruta "Värt att se över": upp till fem poster där det kan finnas pengar att spara, med skälet i en rad.

## Så läser du den
- Säg aldrig upp något och ändra ingenting. Föreslå bara vad användaren kan titta på.
- En dubbeldragning kan vara två licenser. Skriv "möjlig", inte "fel".
- Betalas vissa tjänster privat och ersätts som utlägg syns de klumpvis: säg det om månaderna ser ojämna ut.

## Tools
- `gnubok_list_uncategorized_transactions` och `gnubok_query_journal` för bankens dragningar, bokförda och obokförda.
- `gnubok_list_supplier_invoices` för leverantörer som fakturerar.
- `gnubok_list_cash_accounts` (via `gnubok_call_tool`, den finns inte i tools/list) för vilka konton som är bankkonton.

{{dashboard_rules}}
