# ruff: noqa: E501 (Swedish and English messages are kept on one line, verbatim from the TS)
"""Maps raw errors to user-friendly localized messages (lib/errors/get-error-message.ts).

Priority chain:
1. Zod validation field errors
2. Postgres error code map (a database error envelope never shows the database's own text: see
   _database_error_message)
3. HTTP status code map
4. Context-specific fallback
5. Generic fallback

Callers can pass an explicit `locale` ('sv' | 'en'). Default 'sv' so server-side callers (cron, background jobs,
logs) keep their Swedish output. Specific domain phrases (locked period, unbalanced voucher, etc.) remain Swedish:
those refer to statutory accounting concepts.

`error` is anything a TS caller handed getErrorMessage: a string, a parsed response body or an inner envelope
(a mapping), an exception (a JS Error: `code` and the other own props are its attributes), or None. A driver error
(SQLAlchemy/asyncpg) reads as the `{code, message, details, hint}` object supabase-js returned.
"""

import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Literal

from api.common.database_refusal import DOCUMENT_PERIOD_LOCK_REFUSAL
from api.common.error_entry import StructuredErrorEntry
from api.common.foreign_key_refusal import FOREIGN_KEY_REFUSAL_CODES, foreign_key_refusal
from api.common.format import format_currency
from api.common.invariants.account_number import ACCOUNT_NUMBER_MESSAGE
from api.common.js_error import (
  UNDEFINED,
  Undefined,
  as_js,
  error_message,
  is_array,
  is_error,
  is_number,
  is_object,
  is_object_prototype_key,
  js_join,
  js_record_get,
  js_slice,
  js_str,
  js_trim,
  own_props,
  prop,
  truthy,
)
from api.common.js_regex import js_re
from api.common.match_si_tx_already_booked import bank_row_already_booked_messages
from api.common.structured_errors import conflict_code, get_error_entry, has_error_entry, si_create_invalid_input_messages
from api.transactions.bank_feed_failure_text import bank_refusal_message
from api.transactions.sync_hold_message import sync_hold_message

type ErrorContext = Literal["invoice", "supplier_invoice", "customer", "article", "supplier", "transaction", "journal_entry", "settings", "auth", "salary"]
type ErrorLocale = Literal["sv", "en"]


@dataclass(frozen=True, slots=True)
class _Options:
  context: ErrorContext | None = None
  status_code: int | None = None
  locale: ErrorLocale = "sv"
  # The caller's own sentence for this failure ("Kunde inte nollställa året"), already in the user's language. Used
  # when nothing in the error is readable, in place of the generic fallback.
  fallback: str | None = None


def _pick(b: Mapping[str, str], locale: ErrorLocale) -> str:
  return b.get(locale) or b["sv"]


def _entry_text(entry: StructuredErrorEntry, locale: ErrorLocale) -> str:
  return _pick({"sv": entry.message_sv, "en": entry.message_en}, locale)


# A refused delete names the register that still depends on the row, so the refusal can say what the row is and
# what to do instead. The table of mapped constraints lives in api.common.foreign_key_refusal (one definition for
# this mapper, get_structured_error and error_response). An unmapped refusal still gets the generic 23503 sentence
# below, never the database's own text.
def _match_foreign_key_refusal(code: str, message: str, locale: ErrorLocale) -> str | None:
  refusal = foreign_key_refusal({"code": code, "message": message})
  if refusal is None or refusal.message_sv is None:
    return None
  text = refusal.message_en if locale == "en" else refusal.message_sv
  # UNDEFINED for a constraint named after an Object.prototype key (the TS returns undefined; the caller's truthiness
  # check reads it as no match).
  return text if isinstance(text, str) else None


# Postgres error codes -> localized messages
_POSTGRES_ERROR_MAP: dict[str, dict[str, str]] = {
  "23505": {"sv": "En post med samma uppgifter finns redan.", "en": "A record with the same details already exists."},
  "23503": {"sv": "Posten kan inte ändras eftersom den refereras av annan data.", "en": "This record cannot be changed because other data refers to it."},
  "23502": {"sv": "Ett obligatoriskt fält saknas.", "en": "A required field is missing."},
  "42501": {
    "sv": "Du har inte behörighet att göra det här i företaget. Be en ägare eller administratör om behörighet.",
    "en": "You do not have permission to do this in the company. Ask an owner or administrator for access.",
  },
  "42P01": {"sv": "Resursen kunde inte hittas.", "en": "The resource could not be found."},
  "23514": {"sv": "Värdet uppfyller inte de tillåtna kraven.", "en": "The value does not meet the allowed constraints."},
  "40001": {"sv": "En annan ändring pågick samtidigt. Försök igen.", "en": "A concurrent change was in progress. Please try again."},
  "PT409": {"sv": "En konflikt uppstod. Ladda om sidan och försök igen.", "en": "A conflict occurred. Reload the page and try again."},
  "40P01": {"sv": "En konflikt uppstod. Försök igen.", "en": "A conflict occurred. Please try again."},
  "22P02": {"sv": "Ogiltigt värde angavs.", "en": "Invalid value supplied."},
  "22003": {"sv": "Värdet är utanför tillåtet intervall.", "en": "Value is out of allowed range."},
}

# Why a month-end cannot take an upplupen kostnad or intäkt (SI_ACCRUED_COST_PERIOD_LOCKED /
# INVOICE_ACCRUED_INCOME_PERIOD_LOCKED details.blocked[].reason, checkPeriodLock's vocabulary).
_ACCRUED_COST_BLOCK_REASON_SV: dict[str, str] = {
  "company_lock_date_covers": "inom företagets låsdatum",
  "period_locked_at_set": "perioden är låst",
  "period_is_closed": "räkenskapsåret är stängt",
  "no_fiscal_period": "inget räkenskapsår",
  "lookup_failed": "kunde inte kontrolleras",
}

# HTTP status codes -> localized messages
_HTTP_STATUS_MAP: dict[int, dict[str, str]] = {
  400: {
    "sv": "Några uppgifter stämmer inte. Kontrollera fälten och försök igen.",
    "en": "Some of the details are not valid. Check the fields and try again.",
  },
  401: {"sv": "Din session har gått ut. Logga in igen.", "en": "Your session has expired. Please sign in again."},
  403: {
    "sv": "Du har inte behörighet att göra det här i företaget. Be en ägare eller administratör om behörighet.",
    "en": "You do not have permission to do this in the company. Ask an owner or administrator for access.",
  },
  404: {"sv": "Det gick inte att hitta. Det kan ha tagits bort: ladda om sidan.", "en": "It could not be found. It may have been removed: reload the page."},
  409: {"sv": "En konflikt uppstod. Ladda om sidan och försök igen.", "en": "A conflict occurred. Reload the page and try again."},
  # 413 is answered by the proxy, before any route runs, with a plain-text body: the status is the only thing a
  # caller has to go on.
  413: {"sv": "Filen är för stor för att skickas. Försök igen med en mindre fil.", "en": "The file is too large to send. Try again with a smaller file."},
  415: {"sv": "Filtypen stöds inte.", "en": "That file type is not supported."},
  422: {
    "sv": "Uppgifterna kunde inte bearbetas. Kontrollera fälten och försök igen.",
    "en": "The data could not be processed. Check the fields and try again.",
  },
  429: {"sv": "För många förfrågningar. Vänta en stund och försök igen.", "en": "Too many requests. Wait a moment and try again."},
  500: {
    "sv": "Ett oväntat fel uppstod. Försök igen om en stund, och kontakta support om det fortsätter.",
    "en": "An unexpected error occurred. Try again in a moment, and contact support if it keeps happening.",
  },
  502: {"sv": "Servern är tillfälligt otillgänglig. Försök igen om en stund.", "en": "The server is temporarily unavailable. Please try again shortly."},
  503: {"sv": "Tjänsten är tillfälligt otillgänglig. Försök igen om en stund.", "en": "The service is temporarily unavailable. Please try again shortly."},
  # 408 and 504 are answered by the browser or the proxy (a request that ran past its time limit), with no body a
  # route wrote: the status is all there is. Without them a timeout read as the generic "Något gick fel", which does
  # not say that waiting and retrying helps.
  408: {
    "sv": "Det tog för lång tid att skicka uppgifterna. Kontrollera anslutningen och försök igen.",
    "en": "Sending took too long. Check your connection and try again.",
  },
  504: {"sv": "Det tog för lång tid att få svar. Försök igen om en stund.", "en": "The answer took too long. Please try again shortly."},
}

