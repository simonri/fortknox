"""Behandlingshistorik (BFL 5 kap. 11 §, BFNAR 2013:2 p. 9.16), port of src/lib/reports/behandlingshistorik.ts.

The statutory processing history has two limbs: every bokföringspost that entered the system with its registreringsdatum, in order,
including corrections and who or what registered it; and the changes to the bookkeeping system that affect how posts are processed,
and when they were made. This is a read model over the stores that already record both, turned into one chronological list of
events. It never writes.

- Fiscal-year mode (no range): every posted or reversed entry of the period whenever it was committed (bokslut and storno land after
  period_end), every system change logged inside the period's dates, and the audit rows about the period's entries whenever logged.
- Date-range mode: what happened between those dates.

Its parts: the reads in behandlingshistorik_repository, the events in behandlingshistorik_audit (with _periods), _imports and _other,
the wording in _labels and _values."""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Literal
from uuid import UUID
from zoneinfo import ZoneInfo

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.agent.suggestion_log.receipts import DecisionReceipt, build_decision_receipts, period_receipt_context
from api.arkiv.predicates import PREDICATE_LABELS
from api.common.js_collation import root_collation_key
from api.common.js_json import to_js_value, utf16_sort_key
from api.reports.app_releases import fetch_app_releases
from api.reports.behandlingshistorik_audit import NormaliseContext, audit_row_to_event, commit_event_from_entry, linked_entry_ids, rattelse_event
from api.reports.behandlingshistorik_imports import bank_file_import_event, migration_reset_event, sie_import_events
from api.reports.behandlingshistorik_other import (
  app_release_events,
  arkiv_activity_events,
  collection_case_events,
  collection_decision_event,
  company_fact_events,
  decision_events,
)
from api.reports.behandlingshistorik_periods import pair_period_decision_rows
from api.reports.behandlingshistorik_repository import BehandlingshistorikRepository, behandlingshistorik_decisions, behandlingshistorik_sources
from api.reports.behandlingshistorik_types import (
  BEHANDLINGSHISTORIK_CATEGORIES,
  BEHANDLINGSHISTORIK_CATEGORY_LABELS,
  BehandlingshistorikCategory,
  BehandlingshistorikEvent,
  BehandlingshistorikReport,
  BehandlingshistorikSource,
)
from api.reports.behandlingshistorik_values import RawEvent, UserLabels, format_actor_label, format_verified_label, is_within, to_ms
from api.reports.repository import ReportRepository
from api.reports.xlsx_export import export_filename, integer_column, report_to_workbook, text_column

_STOCKHOLM = ZoneInfo("Europe/Stockholm")

_SOURCE_ORDER: dict[BehandlingshistorikSource, int] = {
  "journal_entries": 0,
  "audit_log": 1,
  "rattelse_log": 2,
  "migration_reset": 3,
  "sie_import": 4,
  "bank_file_import": 5,
  "collection_case": 6,
  "suggestion_log": 7,
}


@dataclass(frozen=True, slots=True)
class ReportFile:
  buffer: bytes
  content_type: str
  filename: str


async def resolve_user_labels_from_profiles(session: AsyncSession, user_ids: Sequence[str], company_id: UUID | str) -> dict[str, str]:
  """resolveUserLabelsFromProfiles: each user's label (e-mail, else full name) by user id, for those that have one. A deleted account
  has none in `profiles`, so its id is looked up in rattelse_actor_names next: the name erasure kept for this company only (BFL 5
  kap. 5 §, 7 kap. 2 §)."""
  rows = await session.execute(
    text("""
      SELECT ids.id::text AS id,
             coalesce(nullif(p.email, ''), nullif(p.full_name, ''), nullif(r.email, ''), nullif(r.full_name, '')) AS label
      FROM unnest(CAST(:ids AS uuid[])) AS ids(id)
      LEFT JOIN profiles p ON p.id = ids.id
      LEFT JOIN rattelse_actor_names r ON r.user_id = ids.id AND r.company_id = CAST(:c AS uuid)
    """),
    {"ids": list(user_ids), "c": str(company_id)},
  )
  return {row.id: row.label for row in rows if row.label}


