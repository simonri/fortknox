# Månadsöversikt

Så har det gått månad för månad: intäkter, kostnader, resultat och några nyckeltal, jämfört med samma period förra året.

## Så räknas den
- Period: de senaste 12 hela månaderna. Jämförelse: samma 12 månader året innan, om bokföringen finns.
- Intäkter = kontoklass 3. Kostnader = kontoklass 4 till 7. Resultat före bokslutsposter = intäkter minus kostnader (klass 8 räknas inte med, men nämn finansiella poster om de är stora).
- Bruttomarginal = (intäkter minus klass 4) delat med intäkter. Visa den bara när det finns både intäkter och klass 4.
- Likvida medel = saldot på 19xx vid varje månads slut.
- Hämta siffrorna ur resultat- och balansräkningen eller huvudboken i Fortknox.

## Så visas den
- Överst fyra nyckeltal för perioden: intäkter, resultat, bruttomarginal och likvida medel idag, var och en med förändringen mot året innan.
- Ett stapeldiagram per månad med intäkter och kostnader, och resultatet som linje.
- En tabell månad för månad.
- De fem kostnadskonton som ökat mest mot året innan, i kronor. Finns inget jämförelseår: visa periodens fem största kostnadskonton och säg det.
- Tre korta insikter i klartext, till exempel en månad som sticker ut.

## Så läser du den
- Obokförda banktransaktioner finns inte med. Säg hur många de är och vad de summerar till, så att läsaren vet hur komplett bilden är.
- Ser en siffra orimlig ut (till exempel en stor omföring eller en import som vänder ett helt år), säg det i stället för att dra slutsatser av den.
- Det är en sammanställning, inte ett bokslut.

## Tools
- `gnubok_get_income_statement` och `gnubok_get_balance_sheet` per månad, eller `gnubok_get_general_ledger` för kontoklasserna.
- `gnubok_get_kpi_report` för nyckeltal när den räcker.
- `gnubok_list_uncategorized_transactions` för hur mycket som är obokfört.

{{dashboard_rules}}