# Context-specific fallbacks
_CONTEXT_FALLBACKS: dict[str, dict[str, str]] = {
  "invoice": {"sv": "Kunde inte hantera fakturan. Försök igen.", "en": "Could not process the invoice. Please try again."},
  "supplier_invoice": {"sv": "Kunde inte hantera leverantörsfakturan. Försök igen.", "en": "Could not process the supplier invoice. Please try again."},
  "customer": {"sv": "Kunde inte hantera kunden. Försök igen.", "en": "Could not process the customer. Please try again."},
  "article": {"sv": "Kunde inte hantera artikeln. Försök igen.", "en": "Could not process the article. Please try again."},
  "supplier": {"sv": "Kunde inte hantera leverantören. Försök igen.", "en": "Could not process the supplier. Please try again."},
  "transaction": {"sv": "Kunde inte hantera transaktionen. Försök igen.", "en": "Could not process the transaction. Please try again."},
  "journal_entry": {"sv": "Kunde inte hantera verifikationen. Försök igen.", "en": "Could not process the journal entry. Please try again."},
  "settings": {"sv": "Kunde inte spara inställningarna. Försök igen.", "en": "Could not save settings. Please try again."},
  "auth": {"sv": "Ett fel uppstod vid inloggningen. Försök igen.", "en": "An error occurred while signing in. Please try again."},
  "salary": {"sv": "Kunde inte hantera löneuppgifterna. Försök igen.", "en": "Could not process the payroll data. Please try again."},
}

# Every sentence in the fallback chain names a next step; the last one also names the way out when trying again does
# not help (the dashboard error boundary says the same).
_GENERIC_FALLBACK = {
  "sv": "Något gick fel. Försök igen, och kontakta support om det fortsätter.",
  "en": "Something went wrong. Try again, and contact support if it keeps happening.",
}


def _required_entry(code: str) -> StructuredErrorEntry:
  entry = get_error_entry(code)
  assert entry is not None, code
  return entry


# Known error patterns → user-friendly Swedish messages. None = extract the Swedish message from the raw text.
_ERROR_PATTERN_MAP: list[tuple[re.Pattern[str], str | None]] = [
  # A document on a verifikat in a locked or closed year: the registry's sentence, read before the generic pattern
  # below, which matches this text too and spoke of creating a verifikat.
  (DOCUMENT_PERIOD_LOCK_REFUSAL, _required_entry("DOC_UPLOAD_PERIOD_LOCKED").message_sv),
  (js_re(r"locked\/closed fiscal period", "i"), "Perioden är låst. Verifikationen kan inte skapas i en stängd eller låst period."),
  (js_re(r"Bokföringen är låst t\.o\.m\."), None),
  # block_cancel_invoice_with_open_collection_case (migration 20261012030200): an invoice the collections provider is
  # pursuing is never cancelled under it.
  (js_re(r"COLLECTION_CASE_OPEN"), "Fakturan har ett öppet inkassoärende. Återkalla ärendet på fakturan innan du makulerar den."),
  # block_delete_collected_payment and guard_collected_payment_source (migration 20261012030300): a payment the
  # collections provider collected is part of its payout and is rebooked, never removed.
  (
    js_re(r"COLLECTED_PAYMENT_(DELETE_BLOCKED|SOURCE_LOCKED)"),
    "Betalningen togs emot av inkassobolaget och ingår i dess utbetalning. Den kan inte tas bort här; bokför om den via avräkningen.",
  ),
  # guard_invoice_written_off_status (migration 20261021120700): a claim written off as a konstaterad kundförlust is
  # no longer on 1510.
  (
    js_re(r"INVOICE_WRITTEN_OFF_STATUS_LOCKED"),
    "Fakturan är bokförd som kundförlust. En betalning efter avskrivningen bokförs som återvunnen kundförlust på fakturan.",
  ),
  # guard_customer_loss_voucher_* (migration 20261021120700): the decision row names the voucher's amounts and date.
  (
    js_re(r"CUSTOMER_LOSS_VOUCHER_LOCKED"),
    "En kundförlustverifikation rättas inte. Återför verifikationen (storno) och bokför kundförlusten på nytt.",
  ),
  # guard_counterparty_setoff_voucher_* (migration 20261022130100): the set-off row and both invoices name the
  # voucher's amount and date.
  (js_re(r"SETOFF_VOUCHER_LOCKED"), "En kvittningsverifikation rättas inte. Återför verifikationen (storno) och bokför kvittningen på nytt."),
  # counterparty_setoffs_guard (migration 20261022130100): delete_last_voucher or any delete reaching a set-off row.
  (js_re(r"SETOFF_DELETE_BLOCKED|SETOFF_IMMUTABLE"), "En kvittning tas aldrig bort eller ändras. Återför kvittningsverifikationen (storno) i stället."),
  (js_re(r"Entry date .+ is outside fiscal period", "i"), "Datumet ligger utanför det valda räkenskapsåret."),
  (js_re(r"Only company owners and admins can delete vouchers", "i"), "Endast ägare och administratörer kan radera verifikationer."),
  (js_re(r"Journal entry not found", "i"), "Verifikationen kunde inte hittas."),
  # delete_last_voucher raises "Only posted or draft entries can be deleted (current status: ...)"; the older
  # wording stays matched for any caller still on it.
  (js_re(r"Only posted (or draft )?entries can be deleted", "i"), "Endast bokförda verifikationer och utkast kan raderas."),
  (js_re(r"Cannot delete voucher in a closed fiscal period", "i"), "Verifikationen kan inte raderas: räkenskapsåret är stängt."),
  (js_re(r"Cannot delete voucher in a locked fiscal period", "i"), "Verifikationen kan inte raderas: perioden är låst."),
  (
    js_re(r"Cannot delete: other entries reference this voucher", "i"),
    "Verifikationen kan inte raderas eftersom andra verifikationer (t.ex. storno eller rättelse) refererar till den.",
  ),
  # retain_sie_batch_entry (migration 20260911140532): a verifikation an SIE import posted leaves the ledger only with
  # its whole import, by storno. PH 212: the raw English reached the user, naming no way out.
  (
    js_re(r"SIE batch entries cannot be deleted", "i"),
    "Verifikationen kommer från en SIE-import och kan inte raderas en och en. Ångra hela importen under Bokföring > Importera/Exportera > Importhistorik: alla verifikationer i importen makuleras då med storno, och filen kan importeras igen.",
  ),
  # retain_sie_undo_reversal (migration 20261026003000): deleting a storno of an undone SIE import would make the
  # import's verifikationer active again while the import stays undone.
  (
    js_re(r"undone SIE import cannot be restored", "i"),
    "Verifikationen makulerar en ångrad SIE-import och kan inte raderas: då blir importens verifikationer aktiva igen. Importera filen på nytt under Bokföring > Importera/Exportera, eller börja om med tomma verifikationsserier med Gör om migrering under Inställningar > Företaget > Företagsuppgifter > Riskzon.",
  ),
  (js_re(r"timed out after \d+m?s", "i"), "Anslutningen mot tjänsten tog för lång tid. Försök igen."),
  (js_re(r"already has a journal entry", "i"), "Transaktionen är redan bokförd. Ångra kategoriseringen om du vill ändra den."),
  # The auth service refuses a signup when the installation runs with signups disabled (closed self-hosted
  # instances). The invitee cannot fix it themselves: point them to whoever runs the installation.
  (
    js_re(r"signups? not allowed", "i"),
    "Kontoregistrering är avstängd på den här installationen. Kontakta den som bjöd in dig eller din administratör för att få ett konto.",
  ),
  # The auth service could not send its own mail: almost always missing SMTP configuration on self-hosted.
  (
    js_re(r"error sending (invite|confirmation|recovery|magic link|email change) email", "i"),
    "E-postmeddelandet kunde inte skickas av autentiseringstjänsten. Kontrollera installationens SMTP-inställningar och försök igen.",
  ),
]
_LOCK_DATE_SENTENCE = js_re(r"Bokföringen är låst t\.o\.m\. [^.]+\.")


