"""One audit_log row → zero or one behandlingshistorik event (the normalisers of src/lib/reports/behandlingshistorik.ts)."""

import math
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import NamedTuple

from api.common.js_error import js_str
from api.common.js_json import js_number, utf16_sort_key
from api.companies.modules.packages import get_package, package_for_config_key
from api.reports import behandlingshistorik_labels as labels
from api.reports.behandlingshistorik_periods import PeriodDecisionTwins, owner_reopen_details, period_decision_kind, period_decision_object
from api.reports.behandlingshistorik_types import BehandlingshistorikCategory
from api.reports.behandlingshistorik_values import (
  RawActor,
  RawEvent,
  Row,
  State,
  describe_lines,
  diff_fields,
  entry_voucher,
  finite,
  finite_set,
  fmt_amount,
  fmt_kronor,
  fmt_value,
  instant,
  joined,
  length,
  normalise_actor_type,
  num_of,
  same,
  strings,
  text_of,
  to_ms,
  to_number,
  truncate,
  user_actor,
  voucher_label,
)
from api.reports.system_rules import SOURCE_TYPE_LABELS_SV

RATTELSE_DUPLICATE_WINDOW_MS = 30_000
ACCOUNTING_METHOD_MID_YEAR_GUARD = "accounting_method_mid_year"
"""`new_state.guard` of an accounting method corrected in a year that already had posted verifikat."""

LINK_AUDIT_TABLES = frozenset({"skattekonto_transactions", "transactions", "transaction_voucher_links"})
"""The audited tables whose rows name a verifikat they were linked to or moved from."""


@dataclass(slots=True)
class NormaliseContext:
  rattelse_metadata_at: Mapping[str, Sequence[float]] = field(default_factory=dict)
  """When each verifikat's metadata rättelser were made (ms), to leave out the trigger's duplicate UPDATE row."""
  entry_by_id: Mapping[str, Row] = field(default_factory=dict)
  linked_entry_by_id: Mapping[str, Row] | None = None
  """The verifikat link rows name, read by id whatever their period; None when nothing was looked up."""
  period_decision_twins: PeriodDecisionTwins = field(default_factory=PeriodDecisionTwins)


def is_booked(status: object) -> bool:
  """A posted or reversed entry, i.e. a real bokföringspost."""
  return status in ("posted", "reversed")


# ── verifikat and rättelser ─────────────────────────────────────────────


def commit_event_from_entry(entry: Row) -> RawEvent | None:
  """commitEventFromEntry: the bokföringspost, dated by its registreringstidpunkt."""
  if not is_booked(entry["status"]) or not entry["committed_at"]:
    return None
  method, source_type = entry["commit_method"], entry["source_type"]
  details = [f"Datum: {entry['entry_date']}"]
  if entry["description"]:
    details.append(f"Text: {truncate(entry['description'])}")
  details.append(f"Källa: {SOURCE_TYPE_LABELS_SV.get(source_type, source_type) if source_type else 'Okänd'}")
  if method == "migration" and entry["reverses_id"]:
    # The storno of an SIE undo or a reviewed duplicate repair: imported history taken back out, not imported.
    details.append("Bokföringssätt: Makulering av importerad verifikation (SIE)")
  elif method:
    details.append(f"Bokföringssätt: {labels.COMMIT_METHOD_LABELS.get(method, method)}")
  if entry["reverses_id"]:
    details.append("Vändningsverifikation (storno)")
  if entry["correction_of_id"]:
    details.append("Rättelseverifikation")
  event: RawEvent = {
    "id": f"entry:{entry['id']}",
    "occurred_at": instant(entry, "committed_at"),
    "category": "verifikation",
    "code": "journal_entry.committed",
    "event": "Verifikation bokförd",
    "object": entry_voucher(entry),
    "actor": {
      "type": normalise_actor_type(entry["committed_actor_type"] or ("api_key" if method == "api_key" else None)),
      "user_id": entry["user_id"],
      "actor_label": entry["committed_actor_label"],
    },
    "details": details,
    "source": "journal_entries",
    "count": 1,
  }
  if role := entry.get("committed_auth_role"):
    event["verified"] = {"role": role, "user_id": entry.get("committed_auth_uid")}
  return event


def rattelse_event(row: Row, entry_by_id: Mapping[str, Row]) -> RawEvent:
  """rattelseEvent: a rättelse in the same verifikat, or the correction history an SIE file carried."""
  details: list[str] = []
  imported = row.get("source") == "sie_import"
  where = " i källsystemet" if imported else ""
  if imported or row["rattelse_type"] != "metadata":
    for word, lines in (("Strukna", row["struck_lines"]), ("Tillagda", row["added_lines"])):
      if length(lines):
        details.append(f"{word} rader{where} ({len(lines)}): {describe_lines(lines)}")
  else:
    for label, column in (("Beskrivning", "description"), ("Datum", "entry_date")):
      before, after = row[f"old_{column}"], row[f"new_{column}"]
      if not same(before, after):
        details.append(f"{label}: {fmt_value(before)} → {fmt_value(after)}")
  actor: RawActor = {
    "type": normalise_actor_type(row.get("actor_type")),
    "user_id": row["actor"],
    "actor_label": row.get("actor_label"),
  }
  if imported:
    # Not a rättelse made here: SIE carries who corrected, never when, and created_at is the import's moment.
    if row.get("external_signature"):
      details.append(f"Signatur i källsystemet: {row['external_signature']}")
    details.append("Tidpunkt = registrering vid SIE-import; rättelsedatum saknas i SIE-formatet")
    code, event = "journal_entry.imported_correction_history", "Rättelsehistorik från källsystemet (SIE-import)"
    actor = {"type": "system", "user_id": None, "actor_label": "SIE-import"}
  elif row["rattelse_type"] == "lines":
    code, event = "journal_entry.corrected_lines", "Verifikation rättad i samma verifikat (rader)"
  else:
    code, event = "journal_entry.corrected_metadata", "Verifikation rättad i samma verifikat (text/datum)"
  return {
    "id": f"rattelse:{row['id']}",
    "occurred_at": instant(row, "created_at"),
    "category": "verifikation",
    "code": code,
    "event": event,
    "object": entry_voucher(entry_by_id.get(row["journal_entry_id"])),
    "actor": actor,
    "details": details,
    "source": "rattelse_log",
    "count": 1,
  }


# ── audit_log ───────────────────────────────────────────────────────────


def _row_user(row: Row) -> str | None:
  return row["user_id"] if row["user_id"] is not None else row["actor_id"]


