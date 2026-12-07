"""Generate the structured-error registry and re-record the lib/errors parity fixtures from Accounted (PLAN §6.2).

  docs/port/tools/parity/setup.sh                                   # once: the Accounted copy and its node_modules
  python3 -I docs/port/tools/parity/record_platform_errors.py       # writes error_registry.py and the fixtures
  python3 -I docs/port/tools/parity/record_platform_errors.py --stubs   # only the stub_*.expected.json.gz fixtures

1. services/api/src/api/common/error_registry.py is generated from parity:errors_oracle.ts#registryDump: every code
   of lib/errors/structured-errors.ts in listErrorCodes() order (the order its spreads leave), with its entry. The
   only change is branding: "Accounted" in prose becomes "Fortknox" and "an Accounted" becomes "a Fortknox" (PLAN §1:
   user-visible branding says Fortknox); the `Accounted://...` MCP resource URIs are wire identifiers and stay. The
   file is then run through ruff format.

2. The fixtures under services/api/src/api/tests/parity/platform/:

| Fixture                                  | TS (parity:errors_oracle.ts)                        | Python                                       |
| ---------------------------------------- | --------------------------------------------------- | -------------------------------------------- |
| errors_swedish.expected.json.gz          | swedishChecks (isSwedishUserMessage, looksLike...)  | api.common.error_messages                    |
| errors_message.expected.json.gz          | errorMessage (getErrorMessage)                      | api.common.error_messages.get_error_message  |
| errors_structured.expected.json.gz       | structuredError (getStructuredError)                | api.common.errors.get_structured_error       |
| errors_fk_refusal.expected.json.gz       | fkRefusal (foreignKeyRefusal)                       | api.common.foreign_key_refusal               |
| errors_bank_connection.expected.json.gz  | bankConnection (getBankConnectionErrorMessage, ...) | api.common.error_messages                    |
| errors_proto_*.expected.json.gz          | the *Raw exports: Object.prototype keys through the | api.common.js_error.js_record_get, the       |
|                                          | plain-object lookups (PLAN §1 decision 1), and      | mappers above and api.common.errors          |
|                                          | errorResponseRaw (errorResponse's status and body)  | .error_response                              |
| stub_error_classes.expected.json.gz      | bookkeeping_errors_oracle.ts errorClasses           | the stub classes in api.bookkeeping.service  |
| stub_bookkeeping_database_error_code...  | bookkeeping_errors_oracle.ts bookkeepingDatabase... | and api.dimensions.service (RULINGS ruling 1)|
| stub_deferral_period_past.expected...    | bookkeeping_errors_oracle.ts deferralPeriodPast     | DeferralPeriodPastError, its details stub    |

A thrown Error goes to Node as {"$error": message, ...own props}; errors_oracle.ts revives it with Object.assign.
The recorded strings carry Accounted's branding; the parity test rebrands them the same way as step 1 before it
compares. The inputs are seeded, so a re-record against the same Accounted commit reproduces the files byte for byte.
"""

import gzip
import json
import random
import re
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
RUN = HERE / "run.mjs"
REPO = HERE.parents[3]
API = REPO / "services/api"
REGISTRY_PY = API / "src/api/common/error_registry.py"
PLATFORM = API / "src/api/tests/parity/platform"
SEED = 20261117


def rebrand(text: str) -> str:
  text = re.sub(r"\b([Aa])n Accounted(?!://)", r"\1 Fortknox", text)
  return re.sub(r"Accounted(?!://)", "Fortknox", text)


def node(export: str, cases: list[list[object]], out: Path, tmp: Path, oracle: str = "errors_oracle.ts") -> None:
  inputs = tmp / f"{out.name}.cases.json"
  inputs.write_text(json.dumps({"cases": [{"args": args} for args in cases]}, ensure_ascii=False))
  subprocess.run(["node", str(RUN), f"parity:{oracle}", export, str(inputs), "--out", str(out)], check=True)


def load(path: Path) -> dict:
  raw = path.read_bytes()
  return json.loads(gzip.decompress(raw) if path.suffix == ".gz" else raw)


# ── 1. the registry ────────────────────────────────────────────────────────────────────────────────────────────