def _conflict_message(db_message: Any, locale: ErrorLocale) -> str:
  """A PT409 refusal the database raised by a registered name speaks for itself."""
  code = conflict_code(db_message)
  entry = None if code == "CONFLICT" else get_error_entry(code)
  return _entry_text(entry, locale) if entry is not None else _pick(_POSTGRES_ERROR_MAP["PT409"], locale)


def _try_match_known_error(message: str) -> str | None:
  """The Swedish translation of a known error pattern, or None."""
  for pattern, translation in _ERROR_PATTERN_MAP:
    if pattern.search(message):
      if translation is not None:
        return translation
      match = _LOCK_DATE_SENTENCE.search(message)
      return match.group(0) if match else "Bokföringen är låst för denna period."
  return None


_SQLSTATE_RE = js_re(r"^(?=.*\d)[0-9A-Z]{5}$")
_PGRST_RE = js_re(r"^PGRST\d{3}$")


def _is_database_error_code(code: Any) -> bool:
  """A Postgres SQLSTATE or a PostgREST PGRSTnnn code. Every SQLSTATE carries a digit, which keeps an all-letter
  five-character value (a ROT/RUT work code such as 'BUTIK') from being read as one."""
  return isinstance(code, str) and bool(_SQLSTATE_RE.search(code) or _PGRST_RE.search(code))


def _is_database_authored_code(code: str) -> bool:
  """Codes whose message the database writes itself: data exceptions (22), integrity constraint violations (23),
  syntax and access rule violations (42), and PostgREST's PGRST codes. That text is English and names tables,
  columns, constraints and the rejected values, so it never reaches the user. Codes the RPCs (now the Python
  services) speak through by default (P0001 and the rest) are not in this set: their message is ours."""
  return code.startswith("PGRST") or code[:2] in ("22", "23", "42")


_REGISTERED_CODE_PREFIX = js_re(r"^([A-Z][A-Z0-9_]*)(?::|$)")


def _registered_code_message(message: str, locale: ErrorLocale) -> str | None:
  """A message that opens with a registered code ("CODE" or "CODE: detail")."""
  match = _REGISTERED_CODE_PREFIX.search(message)
  entry = get_error_entry(match.group(1)) if match else None
  return _entry_text(entry, locale) if entry is not None else None


def _database_error_message(code: str, message: str, options: _Options) -> str | None:
  """What a database error envelope says to the user (issue #2831).

  The message is heard only when it was written for the reader: a constraint with its own sentence, a registered
  code (raised e.g. as "CASH_ACCOUNT_PRIMARY_INELIGIBLE: disabled" under 23514), a Swedish sentence, or a known
  pattern. For a database-authored code anything else gets the code's generic Swedish sentence, then the status,
  context and generic fallbacks. Beyond these translations, None for the codes the services speak through (P0001
  and the rest): the caller keeps its handling, so their messages pass as before."""
  locale = options.locale
  text = js_trim(message)
  if text:
    refusal = _match_foreign_key_refusal(code, text, locale)
    if refusal:
      return refusal
    registered = _registered_code_message(text, locale)
    if registered:
      return registered
    if _is_swedish_database_message(text):
      return text
    known = _try_match_known_error(text)
    if known:
      return known

  if not _is_database_authored_code(code):
    return None
  mapped = _POSTGRES_ERROR_MAP.get(code)
  return _pick(mapped, locale) if mapped else _fallback_message(options)


def _fallback_message(options: _Options) -> str:
  """Steps 4 to 6 of the priority chain: HTTP status, context, the caller's own sentence, generic."""
  if options.status_code and options.status_code in _HTTP_STATUS_MAP:
    return _pick(_HTTP_STATUS_MAP[options.status_code], options.locale)
  if options.context and options.context in _CONTEXT_FALLBACKS:
    return _pick(_CONTEXT_FALLBACKS[options.context], options.locale)
  if options.fallback is not None and js_trim(options.fallback):
    return options.fallback
  return _pick(_GENERIC_FALLBACK, options.locale)


# Swedish tokens that mark a sentence as Swedish. STRONG ones are unambiguous (never English, rare in technical
# output) and count 2 on their own; WEAK ones are common function words that also exist in English or are too short
# to be decisive ("till", "den", "det") and count 1 each. Words that are plainly English as well ("under", "men",
# "om", "en", "vi") are left out on purpose, so an English framework message cannot score on them.
_SWEDISH_STRONG_WORDS = frozenset(
  [
    "och", "att", "inte", "är", "ska", "finns", "ingen", "inget", "inga", "redan",
    "bara", "hos", "från", "eller", "utan", "också", "endast", "ännu", "igen",
    "kunde", "gick", "går", "måste", "får", "saknas", "lyckades", "misslyckades",
    "bifogad", "svarade", "ange", "anges",
  ]
)  # fmt: skip
_SWEDISH_WEAK_WORDS = frozenset(
  [
    "för", "med", "till", "det", "den", "ett", "av", "på", "som", "har", "kan",
    "när", "över", "mot", "vid", "efter", "innan", "alla", "sedan", "här", "där",
    "din", "ditt", "dina", "denna", "detta", "dessa", "minst", "högst",
  ]
)  # fmt: skip


def _letter_runs(text: str) -> list[str]:
  """The lowercased maximal runs of letters (Unicode category L, as JS \\p{L}) in `text`. A word of the lists
  matches the TS regexes `(^|[^\\p{L}])(word|...)(?=$|[^\\p{L}])` exactly when it is one whole run."""
  runs: list[str] = []
  start = None
  for i, ch in enumerate(text):
    if ch.isalpha():
      if start is None:
        start = i
    elif start is not None:
      runs.append(text[start:i].lower())
      start = None
  if start is not None:
    runs.append(text[start:].lower())
  return runs


# Signs that a string is a technical leak rather than a sentence written for the user: stack frames, file:line
# references, JS/Node error vocabulary, Postgres/PostgREST/SQL fragments, JSON, URLs. A message carrying any of these
# is never shown raw, whatever language it is in.
_TECHNICAL_LEAK_PATTERNS: list[re.Pattern[str]] = [
  js_re(r"\bat \S+ \("),  # stack frame: "at fn (file:1:2)"
  js_re(r"\.(?:ts|tsx|js|mjs|cjs):\d+"),  # file:line
  js_re(r"\b(?:TypeError|ReferenceError|SyntaxError|RangeError|EvalError)\b"),
  js_re(r"cannot read propert", "i"),
  js_re(r"is not a function\b", "i"),
  js_re(r"is not defined\b", "i"),
  js_re(r"\bundefined\b"),
  js_re(r"\bNaN\b"),
  js_re(r"\bPGRST\d+"),
  js_re(r"\bSQLSTATE\b"),
  js_re(r"violates .*constraint", "i"),
  js_re(r"duplicate key value", "i"),
  js_re(r'relation "', "i"),
  js_re(r'column "', "i"),
  js_re(r"syntax error at", "i"),
  js_re(r"\bE(?:CONN\w+|TIMEDOUT|NOTFOUND|PIPE|HOSTUNREACH)\b"),
  js_re(r"fetch failed", "i"),
  js_re(r"unexpected token", "i"),
  js_re(r'\{\s*"'),  # JSON object start
  js_re(r"https?:\/\/"),
]
_SWEDISH_LETTER = js_re(r"[åäöÅÄÖ]")