def _base_actor(row: Row) -> RawActor:
  return {"type": normalise_actor_type(row.get("actor_type")), "user_id": _row_user(row), "actor_label": row.get("actor_label")}


def _event(
  row: Row,
  category: BehandlingshistorikCategory,
  code: str,
  event: str,
  object_: str | None = None,
  details: list[str] | None = None,
  *,
  actor: RawActor | None = None,
) -> RawEvent:
  return {
    "id": f"audit:{row['id']}",
    "occurred_at": instant(row, "created_at"),
    "category": category,
    "code": code,
    "event": event,
    "object": object_,
    "actor": actor or _base_actor(row),
    "details": details or [],
    "source": "audit_log",
    "count": 1,
  }


def _states(row: Row) -> tuple[State, State]:
  return row["old_state"] or {}, row["new_state"] or {}


def _state(row: Row) -> State:
  """The row after the change, or before it when it was deleted."""
  after = row["new_state"]
  return after if after is not None else row["old_state"] or {}


def _was_revoked(row: Row) -> bool:
  before, after = _states(row)
  return row["action"] == "UPDATE" and not before.get("revoked_at") and bool(after.get("revoked_at"))


def _reversal_actor(row: Row, ctx: NormaliseContext) -> RawActor:
  """Who reversed a verifikat. The trigger's REVERSE row carries who booked it; the storno's user_id is the reverser and its
  committed_actor_* the credential. Without the storno in the report the row speaks for itself."""
  storno = ctx.entry_by_id.get(text_of(_states(row)[1].get("reversed_by_id")) or "")
  if not storno or not storno["user_id"]:
    return _base_actor(row)
  if storno["committed_actor_type"]:
    return {"type": normalise_actor_type(storno["committed_actor_type"]), "user_id": storno["user_id"], "actor_label": storno["committed_actor_label"]}
  # An actor the row itself records (an SIE undo sets one) wins over an unattributed storno.
  return _base_actor(row) if (row.get("actor_type") or "user") != "user" else user_actor(storno["user_id"])


def _journal_entry(row: Row, ctx: NormaliseContext) -> RawEvent | None:
  before, after = _states(row)
  state = _state(row)
  object_ = voucher_label(state.get("voucher_series"), state.get("voucher_number"))
  header = [f"Datum: {fmt_value(before.get('entry_date'))}", f"Text: {fmt_value(before.get('description'))}"]
  match row["action"]:
    # COMMIT adds nothing: the bokföringspost itself comes from journal_entries, which predates the audit log.
    case "REVERSE":
      details = ["Bokförd verifikation vänd med en vändningsverifikation"]
      return _event(row, "verifikation", "journal_entry.reversed", "Verifikation makulerad (storno)", object_, details, actor=_reversal_actor(row, ctx))
    case "DELETE" if is_booked(before.get("status")):
      return _event(row, "verifikation", "journal_entry.deleted", "Bokförd verifikation raderad", object_, header)
    case "RESET_SNAPSHOT":
      # reset_fiscal_year archives the whole verifikat before deleting it; the trigger's DELETE row carries only the header.
      raw_lines = before.get("lines")
      lines = [
        f"{text_of(line.get('account_number')) or '?'}: debet {fmt_value(line.get('debit_amount'))}, kredit {fmt_value(line.get('credit_amount'))}"
        for line in (raw_lines if isinstance(raw_lines, list) else [])
      ]
      return _event(row, "verifikation", "journal_entry.reset_snapshot", "Verifikationsinnehåll arkiverat inför nollställning", object_, [*header, *lines])
    case "COMMITTED_AT_OVERRIDE":
      if object_ is None and row["record_id"]:
        object_ = f"Verifikat {row['record_id'][:8]}"
      details = [
        f"Förinställd tidpunkt: {fmt_value(after.get('preset_committed_at'))}",
        f"Verklig tidpunkt: {fmt_value(after.get('wall_clock'))}",
        f"Databasroll: {fmt_value(after.get('jwt_role'))}",
      ]
      return _event(row, "verifikation", "journal_entry.committed_at_override", "Registreringstidpunkt förinställd av systemkörning", object_, details)
    case "UPDATE" if is_booked(before.get("status")) or is_booked(after.get("status")):
      lines, keys = diff_fields(before, after, labels.JOURNAL_ENTRY_FIELDS)
      if not lines:
        return None
      # A metadata rättelse writes its log row (the true actor) and this trigger row (the entry's owner): the log row is kept.
      if set(keys) <= {"description", "entry_date"} and row["record_id"]:
        at = to_ms(row["created_at"])
        if any(abs(made - at) <= RATTELSE_DUPLICATE_WINDOW_MS for made in ctx.rattelse_metadata_at.get(row["record_id"], ())):
          return None
      return _event(row, "verifikation", "journal_entry.updated", "Verifikation ändrad", object_, lines)
  return None


def _account(row: Row) -> RawEvent | None:
  state = _state(row)
  number = text_of(state.get("account_number"))
  object_ = joined(number, text_of(state.get("account_name"))) if number else None
  match row["action"]:
    case "INSERT":
      details = [f"{label}: {value}" for label, key in (("Typ", "account_type"), ("Momskod", "default_vat_code")) if (value := text_of(state.get(key)))]
      return _event(row, "kontoplan", "account.created", "Konto tillagt", object_, details)
    case "UPDATE":
      lines, _ = diff_fields(row["old_state"], row["new_state"], labels.ACCOUNT_FIELDS)
      return _event(row, "kontoplan", "account.updated", "Konto ändrat", object_, lines) if lines else None
    case "DELETE":
      return _event(row, "kontoplan", "account.deleted", "Konto borttaget", object_)
  return None


def _settings(row: Row) -> RawEvent | None:
  before, after = _states(row)
  match row["action"]:
    case "INSERT":
      shown = (("Företagsform", "entity_type"), ("Redovisningsmetod", "accounting_method"), ("Momsperiod", "moms_period"))
      details = [f"{label}: {fmt_value(after[key], key)}" for label, key in shown if after.get(key)]
      return _event(row, "installningar", "settings.created", "Företagsinställningar skapade", text_of(after.get("company_name")), details)
    case "UPDATE":
      lines, _ = diff_fields(before, after, labels.SETTINGS_FIELDS)
      return _event(row, "installningar", "settings.updated", "Företagsinställningar ändrade", None, lines) if lines else None
    case "DELETE":
      return _event(row, "installningar", "settings.deleted", "Företagsinställningar raderade", text_of(before.get("company_name")))
  return None