def format_stockholm_timestamp(iso: str) -> str:
  """formatStockholmTimestamp: '2026-08-21 10:15:03' in Swedish local time; the input when it is no timestamp."""
  try:
    at = datetime.fromisoformat(iso)
  except ValueError:
    return iso
  return (at if at.tzinfo else at.replace(tzinfo=UTC)).astimezone(_STOCKHOLM).strftime("%Y-%m-%d %H:%M:%S")


# ── ordering and burst collapse ─────────────────────────────────────────


def sort_events(events: Sequence[RawEvent]) -> list[RawEvent]:
  """sortEvents: chronological, then by source, then by id."""
  return sorted(events, key=lambda e: (to_ms(e["occurred_at"]), _SOURCE_ORDER[e["source"]], root_collation_key(e["id"])))


@dataclass(frozen=True, slots=True)
class CollapseRule:
  min_size: int
  event: str
  noun: str
  category: BehandlingshistorikCategory
  mode: Literal["accounts", "documents"]


COLLAPSIBLE: dict[str, CollapseRule] = {
  "account.created": CollapseRule(10, "Kontoplan upplagd", "konton", "kontoplan", "accounts"),
  "account.updated": CollapseRule(10, "Kontoplan ändrad", "konton", "kontoplan", "accounts"),
  "account.deleted": CollapseRule(10, "Konton borttagna ur kontoplanen", "konton", "kontoplan", "accounts"),
  "document.deleted": CollapseRule(3, "Underlag borttagna", "underlag", "ovrigt", "documents"),
  "skattekonto.linked": CollapseRule(10, "Skattekontohändelser kopplade till verifikat", "händelser", "beslut", "documents"),
  "skattekonto.unlinked": CollapseRule(10, "Skattekontohändelsers kopplingar borttagna", "händelser", "beslut", "documents"),
  "skattekonto.ignored": CollapseRule(10, "Skattekontohändelser ignorerade", "händelser", "beslut", "documents"),
  "skattekonto.restored": CollapseRule(10, "Ignorerade skattekontohändelser återställda", "händelser", "beslut", "documents"),
}
"""The event codes that come in bursts: seeding a kontoplan writes about 1 000 rows, a receipt clean-up deletes dozens of underlag."""

BURST_GAP_MS = 120_000
MAX_LISTED_OBJECTS = 5


def collapse_bursts(events: Sequence[RawEvent]) -> list[RawEvent]:
  """collapseBursts: consecutive events of a collapsible code by one actor within a short gap become one summary event ("Kontoplan
  upplagd: 41 konton"). The events must be sorted."""
  collapsed: list[RawEvent] = []
  run: list[RawEvent] = []

  def flush() -> None:
    if run:
      rule = COLLAPSIBLE[run[0]["code"]]
      collapsed.extend(run if len(run) < rule.min_size else [_summarise(run, rule)])
      run.clear()

  for event in events:
    if event["code"] not in COLLAPSIBLE:
      flush()
      collapsed.append(event)
      continue
    if run and not _continues(run[-1], event):
      flush()
    run.append(event)
  flush()
  return collapsed


def _continues(previous: RawEvent, event: RawEvent) -> bool:
  same_actor = all((previous["actor"][key] or "") == (event["actor"][key] or "") for key in ("type", "user_id", "actor_label"))
  return previous["code"] == event["code"] and same_actor and to_ms(event["occurred_at"]) - to_ms(previous["occurred_at"]) <= BURST_GAP_MS