def looks_like_technical_leak(message: str) -> bool:
  """Whether a string carries a technical leak (_TECHNICAL_LEAK_PATTERNS): never show it raw."""
  return any(p.search(message) for p in _TECHNICAL_LEAK_PATTERNS)


def looks_like_user_facing_swedish(message: str) -> bool:
  """Whether a free-text string reads as a Swedish sentence written for the user (issue #2086): it carries å/ä/ö or
  Swedish words, and shows no sign of being a technical leak. Scoring: å/ä/ö or any STRONG word counts 2, each
  distinct WEAK word 1, pass at 2. So "Inget skattekonto är registrerat hos Skatteverket." and "Kopplingen
  misslyckades." pass; "Failed to fetch customer", "Redirect till /login" and "TypeError: x is not a function" do
  not."""
  text = js_trim(message)
  if not text:
    return False
  if looks_like_technical_leak(text):
    return False
  if _SWEDISH_LETTER.search(text):
    return True
  return _has_swedish_words(text)


def user_facing_failure(error: Any, fallback: str) -> str:
  """A failed sync's error as the person may read it: the thrown error through the app's error mapping, kept only
  when that reads as a Swedish sentence written for a user (the mapping passes a few keywords through, "session"
  among them, that an English provider error can carry), else `fallback`. Never the raw exception. The nightly feed
  runners and the manual feed routes answer with it."""
  mapped = get_error_message(error, fallback=fallback)
  return mapped if isinstance(mapped, str) and looks_like_user_facing_swedish(mapped) else fallback


def _has_swedish_words(text: str) -> bool:
  runs = _letter_runs(text)
  if any(run in _SWEDISH_STRONG_WORDS for run in runs):
    return True
  return len({run for run in runs if run in _SWEDISH_WEAK_WORDS}) >= 2


_QUOTED = js_re(r'"[^"]*"')


def _is_swedish_database_message(text: str) -> bool:
  """looks_like_user_facing_swedish for a message the database raised, judged on its own words only. The å/ä/ö
  shortcut does not apply: SQL functions raise English prose around Swedish names ("Only byrå team owners and
  admins ..."), and Postgres quotes the rejected value verbatim (22P02: invalid input syntax for type uuid:
  "Företag"), so quoted text does not count either."""
  if looks_like_technical_leak(text):
    return False
  return _has_swedish_words(_QUOTED.sub("", text))


_SWEDISH_PATTERNS: list[re.Pattern[str]] = [
  js_re(source, "i")
  for source in (
    r"kunde inte",
    r"kan inte",
    r"hittades",
    r"redan",
    r"låst",
    r"försök igen",
    r"ogiltigt?",
    r"saknas",
    r"saknar",
    r"krävs",
    r"måste",
    r"redan finns",
    r"gick fel",
    r"valideringsfel",
    r"korrigera",
    r"bankuppgifter",
    r"behörighet",
    r"session",
    r"förfrågan",
    r"obligatorisk",
    r"är låst",
    r"fält",
    r"värde",
    r"felaktig",
    r"för (lång|kort|stor|liten|många|få)",
    r"bankgiro",
    r"personnummer",
    r"kontonummer",
    r"clearingnummer",
    r"nummer är",
    r"tillgängligt",
    r"verifikation",
    r"importera|importen",
  )
]


def is_swedish_user_message(message: str) -> bool:
  """Whether a route's free-text `error` / `message` string is a user-facing Swedish message that should be shown
  as-is. Two ways in: the original keyword list (callers rely on the odd tokens it lets through, e.g. "session"),
  and looks_like_user_facing_swedish (issue #2086: 155 of the registry's message_sv strings failed the keyword test
  alone). A registry-wide test pins that every message_sv passes one of the two."""
  return any(p.search(message) for p in _SWEDISH_PATTERNS) or looks_like_user_facing_swedish(message)


def _require_object(value: Any, key: str) -> None:
  """`value.key` without optional chaining: a null or undefined entry throws a TypeError in the TS (a null entry in
  `issues` or `errors`). Kept as the TS has it (PLAN §1 decision 1)."""
  if value is None or value is UNDEFINED:
    raise TypeError(f"Cannot read properties of {'null' if value is None else 'undefined'} (reading '{key}')")


def _join_path(path: Any) -> str:
  """`issue.path?.join('.')`: only a nullish path is skipped; any other non-array has no join and throws."""
  if path is None or path is UNDEFINED:
    return ""
  if not is_array(path):
    raise TypeError("issue.path?.join is not a function")
  return ".".join("" if part is None or part is UNDEFINED else js_str(part) for part in path)


def _try_parse_zod_errors(obj: Any) -> str | None:
  """A user-friendly message from a Zod validation error shape, or None when it is not one."""
  issues = prop(obj, "issues")
  if is_array(issues):
    messages = []
    for issue in list(issues)[:3]:
      _require_object(issue, "path")
      field = _join_path(prop(issue, "path"))
      msg = prop(issue, "message")
      text = js_str(msg) if truthy(msg) else "ogiltigt värde"
      messages.append(f"{field}: {text}" if field else text)
    if messages:
      return ". ".join(messages)

  # { errors: [{ field, message, code }] } shape from validateBody
  errors = prop(obj, "errors")
  if is_array(errors):
    messages = []
    for item in list(errors)[:3]:
      _require_object(item, "field")
      field_value, msg = prop(item, "field"), prop(item, "message")
      field = js_str(field_value) if truthy(field_value) else ""
      text = js_str(msg) if truthy(msg) else "ogiltigt värde"
      out = f"{field}: {text}" if field else text
      if out:
        messages.append(out)
    if messages:
      return ". ".join(messages)

  # { errors: { field: ["msg"] } } shape (legacy)
  if is_object(errors):
    messages = []
    # Object.entries(): an array here is empty (a non-empty one returned above).
    if isinstance(errors, Mapping):
      entries = list(errors.items())
    elif is_error(errors):
      entries = list(own_props(errors).items())
    else:
      entries = list(vars(errors).items()) if hasattr(errors, "__dict__") else []
    for field, msgs in entries:
      if is_array(msgs) and len(msgs) > 0:
        messages.append(f"{field}: {js_str(msgs[0])}")
      if len(messages) >= 3:
        break
    if messages:
      return ". ".join(messages)

  return None