def py(value: object) -> str:
  """A Python literal for a JSON value (dict key order kept)."""
  if isinstance(value, dict):
    return "{" + ", ".join(f"{py(k)}: {py(v)}" for k, v in value.items()) + "}"
  if isinstance(value, list):
    return "[" + ", ".join(py(v) for v in value) + "]"
  if isinstance(value, str):
    return json.dumps(rebrand(value), ensure_ascii=False)
  return repr(value)


def generate_registry(tmp: Path) -> list[dict]:
  out = tmp / "registry.json"
  node("registryDump", [[]], out, tmp)
  rows = load(out)["cases"][0]["result"]
  lines = [
    "# ruff: noqa: E501",
    '"""The structured-error registry of lib/errors/structured-errors.ts: every code, in listErrorCodes() order.',
    "",
    "GENERATED by docs/port/tools/parity/record_platform_errors.py from Accounted; do not edit by hand. Adding a code",
    "means adding it in the TS and regenerating (or, once the port has moved on, editing here and the parity test).",
    '"""',
    "",
    "from api.common.error_entry import StructuredErrorEntry as E",
    "",
    "# The names the bank-booking guards raise with SQLSTATE PT409 (DB_CONFLICTS): a registered name becomes the",
    "# response code instead of the catch-all CONFLICT (conflictCode).",
    "DB_CONFLICTS: frozenset[str] = frozenset({" + ", ".join(py(r["code"]) for r in rows if r["conflict"]) + "})",
    "",
    "REGISTRY: dict[str, E] = {",
  ]
  for row in rows:
    entry = json.loads(row["entry"])
    args = [str(entry["httpStatus"]), py(entry["message_sv"]), py(entry["message_en"])]
    if "remediation" in entry:
      args.append(f"remediation={py(entry['remediation'])}")
    if "retryable" in entry:
      args.append(f"retryable={entry['retryable']!r}")
    if entry.get("thrown_message_sv"):
      args.append("thrown_message_sv=True")
    lines.append(f"  {py(row['code'])}: E({', '.join(args)}),")
  lines.append("}")
  REGISTRY_PY.write_text("\n".join(lines) + "\n")
  subprocess.run(["uv", "run", "--quiet", "ruff", "format", str(REGISTRY_PY)], cwd=API, check=True)
  return rows


# ── 2. the fixtures ────────────────────────────────────────────────────────────────────────────────────────────

SWEDISH_SAMPLES = [
  "Inget skattekonto är registrerat hos Skatteverket.",
  "Det finns inget att rätta.",
  "Kopplingen misslyckades.",
  "Ingen fil bifogad.",
  "Kan hittas med den.",
  "Not found",
  "Request failed with status 500",
  "Invalid input: expected string, received undefined",
  "",
  "   ",
  "Redirect till /login",
  "Set the value for det",
  "Failed to fetch customer",
  'TypeError: Cannot read properties of undefined (reading "id")',
  "Kontot är trasigt: TypeError: x is not a function",
  'Det gick inte att läsa relation "public.invoices"',
  "Datumet ligger utanför det valda räkenskapsåret.",
  "Rättelsen motsvarar ingen ekonomisk händelse: det finns inget att rätta.",
  "Funktionen är inte implementerad ännu.",
  "Only byrå team owners and admins can create client companies",
  'invalid input syntax for type integer: "två"',
  "column invoices.session_ref does not exist",
  "Ingående saldon är låsta: den anställda har en bokförd lönekörning.",
  'Endast ägare kan ändra detta för "Företaget AB".',
  "Payment batch is not in an exportable state",
  "connect ECONNREFUSED 127.0.0.1:5432",
  "Skattekonto-transaktionen hittades inte.",
  "Transaktionen är redan bokförd.",
  "Extension context required",
  "SESSION expired",
  "LÅST period",
  "FÖRSÖK IGEN",
  "ÄR det klart",
  "För och emot",
  "med till",
  "Kör den här för mig",
  "på 3 dagar",
  "undefinedär",
  "såundefined",
  "x.ts:12 fel",
  "at fn (file.ts:1:2) och mer",
  'Bara { "x": 1 }',
  "Se https://example.com för mer",
  "ECONNRESET kunde inte",
  "INTE",
  "och_att",
  "att2",
  "2att",
  "kan_det",
  "är",
  "﻿inte",
  "inte﻿",
]