def _summarise(run: Sequence[RawEvent], rule: CollapseRule) -> RawEvent:
  first = run[0]
  details: list[str] = []
  if rule.mode == "accounts":
    if numbers := sorted((number for e in run if (number := (e["object"] or "").split(" ")[0])), key=utf16_sort_key):
      details.append(f"Konton {numbers[0]} till {numbers[-1]}")
    if first["code"] == "account.updated":
      changed = dict.fromkeys(detail.split(":")[0] for e in run for detail in e["details"])
      if changed:
        details.append(f"Ändrade fält: {', '.join(changed)}")
  elif names := list(dict.fromkeys(e["object"] for e in run if e["object"])):
    listed, rest = ", ".join(names[:MAX_LISTED_OBJECTS]), len(names) - MAX_LISTED_OBJECTS
    details.append(f"{listed} och {rest} till" if rest > 0 else listed)
  return {
    "id": f"{first['id']}:bulk",
    "occurred_at": first["occurred_at"],
    "category": rule.category,
    "code": f"{first['code']}.bulk",
    "event": rule.event,
    "object": f"{len(run)} {rule.noun}",
    "actor": first["actor"],
    "details": details,
    "source": "audit_log",
    "count": len(run),
  }


# ── generator ───────────────────────────────────────────────────────────


async def generate_behandlingshistorik(
  session: AsyncSession,
  company_id: UUID | str,
  *,
  period_id: UUID | str,
  from_date: str | None = None,
  to_date: str | None = None,
  categories: Sequence[BehandlingshistorikCategory] | None = None,
  app_version: str | None = None,
  now: datetime | None = None,
) -> BehandlingshistorikReport | None:
  """generateBehandlingshistorik: the report of a fiscal period, or of the (inclusive, ISO) dates inside it that the caller has
  validated; None for a period that is not the company's."""
  company_id = str(company_id)
  settings_repo = ReportRepository(session)
  period = await settings_repo.fiscal_period(company_id, str(period_id))
  if period is None:
    return None
  company = await settings_repo.company_settings(company_id) or {}
  fiscal_year = not (from_date or to_date)
  start = from_date if from_date is not None else period["period_start"]
  end = to_date if to_date is not None else period["period_end"]
  from_at = datetime.fromisoformat(start).replace(tzinfo=UTC)
  to_at = datetime.fromisoformat(end).replace(tzinfo=UTC) + timedelta(days=1) - timedelta(milliseconds=1)

  raw, user_labels = await _collect(session, company_id, period["id"], from_at, to_at, fiscal_year=fiscal_year)
  events = collapse_bursts(sort_events(raw))
  if categories:
    events = [e for e in events if e["category"] in categories]

  user_ids = {id_ for e in events for id_ in (e["actor"]["user_id"], e["verified"]["user_id"] if "verified" in e else None) if id_}
  if unnamed := sorted(user_ids - user_labels.keys()):
    user_labels |= await resolve_user_labels_from_profiles(session, unnamed, company_id)
  by_category: dict[BehandlingshistorikCategory, int] = dict.fromkeys(BEHANDLINGSHISTORIK_CATEGORIES, 0)
  for event in events:
    by_category[event["category"]] += 1
  return {
    "company": {"name": company.get("company_name") or "", "org_number": company.get("org_number")},
    "period": {"id": period["id"], "name": period["name"], "start": period["period_start"], "end": period["period_end"]},
    "range": {"from": start, "to": end},
    "mode": "fiscal_year" if fiscal_year else "date_range",
    "generated_at": to_js_value(now or datetime.now(UTC)),
    "app_version": app_version,
    "total_events": len(events),
    "by_category": by_category,
    "events": [_finalise(event, user_labels) for event in events],
    "category_filter": list(categories) if categories else None,
  }