def _structured_message(structured: Any, options: _Options) -> str | None:
  """The `{error: {code, message, message_en?, ...}}` branch of get_error_message; None to fall through."""
  locale = options.locale
  code = prop(structured, "code")
  message = prop(structured, "message")
  if code == "PT409":
    return _conflict_message(message, locale)

  # A bank sync that is held back: the registry sentence points agents at the field the time is in
  # (next_allowed_at); a person reads the time.
  sync_hold = sync_hold_message(code, prop(structured, "details"), locale)
  if sync_hold:
    return sync_hold

  # A bank's refusal the bank feed has a sentence for (another BankID session still open, a missing right, KYC): the
  # route words only the Swedish, and the registry's English for the code is the line for a refusal without one.
  bank_refusal = bank_refusal_message(code, prop(structured, "details"), locale)
  if bank_refusal:
    return bank_refusal

  # A refused delete as error_response sends it: the envelope already carries the register's own sentence in both
  # languages (#2831).
  if isinstance(code, str) and code in FOREIGN_KEY_REFUSAL_CODES:
    own = prop(structured, "message_en") if locale == "en" else message
    if isinstance(own, str) and js_trim(own):
      return own

  # A database error forwarded inside the envelope is judged the same way.
  if _is_database_error_code(code) and isinstance(message, str):
    database_message = _database_error_message(code, message, options)
    if database_message is not None:
      return database_message

  details = prop(structured, "details")

  # The canonical envelope keeps Zod issues under error.details. Read them before the generic VALIDATION_ERROR
  # registry message in either locale.
  if code == "VALIDATION_ERROR":
    issues = prop(details, "issues")
    if is_array(issues):
      messages: list[str] = []
      for issue in issues:
        if not truthy(issue) or not is_object(issue):
          continue
        item_message = prop(issue, "message")
        if not isinstance(item_message, str) or not js_trim(item_message):
          continue
        field_value = prop(issue, "field")
        field = js_slice(field_value, 120) if isinstance(field_value, str) else ""
        source_value = prop(issue, "sourceAccount")
        source = source_value if isinstance(source_value, str) and js_re(r"^\d{1,40}$").search(source_value) else None
        if item_message == ACCOUNT_NUMBER_MESSAGE:
          label = (f"Source account {source}" if locale == "en" else f"Källkonto {source}") if source else field
          if js_re(r"^accounts\.\d+\.number$").search(field):
            text = (
              "The account could not be created. Select a target account with exactly four digits in the account mapping step."
              if locale == "en"
              else "Kontot kunde inte skapas. Välj ett målkonto med exakt fyra siffror i kontomappningen."
            )
          elif field.endswith("targetAccount"):
            text = (
              "The target account must have exactly four digits. Select an account in the account mapping step."
              if locale == "en"
              else "Målkontot måste ha exakt fyra siffror. Välj ett konto i kontomappningen."
            )
          else:
            text = "The account number must contain four digits." if locale == "en" else ACCOUNT_NUMBER_MESSAGE
          messages.append(f"{label}: {text}" if label else text)
          continue
        if looks_like_technical_leak(item_message):
          continue
        text = js_slice(item_message, 500)
        messages.append(f"{field}: {text}" if field else text)
      if messages:
        remaining = len(messages) - 3
        more = f" (+{remaining} {'more' if locale == 'en' else 'till'})" if remaining > 0 else ""
        return " ".join(messages[:3]) + more

  # Say what is missing for THIS invoice's currency: on a SEK invoice the registry's currency-neutral text read as a
  # foreign-currency account when the gap was the company's bankgiro (#2126). Before the English registry shortcut
  # on purpose: both locales get the specific text.
  if code == "INVOICE_SEND_PAYMENT_ACCOUNT_MISSING":
    from api.invoices.service import describe_missing_invoice_payment_account, is_invoice_payment_account_currency

    currency = prop(details, "currency")
    # isInvoicePaymentAccountCurrency is false for anything but a string: asked only for one, so an envelope without
    # a currency never reaches the invoicing stub.
    if isinstance(currency, str) and is_invoice_payment_account_currency(currency):
      return _pick(describe_missing_invoice_payment_account(currency), locale)

  # Say which rule refused the supplier invoice: the registry's one sentence for every reason left a customer unable
  # to tell what to change (crm#1377, #96). Both locales, before the English shortcut.
  if code == "SI_CREATE_INVALID_INPUT":
    reason = si_create_invalid_input_messages(details)
    if reason:
      return reason["message_en"] if locale == "en" else reason["message_sv"]

  # A match on a booked bank row: name the verifikat that books it, in the UI's locale (accounted#58).
  booked = bank_row_already_booked_messages(code, details) if isinstance(code, str) else None
  if booked:
    return booked["message_en"] if locale == "en" else booked["message_sv"]

  # A refused re-date names each blocker (a verifikat, a lock date, a filed declaration) in Swedish domain copy, and
  # the blockers are what the user can act on: an English UI gets the English lead with them, not the lead alone
  # (accounted#18).
  if locale == "en" and code in ("FISCAL_PERIOD_DATES_BLOCKED", "FISCAL_PERIOD_DELETE_BLOCKED"):
    blockers = prop(details, "blockers")
    named: list[str] = []
    if is_array(blockers):
      for blocker in blockers:
        sv = prop(blocker, "message_sv") if truthy(blocker) else UNDEFINED
        if isinstance(sv, str) and js_trim(sv):
          named.append(js_trim(sv))
    lead_entry = get_error_entry(code)
    return js_trim(" ".join([lead_entry.message_en if lead_entry is not None else "", *named]))

  # Vacation days the calculation cannot price (issue #85), and a payment file whose paying account lacks its IBAN or
  # BIC (crm#1483): both sentences are composed where the request is refused and name who or which account and what
  # to do, so an English UI gets the English one, not the registry's generic line. A role refusal is the same: it
  # says why this person may not (readOnlyRefusal), and without its own sentence it carries the registry's. So is a
  # mailbox send refused while sending is off, waits for the provider or was declined.
  if locale == "en" and code in (
    "SALARY_RUN_VACATION_PAY_UNDETERMINED",
    "SALARY_RUN_PAYMENT_FILE_MISSING_BANK_DETAILS",
    "DIGITAL_MAILBOX_SENDING_NOT_ACTIVE",
    "FORBIDDEN",
  ):
    own_en = prop(structured, "message_en")
    if isinstance(own_en, str) and js_trim(own_en):
      return own_en

  # For English UI, the registry's English message for any known code instead of the Swedish branches below. The
  # Swedish path is unchanged; codes absent from the registry still fall through.
  if locale == "en" and isinstance(code, str):
    entry = get_error_entry(code)
    if entry is not None and entry.message_en:
      return entry.message_en

  account_numbers = prop(structured, "account_numbers")
  if code == "ACCOUNTS_NOT_IN_CHART" and is_array(account_numbers):
    return f"Följande konton behöver aktiveras: {js_join(account_numbers, ', ')}"

  # Name the accounts: every import entry routes class 9 amounts to 2999 itself (#3312), so this fires only for a
  # target someone chose in a mapping: point back at that choice, never at a page outside the user's flow.
  if code == "SIE_IMPORT_UNSUPPORTED_ACCOUNT_CLASS":
    accounts = prop(details, "account_numbers")
    if is_array(accounts) and len(accounts) > 0:
      listed = js_join(accounts, ", ")
      subject = f"Målkonto {listed} ligger" if len(accounts) == 1 else f"Målkontona {listed} ligger"
      return f"{subject} utanför 1000-8999 och kan inte ta emot belopp i balans- och resultatrapporterna. Välj ett konto i 1000-8999 i kontomappningen och försök igen (observationskonton i klass 9 hör hemma på 2999 OBS-konto)."

  # Name both numbers, so the reader can tell a wrong file from a company registered under the wrong number.
  if code == "SIE_IMPORT_ORG_NUMBER_MISMATCH":
    file_org, company_org = prop(details, "file_org_number"), prop(details, "company_org_number")
    if isinstance(file_org, str) and isinstance(company_org, str):
      return f"SIE-filen gäller organisationsnummer {file_org}, men företaget har {company_org}. Kontrollera att det är rätt fil och rätt företag, och bekräfta för att importera ändå."

  if code == "JOURNAL_ENTRY_NOT_BALANCED":
    total_debit, total_credit = prop(details, "totalDebit"), prop(details, "totalCredit")
    if truthy(details) and is_number(total_debit) and is_number(total_credit):
      return f"Verifikationen balanserar inte ({format_currency(total_debit)} debet vs {format_currency(total_credit)} kredit)."
    return "Verifikationen balanserar inte. Kontrollera att debet och kredit är lika stora."

  fixed = _FIXED_CODE_MESSAGES.get(code) if isinstance(code, str) else None
  if fixed is not None:
    return fixed

  if code == "FX_CLOSING_RATE_UNAVAILABLE":
    # Name the currency and the date: the user needs to know exactly which rate is missing to judge whether to wait
    # or pick another closing date. Nothing was posted, so this is never a partial-state message.
    missing_rates = prop(details, "missingRates")
    missing = (
      [f"{prop(m, 'currency')} per {prop(m, 'date')}" for m in missing_rates if isinstance(prop(m, "currency"), str) and isinstance(prop(m, "date"), str)]
      if is_array(missing_rates)
      else []
    )
    what = ", ".join(missing) if missing else "balansdagen"
    return f"Ingen valutakurs från Riksbanken finns för {what}. Valutaomvärderingen har inte bokförts: en uppskattad kurs får inte bokföras mot 3960/7960. Försök igen när kursen är publicerad."

  if code == "INVALID_MAPPING_RESULT":
    return "Kontering saknas för transaktionen. Kontrollera bokföringsreglerna."

  if code == "DIMENSION_VALIDATION_FAILED":
    # Prefer reconstructing the per-code Swedish sentences from the machine-readable issue list; fall back to the
    # message, which the engine already emits in Swedish naming the offending codes.
    from api.dimensions.service import format_dimension_validation_issues

    issues = prop(details, "issues")
    # formatDimensionValidationIssues is null for anything but a non-empty array: asked only for one.
    formatted = format_dimension_validation_issues(issues) if is_array(issues) and len(issues) > 0 else None
    if formatted:
      return formatted
    if isinstance(message, str) and js_trim(message):
      return message
    return "Ett angivet dimensionsvärde finns inte i dimensionsregistret eller är arkiverat. Skapa värdet i registret först."

  if code == "NO_OPEN_PERIOD_FOR_DATE":
    return "Det finns ingen räkenskapsperiod som täcker det valda datumet. Skapa eller öppna räkenskapsåret först."

  # TARGET_PERIOD_CLOSED has no branch here: the registry's sentence (both locales) is the one answer. A copy here
  # said the year "kan inte återöppnas", which sent a customer with an unsigned årsredovisning into a dead end
  # (crm#1290).

  if code == "TARGET_PERIOD_LOCKED":
    lock_date = prop(details, "lockDate")
    return (
      f"Räkenskapsperioden för det valda datumet är låst (t.o.m. {js_str(lock_date)}). Lås upp perioden för att flytta verifikationen dit."
      if truthy(lock_date)
      else "Räkenskapsperioden för det valda datumet är låst. Lås upp perioden för att flytta verifikationen dit."
    )

  # Name each month-end an upplupen kostnad or intäkt cannot book on, and why: the user has to unlock exactly those
  # periods (or create the year).
  if code in ("SI_ACCRUED_COST_PERIOD_LOCKED", "INVOICE_ACCRUED_INCOME_PERIOD_LOCKED"):
    income = code == "INVOICE_ACCRUED_INCOME_PERIOD_LOCKED"
    blocked = prop(details, "blocked")
    named_dates: list[str] = []
    if is_array(blocked):
      for item in blocked:
        date, reason = (prop(item, "date"), prop(item, "reason")) if truthy(item) else (UNDEFINED, UNDEFINED)
        if not isinstance(date, str):
          continue
        why = _ACCRUED_COST_BLOCK_REASON_SV.get(reason) if isinstance(reason, str) else None
        named_dates.append(f"{date} ({why})" if why else date)
    if named_dates:
      listed = ", ".join(named_dates)
      return (
        f"En upplupen intäkt bokförs sista dagen i varje månad, men {listed} kan inte ta emot verifikationer. Intäkten flyttas inte till en annan månad, så inget har bokförts. Lås upp perioden eller lägg upp räkenskapsåret, eller bokför raden utan periodisering."
        if income
        else f"En upplupen kostnad bokförs sista dagen i varje månad, men {listed} kan inte ta emot verifikationer. Kostnaden flyttas inte till en annan månad, så inget har bokförts. Lås upp perioden eller lägg upp räkenskapsåret, eller bokför raden utan periodisering."
      )

  if code == "OB_COMPANY_LOCK_DATE":
    lock_date = prop(details, "lockDate")
    return (
      f"Bokföringen är låst t.o.m. {js_str(lock_date)} och ingående balanser kan inte korrigeras. Ta bort eller flytta låsdatumet under Inställningar → Bokföring och försök igen."
      if truthy(lock_date)
      else "Bokföringen är låst av företagets låsdatum och ingående balanser kan inte korrigeras. Ta bort eller flytta låsdatumet under Inställningar → Bokföring och försök igen."
    )

  if code == "MEANINGLESS_CORRECTION":
    reason = prop(details, "reason")
    if reason == "no_date_change":
      return "Det nya datumet är samma som det nuvarande: det finns inget att flytta."
    if reason == "identical_to_original":
      return "Rättelsen är identisk med originalverifikationen: inget har ändrats."
    if reason == "currency_incomplete":
      return "Rättelsen ändrar bara valuta, men en rads valuta är ofullständig. En rad vars original är i utländsk valuta bokförs i kronor om valutan saknas, och en rad i utländsk valuta behöver belopp i valuta och kurs. Ange valuta, belopp i valuta och kurs på raden, eller SEK om den ska bokföras i kronor."
    if reason == "negates_original":
      return "Rättelsen är originalet med debet och kredit omkastade. Stornon nollställer redan originalet, så rättelsen skulle vända beloppen en gång till. Vill du bara ta bort verifikationen: använd Återför (storno). En rättelse innehåller de rader som borde ha bokförts, och omkastade sidor är bara rätt om originalet hade debet och kredit omkastade."
    return "Rättelsen saknar ekonomisk innebörd: varje konto netto till noll. En rättelse måste beskriva en faktisk affärshändelse (BFL 5 kap. 5 §)."

  if code == "CORRECTION_CHAIN_TOO_DEEP":
    depth, root = prop(details, "depth"), prop(details, "chainRootVoucher")
    depth_part = f"Kedjan är redan {js_str(depth)} nivåer djup" if is_number(depth) else "Rättelsekedjan är redan flera nivåer djup"
    root_part = f" (ursprungsverifikat {js_str(root)})" if truthy(root) else ""
    return (
      f"{depth_part}{root_part}. Räkna ut nettoeffekten av hela kedjan och gör EN rättelse istället, eller skicka allow_deep_chain=true för att rätta ändå."
    )

  if code in ("BOOKKEEPING_DATABASE_ERROR", "PERIOD_LOCKED"):
    # A DB-layer error may carry a user-relevant cause (e.g. the period lock trigger), and a lock refusal the engine
    # names PERIOD_LOCKED carries the trigger's own text, the lock date in it. Try the known-pattern map before
    # falling back to the generic "kunde inte sparas" message, or, for a lock, to the registry's sentence below.
    if isinstance(message, str):
      matched = _try_match_known_error(message)
      if matched:
        return matched
    if code == "BOOKKEEPING_DATABASE_ERROR":
      return "Verifikationen kunde inte sparas. Försök igen."

  message_en = prop(structured, "message_en")
  if locale == "en" and isinstance(message_en, str) and js_trim(message_en):
    return message_en
  if isinstance(message, str) and js_trim(message):
    # Known codes without a dynamic branch above (e.g. CANNOT_REVERSE_STORNO) carry raw English engine messages:
    # prefer the registry's Swedish message so no typed code surfaces English in a Swedish UI. A code flagged
    # thrown_message_sv composes its Swedish text at the throw site (a date, an amount): that text wins.
    if locale == "sv" and isinstance(code, str) and not is_swedish_user_message(message):
      entry = get_error_entry(code)
      if entry is not None and entry.message_sv and not entry.thrown_message_sv:
        return entry.message_sv
    return message
  return None