def _period(row: Row, ctx: NormaliseContext) -> RawEvent | None:
  twins = ctx.period_decision_twins
  if row["id"] in twins.folded:
    return None
  # A decision row takes from its trigger row the period's name and, when that row names the same person, its actor with the
  # credential: the decision row records only 'user'. A trigger row naming someone else lends nothing.
  twin = twins.trigger_of.get(row["id"])
  actor = _base_actor(twin) if twin and _row_user(twin) == _row_user(row) else None
  state = _state(twin or row)
  start, end = text_of(state.get("period_start")), text_of(state.get("period_end"))
  span = f"{start} till {end}" if start and end else None
  object_ = text_of(state.get("name")) or span
  match row["action"]:
    case "INSERT":
      return _event(row, "period", "period.created", "Räkenskapsår skapat", object_, [span] if span else [])
    case "LOCK_PERIOD":
      return _event(row, "period", "period.locked", "Räkenskapsår låst", object_)
    case "CLOSE_PERIOD":
      return _event(row, "period", "period.closed", "Räkenskapsår stängt (bokslut)", object_)
    case "DELETE":
      return _event(row, "period", "period.deleted", "Räkenskapsår raderat", object_)
    case "UPDATE":
      return _period_update(row, object_, actor)
  return None


def _period_update(row: Row, object_: str | None, actor: RawActor | None) -> RawEvent | None:
  before, after = _states(row)

  def gone(key: str) -> bool:
    return bool(before.get(key)) and not after.get(key)

  def came(key: str) -> bool:
    return bool(after.get(key)) and not before.get(key)

  # The two reopens go ahead of the unlock: both clear the lock too.
  if period_decision_kind(row) == "reopened_by_owner":
    event = "Räkenskapsår öppnat igen av ägaren (bokslutet återförs med storno)"
    named = object_ or period_decision_object(row, "reopened_by_owner")
    return _event(row, "period", "period.reopened", event, named, owner_reopen_details(after), actor=actor)
  if gone("closed_externally"):
    event = "Räkenskapsår öppnat igen (markeringen som stängt i tidigare system ångrad)"
    return _event(row, "period", "period.reopened_externally", event, object_ or period_decision_object(row, "reopened_externally"), actor=actor)
  if gone("locked_at"):
    return _event(row, "period", "period.unlocked", "Räkenskapsår upplåst", object_ or period_decision_object(row, "unlocked"), actor=actor)
  if came("closed_externally"):
    event = "Räkenskapsår markerat som stängt i tidigare system"
    return _event(row, "period", "period.closed_externally", event, object_ or period_decision_object(row, "closed_externally"), actor=actor)
  if came("locked_at"):
    return _event(row, "period", "period.locked", "Räkenskapsår låst", object_)
  if came("is_closed"):
    return _event(row, "period", "period.closed", "Räkenskapsår stängt (bokslut)", object_)
  lines, _ = diff_fields(before, after, labels.PERIOD_FIELDS)
  return _event(row, "period", "period.updated", "Räkenskapsår ändrat", object_, lines) if lines else None


def _api_key(row: Row) -> RawEvent | None:
  state = _state(row)
  object_ = text_of(state.get("name")) or text_of(state.get("key_prefix"))
  match row["action"]:
    case "INSERT":
      details: list[str] = []
      if length(state.get("scopes")):
        details.append(f"Behörigheter: {fmt_value(state['scopes'])}")
      if state.get("expires_at"):
        details.append(f"Giltig till: {fmt_value(state['expires_at'])}")
      return _event(row, "atkomst", "api_key.created", "API-nyckel skapad", object_, details)
    case "UPDATE" if _was_revoked(row):
      return _event(row, "atkomst", "api_key.revoked", "API-nyckel återkallad", object_)
    case "UPDATE":
      lines, _ = diff_fields(row["old_state"], row["new_state"], labels.API_KEY_FIELDS)
      return _event(row, "atkomst", "api_key.updated", "API-nyckel ändrad", object_, lines) if lines else None
    case "DELETE":
      return _event(row, "atkomst", "api_key.deleted", "API-nyckel raderad", object_)
  return None


def _service_account(row: Row) -> RawEvent | None:
  object_ = text_of(_state(row).get("name"))
  if row["action"] == "INSERT":
    return _event(row, "atkomst", "service_account.created", "Tjänstekonto skapat", object_)
  if _was_revoked(row):
    return _event(row, "atkomst", "service_account.revoked", "Tjänstekonto återkallat", object_)
  return None


def _package_choice(row: Row) -> RawEvent | None:
  """A package or a data choice switched on or off by the company; a capability key row is entitlement state and renders nothing."""
  if row["action"] not in ("INSERT", "UPDATE"):
    return None
  after = _states(row)[1]
  key, source, enabled = text_of(after.get("capability_key")) or "", text_of(after.get("source")), after.get("enabled") is True
  if key in labels.DATA_CHOICE_OBJECTS and source == "company":
    code, event = ("data_choice.switched_on", "Inställning påslagen") if enabled else ("data_choice.switched_off", "Inställning avstängd")
    return _event(row, "installningar", code, event, labels.DATA_CHOICE_OBJECTS[key], ["Källa: företagets eget val"])
  package_id = package_for_config_key(key)
  package = get_package(package_id) if package_id else None
  if package is None:
    return None
  origin = {"suggestion": ["Källa: godkänt förslag"], "company": ["Källa: företagets eget val"]}
  code, event = ("package.switched_on", "Paket påslaget") if enabled else ("package.switched_off", "Paket avstängt")
  return _event(row, "installningar", code, event, package.name_sv, origin.get(source or ""))


# ── rules for booking and attest ────────────────────────────────────────


def _item_line_label(line: str) -> str:
  """ "konto 6212 moms 25 %": one invoice line's booking under a supplier-invoice rule ('6212:25')."""
  account, *rest = line.split(":")
  rate = rest[0] if rest else "undefined"
  return f"konto {account} utan moms" if rate == "0" else f"konto {account} moms {rate} %"


def _version_details(state: State) -> list[str]:
  version = finite(state, "version")
  return [] if version is None else [f"Version: {js_number(version)}"]


