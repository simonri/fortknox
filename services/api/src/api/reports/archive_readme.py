"""LÄSMIG.txt for the full archive (port of src/lib/reports/archive-readme.ts): a Swedish map of the ZIP. The archive outlives the
subscription, so whoever opens it (the user years later, a revisor, a Skatteverket auditor) must understand it without the
product running."""

from typing import Literal

_APP_NAME = "Fortknox"

_ALL_YEARS_CONTENTS = (
  "sie/                 Bokföringen som SIE4-filer, en per räkenskapsår.",
  "                     Kan importeras i de flesta svenska bokföringsprogram.",
  "sie/original/        Ursprungliga SIE-filer som importerats, bevarade",
  "                     byte för byte. manifest.json beskriver varje fil.",
  "rapporter/<år>/      Rapporter per räkenskapsår: saldobalans, resultat-",
  "                     och balansräkning, huvudbok, grundbok och moms.",
  "                     JSON för maskiner, CSV för Excel (semikolonavgränsad,",
  "                     svensk teckenkodning).",
  "dokument/<år>/       Underlag (kvitton, fakturor) döpta efter verifikat,",
  "                     t.ex. A17_kvitto.pdf. dokument/_okopplade/ innehåller",
  "                     dokument som ännu inte kopplats till något verifikat.",
  "                     dokument/manifest.json listar alla filer med SHA-256.",
  "data/                Register som JSON: kunder, leverantörer, fakturor,",
  "                     anställda, löner, tillgångar, med mera. En fil per",
  "                     tabell, radernas fältnamn följer databasen.",
  "                     Radfiler (t.ex. invoice_items.json) innehåller",
  "                     dessutom moderpostens valuta, t.ex. invoice_currency",
  "                     och invoice_exchange_rate, så att varje belopps",
  "                     enhet framgår direkt i filen.",
  "revision/            behandlingshistorik.json (alla ändringar, BFL 5 kap",
  "                     11 §) och systemdokumentation.json (kontoplan,",
  "                     verifikationsserier, arkiveringsprinciper).",
)
_ONE_YEAR_CONTENTS = (
  "bokforing.se         Räkenskapsårets bokföring som SIE4-fil.",
  "rapporter/           Saldobalans, resultat- och balansräkning, huvudbok,",
  "                     grundbok och momsdeklaration. JSON för maskiner,",
  "                     CSV för Excel (semikolonavgränsad).",
  "dokument/            Underlag (kvitton, fakturor) döpta efter verifikat.",
  "                     dokument/manifest.json listar alla filer med SHA-256.",
  "revision/            behandlingshistorik.json (ändringar under året samt",
  "                     ändringar som rör årets verifikat även när de",
  "                     bokförts efter årets slut) och systemdokumentation.json.",
)


def _company_line(company_name: str, org_number: str | None) -> str:
  return f"Företag: {company_name}{f' ({org_number})' if org_number else ''}"


def build_drive_folder_readme(*, company_name: str, org_number: str | None, generated_at: str, app_name: str | None = None) -> str:
  """buildDriveFolderReadme: the backup folder's layout, one `Arkiv <år>.zip` per räkenskapsår and `Grunddata.zip`. Uploaded both beside
  them and inside Grunddata.zip."""
  app_name = app_name or _APP_NAME
  lines = [
    f"SÄKERHETSKOPIA FRÅN {app_name.upper()}",
    "==============================",
    "",
    _company_line(company_name, org_number),
    f"Senast uppdaterad: {generated_at}",
    "",
    "Den här mappen innehåller företagets löpande säkerhetskopia:",
    "",
    "Arkiv <år>.zip       Ett komplett arkiv per räkenskapsår: bokföringen som",
    "                     SIE4-fil, rapporter (JSON och CSV), underlag döpta",
    "                     efter verifikat samt behandlingshistorik för årets",
    "                     bokföring.",
    "Grunddata.zip        Register (kunder, leverantörer, fakturor, anställda,",
    "                     löner, tillgångar med mera), ursprungliga SIE-filer,",
    "                     dokument som ännu inte kopplats till verifikat samt",
    "                     fullständig behandlingshistorik.",
    "",
    "Filerna uppdateras på plats vid varje säkerhetskopiering: bara år med",
    "ändringar laddas upp på nytt. Google Drive sparar tidigare versioner i",
    "cirka 30 dagar (högerklicka på filen och välj Hantera versioner).",
    "",
    "Den här mappen är en extra säkerhetskopia som du själv råder över.",
    "Filer i Drive kan ändras eller raderas, så mappen utgör inte företagets",
    f"lagliga arkiv enligt bokföringslagen: {app_name} bevarar",
    "räkenskapsinformationen i oföränderligt skick i minst 7 år (BFL 7 kap.).",
    "",
    "Varje zip innehåller en egen LÄSMIG.txt som beskriver innehållet.",
    f"{app_name} är öppen källkod (AGPL): bokföringen förblir läsbar utan tjänsten.",
    "",
  ]
  return "\n".join(lines)


def build_archive_readme(
  *,
  company_name: str,
  org_number: str | None,
  generated_at: str,
  scope: Literal["all", "period"],
  period_label: str | None = None,
  app_name: str | None = None,
) -> str:
  """buildArchiveReadme"""
  app_name = app_name or _APP_NAME
  scope_line = "Hela bokföringen (samtliga räkenskapsår)" if scope == "all" else f"Räkenskapsår {period_label or ''}".strip()
  lines = [
    f"SÄKERHETSKOPIA FRÅN {app_name.upper()}",
    "==============================",
    "",
    _company_line(company_name, org_number),
    f"Skapad: {generated_at}",
    f"Omfattning: {scope_line}",
    "",
    "Det här arkivet innehåller företagets räkenskapsinformation i öppna",
    "format (SIE4, JSON, CSV), läsbart utan särskild programvara.",
    "",
    "Arkivet är en säkerhetskopia. En fil som lagras utanför tjänsten kan",
    "ändras eller raderas och utgör därför inte i sig det lagliga arkivet",
    f"enligt bokföringslagen: {app_name} bevarar räkenskapsinformationen i",
    "oföränderligt skick i minst 7 år (BFL 7 kap.).",
    "",
    "INNEHÅLL",
    "--------",
    *(_ALL_YEARS_CONTENTS if scope == "all" else _ONE_YEAR_CONTENTS),
    "",
    "ÅTERSTÄLLNING",
    "-------------",
    f"SIE-filerna kan importeras i {app_name} eller annat bokföringsprogram.",
    "Dokumentens koppling till verifikat framgår av dokument/manifest.json",
    "(fältet journal_entry_id samt verifikatnumret i filnamnet).",
    "",
    f"{app_name} är öppen källkod (AGPL): programvaran kan även köras självhostad,",
    "så bokföringen förblir åtkomlig oavsett tjänstens framtid.",
    "",
  ]
  return "\n".join(lines)