# The codes whose Swedish sentence is fixed (the plain `if (code === X) return '...'` arms, in their order).
_FIXED_CODE_MESSAGES: dict[str, str] = {
  "JOURNAL_LINE_NEGATIVE_AMOUNT": "En verifikationsrad har ett negativt belopp. Boka beloppet på motsatt sida i stället.",
  "JOURNAL_LINE_BOTH_SIDES_NONZERO": "En verifikationsrad kan inte ha både debet och kredit nollskilda.",
  "FISCAL_PERIOD_NOT_FOUND": "Räkenskapsperioden kunde inte hittas.",
  "ENTRY_DATE_OUTSIDE_FISCAL_PERIOD": "Datumet ligger utanför det valda räkenskapsåret.",
  "JOURNAL_ENTRY_NOT_FOUND": "Verifikationen kunde inte hittas.",
  "CANNOT_REVERSE_NON_POSTED": "Endast bokförda verifikationer kan stornas.",
  "CANNOT_CORRECT_NON_POSTED": "Endast bokförda verifikationer kan rättas.",
  "ENTRY_ALREADY_REVERSED": "Verifikationen har redan stornats. Ladda om sidan och försök igen.",
  "CURRENCY_REVALUATION_ALREADY_EXISTS": "En valutaomvärdering finns redan för denna period.",
}