WORDS = [
  "och", "att", "inte", "är", "ska", "finns", "ingen", "inget", "redan", "bara", "hos", "från", "eller", "kunde",
  "får", "saknas", "för", "med", "till", "det", "den", "ett", "av", "på", "som", "har", "kan", "när", "över", "mot",
  "denna", "minst", "högst", "the", "and", "to", "of", "a", "is", "not", "found", "invoice", "fakturan", "konto",
  "Kontot", "OCH", "Att", "ÄR", "Inte", "TILL", "Det", "session", "värde", "fält", "låst", "felaktig", "nummer",
  "undefined", "NaN", "PGRST116", "SQLSTATE", "TypeError", "ECONNREFUSED", "EHOSTUNREACH", "fetch", "failed",
  "relation", "column", "violates", "constraint", "duplicate", "key", "value", "http://x", "https://y.se", "x.ts:1",
  "a.mjs:20", "at", "fn", "(", "{", '"', '{ "', "is not a function", "is not defined", "cannot read property",
  "syntax error at", "unexpected token", "importen", "verifikation", "bankgiro", "för lång", "för många",
  "räkenskapsår", "Företag", "byrå", "två", "ÅÄÖ", "ö", "é", "ß", "İnte", "ﬁnns", "Ｉnte", "_och_", "och1", "1och",
]  # fmt: skip
SEPARATORS = [" ", " ", " ", ", ", ". ", ": ", "-", "_", " ", "\t", "\n", "/", '"', "'", "1", "", " ", "　", "é"]


def random_text(rng: random.Random) -> str:
  parts = [rng.choice(WORDS) for _ in range(rng.randint(1, 6))]
  out = parts[0]
  for part in parts[1:]:
    out += rng.choice(SEPARATORS) + part
  if rng.random() < 0.3:
    out += rng.choice([".", "!", "?", " ", "\n", ""])
  return out


PG_CODES = ["23505", "23503", "23502", "42501", "42P01", "23514", "40001", "PT409", "40P01", "22P02", "22003", "22001", "42703", "PGRST116", "PGRST202", "P0001", "P0002", "57014", "XX000", "BUTIK", "08006"]  # fmt: skip
PG_MESSAGES = [
  'duplicate key value violates unique constraint "bankid_consumed_sessions_pkey"',
  'update or delete on table "customers" violates foreign key constraint "recurring_invoice_schedules_customer_id_fkey" on table "recurring_invoice_schedules"',
  'update or delete on table "journal_entries" violates foreign key constraint "depreciation_schedules_journal_entry_id_fkey" on table "depreciation_schedules"',
  'update or delete on table "journal_entries" violates foreign key constraint "salary_runs_pension_entry_id_fkey" on table "salary_runs"',
  '  update or delete on table "document_attachments" violates foreign key constraint "transactions_document_id_fkey" on table "transactions"  ',
  'insert or update on table "salary_payment_files" violates foreign key constraint "salary_payment_files_salary_run_id_fkey"',
  'new row for relation "transactions" violates check constraint "transactions_is_ignored_no_journal_entry"',
  'null value in column "company_id" of relation "invoices" violates not-null constraint',
  'invalid input syntax for type uuid: "Företag AB"',
  "numeric field overflow",
  "permission denied for table invoices",
  "Only byrå team owners and admins can create client companies",
  "CASH_ACCOUNT_PRIMARY_INELIGIBLE: not_sek",
  "INVOICE_QUOTE_ALREADY_INVOICED",
  "SOME_UNREGISTERED_REFUSAL: detail",
  "BANK_BOOKING_SOURCE_CHANGED",
  "CASH_ACCOUNT_OPERATION_BUSY",
  "Ingående saldon är låsta: den anställda har en bokförd lönekörning.",
  "Only posted or draft entries can be deleted (current status: cancelled)",
  "Cannot delete voucher in a locked fiscal period",
  "Cannot create entry in locked/closed fiscal period",
  "Bokföringen är låst t.o.m. 2024-12-31. Mer text",
  "canceling statement due to statement timeout",
  "Payment batch is not in an exportable state",
  "Cannot coerce the result to a single JSON object",
  "",
  "   ",
]
OPTIONS: list[dict] = [
  {},
  {"locale": "en"},
  {"statusCode": 400},
  {"statusCode": 409, "locale": "en"},
  {"context": "journal_entry", "statusCode": 400},
  {"context": "customer"},
  {"statusCode": 423, "context": "salary"},
  {"statusCode": 413},
]