def _grant(row: Row) -> RawEvent | None:
  """A rule for automatic booking: an automatkontering (BFNAR 2013:2 p. 9.16), dated when accepted, superseded or revoked."""
  state = _state(row)
  supplier_invoice = text_of(state.get("operation_type")) == "create_supplier_invoice_from_inbox"
  counterparty = text_of(state.get("counterparty_label"))
  if counterparty is None:
    counterparty = "okänd leverantör" if supplier_invoice else text_of(state.get("counterparty_key")) or "okänd motpart"
  limit = finite(state, "amount_limit_sek")
  limit_text = "" if limit is None else f", upp till {fmt_kronor(limit)} kr{' inklusive moms' if supplier_invoice else ''}"
  object_ = f"Regel för automatisk bokföring{' av leverantörsfakturor' if supplier_invoice else ''}: {counterparty}{limit_text}"
  if row["action"] == "INSERT":
    details = _grant_terms(state, counterparty, supplier_invoice=supplier_invoice)
    return _event(row, "installningar", "grant.accepted", "Regel för automatisk bokföring godkänd", object_, details)
  if not _was_revoked(row):
    return None
  code, event = "grant.revoked", "Regel för automatisk bokföring återkallad"
  if state.get("revoked_reason") == "superseded":
    code, event = "grant.superseded", "Regel för automatisk bokföring ersatt av ny version"
  return _event(row, "installningar", code, event, object_, _version_details(state))


def _grant_terms(state: State, counterparty: str, *, supplier_invoice: bool) -> list[str]:
  """What the rule permits, one line per term."""
  details = _version_details(state)
  vat = text_of(state.get("vat_treatment"))
  vat_label = labels.GRANT_VAT_LABELS.get(vat, vat) if vat else None
  if account := text_of(state.get("account_number")):
    details.append(f"Bokföring: konto {account}{f', {vat_label}' if vat_label else ''}")
  if supplier_invoice:
    if supplier_id := text_of(state.get("supplier_id")):
      details.append(f"Leverantör: {counterparty} ({supplier_id})")
    if lines := strings(state.get("item_lines")):
      details.append(f"Fakturarader: {', '.join(map(_item_line_label, lines))}")
    if vat_label:
      kind = text_of(state.get("reverse_charge_kind"))
      details.append(f"Momsbehandling: {vat_label}{f' ({labels.GRANT_REVERSE_CHARGE_LABELS.get(kind, kind)})' if kind else ''}")
    details.append("Gäller: fakturor från inkorgen i SEK med underlag, som bokförs när de registreras")
  if accounts := strings(state.get("line_accounts")):
    details.append(f"Konton i verifikatet: {', '.join(accounts)}")
  monthly = finite_set(state, "monthly_limit_sek")
  if monthly is not None:
    details.append(f"Högst per månad: {fmt_kronor(monthly)} kr")
  scopes = {"api_key": "Gäller: en namngiven API-nyckel", "service_account": "Gäller: ett namngivet tjänstekonto"}
  details.append(scopes.get(text_of(state.get("credential_scope")) or "", "Gäller: alla nycklar i företaget"))
  if valid_from := text_of(state.get("valid_from")):
    details.append(f"Gäller från: {valid_from[:10]}")
  return details


def _grant_settings(row: Row) -> RawEvent | None:
  before, after = _states(row)
  paused = after.get("paused") is True
  if row["action"] not in ("INSERT", "UPDATE") or (row["action"] == "UPDATE" and (before.get("paused") is True) == paused):
    return None
  code, event = ("grants.paused", "Automatisk bokföring enligt regler pausad")
  if not paused:
    code, event = ("grants.resumed", "Automatisk bokföring enligt regler återupptagen")
  return _event(row, "installningar", code, event, "Alla regler för automatisk bokföring")


def _booking_review_criteria(state: State) -> str:
  """ "konto 6250, Google Cloud, från 5 000 kr, omvänd betalningsskyldighet": what a block matches."""
  parts: list[str] = []
  if accounts := strings(state.get("accounts")):
    parts.append(f"{'konto' if len(accounts) == 1 else 'konton'} {', '.join(accounts)}")
  if counterparty := text_of(state.get("counterparty_label")) or text_of(state.get("counterparty_key")):
    parts.append(counterparty)
  amount_from = finite_set(state, "amount_from_sek")
  if amount_from is not None:
    parts.append(f"från {fmt_kronor(amount_from)} kr")
  if vat := text_of(state.get("vat_treatment")):
    parts.append(labels.BOOKING_REVIEW_VAT_LABELS.get(vat, vat))
  return ", ".join(parts)


def _booking_review_rule(row: Row) -> RawEvent | None:
  """A hard block: while it is active, a bank row it matches is booked only by a person, from its review."""
  state = _state(row)
  object_ = f"Spärr: {_booking_review_criteria(state) or 'okänd'}"
  details = _version_details(state)
  if row["action"] == "INSERT":
    details.append("Gäller: bokningar av bankrader som spärren träffar bokförs bara av en person, från granskningen")
    if note := text_of(state.get("note")):
      details.append(f"Anteckning: {note}")
    if valid_from := text_of(state.get("valid_from")):
      details.append(f"Gäller från: {valid_from[:10]}")
    return _event(row, "installningar", "booking_review_rule.created", "Spärr för bokföring tillagd", object_, details)
  if not _was_revoked(row):
    return None
  code, event = "booking_review_rule.archived", "Spärr för bokföring arkiverad"
  if state.get("revoked_reason") == "superseded":
    code, event = "booking_review_rule.superseded", "Spärr för bokföring ersatt av ny version"
  return _event(row, "installningar", code, event, object_, details)


def _kronor_or(value: object, unset: str) -> str:
  if value is None:
    return unset
  number = to_number(value)
  return f"{fmt_kronor(number)} kr" if math.isfinite(number) else fmt_value(value)


def _attest_rule_value(key: str, value: object) -> str:
  match key:
    case "threshold_amount":
      return _kronor_or(value, "alla fakturor")
    case "two_step_from_sek":
      return _kronor_or(value, "aldrig")
    case "mode":
      return "alla attestanter" if value == "all" else "en attestant räcker"
    case "attesters" | "pre_attesters":
      return f"{length(value)} st"
    case "project_attesters":
      return f"{len(value) if isinstance(value, dict) else 0} projekt"
    case _:
      return fmt_value(value)


_NAMED_ATTESTERS: dict[str, list[str] | dict[str, str]] = {"attesters": [], "pre_attesters": [], "project_attesters": {}}
"""The rules that name people: counted in the report, so a swap is seen only by comparing them. Each with its empty value."""