def get_error_message(
  error: Any, *, context: ErrorContext | None = None, status_code: int | None = None, locale: ErrorLocale = "sv", fallback: str | None = None
) -> str | Undefined:
  """A user-friendly (Swedish by default) message for a raw error: an API response body, an exception, a string or
  anything else. UNDEFINED where the TS returned undefined: an object whose `code` is an Object.prototype key
  ('constructor', 'toString', ...) and that no earlier step answers (PLAN §1 decision 1, ported quirk)."""
  return _get_error_message(error, _Options(context, status_code, locale, fallback))


def _get_error_message(error: Any, options: _Options) -> str | Undefined:
  locale = options.locale
  error = as_js(error)

  # 1. A string: already Swedish, or a known pattern
  if isinstance(error, str) and js_trim(error):
    if is_swedish_user_message(error):
      return error
    known_error = _try_match_known_error(error)
    if known_error:
      return known_error

  # 2. An object: the parsing strategies in turn
  if is_object(error):
    obj = error
    code = prop(obj, "code")
    message = prop(obj, "message")

    # Before the bare-envelope branch below: a raw database error has the same {code, message} shape and would be
    # returned verbatim from there. Keyed on `message` being present too, the shape the driver gives: a route body
    # like {error: 'Swedish sentence', code} is not one.
    if code == "PT409":
      return _conflict_message(message, locale)
    if _is_database_error_code(code) and isinstance(message, str):
      database_message = _database_error_message(code, message, options)
      if database_message is not None:
        return database_message

    # Bare envelope inner-error shape: {code, message, message_en?, ...}. Happens when a caller forwards
    # `result.error` (the inner object) instead of the whole body.
    if isinstance(code, str) and isinstance(message, str) and js_trim(message):
      # Typed domain exceptions also match this shape, but their `message` is raw English (often a DB constraint
      # string) and must never reach the user verbatim. A registered code is normalized into the structured
      # envelope so the per-code branches own the translation, its own props ({...err}) as details. An unknown
      # code (a network error like ECONNREFUSED, a SQLSTATE on a wrapped error) falls through to the plain
      # handling below. Plain objects keep the passthrough.
      if is_error(obj):
        if has_error_entry(code):
          return _get_error_message(
            {
              "error": {
                "code": code,
                "message": message,
                "account_numbers": prop(obj, "accountNumbers"),
                "details": own_props(obj),
              }
            },
            options,
          )
      else:
        message_en = prop(obj, "message_en")
        if locale == "en" and isinstance(message_en, str) and js_trim(message_en):
          return message_en
        return message

    # Structured application error: {error: {code, message, message_en?, ...}}
    inner = as_js(prop(obj, "error"))
    if is_object(inner):
      structured = _structured_message(inner, options)
      if structured is not None:
        return structured

    # Accumulated per-item validation list from routes that collect several problems before responding:
    #   {error: 'Valideringsfel …', details: ['Anna Andersson: Bankuppgifter saknas …', …]}
    details = prop(obj, "details")
    if is_array(details) and len(details) > 0 and all(isinstance(d, str) and js_trim(d) != "" for d in details):
      items = [js_trim(d) for d in details]
      shown = " • ".join(items[:5])
      more = f" (+{len(items) - 5} till)" if len(items) > 5 else ""
      lead_value = prop(obj, "error")
      lead = f"{js_trim(lead_value)}: " if isinstance(lead_value, str) and js_trim(lead_value) else ""
      return f"{lead}{shown}{more}"

    # The dashboard's validation summary (lib/api/validate.ts): field labels and Swedish reasons, already the sentence
    # for the person. The errors[] beside it keeps Zod's English for machines, and read first it put
    # "bankgiro: Invalid Bankgiro (...)" in front of a Swedish user.
    summary = prop(obj, "error")
    if locale == "sv" and prop(obj, "type") == "validation_error" and isinstance(summary, str) and summary.startswith("Valideringsfel: "):
      return summary

    # Zod validation errors
    zod_message = _try_parse_zod_errors(obj)
    if zod_message:
      return zod_message

    # Postgres error code. An Object.prototype key ('toString', 'constructor', ...) is truthy here in the TS too, and
    # pick() reads `sv`/`en` off the prototype member: getErrorMessage returns undefined (PLAN §1 decision 1, ported
    # quirk; DECISIONS 2026-11-15, pinned against Node by test_parity_errors_prototype_keys.py).
    if isinstance(code, str) and code in _POSTGRES_ERROR_MAP:
      return _pick(_POSTGRES_ERROR_MAP[code], locale)
    if is_object_prototype_key(code):
      return UNDEFINED

    # Known error patterns (e.g. locked period triggers)
    for field in ("error", "message"):
      value = prop(obj, field)
      if isinstance(value, str) and js_trim(value):
        known_error = _try_match_known_error(value)
        if known_error:
          return known_error

    # error / message when it is already a good Swedish message
    error_text = prop(obj, "error")
    if isinstance(error_text, str) and js_trim(error_text) and is_swedish_user_message(error_text):
      return error_text
    if isinstance(message, str) and js_trim(message) and is_swedish_user_message(message):
      return message

  # 3. An exception
  if is_error(error):
    text = error_message(error)
    if js_trim(text):
      known_error = _try_match_known_error(text)
      if known_error:
        return known_error
      if is_swedish_user_message(text):
        return text

  # 4-6. HTTP status code map, context-specific fallback, generic fallback
  return _fallback_message(options)


# ── PSD2 bank-connection OAuth callback errors ──────────────────────────────────────────────────────────────
#
# The Enable Banking callback redirects the browser back to /settings/banking with a user-facing message. The raw
# provider code/description used to be passed through verbatim ("server_error", "invalid_state"), which left a stuck
# user with nothing to act on (issue #1716: Handelsbanken corporate fullmakt failures). Known codes get a Swedish
# explanation; the raw provider description is appended in parentheses so it still reaches a screenshot to support.
_BANK_CONNECTION_ERROR_MAP: dict[str, str] = {
  "server_error": "Banken kunde inte slutföra godkännandet på grund av ett fel på bankens sida. Försök igen om en stund. Gäller det företagskonton kan banken kräva en fullmakt innan kopplingen godkänns.",
  "temporarily_unavailable": "Bankens anslutningstjänst är tillfälligt otillgänglig. Försök igen om en stund.",
  "invalid_request": "Banken avvisade anslutningsförfrågan som ogiltig. Försök igen, och kontakta supporten om felet kvarstår.",
  # Internal callback tokens (not from the bank) that were previously shown raw.
  "invalid_state": "Anslutningsförsöket kunde inte matchas mot ett pågående försök. Det kan hända om försöket tog för lång tid eller om ett nytt försök startades under tiden. Starta bankkopplingen på nytt.",
  "missing_parameters": "Banken skickade ett ofullständigt svar tillbaka. Starta bankkopplingen på nytt.",
  "invalid_code_format": "Banken skickade ett ogiltigt svar tillbaka. Starta bankkopplingen på nytt.",
}