def error_message_cases(codes: list[str], rng: random.Random) -> list[list[object]]:
  cases: list[list[object]] = []
  for code in codes:
    cases.append([{"error": {"code": code, "message": "..."}}, {}])
    cases.append([{"error": {"code": code, "message": "..."}}, {"locale": "en"}])
    cases.append([{"error": {"code": code, "message": "The engine refused the request"}}, {}])
    cases.append([{"error": {"code": code, "message": "Kunde inte spara: värdet saknas", "message_en": "Could not save"}}, {"locale": "en"}])
    cases.append([{"$error": "The engine refused the request", "code": code}, {}])
    cases.append([{"$error": "The engine refused the request", "code": code}, {"locale": "en"}])
  for code in PG_CODES:
    for message in PG_MESSAGES:
      cases.append([{"code": code, "message": message, "details": None, "hint": None}, rng.choice(OPTIONS)])
      cases.append([{"error": {"code": code, "message": message}}, rng.choice(OPTIONS)])
      cases.append([{"$error": message, "code": code}, rng.choice(OPTIONS)])
  for text in SWEDISH_SAMPLES + PG_MESSAGES + [random_text(rng) for _ in range(400)]:
    options = rng.choice(OPTIONS)
    cases.append([text, options])
    cases.append([{"error": text}, options])
    cases.append([{"message": text}, rng.choice(OPTIONS)])
    cases.append([{"$error": text}, rng.choice(OPTIONS)])
  issue_shapes: list[object] = [
    None,
    [],
    [None, {}, {"message": 42}],
    [{"message": "TypeError at secret.ts:12"}],
    [{"field": "0.targetAccount", "message": "Kontonummer måste vara 4 siffror", "sourceAccount": "193000"}],
    [{"field": "accounts.3.number", "message": "Kontonummer måste vara 4 siffror"}],
    [{"field": "rows.1.account", "message": "Kontonummer måste vara 4 siffror", "sourceAccount": "12a"}],
    [{"message": "Kontonummer måste vara 4 siffror"}],
    [{"field": f"rows.{i}.name", "message": "Namnet saknas."} for i in range(5)],
    [{"field": "x" * 130, "message": "y" * 520}],
    [{"field": 7, "message": "Fel"}],
  ]
  for issues in issue_shapes:
    for options in ({}, {"locale": "en"}):
      cases.append([{"error": {"code": "VALIDATION_ERROR", "message": "Förfrågan innehåller ogiltiga uppgifter.", "details": {"issues": issues}}}, options])
  dynamic: list[dict] = [
    {"code": "ACCOUNTS_NOT_IN_CHART", "message": "...", "account_numbers": ["1930", "2641"]},
    {"code": "SIE_IMPORT_UNSUPPORTED_ACCOUNT_CLASS", "message": "x", "details": {"account_numbers": ["9999"]}},
    {"code": "SIE_IMPORT_UNSUPPORTED_ACCOUNT_CLASS", "message": "x", "details": {"account_numbers": ["9998", "9999"]}},
    {"code": "JOURNAL_ENTRY_NOT_BALANCED", "message": "x", "details": {"totalDebit": 100, "totalCredit": 80.5}},
    {"code": "JOURNAL_ENTRY_NOT_BALANCED", "message": "x", "details": {"totalDebit": 1234567.891, "totalCredit": -0.004}},
    {"code": "FX_CLOSING_RATE_UNAVAILABLE", "message": "x", "details": {"missingRates": [{"currency": "EUR", "date": "2026-12-31"}, {"currency": 5}, None]}},
    {"code": "FX_CLOSING_RATE_UNAVAILABLE", "message": "x"},
    {"code": "TARGET_PERIOD_LOCKED", "message": "x", "details": {"lockDate": "2026-03-31"}},
    {"code": "OB_COMPANY_LOCK_DATE", "message": "x", "details": {"lockDate": "2026-03-31"}},
    {"code": "OB_COMPANY_LOCK_DATE", "message": "x", "details": {}},
    {"code": "MEANINGLESS_CORRECTION", "message": "x", "details": {"reason": "no_date_change"}},
    {"code": "MEANINGLESS_CORRECTION", "message": "x", "details": {"reason": "identical_to_original"}},
    {"code": "CORRECTION_CHAIN_TOO_DEEP", "message": "x", "details": {"depth": 4, "chainRootVoucher": "A-12"}},
    {"code": "CORRECTION_CHAIN_TOO_DEEP", "message": "x", "details": {"depth": "4"}},
    {"code": "DIMENSION_VALIDATION_FAILED", "message": 'Okänt värde "P1" i Projekt.'},
    {"code": "DIMENSION_VALIDATION_FAILED", "message": " "},
    {"code": "BOOKKEEPING_DATABASE_ERROR", "message": "Cannot create entry in locked/closed fiscal period"},
    {"code": "INVOICE_SEND_PAYMENT_ACCOUNT_MISSING", "message": "..."},
    {"code": "RECORD_STILL_REFERENCED", "message": "Posten används.", "message_en": "Still used."},
    {"code": "JOURNAL_ENTRY_DELETE_BLOCKED_BY_REGISTER", "message": " ", "message_en": "Blocked."},
    {"code": "PT409", "message": "BANK_INGEST_ROUTE_UNRESOLVED"},
    {"code": "NOT_REGISTERED_CODE", "message": "Some English", "message_en": "Some English"},
    {"code": "NOT_REGISTERED_CODE", "message": "Kunde inte spara."},
  ]
  for structured in dynamic:
    for options in ({}, {"locale": "en"}):
      cases.append([{"error": structured}, options])
  shapes: list[object] = [
    {"error": "Valideringsfel: korrigera innan godkännande", "details": ["Tomas Tysén: Bankuppgifter saknas"], "warnings": []},
    {"error": "Valideringsfel", "details": [f"Anställd {i + 1}: Bankuppgifter saknas" for i in range(7)]},
    {"error": "oklart fel", "details": [{"x": 1}]},
    {"details": ["  a  ", "b"]},
    {"details": ["a", " "]},
    {"issues": [{"path": ["a", 0, "b"], "message": "too short"}, {"path": [], "message": ""}, {"message": "x"}, {"path": ["d"], "message": "4th"}]},
    {"issues": []},
    {"errors": [{"field": "name", "message": "required"}, {"message": ""}, {"field": "", "message": "plain"}, {"field": "z", "message": "4th"}]},
    {"errors": {"name": ["krävs", "x"], "email": [], "age": "x", "a": ["1"], "b": ["2"], "c": ["3"]}},
    {"errors": {}},
    {"code": "23505"},
    {"code": "PT409"},
    {"code": "SOME_CODE", "message": "Kunde inte hantera fakturan. Försök igen."},
    {"code": "SOME_CODE", "message": "  "},
    {"code": "BUTIK", "message": "Arbetet kan inte väljas här."},
    {"$error": "[object Object]"},
    {"$error": "Signups not allowed for this instance", "code": "signup_disabled", "status": 422},
    {"$error": "Error sending invite email", "code": "unexpected_failure", "status": 500},
    {"$error": "boom", "issues": [{"field": "f0", "message": "Fel 0."}], "code": "VALIDATION_ERROR"},
    {"$error": "x", "code": "ECONNREFUSED"},
    {"$error": "Kunde inte hantera fakturan. Försök igen.", "code": "EXT_CUSTOM_CODE"},
    {"$error": "timed out after 3000ms"},
    {"$error": 'Entry date 2024-06-15 is outside fiscal period "FY 2025"'},
    None,
    42,
    True,
    [],
    ["a"],
  ]
  for shape in shapes:
    for options in OPTIONS[:4]:
      cases.append([shape, options])
  return cases