def _attest_policy(row: Row) -> RawEvent | None:
  before, after = _states(row)
  details: list[str] = []
  if row["action"] == "INSERT":
    for key, label in labels.ATTEST_POLICY_RULES.items():
      # A rule newer than the row is not stated, nor a förattest nobody is named for.
      unused = key in ("pre_attesters", "project_attesters") and same(after.get(key), _NAMED_ATTESTERS[key])
      if key in after and not unused:
        details.append(f"{label}: {_attest_rule_value(key, after[key])}")
    return _event(row, "installningar", "attest_policy.created", "Attestregler för leverantörsfakturor sparade", "Leverantörsfakturor", details)
  if row["action"] != "UPDATE":
    return None
  for key, label in labels.ATTEST_POLICY_RULES.items():
    old, new = _attest_rule_value(key, before.get(key)), _attest_rule_value(key, after.get(key))
    if (not same(before.get(key), after.get(key))) if key in _NAMED_ATTESTERS else old != new:
      details.append(f"{label}: {old} → {new}")
  if not details:
    return None
  return _event(row, "installningar", "attest_policy.updated", "Attestregler för leverantörsfakturor ändrade", "Leverantörsfakturor", details)


def _attest_substitute(row: Row) -> RawEvent | None:
  before, after = _states(row)
  deleted = row["action"] == "DELETE"
  if not deleted and row["action"] != "INSERT":
    return None
  state = before if deleted else after
  code, event = ("attest_substitute.removed", "Ersättare för attest borttagen") if deleted else ("attest_substitute.added", "Ersättare för attest vald")
  period = f"Period: {fmt_value(state.get('starts_on'))} till {fmt_value(state.get('ends_on'))}"
  return _event(row, "installningar", code, event, "Leverantörsfakturor", [period])


def _attest_limit(row: Row) -> RawEvent | None:
  """How much one attester's approval covers."""
  before, after = _states(row)
  scope_value = after.get("scope") if after.get("scope") is not None else before.get("scope")
  scope, object_ = ("granskning av bokningar", "Bokföring") if scope_value == "booking_review" else ("leverantörsfakturor", "Leverantörsfakturor")
  old, new = (_kronor_or(state.get("max_amount_sek"), "ingen gräns") for state in (before, after))
  match row["action"]:
    case "INSERT":
      return _event(row, "installningar", "attest_limit.set", f"Attestgräns satt för {scope}", object_, [f"Gräns: {new}"])
    case "UPDATE" if old != new:
      return _event(row, "installningar", "attest_limit.changed", f"Attestgräns ändrad för {scope}", object_, [f"Gräns: {old} → {new}"])
    case "DELETE":
      return _event(row, "installningar", "attest_limit.removed", f"Attestgräns borttagen för {scope}", object_, [f"Gräns: {old}"])
  return None


def _contract_revenue(row: Row) -> RawEvent | None:
  """The method and account of pågående arbeten."""
  before, after = _states(row)

  def method(state: State) -> str:
    return labels.CONTRACT_REVENUE_METHOD_LABELS.get(text_of(state.get("method")) or "") or fmt_value(state.get("method"))

  def terms(state: State) -> list[str]:
    return [f"Metod: {method(state)}", f"Konto för upparbetade intäkter: {fmt_value(state.get('revenue_account'))}"]

  def event(verb: str, text: str, details: list[str]) -> RawEvent:
    return _event(row, "installningar", f"contract_revenue_settings.{verb}", text, "Pågående arbeten", details)

  match row["action"]:
    case "INSERT":
      return event("created", "Metod och konto för pågående arbeten valda", terms(after))
    case "UPDATE":
      details: list[str] = []
      if not same(before.get("method"), after.get("method")):
        details.append(f"Metod: {method(before)} → {method(after)}")
      if not same(before.get("revenue_account"), after.get("revenue_account")):
        details.append(f"Konto för upparbetade intäkter: {fmt_value(before.get('revenue_account'))} → {fmt_value(after.get('revenue_account'))}")
      return event("updated", "Metod eller konto för pågående arbeten ändrat", details) if details else None
    case "DELETE":
      return event("deleted", "Pågående arbeten används inte längre", terms(before))
  return None


# ── connections ─────────────────────────────────────────────────────────


def _mail_connection(row: Row) -> RawEvent | None:
  """A mailbox the receipt hunt reads underlag from: connected, and disconnected with whether the provider confirmed it."""
  before, after = _states(row)
  object_ = text_of(after.get("email_address")) or text_of(before.get("email_address"))
  match row["action"]:
    case "INSERT":
      scopes = after.get("scopes")
      return _event(row, "atkomst", "mail_connection.connected", "Brevlåda ansluten", object_, [f"Behörighet: {fmt_value(scopes)}"] if length(scopes) else [])
    case "DELETE":
      revocation = text_of(after.get("provider_revocation"))
      details = [f"Återkallad hos leverantören: {labels.MAIL_REVOCATION_LABELS.get(revocation, revocation)}"] if revocation else []
      return _event(row, "atkomst", "mail_connection.disconnected", "Brevlåda frånkopplad", object_, details)
  return None


def _label_collection_values(state: State) -> State:
  labelled = dict(state)
  for key, values in labels.COLLECTION_CONNECTION_VALUE_LABELS.items():
    if isinstance(value := state.get(key), str):
      labelled[key] = values.get(value, value)
  return labelled


def _collection_connection(row: Row) -> RawEvent | None:
  """The collections connection: the consent, the provider's terms, activation and ending, and every change to its rules. A change
  the status poll stored carries no person and shows as the system."""
  before, after = _states(row)
  state = _state(row)
  object_ = text_of(state.get("display_name"))
  match row["action"]:
    case "INSERT":
      details = [f"Villkor lästa och godkända i appen: version {fmt_value(state.get('catalogue_terms_version'))}"]
      if dpa := text_of(state.get("dpa_version")):
        details.append(f"Personuppgiftsvillkor: version {fmt_value(dpa)}")
      return _event(row, "atkomst", "collection_connection.consented", "Påminnelser och inkasso: aktivering påbörjad", object_, details)
    case "DELETE":
      return _event(row, "atkomst", "collection_connection.deleted", "Koppling för påminnelser och inkasso borttagen", object_)
    case "UPDATE":
      lines, _ = diff_fields(_label_collection_values(before), _label_collection_values(after), labels.COLLECTION_CONNECTION_FIELDS)
      status = text_of(after.get("state"))
      changed = labels.COLLECTION_CONNECTION_STATE_EVENTS.get(status) if status and status != text_of(before.get("state")) else None
      if changed:
        return _event(row, "atkomst", changed["code"], changed["event"], object_, lines)
      terms = text_of(after.get("terms_version"))
      if terms and terms != text_of(before.get("terms_version")):
        return _event(row, "atkomst", "collection_connection.terms_accepted", "Inkassobolagets villkor godkända", object_, [f"Version: {terms}", *lines])
      if lines:
        return _event(row, "installningar", "collection_connection.updated", "Regler för påminnelser och inkasso ändrade", object_, lines)
  return None