_BANK_CONNECTION_CANCELLED_MESSAGE = (
  "Anslutningen avbröts hos banken innan den slutfördes. Ingen bankkoppling skapades. Försök igen och slutför alla steg hos banken."
)

# The bank refused the login itself. For a company account this is almost always a missing or unlinked open banking
# permission (fullmakt) for the person logging in (Handelsbanken reports it as access_denied "Invalid credentials").
_BANK_CONNECTION_INVALID_CREDENTIALS_MESSAGE = "Banken godkände inte inloggningen. Gäller det företagskonton behöver personen som loggar in ha bankens fullmakt för öppna API:er (open banking) kopplad till sig innan anslutningen kan godkännas. Kontrollera fullmakten hos banken och försök igen."

# The login worked but the bank has not opened account information to it (SEB: "You cannot retrieve account
# information, please ask PSU to contact bank"). Retrying cannot help; the bank has to enable access.
_BANK_CONNECTION_ACCOUNT_ACCESS_MESSAGE = "Banken har inte gett den här inloggningen tillgång till kontoinformation. Be banken aktivera åtkomst via öppna API:er (open banking) för kontot och försök sedan igen."

_BANK_CONNECTION_SESSION_EXPIRED_MESSAGE = (
  "Bankens inloggningssession hann gå ut innan anslutningen slutfördes. Starta bankkopplingen på nytt och slutför alla steg hos banken direkt."
)

_BANK_CONNECTION_FALLBACK_MESSAGE = "Banken avvisade anslutningen. Försök igen, och kontakta supporten om felet kvarstår."

# Same shape the callback route keys its expired-vs-error decision on.
_BANK_SESSION_EXPIRY_PATTERN = js_re(r"session.?expired|expired.?session|closed.?session|session.?closed|invalid.?session|session.?not.?found", "i")

type BankConnectionDenialReason = Literal["cancelled", "invalid_credentials", "account_access", "other"]

_BANK_DENIAL_CANCEL_PATTERN = js_re(r"cancel|abort|denied|declin", "i")
_BANK_CODE_CANCEL_PATTERN = js_re(r"cancel|abort", "i")
_BANK_DENIAL_CREDENTIALS_PATTERN = js_re(
  r"invalid.?credential|wrong.?credential|bad.?credential|authentication.?failed|login.?failed|incorrect.?(password|pin|credential)", "i"
)
_BANK_DENIAL_ACCOUNT_ACCESS_PATTERN = js_re(
  r"cannot.?retrieve.?account|account.?information|contact.?(the.?)?bank|ask.?psu|psu.?(has|must|should|needs)|not.?(been.?)?(authori[sz]ed|entitled|permitted)|no.?(access|permission).?to.?account",
  "i",
)


def classify_bank_connection_denial(error_code: str, error_description: str | None = None) -> BankConnectionDenialReason | None:
  """What an `access_denied` (or cancel-worded) callback actually meant, read from the provider description; None
  for every other code. Shared by the message mapper, the callback's log level and the settings page hints so the
  three cannot drift apart.

  - cancelled: the person stopped at the bank (cancel/abort/denied consent, or a bare access_denied).
  - invalid_credentials: the bank refused the login; on a company account, the missing or unlinked fullmakt.
  - account_access: login accepted, account information not opened to it.
  - other: access_denied with a description we do not recognise."""
  code = js_trim(error_code)
  description = (js_trim(error_description) if error_description is not None else "") or None

  # A cancel can arrive under any code ("server_error: Cancelled by user"). Matched on the description alone: the
  # code access_denied itself contains "denied" and must not turn every denial into a cancel.
  if description and _BANK_DENIAL_CANCEL_PATTERN.search(description):
    return "cancelled"
  # Some banks name the cancel in the code itself (error=cancelled, no description). Only cancel/abort count there,
  # for the reason above.
  if code != "access_denied":
    return "cancelled" if _BANK_CODE_CANCEL_PATTERN.search(code) else None
  if not description:
    return "cancelled"
  if _BANK_DENIAL_CREDENTIALS_PATTERN.search(description):
    return "invalid_credentials"
  if _BANK_DENIAL_ACCOUNT_ACCESS_PATTERN.search(description):
    return "account_access"
  return "other"


def get_bank_connection_error_message(error_code: str, error_description: str | None = None) -> str:
  """A PSD2 authorization callback outcome (OAuth error code plus optional provider description) as a Swedish user
  message. Always Swedish: the bank redirect carries no locale."""
  code = js_trim(error_code)
  description = (js_trim(error_description) if error_description is not None else "") or None
  combined = f"{code} {description or ''}"

  denial = classify_bank_connection_denial(code, description)
  # User cancelled at the bank: an expected outcome, kept clean without echoing the provider text back.
  if denial == "cancelled":
    return _BANK_CONNECTION_CANCELLED_MESSAGE
  # The two denial shapes a retry cannot fix get their own explanation; the bank's own sentence rides along.
  if denial == "invalid_credentials":
    return f"{_BANK_CONNECTION_INVALID_CREDENTIALS_MESSAGE} ({description})"
  if denial == "account_access":
    return f"{_BANK_CONNECTION_ACCOUNT_ACCESS_MESSAGE} ({description})"

  if _BANK_SESSION_EXPIRY_PATTERN.search(combined):
    base = _BANK_CONNECTION_SESSION_EXPIRED_MESSAGE
  else:
    # `BANK_CONNECTION_ERROR_MAP[code] ?? FALLBACK` on a plain object: an Object.prototype key ('constructor',
    # 'toString', ...) answers the inherited member, which the callback route stringifies into the redirect
    # ("function Object() { [native code] }"). Kept as the TS has it (PLAN §1 decision 1, FOLLOWUPS).
    mapped = js_record_get(_BANK_CONNECTION_ERROR_MAP, code)
    base = mapped if mapped is not None else _BANK_CONNECTION_FALLBACK_MESSAGE

  # Surface the underlying provider error: without it the user (and support, via a screenshot) cannot tell one
  # failure from another.
  return f"{base} ({description})" if description and description != code else base


_PROVIDER_REASON_PREFIX = {"sv": "Leverantörens svar", "en": "Provider response"}


def get_provider_resource_forbidden_message(reason: str | None = None, locale: ErrorLocale = "sv") -> str:
  """The provider refused ONE register while the grant itself keeps working (a Fortnox user without rights to
  leverantörsregistret, a Bokio token with a narrower scope). A reconnect as the same user re-mints the same grant
  and hits the same refusal, so the copy names a different user instead.

  The base copy is the registry's PROVIDER_RESOURCE_FORBIDDEN entry: the same sentence reaches the toast, the API
  envelope and the public error catalogue. `reason` is the provider's own sentence, appended verbatim because it is
  the only part that names the register; omitted when the provider sent an opaque body."""
  entry = get_error_entry("PROVIDER_RESOURCE_FORBIDDEN")
  assert entry is not None
  base = _entry_text(entry, locale)
  detail = js_trim(reason) if reason is not None else ""
  return f'{base} {_pick(_PROVIDER_REASON_PREFIX, locale)}: "{detail}"' if detail else base


async def get_response_error_message(response: Any, context: ErrorContext | None = None, locale: ErrorLocale | None = None) -> str | Undefined:
  """A user-friendly message for an HTTP response (an httpx.Response): its parsed body plus its status."""
  status = getattr(response, "status_code", None)
  # Both the parse and the message lookup sit inside the TS's try: either failing falls back to the status message.
  try:
    return get_error_message(response.json(), context=context, status_code=status, locale=locale or "sv")
  except Exception:
    return get_error_message(None, context=context, status_code=status, locale=locale or "sv")