async def _collect(
  session: AsyncSession, company_id: str, period_id: str, from_at: datetime, to_at: datetime, *, fiscal_year: bool
) -> tuple[list[RawEvent], dict[str, str]]:
  """Every event of the report, unordered, and the user labels the decisions' details already needed."""
  repo = BehandlingshistorikRepository(session, company_id)
  from_ms, to_bound = to_ms(from_at.isoformat()), to_ms(to_at.isoformat())

  def inside(event: RawEvent) -> bool:
    return is_within(event["occurred_at"], from_ms, to_bound)

  ledger = await behandlingshistorik_sources(session, company_id, period_id, from_at, to_at, fiscal_year)
  # Disjoint by created_at: the window's rows, then those about the period's verifikat logged outside it.
  audit_rows = [*ledger["audit"], *ledger["audit_outside"]]
  entry_by_id = {entry["id"]: entry for entry in ledger["entries"]}

  # (a) The bokföringsposter, from journal_entries, the complete source, and what was corrected in them.
  entries = [e for e in ledger["entries"] if fiscal_year or is_within(e["committed_at"], from_ms, to_bound)]
  raw = [event for entry in entries if (event := commit_event_from_entry(entry))]
  rattelse_metadata_at: dict[str, list[float]] = {}
  for row in ledger["rattelse"]:
    if row["rattelse_type"] == "metadata":
      rattelse_metadata_at.setdefault(row["journal_entry_id"], []).append(to_ms(row["created_at"]))
    raw.append(rattelse_event(row, entry_by_id))
  linked_ids = linked_entry_ids(audit_rows)
  ctx = NormaliseContext(
    rattelse_metadata_at=rattelse_metadata_at,
    entry_by_id=entry_by_id,
    linked_entry_by_id=await repo.linked_entries(linked_ids) if linked_ids else None,
    period_decision_twins=pair_period_decision_rows(audit_rows),
  )
  raw += [event for row in audit_rows if (event := audit_row_to_event(row, ctx))]

  # (b) System-wide changes (p. 9.16 second paragraph): program versions, the statutory payroll constants, and the facts, schema and
  # software versions of Arkiv.
  releases = await fetch_app_releases(session, from_ts=from_at, to_ts=to_at)
  raw += app_release_events([{**row, "first_seen_at": to_js_value(row["first_seen_at"])} for row in releases])
  raw += [event for row in await repo.global_audit_rows(from_at, to_at) if (event := audit_row_to_event(row))]
  for fact in await repo.company_facts(from_at, to_at):
    raw += filter(inside, company_fact_events(fact, lambda predicate: PREDICATE_LABELS.get(predicate, predicate)))
  raw += filter(inside, arkiv_activity_events(await repo.arkiv_activities()))

  # Imports and migrations.
  raw += filter(inside, (migration_reset_event(row, company_id) for row in await repo.migration_resets()))
  for row in await repo.sie_imports():
    # A support removal changed this year's verifikat, so the year's own report shows it whenever it happened, as it shows a later
    # storno.
    of_this_year = fiscal_year and (row["support_removal"] or {}).get("fiscal_period_id") == period_id
    raw += [event for event in sie_import_events(row) if inside(event) or (of_this_year and event["code"] == "sie_import.removed")]
  raw += filter(inside, map(bank_file_import_event, await repo.bank_file_imports()))

  # Invoices handed over to collection, the provider closing a case, and the company's decisions on it.
  cases = {row["id"]: row for row in await repo.collection_cases()}
  for case in cases.values():
    raw += filter(inside, collection_case_events(case))
  raw += [collection_decision_event(row, cases.get(row["case_id"])) for row in await repo.collection_decisions(from_at, to_at)]

  found = await behandlingshistorik_decisions(session, company_id, period_id, from_at, to_at, fiscal_year)
  receipts = build_decision_receipts(found["rows"], period_receipt_context(found))
  sponsors = await _name_sponsors(repo, receipts)
  user_labels = await resolve_user_labels_from_profiles(session, sponsors, company_id) if sponsors else {}
  return raw + decision_events(receipts, user_labels), user_labels


async def _name_sponsors(repo: BehandlingshistorikRepository, receipts: Sequence[DecisionReceipt]) -> list[str]:
  """withProposalSponsors: the person each agent proposal was staged for (the key's owner, a service account's sponsor, who chatted),
  put on its receipts; the ids of those people."""
  proposals = [p for r in receipts if (p := r["proposed_by"]) and p["actor_type"] != "user" and not p.get("user_id")]
  if proposals:
    sponsors = await repo.operation_sponsors(sorted({p["pending_operation_id"] for p in proposals}))
    for proposal in proposals:
      if sponsor := sponsors.get(proposal["pending_operation_id"]):
        proposal["user_id"] = sponsor
  return sorted({user_id for r in receipts if (p := r["proposed_by"]) and (user_id := p.get("user_id"))})


