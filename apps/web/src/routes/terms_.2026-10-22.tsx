import { createFileRoute } from "@tanstack/react-router";
import { Link } from "@/components/auth/HrefLink";
import { LegalSection, LegalShell } from "@/components/legal/LegalShell";
import { LEGAL_DOCUMENTS, LEGAL_PROVIDER } from "@/lib/legal/documents";

/**
 * The terms that applied before terms v2: the wording of 2026-10-22. Terms v2 binds the customers who sign up from its
 * acceptanceVersion (its 13.4); everyone who signed up earlier stays on this text until a notice under 13.1 of theirs
 * moves them.
 *
 * Port of Accounted's src/app/(public)/terms/2026-10-22/page.tsx under Fortknox's name, without its point 6 (prices and
 * payment) and the unpaid fees of its 13.2: Fortknox is free (RULINGS 17). Its points 7 to 15 are therefore 6 to 14
 * here. Accounted's customers agreed to this text, nobody at Fortknox has: whether to publish it at all is settled at
 * switch-on (FOLLOWUPS).
 */
export const Route = createFileRoute("/terms_/2026-10-22")({
  head: () => ({
    meta: [{ title: "Användarvillkor, tidigare version - Fortknox" }],
  }),
  component: PreviousTermsPage,
});

const link = "text-primary underline underline-offset-4";