# ── registers with no wording of their own ──────────────────────────────


class _Register(NamedTuple):
  code_prefix: str
  noun: str
  fields: dict[str, str]
  object_keys: tuple[str, ...]


_REGISTERS: dict[str, _Register] = {
  "dimensions": _Register("dimension", "Dimension", labels.DIMENSION_FIELDS, ("name",)),
  "dimension_values": _Register("dimension_value", "Dimensionsvärde", labels.DIMENSION_FIELDS, ("code", "name")),
  "account_dimension_rules": _Register(
    "dimension_rule",
    "Dimensionsregel",
    {"requirement": "Krav", "account_from": "Konto från", "account_to": "Konto till"},
    ("account_from", "account_to"),
  ),
  "accrual_schedules": _Register("accrual_schedule", "Periodiseringsplan", labels.ACCRUAL_FIELDS, ("description",)),
  "mapping_rules": _Register("mapping_rule", "Konteringsregel", labels.MAPPING_RULE_FIELDS, ("rule_name",)),
  "categorization_templates": _Register("categorization_template", "Konteringsmall för motpart", labels.CATEGORIZATION_TEMPLATE_FIELDS, ("counterparty_name",)),
  "booking_template_library": _Register("booking_template", "Konteringsmall", labels.BOOKING_TEMPLATE_FIELDS, ("name",)),
  "cash_accounts": _Register("cash_account", "Bankkonto", labels.CASH_ACCOUNT_FIELDS, ("name", "ledger_account")),
  # Both keys on every action: a created or deleted default must name the account, not just the currency.
  "invoice_payee_defaults": _Register(
    "invoice_payee_default", "Standardkonto för kundfakturor", labels.INVOICE_PAYEE_DEFAULT_FIELDS, ("currency", "cash_account_id")
  ),
}


def _register(row: Row) -> RawEvent | None:
  register = _REGISTERS[row["table_name"]]
  state = _state(row)
  object_ = joined(*(text_of(state.get(key)) for key in register.object_keys))
  match row["action"]:
    case "INSERT":
      return _event(row, "installningar", f"{register.code_prefix}.created", f"{register.noun} skapad", object_)
    case "UPDATE":
      lines, _ = diff_fields(row["old_state"], row["new_state"], register.fields)
      return _event(row, "installningar", f"{register.code_prefix}.updated", f"{register.noun} ändrad", object_, lines) if lines else None
    case "DELETE":
      return _event(row, "installningar", f"{register.code_prefix}.deleted", f"{register.noun} borttagen", object_)
  return None


def _cash_account(row: Row) -> RawEvent | None:
  before, after = _states(row)
  if row["action"] == "DELETE" and "deleted_transactions" in after:
    # A user removing an unbooked account: the account is old_state, what went with it new_state.
    details = [f"Obokförda transaktioner borttagna: {fmt_value(after['deleted_transactions'])}"]
    object_ = joined(text_of(before.get("name")), text_of(before.get("ledger_account")))
    return _event(row, "installningar", "cash_account.deleted", "Bankkonto borttaget", object_, details)
  return _register(row)


# ── documents and imports: only what the rows themselves can no longer show ─


def _document(row: Row) -> RawEvent | None:
  if row["action"] != "DELETE":
    return None
  return _event(row, "ovrigt", "document.deleted", "Underlag borttaget", text_of(_states(row)[0].get("file_name")))


def _sie_import(row: Row) -> RawEvent | None:
  if row["action"] != "DELETE":
    return None
  return _event(row, "import", "sie_import.deleted", "SIE-importlogg raderad", text_of(_states(row)[0].get("filename")))


def _bank_file_import(row: Row) -> RawEvent | None:
  if row["action"] != "DELETE":
    return None
  return _event(row, "import", "bank_file_import.deleted", "Bankfilsimport raderad", text_of(_states(row)[0].get("filename")))


def _sie_import_chunk(row: Row) -> RawEvent | None:
  if row["action"] != "COMMIT":
    return None
  state = _states(row)[1]
  entries = state.get("entries")
  details = [f"Del: {fmt_value(state.get('phase'))} {fmt_value(state.get('chunk_no'))}", f"Kontrollsumma: {fmt_value(state.get('payload_hash'))}"]
  for entry in entries if isinstance(entries, list) else []:
    details.append(f"{voucher_label(entry.get('series'), entry.get('voucherNumber')) or 'null'}: {fmt_value(entry.get('id'))}")
  return _event(row, "import", "sie_import.chunk_committed", "SIE-importdel bokförd", text_of(state.get("import_id")), details)


# ── bank rows and skattekonto rows linked to verifikat ──────────────────


def linked_entry_ids(rows: Iterable[Row]) -> list[str]:
  """linkedEntryIds: the verifikat ids the link rows (skattekonto, bank anchors) name, before and after."""
  states = (state or {} for row in rows if row["table_name"] in LINK_AUDIT_TABLES for state in (row["old_state"], row["new_state"]))
  return list(dict.fromkeys(entry_id for state in states if (entry_id := text_of(state.get("journal_entry_id")))))


def _linked_entry_label(entry_id: str, ctx: NormaliseContext) -> str:
  """The voucher label, "utkast" before it is numbered, "borttaget" when it no longer exists, "okänt" when it was not looked up."""
  entry = (ctx.linked_entry_by_id or {}).get(entry_id) or ctx.entry_by_id.get(entry_id)
  if entry:
    return entry_voucher(entry) or "utkast"
  return "okänt" if ctx.linked_entry_by_id is None else "borttaget"