def _finalise(raw: RawEvent, user_labels: UserLabels) -> BehandlingshistorikEvent:
  actor = raw["actor"]
  event: BehandlingshistorikEvent = {
    "id": raw["id"],
    "occurred_at": raw["occurred_at"],
    "category": raw["category"],
    "code": raw["code"],
    "event": raw["event"],
    "object": raw["object"],
    "actor": {"type": actor["type"], "user_id": actor["user_id"], "label": format_actor_label(actor, user_labels)},
    "details": raw["details"],
    "source": raw["source"],
    "count": raw["count"],
  }
  if "verified" in raw:
    event["verified"] = {**raw["verified"], "label": format_verified_label(raw["verified"], user_labels)}
  return event


# ── export (xlsx / csv) ─────────────────────────────────────────────────


def actor_with_verified(event: Mapping[str, Any]) -> str:
  """actorWithVerified: the "Utförd av" cell: the actor, and the verified principal when the event has one."""
  label, verified = event["actor"]["label"], event.get("verified")
  return f"{label} (verifierat av databasen: {verified['label']})" if verified else label


def _event_cells(event: BehandlingshistorikEvent) -> list[Any]:
  return [
    format_stockholm_timestamp(event["occurred_at"]),
    BEHANDLINGSHISTORIK_CATEGORY_LABELS[event["category"]],
    event["event"],
    event["object"],
    actor_with_verified(event),
    " | ".join(event["details"]),
    event["code"],
    event["count"],
  ]


def behandlingshistorik_sheet_specs(report: BehandlingshistorikReport) -> list[dict[str, Any]]:
  period, window = report["period"], report["range"]
  text_headers = ("Tidpunkt", "Kategori", "Händelse", "Objekt", "Utförd av", "Detaljer", "Kod")
  return [
    {
      "name": "Behandlingshistorik",
      "columns": [*map(text_column, text_headers), integer_column("Antal")],
      "rows": report["events"],
      "map_row": _event_cells,
    },
    {
      "name": "Rapport",
      "columns": [text_column("Uppgift"), text_column("Värde")],
      "rows": [
        ["Rapport", "Behandlingshistorik (BFL 5 kap. 11 §, BFNAR 2013:2 p. 9.16)"],
        ["Företag", report["company"]["name"]],
        ["Organisationsnummer", report["company"]["org_number"] or ""],
        ["Räkenskapsår", f"{period['name']} ({period['start']} till {period['end']})"],
        ["Urval", "Hela räkenskapsåret" if report["mode"] == "fiscal_year" else f"{window['from']} till {window['to']}"],
        ["Antal händelser", str(report["total_events"])],
        ["Genererad", format_stockholm_timestamp(report["generated_at"])],
        ["Programversion", "okänd" if report["app_version"] is None else report["app_version"]],
        ["Tidszon", "Europe/Stockholm"],
      ],
      "map_row": list,
    },
  ]


async def build_behandlingshistorik_export(report: BehandlingshistorikReport, format_: Literal["csv", "xlsx"]) -> ReportFile:
  """buildBehandlingshistorikExport. CSV carries the events only; the metadata sheet is xlsx-only."""
  specs = behandlingshistorik_sheet_specs(report)
  day = report["period"]["end"] if report["mode"] == "fiscal_year" else report["range"]["to"]
  content_types = {"csv": "text/csv; charset=utf-8", "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"}
  buffer = await report_to_workbook(specs[:1] if format_ == "csv" else specs, book_type=format_)
  return ReportFile(buffer, content_types[format_], export_filename("behandlingshistorik", report["company"]["name"], day, format_))