function PreviousTermsPage() {
  return (
    <LegalShell
      title="Användarvillkor, tidigare version"
      subtitle={`Gäller för kunder som registrerade sig före ${LEGAL_DOCUMENTS.terms.acceptanceVersion}`}
      updatedAt="2026-10-22"
    >
      <LegalSection title="1. Parter och definitioner">
        <p>
          Dessa användarvillkor (&quot;Villkoren&quot;) gäller mellan{" "}
          {LEGAL_PROVIDER.name}, org.nr {LEGAL_PROVIDER.orgNumber},
          (&quot;Leverantören&quot;) och den fysiska eller juridiska person som
          registrerar ett konto i Tjänsten (&quot;Kunden&quot;).
        </p>
        <p>
          &quot;Tjänsten&quot; avser den molnbaserade bokföringstjänsten
          Fortknox, tillgänglig via fortknox.example, inklusive samtliga
          funktioner, API:er, integrationer och tillägg.
        </p>
        <p>
          &quot;Användare&quot; avser varje fysisk person som använder Tjänsten
          under Kundens konto.
        </p>
        <p>
          &quot;Räkenskapsinformation&quot; avser all data som utgör
          räkenskapsinformation enligt 1 kap. 2 § bokföringslagen (1999:1078),
          inklusive verifikationer, grundbokföring, huvudbokföring och
          årsbokslut.
        </p>
      </LegalSection>

      <LegalSection title="2. Tjänstens omfattning">
        <p>
          2.1. Tjänsten tillhandahåller verktyg för löpande bokföring,
          fakturering, leverantörsreskontra, momsdeklaration, bankkoppling och
          rapportgenerering i enlighet med BAS-kontoplanen och svensk
          redovisningspraxis.
        </p>
        <p>2.2. Tjänsten stödjer följande företagsformer:</p>
        <ul>
          <li>Enskild firma (enskild näringsidkare)</li>
          <li>Aktiebolag</li>
        </ul>
        <p>
          2.3. Tjänsten utgör ett tekniskt hjälpmedel. Leverantören
          tillhandahåller inte redovisningstjänster, skatterådgivning eller
          revisionstjänster. Kunden bär det fulla ansvaret för att bokföringen
          är korrekt och uppfyller gällande lagstiftning i enlighet med
          bokföringslagen och Bokföringsnämndens allmänna råd.
        </p>
        <p>
          2.4. Leverantören garanterar inte att Tjänsten uppfyller samtliga krav
          i tillämplig lagstiftning för Kundens specifika verksamhet. Kunden
          ansvarar för att bedöma Tjänstens lämplighet.
        </p>
      </LegalSection>

      <LegalSection title="3. Registrering och konto">
        <p>
          3.1. Kunden ansvarar för att uppgifter som lämnas vid registrering är
          korrekta och aktuella.
        </p>
        <p>
          3.2. Kunden ansvarar för att skydda sina inloggningsuppgifter och för
          all aktivitet som sker under Kundens konto.
        </p>
        <p>
          3.3. Ett konto får inte delas mellan flera juridiska personer. Varje
          bokföringsskyldig enhet ska ha ett separat konto.
        </p>
      </LegalSection>

      <LegalSection title="4. Kundens ansvar">
        <p>4.1. Kunden ansvarar för att:</p>
        <ul>
          <li>
            uppfylla bokföringsskyldigheten enligt bokföringslagen (1999:1078),
          </li>
          <li>
            tillämpa god redovisningssed i enlighet med Bokföringsnämndens
            allmänna råd,
          </li>
          <li>
            bokföra affärshändelser löpande inom de tidsfrister som anges i
            BFNAR 2013:2,
          </li>
          <li>
            upprätta och underhålla systemdokumentation och behandlingshistorik
            enligt 5 kap. 11 § BFL och BFNAR 2013:2 kapitel 9,
          </li>
          <li>upprätta en arkivplan enligt BFNAR 2013:2 punkt 8.3,</li>
          <li>upprätta årsbokslut eller årsredovisning inom lagstadgad tid.</li>
        </ul>
        <p>
          4.2. Kunden ansvarar för att verifiera att automatiskt genererade
          bokföringsposter, konteringsförslag och momsberäkningar är korrekta
          innan de bekräftas.
        </p>
        <p>
          4.3. Kunden ansvarar för att inte lagra personuppgifter i Tjänsten
          utöver vad som krävs för att uppfylla bokföringsskyldigheten eller
          annan rättslig förpliktelse.
        </p>
      </LegalSection>

      <LegalSection title="5. Leverantörens ansvar">
        <p>5.1. Leverantören ska:</p>
        <ul>
          <li>
            tillhandahålla Tjänsten med rimlig tillgänglighet (mål: 99,5 % per
            kalendermånad, exklusive planerat underhåll),
          </li>
          <li>säkerställa att data lagras inom EU/EES,</li>
          <li>
            vidta tekniska och organisatoriska åtgärder för att skydda Kundens
            data i enlighet med GDPR,
          </li>
          <li>
            möjliggöra export av Räkenskapsinformation i maskinläsbart format
            (SIE4) under hela avtalsperioden och under en skälig övergångsperiod
            efter avtalets upphörande.
          </li>
        </ul>
        <p>5.2. Leverantören ansvarar inte för:</p>
        <ul>
          <li>felaktiga bokföringsposter som Kunden har bekräftat,</li>
          <li>
            konsekvenser av att Kunden inte fullgör sin bokföringsskyldighet,
          </li>
          <li>
            driftsavbrott orsakade av tredjepartsleverantörer (Supabase, Vercel,
            bankintegrationer),
          </li>
          <li>förlust av data orsakad av Kundens agerande.</li>
        </ul>
        <p>
          5.3. Leverantörens totala skadeståndsansvar under ett kalenderår är
          begränsat till det belopp Kunden har betalat i avgifter under de
          föregående tolv (12) månaderna. Denna begränsning gäller inte vid
          uppsåt eller grov vårdslöshet.
        </p>
        <p>
          5.4. Leverantören ansvarar aldrig för indirekta skador, utebliven
          vinst, förlust av data utöver vad som anges i avsnitt 7, eller
          följdskador.
        </p>
      </LegalSection>

      <LegalSection title="6. Immateriella rättigheter">
        <p>
          6.1. Leverantören innehar samtliga immateriella rättigheter till
          Tjänsten, inklusive programvara, gränssnitt, dokumentation och
          varumärken.
        </p>
        <p>
          6.2. Kunden behåller äganderätten till all data som Kunden registrerar
          i Tjänsten.
        </p>
        <p>
          6.3. Leverantören erhåller en begränsad licens att behandla Kundens
          data i den utsträckning som krävs för att tillhandahålla Tjänsten.
        </p>
      </LegalSection>

      <LegalSection title="7. Datalagring, arkivering och portabilitet">
        <p>
          7.1. Räkenskapsinformation lagras i minst sju (7) år efter utgången av
          det kalenderår då räkenskapsåret avslutades, i enlighet med 7 kap. 2 §
          BFL.
        </p>
        <p>
          7.2. Kunden kan när som helst exportera sin Räkenskapsinformation i
          SIE4-format samt ladda ner bilagor och verifikationsunderlag.
        </p>
        <p>7.3. Vid uppsägning av avtalet ska Leverantören:</p>
        <ul>
          <li>
            ge Kunden minst nittio (90) dagar att exportera sin data efter
            uppsägningsdagens utgång,
          </li>
          <li>
            behålla Räkenskapsinformation som omfattas av den sjuåriga
            arkiveringsskyldigheten i skrivskyddat läge till dess att
            arkiveringsperioden löper ut, alternativt tillhandahålla en
            fullständig dataexport,
          </li>
          <li>
            radera all Kundens data senast trettio (30) dagar efter att
            arkiveringsperioden löpt ut, om inte Kunden begärt radering vid en
            tidigare tidpunkt och radering inte strider mot lagstadgad
            arkiveringsskyldighet.
          </li>
        </ul>
        <p>
          7.4. Leverantören ska vid Kundens begäran tillhandahålla ett datapaket
          som innehåller:
        </p>
        <ul>
          <li>SIE4-filer för samtliga räkenskapsår,</li>
          <li>verifikationsunderlag (PDF eller originalformat),</li>
          <li>kundregister och leverantörsregister,</li>
          <li>kontoplan och kontoinställningar.</li>
        </ul>
      </LegalSection>

      <LegalSection title="8. Personuppgiftsbehandling">
        <p>
          8.1. Leverantören behandlar personuppgifter å Kundens vägnar i
          egenskap av personuppgiftsbiträde. Villkoren för denna behandling
          regleras i ett separat{" "}
          <Link href="/dpa" className={link}>
            Personuppgiftsbiträdesavtal
          </Link>{" "}
          som utgör bilaga till dessa Villkor.
        </p>
        <p>
          8.2. Kunden är personuppgiftsansvarig för de personuppgifter som
          registreras i Tjänsten och ansvarar för att det finns rättslig grund
          för behandlingen.
        </p>
        <p>
          8.3. Leverantören behandlar även vissa personuppgifter i egenskap av
          personuppgiftsansvarig (kontaktuppgifter för kontoadministration och
          kommunikation). Denna behandling beskrivs i Leverantörens{" "}
          <Link href="/privacy" className={link}>
            integritetspolicy
          </Link>
          .
        </p>
      </LegalSection>

      <LegalSection title="9. Sekretess">
        <p>
          9.1. Parterna förbinder sig att inte röja konfidentiell information
          som mottagits från den andra parten, med undantag för vad som krävs
          enligt lag, myndighetsbeslut eller för att fullgöra åtaganden enligt
          detta avtal.
        </p>
        <p>
          9.2. Sekretessåtagandet gäller under avtalstiden och två (2) år
          därefter.
        </p>
      </LegalSection>

      <LegalSection title="10. Tillgänglighet och support">
        <p>
          10.1. Planerat underhåll aviseras minst tjugofyra (24) timmar i förväg
          via Tjänstens statussida eller e-post.
        </p>
        <p>
          10.2. Support tillhandahålls via de kanaler som anges på Tjänstens
          webbplats under Leverantörens ordinarie öppettider.
        </p>
      </LegalSection>

      <LegalSection title="11. Force majeure">
        <p>
          Leverantören ansvarar inte för bristande uppfyllelse av sina åtaganden
          om detta beror på omständighet utanför Leverantörens kontroll, såsom
          naturkatastrof, krig, myndighetsåtgärd, strömavbrott,
          telekommunikationsfel eller andra liknande omständigheter.
        </p>
      </LegalSection>

      <LegalSection title="12. Avtalstid och uppsägning">
        <p>
          12.1. Avtalet gäller tills vidare med en ömsesidig uppsägningstid om
          trettio (30) dagar.
        </p>
        <p>
          12.2. Leverantören har rätt att säga upp avtalet med omedelbar verkan
          om Kunden:
        </p>
        <ul>
          <li>
            väsentligt bryter mot dessa Villkor och inte vidtar rättelse inom
            fjorton (14) dagar efter skriftlig anmaning,
          </li>
          <li>använder Tjänsten i strid med lag.</li>
        </ul>
        <p>
          12.3. Vid uppsägning gäller bestämmelserna i avsnitt 7 avseende
          datalagring och export.
        </p>
      </LegalSection>

      <LegalSection title="13. Ändringar av villkoren">
        <p>
          13.1. Leverantören har rätt att ändra dessa Villkor. Väsentliga
          ändringar meddelas Kunden minst trettio (30) dagar före ikraftträdande
          via e-post.
        </p>
        <p>
          13.2. Fortsatt användning av Tjänsten efter ändringens ikraftträdande
          utgör godkännande av de nya Villkoren.
        </p>
        <p>
          13.3. Om Kunden inte godkänner ändringen har Kunden rätt att säga upp
          avtalet i enlighet med avsnitt 12 och exportera sin data i enlighet
          med avsnitt 7.
        </p>
      </LegalSection>

      <LegalSection title="14. Tillämplig lag och tvistlösning">
        <p>
          14.1. Dessa Villkor ska tolkas och tillämpas i enlighet med svensk
          lag.
        </p>
        <p>
          14.2. Tvist i anledning av dessa Villkor ska i första hand lösas genom
          förhandling. Om parterna inte når en uppgörelse inom trettio (30)
          dagar ska tvisten avgöras av Stockholms tingsrätt som första instans.
        </p>

        <hr />
      </LegalSection>

      <LegalSection title="Bilagor">
        <ul>
          <li>
            Bilaga 1:{" "}
            <Link href="/dpa" className={link}>
              Personuppgiftsbiträdesavtal
            </Link>
          </li>
          <li>
            Bilaga 2:{" "}
            <Link href="/privacy" className={link}>
              Integritetspolicy
            </Link>
          </li>
          <li>Bilaga 3: Tjänstebeskrivning och SLA (att upprättas)</li>
        </ul>
      </LegalSection>
    </LegalShell>
  );
}