def _bank_anchor(row: Row, ctx: NormaliseContext) -> RawEvent | None:
  """A bank row's booking moved to another verifikat or released. The pointer (transactions) and the junction
  (transaction_voucher_links, with its role and allocated amount) are logged apart; a first booking writes no row."""
  is_link, deleted = row["table_name"] == "transaction_voucher_links", row["action"] == "DELETE"
  if row["action"] != "UPDATE" and not (is_link and deleted):
    return None
  before, after = _states(row)
  old_entry = text_of(before.get("journal_entry_id"))
  new_entry = None if deleted else text_of(after.get("journal_entry_id"))
  if not old_entry or old_entry == new_entry:
    return None
  details = [f"Verifikat: {_linked_entry_label(old_entry, ctx)}{f' → {_linked_entry_label(new_entry, ctx)}' if new_entry else ''}"]
  object_ = None
  if is_link:
    if transaction_id := text_of(before.get("transaction_id")):
      details.append(f"Bankhändelse: {transaction_id}")
    if role := text_of(before.get("role")):
      details.append(f"Roll: {labels.BANK_LINK_ROLE_LABEL.get(role, role)}")
    allocated = finite_set(before, "allocated_amount")
    if allocated is not None:
      details.append(f"Belopp: {fmt_amount(allocated)}")
    event = "Bankkoppling flyttad till annat verifikat" if new_entry else "Bankkoppling borttagen"
  else:
    state = _state(row)
    object_ = joined(text_of(state.get("date")), text_of(state.get("description")))
    amount = finite_set(state, "amount")
    if amount is not None:
      details.append(f"Belopp: {fmt_amount(amount)} {text_of(state.get('currency')) or 'SEK'}")
    event = "Bankhändelse flyttad till annat verifikat" if new_entry else "Bankhändelsens koppling till verifikat borttagen"
  return _event(row, "verifikation", f"{'bank_link' if is_link else 'bank_transaction'}.{'moved' if new_entry else 'released'}", event, object_, details)


def _skattekonto_link(row: Row, ctx: NormaliseContext) -> RawEvent | None:
  """A skattekonto row linked, unlinked, ignored or restored. A link to the verifikat Bokför created for the row (source_id = the
  row) reads as booked."""
  if row["action"] != "UPDATE":
    return None
  before, after = _states(row)
  old_entry, new_entry = text_of(before.get("journal_entry_id")), text_of(after.get("journal_entry_id"))
  was_ignored, ignored = before.get("is_ignored") is True, after.get("is_ignored") is True
  if old_entry == new_entry and was_ignored == ignored:
    return None

  details: list[str] = []
  amount = finite_set(after, "belopp_skatteverket")
  if amount is not None:
    details.append(f"Belopp: {fmt_amount(amount)} kr")
  if old_entry == new_entry:
    code, event = ("skattekonto.ignored", "Skattekontohändelse ignorerad")
    if not ignored:
      code, event = ("skattekonto.restored", "Ignorerad skattekontohändelse återställd")
  else:
    if old_entry and new_entry:
      code, event = "skattekonto.relinked", "Skattekontohändelse kopplad om"
      details.append(f"Verifikat: {_linked_entry_label(old_entry, ctx)} → {_linked_entry_label(new_entry, ctx)}")
    elif new_entry:
      entry = (ctx.linked_entry_by_id or {}).get(new_entry)
      booked = bool(entry and entry["source_type"] in ("system", "tax_account") and entry["source_id"] and entry["source_id"] == row["record_id"])
      code, event = ("skattekonto.booked", "Skattekontohändelse bokförd") if booked else ("skattekonto.linked", "Skattekontohändelse kopplad till verifikat")
      details.append(f"Verifikat: {_linked_entry_label(new_entry, ctx)}")
    else:
      code, event = "skattekonto.unlinked", "Skattekontohändelsens koppling borttagen"
      details.append(f"Verifikat: {_linked_entry_label(old_entry or '', ctx)}")
    if was_ignored != ignored:
      details.append(f"Ignorerad: {fmt_value(was_ignored)} → {fmt_value(ignored)}")
  return _event(row, "beslut", code, event, joined(text_of(after.get("transaktionsdatum")), text_of(after.get("transaktionstext"))), details)


# ── payroll ─────────────────────────────────────────────────────────────


def _employee_pay(row: Row) -> RawEvent | None:
  """An employee's pay basis: the starting values when the employee is created, the changed values after."""
  state, after = _state(row), _states(row)[1]
  object_ = joined(text_of(state.get("first_name")), text_of(state.get("last_name")))
  match row["action"]:
    case "INSERT":
      # What was set; an unset field or a "no" adds nothing.
      shown = ((label, after.get(key), key) for key, label in labels.EMPLOYEE_PAY_FIELDS.items())
      details = [f"{label}: {fmt_value(value, key)}" for label, value, key in shown if value is not False and fmt_value(value, key) != "(tomt)"]
      return _event(row, "installningar", "employee.created", "Anställd upplagd med lönegrunder", object_, details)
    case "UPDATE":
      lines, _ = diff_fields(row["old_state"], row["new_state"], labels.EMPLOYEE_PAY_FIELDS)
      return _event(row, "installningar", "employee.pay_basis_updated", "Lönegrunder ändrade", object_, lines) if lines else None
  return None


def _payroll_config(row: Row) -> RawEvent | None:
  """The statutory payroll constants, BFN's own "procentsats för automatkontering av sociala avgifter" example: one global row per
  year."""
  before, after = _states(row)
  year = _state(row).get("config_year")
  object_ = None if year is None else f"Löneår {js_str(year)}"
  actor: RawActor = {
    "type": normalise_actor_type(row.get("actor_type")) if (row.get("actor_type") or "user") != "user" else "user" if row["user_id"] else "system",
    "user_id": row["user_id"],
    "actor_label": row.get("actor_label"),
  }
  match row["action"]:
    case "INSERT":
      event = "Lönekonstanter tillagda (arbetsgivaravgifter, basbelopp, schabloner)"
      return _event(row, "installningar", "payroll_config.created", event, object_, actor=actor)
    case "UPDATE":
      keys = sorted({*before, *after} - {"id", "created_at"}, key=utf16_sort_key)
      lines, _ = diff_fields(before, after, {key: key for key in keys})
      return _event(row, "installningar", "payroll_config.updated", "Lönekonstanter ändrade", object_, lines, actor=actor) if lines else None
    case "DELETE":
      return _event(row, "installningar", "payroll_config.deleted", "Lönekonstanter borttagna", object_, actor=actor)
  return None


# ── actions that matter regardless of table ─────────────────────────────

_GLOBAL_ACTION_EVENTS = {
  "SECURITY_EVENT": ("security.event", "Säkerhetshändelse"),
  "INTEGRITY_FAILURE": ("integrity.failure", "Integritetskontroll misslyckades"),
  "RETENTION_BLOCK": ("retention.blocked", "Radering stoppad av arkiveringskravet"),
  "DOCUMENT_DELETE_BLOCKED": ("document.delete_blocked", "Radering av underlag stoppad"),
}