def structured_cases(error_cases: list[list[object]]) -> list[list[object]]:
  values = [case[0] for case in error_cases]
  picked = values[: len(values) // 2 : 3] + values[len(values) // 2 :]
  extra: list[object] = [
    {"code": "PGRST116", "message": "Cannot coerce the result to a single JSON object", "details": "The result contains 0 rows"},
    {"code": "PGRST116", "message": "Cannot coerce the result to a single JSON object", "details": "The result contains 2 rows"},
    {"code": "PGRST116", "message": "Cannot coerce the result to a single JSON object"},
    {"$error": "slow down", "status": 429},
    {"$error": "bad gateway", "statusCode": 502},
    {"$error": "could not complete", "code": "40001"},
    {"error": {"code": "57014", "message": "x"}},
    {"$error": "over the cap", "code": "RATE_LIMITED"},
    {
      "$error": "Extracted invoice has no usable total",
      "code": "SI_CREATE_INVALID_INPUT",
      "remediation": {"args": {"a": 1}, "resource": "r", "tool": "t", "description": "Fix it."},
    },
    {"$error": "Period must be locked before closing", "remediation": {"tool": "gnubok_lock_period"}},
    {"$error": "Period must be locked before closing", "remediation": {"description": "  "}},
    {"$error": "x", "remediation": {"description": "d", "args": [1]}},
    {"$error": "Year-end closing must be executed first"},
    {"$error": "Kan inte låsa period: 3 affärstransaktion(er) saknar bokföring."},
    {"$error": "Invoice has already been sent"},
    {"$error": "Transaction not found"},
    {"$error": "reason must be 500 characters or fewer"},
    {"$error": "Period is already closed"},
    {"$error": "Bokföringen är låst t.o.m. 2025-01-01."},
    {"$error": "socket hang up"},
    {"$error": "Database error: deadlock detected"},
  ]
  return [[v] for v in picked + extra]


def main() -> None:
  rng = random.Random(SEED)
  PLATFORM.mkdir(exist_ok=True)
  with tempfile.TemporaryDirectory() as tmpdir:
    tmp = Path(tmpdir)
    rows = generate_registry(tmp)
    codes = [r["code"] for r in rows]

    texts = list(SWEDISH_SAMPLES)
    for row in rows:
      entry = json.loads(row["entry"])
      texts += [entry["message_sv"], entry["message_en"]]
    texts += [random_text(rng) for _ in range(3000)]
    node("swedishChecks", [[t] for t in texts], PLATFORM / "errors_swedish.expected.json.gz", tmp)

    error_cases = error_message_cases(codes, rng)
    node("errorMessage", error_cases, PLATFORM / "errors_message.expected.json.gz", tmp)
    node("structuredError", structured_cases(error_cases), PLATFORM / "errors_structured.expected.json.gz", tmp)

    fk: list[list[object]] = []
    constraints = [
      "depreciation_schedules_journal_entry_id_fkey", "assets_disposal_journal_entry_id_fkey",
      "accrual_schedule_installments_journal_entry_id_fkey", "accrual_schedules_origin_journal_entry_id_fkey",
      "salary_runs_salary_entry_id_fkey", "salary_runs_avgifter_entry_id_fkey", "salary_runs_vacation_entry_id_fkey",
      "salary_runs_pension_entry_id_fkey", "salary_payment_files_salary_run_id_fkey", "transactions_document_id_fkey",
      "recurring_invoice_schedules_customer_id_fkey", "x_fkey",
    ]  # fmt: skip
    for constraint in constraints:
      message = f'update or delete on table "parent_t" violates foreign key constraint "{constraint}" on table "child_t"'
      fk += [[{"code": "23503", "message": message}], [{"error": {"code": "23503", "message": message}}], [{"$error": message, "code": "23503"}]]
      fk += [
        [{"code": "23505", "message": message}],
        [{"code": "23503", "message": "\n " + message + " trailing"}],
        [{"code": "23503", "message": "x" + message}],
      ]
    fk += [[None], ["23503"], [{"code": 23503, "message": "m"}], [{"error": None}], [{"$error": "boom"}]]
    node("fkRefusal", fk, PLATFORM / "errors_fk_refusal.expected.json.gz", tmp)

    bank_codes = ["access_denied", "server_error", "temporarily_unavailable", "invalid_request", "invalid_state", "missing_parameters", "invalid_code_format", "aspsp_error", "weird_code", " access_denied "]  # fmt: skip
    descriptions = [
      None, "", "  ", "User cancelled", "Denied data sharing consent", "Invalid credentials", "Login failed",
      "You cannot retrieve account information, please ask PSU to contact bank", "PSU has no mandate",
      "ASPSP internal policy 42", "Session expired at ASPSP", "closed session", "server_error", "Cancelled by user",
      "not authorised", "No access to account", "declined",
    ]  # fmt: skip
    node("bankConnection", [[c, d] for c in bank_codes for d in descriptions], PLATFORM / "errors_bank_connection.expected.json.gz", tmp)

    record_prototype_keys(tmp)
    record_stub_error_classes(tmp)


def record_prototype_keys(tmp: Path) -> None:
  """The mappers' plain-object lookups on Object.prototype keys (PLAN §1 decision 1), each through its public export.
  Results are {type, str} (typeof and String()), so a function or an object the TS returns survives the encoding."""
  out = tmp / "prototype_keys.json"
  node("prototypeKeys", [[]], out, tmp)
  keys: list[str] = load(out)["cases"][0]["result"]
  probe = [*keys, "x", "server_error", "string"]
  node("recordGet", [[k] for k in probe], PLATFORM / "errors_proto_record_get.expected.json.gz", tmp)

  bank = [[c, d] for c in [*keys, f" {keys[0]} ", "weird_code"] for d in [None, "", "  ", "Bank says no", keys[0]]]
  node("bankConnectionRaw", bank, PLATFORM / "errors_proto_bank_connection.expected.json.gz", tmp)

  values: list[object] = []
  for key in keys:
    values += [{"code": key}, {"code": key, "message": " "}, {"$error": "boom", "code": key}, {"error": {"code": key}}]
  values += [
    {"issues": [None]},
    {"issues": [{"path": ["a"], "message": "m"}, None]},
    {"issues": [{"message": "m"}, {"message": "n"}, {"message": "o"}, None]},
    {"issues": [{"path": None, "message": "m"}]},
    {"issues": ["text", 5, True, []]},
    {"issues": [{"path": "ab", "message": "m"}]},
    {"issues": [{"path": 5, "message": "m"}]},
    {"issues": [{"path": {}, "message": "m"}]},
    {"issues": [], "errors": [None]},
    {"errors": [{"field": "f", "message": "m"}, None]},
    {"errors": ["text", 5]},
    {"$error": "boom", "issues": [None]},
  ]
  # A refused delete on a constraint named after a prototype key (MAPPED_REFUSALS[constraint]), downstream of
  # foreignKeyRefusal: getErrorMessage's 23503 floor, getStructuredError's refusal branch and errorResponse.
  refused: list[object] = []
  for key in [*keys, "x_fkey"]:
    message = f'update or delete on table "parent_t" violates foreign key constraint "{key}" on table "child_t"'
    refused += [{"code": "23503", "message": message}, {"error": {"code": "23503", "message": message}}, {"$error": message, "code": "23503"}]
  values += refused
  options: list[dict] = [{}, {"locale": "en"}]
  node("errorMessageRaw", [[v, o] for v in values for o in options], PLATFORM / "errors_proto_message.expected.json.gz", tmp)
  node("structuredErrorRaw", [[v] for v in values], PLATFORM / "errors_proto_structured.expected.json.gz", tmp)

  fk: list[list[object]] = []
  for key in [*keys, "x_fkey"]:
    message = f'update or delete on table "parent_t" violates foreign key constraint "{key}" on table "child_t"'
    fk += [[{"code": "23503", "message": message}]]
  node("fkRefusalRaw", fk, PLATFORM / "errors_proto_fk_refusal.expected.json.gz", tmp)
  node("errorResponseRaw", [[v] for v in refused], PLATFORM / "errors_proto_error_response.expected.json.gz", tmp)

  expected = [*keys, "string", "number", "int", "boolean", "object", "array", "date", "bigint", "nan"]
  node("invalidTypeFieldIssues", [[e] for e in expected], PLATFORM / "errors_proto_refusal.expected.json.gz", tmp)


def record_stub_error_classes(tmp: Path) -> None:
  """RULINGS 2026-11-15 ruling 1's parity pin for the typed bookkeeping/dimension error stub classes."""
  node("errorClasses", [[]], PLATFORM / "stub_error_classes.expected.json.gz", tmp, oracle="bookkeeping_errors_oracle.ts")
  causes: list[list[object]] = [
    [c, p]
    for c in [None, "", "BANK_BOOKING_SOURCE_CHANGED", "CASH_ACCOUNT_OPERATION_BUSY", "NOT_A_REGISTERED_NAME", "BANK_BOOKING_SOURCE_CHANGED: detail"]
    for p in [None, "PT409", "23505", "P0001"]
  ]
  node("bookkeepingDatabaseErrorCode", causes, PLATFORM / "stub_bookkeeping_database_error_code.expected.json.gz", tmp, oracle="bookkeeping_errors_oracle.ts")
  node("deferralPeriodPast", [["expense"], ["revenue"]], PLATFORM / "stub_deferral_period_past.expected.json.gz", tmp, oracle="bookkeeping_errors_oracle.ts")


if __name__ == "__main__":
  if sys.argv[1:] == ["--stubs"]:
    with tempfile.TemporaryDirectory() as stub_tmp:
      record_stub_error_classes(Path(stub_tmp))
  else:
    main()