def _global_action(row: Row) -> RawEvent:
  code, event = _GLOBAL_ACTION_EVENTS[row["action"]]
  return _event(row, "ovrigt", code, event, row["table_name"], [row["description"]] if row["description"] else [])


def _guard_candidate(candidate: object, ctx: NormaliseContext) -> str:
  """One flagged bank row: date, amount, why, and the verifikat it already carries."""
  if not isinstance(candidate, dict):
    return js_str(candidate)
  amount, reason = num_of(candidate.get("amount")), text_of(candidate.get("match_reason"))
  # The direction is already in the event, so the sign adds nothing.
  head = joined(text_of(candidate.get("date")) or "(okänt datum)", None if amount is None else fmt_amount(abs(amount))) or ""
  label = entry_voucher(ctx.entry_by_id.get(text_of(candidate.get("journal_entry_id")) or ""))
  why = labels.DUPLICATE_MATCH_REASON_LABELS.get(reason, reason) if reason else None
  tail = [part for part in (why, f"verifikation {label}" if label else None) if part]
  return f"{head} ({', '.join(tail)})" if tail else head


def _guard_bypassed(row: Row, ctx: NormaliseContext) -> RawEvent | None:
  """A guard the user overrode. The bypass path writes the row, so the wording is built from its structured new_state, not from the
  writer's own English description."""
  state = _states(row)[1]
  guard = text_of(state.get("guard")) or ""
  if guard == ACCOUNTING_METHOD_MID_YEAR_GUARD:
    return _accounting_method_correction(row, state)
  meta = labels.GUARD_LABELS.get(guard)
  if meta is None:
    return None

  invoice_number = text_of(state.get("supplier_invoice_number")) or text_of(state.get("invoice_number"))
  object_ = None
  if entry := ctx.entry_by_id.get(text_of(state.get("journal_entry_id")) or ""):
    object_ = entry_voucher(entry)
  elif invoice_number:
    object_ = f"{'Leverantörsfaktura' if state.get('supplier_invoice_number') else 'Kundfaktura'} {invoice_number}"
  details = [
    f"Kontroll: {meta['check']}{f' {invoice_number}' if invoice_number else ''}",
    "Orsak: användaren valde att bokföra ändå (force)",
  ]
  amount = num_of(state.get("payment_amount"))
  if amount is not None:
    account = text_of(state.get("payment_account"))
    paid = f"{fmt_amount(amount)} {text_of(state.get('payment_currency')) or 'SEK'}, {text_of(state.get('payment_date')) or '(okänt datum)'}"
    details.append(f"Betalning: {paid}{f', konto {account}' if account else ''}")
  found = state.get("candidates")
  candidates = found if isinstance(found, list) else []
  if state.get("detector_failed") is True:
    details.append("Kontrollen kunde inte köras om vid bokföringstillfället.")
  elif not candidates:
    details.append("Kontrollen hittade inga möjliga dubbletter vid bokföringstillfället.")
  else:
    listed = "; ".join(_guard_candidate(candidate, ctx) for candidate in candidates)
    details.append(f"Möjliga dubbletter vid bokföringstillfället ({len(candidates)}): {listed}")
  return _event(row, "verifikation", meta["code"], meta["event"], object_, details)


def _accounting_method_correction(row: Row, state: State) -> RawEvent:
  """The accounting method corrected mid-year: the settings row shows the change, this one why, and what the year already held."""
  details = [
    f"Redovisningsmetod: {fmt_value(state.get('from'), 'accounting_method')} → {fmt_value(state.get('to'), 'accounting_method')}",
    f"Skäl: {text_of(state.get('reason')) or '(inget angivet)'}",
  ]
  posted = num_of(state.get("posted_entries"))
  if posted is not None:
    details.append(f"Bokförda verifikationer i räkenskapsåret vid rättelsen: {js_number(posted)}")
  if timed := num_of(state.get("method_timed_entries")):
    details.append(f"Varav bokförda av fakturaflödet enligt tidigare metod: {js_number(timed)} (oförändrade)")
  event = "Redovisningsmetod rättad under räkenskapsåret"
  return _event(row, "installningar", "settings.accounting_method_corrected", event, text_of(state.get("fiscal_year")), details)


# ── dispatch ────────────────────────────────────────────────────────────

_BY_TABLE: dict[str, Callable[[Row], RawEvent | None]] = {
  "chart_of_accounts": _account,
  "company_settings": _settings,
  "api_keys": _api_key,
  "service_accounts": _service_account,
  "company_capability_config": _package_choice,
  "company_grants": _grant,
  "company_grant_settings": _grant_settings,
  "company_attest_policies": _attest_policy,
  "company_attest_limits": _attest_limit,
  "company_attest_substitutes": _attest_substitute,
  "booking_review_rules": _booking_review_rule,
  "contract_revenue_settings": _contract_revenue,
  "document_attachments": _document,
  "salary_payroll_config": _payroll_config,
  "mail_connections": _mail_connection,
  "collection_connections": _collection_connection,
  "sie_imports": _sie_import,
  "sie_import_chunks": _sie_import_chunk,
  "bank_file_imports": _bank_file_import,
  "employees": _employee_pay,
  **dict.fromkeys(_REGISTERS, _register),
  "cash_accounts": _cash_account,
}
_BY_TABLE_IN_CONTEXT: dict[str, Callable[[Row, NormaliseContext], RawEvent | None]] = {
  "journal_entries": _journal_entry,
  "fiscal_periods": _period,
  "skattekonto_transactions": _skattekonto_link,
  "transactions": _bank_anchor,
  "transaction_voucher_links": _bank_anchor,
}


def audit_row_to_event(row: Row, ctx: NormaliseContext | None = None) -> RawEvent | None:
  """auditRowToEvent: the event of one audit_log row, None for a row that says nothing."""
  ctx = ctx or NormaliseContext()
  # Ahead of the other global actions: a bypassed guard has its own wording, not an untyped "Säkerhetshändelse".
  if row["action"] == "GUARD_BYPASSED":
    return _guard_bypassed(row, ctx)
  if row["action"] in _GLOBAL_ACTION_EVENTS:
    return _global_action(row)
  table = row["table_name"] or ""
  if in_context := _BY_TABLE_IN_CONTEXT.get(table):
    return in_context(row, ctx)
  normalise = _BY_TABLE.get(table)
  return normalise(row) if normalise else None
